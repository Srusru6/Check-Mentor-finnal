"""PDF 输入适配与规范化（Ingestion Layer）。

目标：把"格式待定"的输入统一成分析层可直接消费的规范结构：

    data/<teacher>/
        main/*.md            # 教授代表作
        ref1/*.md            # 领域参考（可选）
        cited/*.md           # 额外参考论文（可选）
        metadata_items.json  # 文件名 -> {authors, publish_date, doi, is_core_journal}
        ingestion_manifest.json

设计要点
--------
1. **适配器注册表**：``resolve_sources`` 按优先级尝试已注册的 ``InputAdapter``。
   目前内置 PDF 文件 / PDF 目录 / ZIP / 清单 JSON / Markdown / 教师提交包等适配器；
   后续新增格式（docx、扫描件清单、机构导出包等）只需实现 ``InputAdapter``
   并调用 ``register_adapter``，无需改动分析层。教师提交包适配器不绑定单一
   schema，会自动识别常见中英文字段名、嵌套结构以及 ``summary.md`` 兜底。
2. **原论文优先**：本地 PDF 先转 Markdown；只有 DOI / arXiv ID / 链接的
   记录会先下载开放获取 PDF（``core/paper_fetch.py``），再走同一套转换，
   确保单篇分析读取的是论文全文而不是教师备注。无法获取全文时至少补充
   公开摘要。
3. **结构化 PDF 解析**：优先使用 ``pymupdf4llm`` 保留标题层级、表格与阅读顺序，
   文本过少时回退 PyMuPDF 原始抽取；配置 ``MINERU_TOKEN`` 时可对扫描件走
   MinerU 批处理。
4. **自动元数据**：正则提取 DOI / arXiv ID，再用 Crossref / arXiv API 补全
   标题、作者与发表时间；全部网络请求失败也能给出可用的本地启发式结果。
5. **幂等缓存**：按 PDF 内容 SHA-1 缓存转换结果；重复输入秒级返回。
   下载的 PDF 单独缓存在 ``cache/ingest/fetched/``。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol

import requests

from .paper_fetch import fetch_paper_abstract, fetch_paper_pdf

ROLES = ("main", "ref1", "cited")

# 本地抽取低于该字符数时视为"可能扫描件/解析失败"
MIN_USABLE_CHARS = 400

DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b", re.IGNORECASE)
ARXIV_NEW_RE = re.compile(r"arXiv[:\s]*(\d{4}\.\d{4,5}(?:v\d+)?)", re.IGNORECASE)
ARXIV_OLD_RE = re.compile(
    r"arXiv[:\s]*([a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)", re.IGNORECASE
)
ARXIV_URL_RE = re.compile(
    r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)",
    re.IGNORECASE,
)
NATURE_ARTICLE_RE = re.compile(
    r"https?://(?:www\.)?nature\.com/articles/([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

_HEADER_NOISE_RE = re.compile(
    r"^(page\s*\d+|第\s*\d+\s*页|doi\b|https?://|arxiv\b|vol\.|volume\b|preprint\b)",
    re.IGNORECASE,
)

CROSSREF_URL = "https://api.crossref.org/works/{doi}"
ARXIV_API_URL = "http://export.arxiv.org/api/query?id_list={arxiv_id}"
HTTP_HEADERS = {
    "User-Agent": "Check-Mentor/1.0 (automated academic report; mailto:noreply@example.com)"
}


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class SourcePaper:
    """一个待处理的原始论文来源。"""

    path: Path | None
    role: str = "main"
    inline_text: str | None = None
    metadata_hint: dict[str, Any] = field(default_factory=dict)
    origin: str = ""
    # 解析后附加到正文前的上下文（如教师填写的论文重要性说明）
    prefix_text: str = ""

    def label(self) -> str:
        if self.path is not None:
            return self.path.name
        return self.metadata_hint.get("title") or "inline"


@dataclass
class PaperMetadataInfo:
    title: str = ""
    authors: list[str] = field(default_factory=list)
    doi: str = ""
    arxiv_id: str = ""
    publish_date: str = ""
    venue: str = ""
    is_core_journal: bool = True
    metadata_source: str = "heuristic"

    def to_metadata_items(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "authors": self.authors,
            "doi": self.doi,
            "publish_date": self.publish_date,
            "is_core_journal": self.is_core_journal,
            "venue": self.venue,
            "metadata_source": self.metadata_source,
        }


@dataclass
class IngestedPaper:
    stem: str
    role: str
    md_text: str
    metadata: PaperMetadataInfo
    source: str
    converter: str
    content_hash: str


# ---------------------------------------------------------------------------
# 适配器协议与注册表
# ---------------------------------------------------------------------------


class InputAdapter(Protocol):
    name: str

    def can_handle(self, path: Path) -> bool:  # pragma: no cover - protocol
        ...

    def discover(self, path: Path) -> list[SourcePaper]:  # pragma: no cover
        ...


_ADAPTERS: list[InputAdapter] = []


def register_adapter(adapter: InputAdapter, *, front: bool = False) -> None:
    """注册输入适配器；``front=True`` 时拥有更高优先级。"""
    if front:
        _ADAPTERS.insert(0, adapter)
    else:
        _ADAPTERS.append(adapter)


def resolve_sources(input_path: str | Path) -> list[SourcePaper]:
    """把任意受支持的输入解析为 ``SourcePaper`` 列表。"""
    path = Path(input_path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"输入路径不存在: {path}")

    matched: list[str] = []
    for adapter in _ADAPTERS:
        if not adapter.can_handle(path):
            continue
        matched.append(adapter.name)
        papers = adapter.discover(path)
        if papers:
            return papers
    if matched:
        raise ValueError(
            f"适配器 {', '.join(matched)} 未能从 {path} 发现论文，"
            "请检查输入目录结构或清单文件。"
        )
    raise ValueError(
        f"无法识别输入格式: {path}。已注册适配器: "
        + ", ".join(a.name for a in _ADAPTERS)
    )


def _discover_in_directory(root: Path, suffixes: Iterable[str]) -> list[SourcePaper]:
    """发现目录中的论文，并递归识别 main/ref1/cited 角色。"""
    suffixes = tuple(s.lower() for s in suffixes)
    found: list[SourcePaper] = []

    role_dirs = {role: root / role for role in ROLES if (root / role).is_dir()}
    if role_dirs:
        for role, role_dir in role_dirs.items():
            for file in sorted(role_dir.rglob("*")):
                if file.is_file() and file.suffix.lower() in suffixes:
                    found.append(SourcePaper(path=file, role=role, origin=str(root)))
        if found:
            return found

    # 没有可用的角色目录时，回退为"目录内所有文件均视为主论文"
    base = root / "pdfs" if (root / "pdfs").is_dir() else root
    for file in sorted(base.rglob("*")):
        if file.is_file() and file.suffix.lower() in suffixes:
            found.append(SourcePaper(path=file, role="main", origin=str(root)))
    return found


class PdfFileAdapter:
    name = "pdf-file"

    def can_handle(self, path: Path) -> bool:
        return path.is_file() and path.suffix.lower() == ".pdf"

    def discover(self, path: Path) -> list[SourcePaper]:
        return [SourcePaper(path=path, role="main", origin=str(path.parent))]


class TextFileAdapter:
    name = "text-file"
    _suffixes = {".md", ".markdown", ".txt"}

    def can_handle(self, path: Path) -> bool:
        return path.is_file() and path.suffix.lower() in self._suffixes

    def discover(self, path: Path) -> list[SourcePaper]:
        text = path.read_text(encoding="utf-8", errors="replace")
        return [SourcePaper(path=path, role="main", inline_text=text, origin=str(path.parent))]


class ZipAdapter:
    name = "zip-bundle"

    def __init__(self, workspace_root: Path | None = None) -> None:
        self.workspace_root = workspace_root

    def can_handle(self, path: Path) -> bool:
        return path.is_file() and path.suffix.lower() == ".zip"

    def discover(self, path: Path) -> list[SourcePaper]:
        root = self.workspace_root or Path.cwd()
        digest = _hash_file(path)[:16]
        target = root / "cache" / "ingest" / "extracted" / digest
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            self._safe_extract(path, target)
        adapters = (PdfDirectoryAdapter(), MarkdownDirectoryAdapter())
        for adapter in adapters:
            papers = adapter.discover(target)
            if papers:
                for paper in papers:
                    paper.origin = str(path)
                return papers
        return []

    @staticmethod
    def _safe_extract(zip_path: Path, target: Path) -> None:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                member = Path(info.filename)
                if member.is_absolute() or ".." in member.parts:
                    continue  # 防 zip-slip
                destination = (target / member).resolve()
                if not destination.is_relative_to(target.resolve()):
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(destination, "wb") as dst:
                    shutil.copyfileobj(src, dst)


class PdfDirectoryAdapter:
    name = "pdf-directory"

    def can_handle(self, path: Path) -> bool:
        return path.is_dir() and any(path.rglob("*.pdf"))

    def discover(self, path: Path) -> list[SourcePaper]:
        return _discover_in_directory(path, {".pdf"})


class MarkdownDirectoryAdapter:
    name = "markdown-directory"
    _suffixes = {".md", ".markdown", ".txt"}

    def can_handle(self, path: Path) -> bool:
        if not path.is_dir():
            return False
        return any(p.suffix.lower() in self._suffixes for p in path.rglob("*") if p.is_file())

    def discover(self, path: Path) -> list[SourcePaper]:
        papers = _discover_in_directory(path, self._suffixes)
        for paper in papers:
            if paper.path is not None and paper.inline_text is None:
                paper.inline_text = paper.path.read_text(encoding="utf-8", errors="replace")
        return papers


# ---------------------------------------------------------------------------
# 教师提交包（raw_data/submission-*.zip）
# ---------------------------------------------------------------------------

SUBMISSION_FILENAME = "submission.json"
SUMMARY_FILENAMES = ("summary.md", "readme.md", "profile.md", "teacher.md", "info.md")

# 不是教师提交清单的运行时 JSON，避免误识别
_EXCLUDED_JSON_NAMES = {
    "metadata_items.json",
    "ingestion_manifest.json",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
}

_TEACHER_CONTAINER_KEYS = (
    "teacher", "teacherInfo", "teacher_info", "basicInfo", "basic_info",
    "profile", "applicant", "user", "author", "pi", "principalInvestigator",
    "contact", "info",
)
_TEACHER_NAME_KEYS = (
    "name", "teacherName", "teacher_name", "professorName", "professor",
    "applicantName", "applicant_name", "userName", "user_name", "fullName",
    "full_name", "chineseName", "chinese_name", "englishName", "english_name",
    "displayName", "realName", "personName",
)
_INSTITUTE_KEYS = (
    "institute", "institution", "organization", "department", "school",
    "university", "affiliation", "unit", "company", "workplace", "employer",
    "instituteName", "institutionName",
)
_PUBLICATION_LIST_KEYS = (
    "publications", "papers", "works", "achievements", "items",
    "publicationList", "publication_list", "paperList", "paper_list",
    "representativeWorks", "representative_works", "researchOutputs",
    "research_outputs", "articles", "outputs", "pubList",
)
_TITLE_KEYS = (
    "title", "paperTitle", "paper_title", "articleTitle", "article_title",
    "workTitle", "work_title", "name", "paperName", "paper_name",
    "zhTitle", "zh_title", "enTitle", "en_title",
)
_URL_KEYS = (
    "url", "link", "href", "paperUrl", "paper_url", "sourceUrl", "source_url",
    "doiUrl", "doi_url", "webUrl", "web_url", "pdfUrl", "pdf_url",
    "downloadUrl", "download_url", "publisherUrl", "publisher_url",
)
_DOI_KEYS = ("doi", "DOI", "digitalObjectIdentifier", "digital_object_identifier")
_ARXIV_KEYS = ("arxiv", "arxivId", "arxiv_id", "arxivUrl", "arxiv_url", "arxivID")
_IMPORTANCE_KEYS = (
    "importance", "significance", "contribution", "reason", "impact",
    "highlight", "selfEvaluation", "self_evaluation", "importanceStatement",
    "importance_statement", "whyImportant",
)
_NOTES_KEYS = (
    "notes", "note", "remark", "remarks", "comment", "comments",
    "description", "summary", "abstract", "abstractText", "abstract_text",
    "annotation", "additionalInfo", "additional_info", "details",
)
_AUTHOR_KEYS = ("authors", "author", "authorList", "author_list", "coauthors", "coAuthors")
_VENUE_KEYS = (
    "venue", "journal", "journalName", "journal_name", "conference",
    "conferenceName", "publication", "publisher", "source", "journalTitle",
)
_DATE_KEYS = (
    "publishDate", "publish_date", "publicationDate", "publication_date",
    "date", "issued", "published", "year", "publishYear", "publish_year",
)
_PDF_KEYS = (
    "pdf", "pdfPath", "pdf_path", "pdfFile", "pdf_file", "fileName",
    "file_name", "file", "attachment", "localPdf", "local_pdf",
)
_ROLE_KEYS = ("role", "type", "category", "paperType", "paper_type", "kind")
_PROFILE_KEYS = (
    "fullDocument", "full_document", "fullText", "full_text", "document",
    "markdown", "content", "text", "resume", "cv", "profileText",
    "profile_text", "selfIntroduction", "self_introduction", "bio",
    "introduction", "summary", "researchSummary", "research_summary",
)
_SECTION_LIST_KEYS = (
    "sections", "profileSections", "profile_sections", "contentSections",
    "content_sections", "parts", "researchAreas", "research_areas",
    "directions", "researchDirections", "research_directions",
)


def _ci_get(mapping: Any, keys: Iterable[str]) -> Any:
    """大小写不敏感地取字段。"""
    if not isinstance(mapping, dict):
        return None
    lowered = {str(key).lower(): value for key, value in mapping.items()}
    for key in keys:
        if key.lower() in lowered:
            return lowered[key.lower()]
    return None


def _as_text(value: Any) -> str:
    """把任意字段值压成一行文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        parts = [_as_text(item) for item in value]
        return ", ".join(part for part in parts if part).strip()
    if isinstance(value, dict):
        for key in ("name", "title", "value", "text", "content", "label"):
            text = _as_text(_ci_get(value, (key,)))
            if text:
                return text
        for item in value.values():
            text = _as_text(item)
            if text:
                return text
    return ""


def _as_list(value: Any) -> list[Any]:
    """把列表 / 单值 / 以 id 为键的字典统一为列表。"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        if _ci_get(value, _TITLE_KEYS) or _ci_get(value, _URL_KEYS):
            return [value]
        values = [item for item in value.values() if isinstance(item, (dict, str))]
        return values
    if isinstance(value, str):
        return [value] if value.strip() else []
    return []


def _split_authors(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = _as_text(value)
    if not text:
        return []
    return [part.strip() for part in re.split(r"[;,、，]\s*", text) if part.strip()]


def _extract_teacher(data: dict[str, Any]) -> tuple[str, str]:
    """从任意层级的教师字段中提取姓名与单位。"""
    name = ""
    institute = ""
    for container_key in _TEACHER_CONTAINER_KEYS:
        container = _ci_get(data, (container_key,))
        if isinstance(container, dict):
            name = name or _as_text(_ci_get(container, _TEACHER_NAME_KEYS))
            institute = institute or _as_text(_ci_get(container, _INSTITUTE_KEYS))
        elif (
            isinstance(container, str)
            and container.strip()
            and container_key.lower()
            in ("teacher", "professor", "applicant", "author", "pi", "principalinvestigator")
        ):
            # {"teacher": "张三"} 这类简写
            name = name or container.strip()
    if not name:
        name = _as_text(_ci_get(data, _TEACHER_NAME_KEYS))
    if not institute:
        institute = _as_text(_ci_get(data, _INSTITUTE_KEYS))
    return name, institute


def _publication_entries(data: Any) -> list[Any]:
    """收集顶层 / sections 内的所有论文条目。"""
    if isinstance(data, list):
        return list(data)
    if not isinstance(data, dict):
        return []

    entries: list[Any] = []
    direct = _ci_get(data, _PUBLICATION_LIST_KEYS)
    if direct is not None:
        entries.extend(_as_list(direct))

    for section in _as_list(_ci_get(data, _SECTION_LIST_KEYS)):
        if not isinstance(section, dict):
            continue
        for key in _PUBLICATION_LIST_KEYS:
            value = _ci_get(section, (key,))
            if value is not None:
                entries.extend(_as_list(value))
    return entries


def _looks_like_submission(data: Any) -> bool:
    if isinstance(data, list):
        return any(isinstance(item, str) for item in data) or any(
            isinstance(item, dict)
            and bool(_ci_get(item, _TITLE_KEYS + _URL_KEYS + _DOI_KEYS))
            for item in data
        )
    if not isinstance(data, dict):
        return False

    teacher_container = any(
        isinstance(container, dict)
        and bool(_ci_get(container, _TEACHER_NAME_KEYS + _INSTITUTE_KEYS))
        for container in (
            _ci_get(data, (key,)) for key in _TEACHER_CONTAINER_KEYS
        )
    )
    # 只有明确的自述结构才算提交；普通论文摘要不算
    strong_profile_keys = (
        "sections", "profileSections", "profile_sections", "contentSections",
        "content_sections", "fullDocument", "full_document", "profileText",
        "profile_text", "selfIntroduction", "self_introduction", "resume", "cv",
    )
    has_profile = bool(_ci_get(data, strong_profile_keys))
    entries = _publication_entries(data)
    if entries:
        def _manifest_like(item: Any) -> bool:
            if not isinstance(item, dict):
                return False
            return bool(
                _ci_get(item, ("path", "filePath", "file_path", "relativePath", "relative_path"))
            )

        submission_marker = bool(
            _ci_get(data, ("receiptId", "receipt_id", "submissionId", "submission_id"))
        ) or has_profile
        if all(_manifest_like(item) for item in entries) and not submission_marker:
            # path/role 清单交给 ManifestAdapter 处理
            return False

        publication_fields = (
            _TITLE_KEYS + _URL_KEYS + _DOI_KEYS + _ARXIV_KEYS
            + _IMPORTANCE_KEYS + _NOTES_KEYS + _VENUE_KEYS + _AUTHOR_KEYS
        )
        has_publication_content = any(
            isinstance(item, str)
            or (
                isinstance(item, dict)
                and bool(_ci_get(item, publication_fields))
            )
            for item in entries
        )
        if has_publication_content or teacher_container or has_profile:
            return True
        return False

    if has_profile or teacher_container:
        return True
    explicit = _ci_get(data, ("teacherName", "teacher_name", "professorName", "professor"))
    return bool(_as_text(explicit))


def _summary_candidates(root: Path) -> list[Path]:
    """只认 summary.md / readme.md 等明确的提交说明，避免把论文 Markdown 误判为清单。"""
    if not root.is_dir():
        return []
    return [root / name for name in SUMMARY_FILENAMES if (root / name).is_file()]


def _parse_summary_markdown(text: str) -> dict[str, Any]:
    """解析 ``summary.md`` 这类人类可读提交说明（姓名/单位/重要论文）。"""
    teacher_name = ""
    institute = ""
    name_match = re.search(
        r"(?:^|\n)\s*[-*]?\s*(?:姓名|教师姓名|老师姓名|姓名/Name|Name)\s*[:：]\s*(.+)",
        text,
        re.IGNORECASE,
    )
    if name_match:
        teacher_name = name_match.group(1).strip().splitlines()[0].strip()
    inst_match = re.search(
        r"(?:^|\n)\s*[-*]?\s*(?:单位|机构|院系|学校|Institution|Affiliation)\s*[:：]\s*(.+)",
        text,
        re.IGNORECASE,
    )
    if inst_match:
        institute = inst_match.group(1).strip().splitlines()[0].strip()

    publications: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    skip_words = re.compile(r"(提交说明|重要论文|代表论文|论文列表|导师资料|基本信息|联系方式)")
    for raw_line in text.splitlines():
        heading = re.match(r"^\s*#{2,4}\s*(?:\d+[.、)]\s*)?(.+?)\s*$", raw_line)
        if heading:
            title = heading.group(1).strip()
            if skip_words.search(title):
                current = None
                continue
            current = {"title": title}
            publications.append(current)
            continue
        if not current:
            continue
        link = re.search(
            r"(?:链接|网址|URL|Link|DOI)\s*[:：]\s*(\S+)", raw_line, re.IGNORECASE
        )
        if link:
            current["url"] = link.group(1).strip().strip("<>")
        importance = re.search(
            r"(?:重要性说明|重要性|说明|Importance)\s*[:：]\s*(.+)",
            raw_line,
            re.IGNORECASE,
        )
        if importance:
            current["importance"] = importance.group(1).strip()
        notes = re.search(r"(?:备注|其他说明|Notes?)\s*[:：]\s*(.+)", raw_line, re.IGNORECASE)
        if notes:
            current["notes"] = notes.group(1).strip()

    publications = [
        pub for pub in publications
        if pub.get("title") and (pub.get("url") or pub.get("importance") or pub.get("notes"))
    ]
    return {
        "teacher": {"name": teacher_name, "institute": institute},
        "publications": publications,
        "fullDocument": text,
    }


def _read_text_member(path: Path, encoding: str = "utf-8-sig") -> str:
    try:
        return path.read_text(encoding=encoding, errors="replace")
    except Exception:
        return ""


def _load_json_candidate(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return None


def _select_submission_data(candidates: list[tuple[str, Any]]) -> dict[str, Any] | None:
    """从多个 JSON 中选择最像提交清单的一个。"""
    best: tuple[int, dict[str, Any]] | None = None
    for name, data in candidates:
        if isinstance(data, list):
            data = {"publications": data}
        if not _looks_like_submission(data):
            continue
        score = 0
        if Path(name).name.lower() == SUBMISSION_FILENAME:
            score += 100
        if _publication_entries(data):
            score += 20
        name_value, _ = _extract_teacher(data)
        if name_value:
            score += 10
        if _ci_get(data, _PROFILE_KEYS) or _ci_get(data, _SECTION_LIST_KEYS):
            score += 5
        if best is None or score > best[0]:
            best = (score, data)
    return best[1] if best else None


def _zip_has_submission(path: Path) -> bool:
    """ZIP 中是否包含可识别的提交清单或 summary.md（不落盘）。"""
    try:
        with zipfile.ZipFile(path) as zf:
            names = [name for name in zf.namelist() if not name.endswith("/")]
            if not any(Path(name).suffix.lower() in (".json", ".md") for name in names):
                return False
            candidates: list[tuple[str, Any]] = []
            for name in names:
                suffix = Path(name).suffix.lower()
                if suffix == ".json" and Path(name).name.lower() not in _EXCLUDED_JSON_NAMES:
                    data = _load_json_candidate(zf.read(name).decode("utf-8-sig", errors="replace"))
                    if data is not None:
                        candidates.append((name, data))
                elif suffix == ".md" and Path(name).name.lower() in SUMMARY_FILENAMES:
                    parsed = _parse_summary_markdown(
                        zf.read(name).decode("utf-8-sig", errors="replace")
                    )
                    if parsed.get("publications") or _extract_teacher(parsed)[0]:
                        return True
            return _select_submission_data(candidates) is not None
    except Exception:
        return False


def _read_submission_json(path: Path) -> dict[str, Any] | None:
    """读取提交清单：支持目录、ZIP、JSON 文件或 summary.md。"""
    try:
        if path.is_dir():
            preferred = path / SUBMISSION_FILENAME
            if preferred.is_file():
                data = _load_json_candidate(_read_text_member(preferred))
                if isinstance(data, list):
                    return {"publications": data} if data else None
                if isinstance(data, dict) and _looks_like_submission(data):
                    return data
            candidates: list[tuple[str, Any]] = []
            for json_file in sorted(path.rglob("*.json")):
                if json_file.name.lower() in _EXCLUDED_JSON_NAMES:
                    continue
                data = _load_json_candidate(_read_text_member(json_file))
                if data is not None:
                    candidates.append((str(json_file.relative_to(path)), data))
            selected = _select_submission_data(candidates)
            if selected is not None:
                return selected
            for summary in _summary_candidates(path):
                parsed = _parse_summary_markdown(_read_text_member(summary))
                if parsed.get("publications") or _extract_teacher(parsed)[0]:
                    return parsed
            return None

        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as zf:
                names = [name for name in zf.namelist() if not name.endswith("/")]
                candidates = []
                for name in names:
                    if Path(name).suffix.lower() != ".json":
                        continue
                    if Path(name).name.lower() in _EXCLUDED_JSON_NAMES:
                        continue
                    data = _load_json_candidate(zf.read(name).decode("utf-8-sig", errors="replace"))
                    if data is not None:
                        candidates.append((name, data))
                selected = _select_submission_data(candidates)
                if selected is not None:
                    return selected
                for name in names:
                    if Path(name).name.lower() in SUMMARY_FILENAMES and Path(name).suffix.lower() == ".md":
                        parsed = _parse_summary_markdown(
                            zf.read(name).decode("utf-8-sig", errors="replace")
                        )
                        if parsed.get("publications") or _extract_teacher(parsed)[0]:
                            return parsed
            return None

        if path.suffix.lower() in (".json", ".md"):
            if path.suffix.lower() == ".md":
                parsed = _parse_summary_markdown(_read_text_member(path))
                return parsed if parsed.get("publications") or _extract_teacher(parsed)[0] else None
            data = _load_json_candidate(_read_text_member(path))
            if isinstance(data, list):
                return {"publications": data} if data else None
            if isinstance(data, dict) and _looks_like_submission(data):
                return data
    except Exception:
        return None
    return None


def _has_direct_submission(directory: Path) -> bool:
    """目录顶层是否直接放有提交清单（不递归，避免把上层目录误判为提交）。"""
    if not directory.is_dir():
        return False
    for name in (SUBMISSION_FILENAME, *SUMMARY_FILENAMES):
        candidate = directory / name
        if candidate.is_file() and _read_submission_json(candidate) is not None:
            return True
    for json_file in sorted(directory.glob("*.json")):
        if json_file.name.lower() in _EXCLUDED_JSON_NAMES:
            continue
        data = _load_json_candidate(_read_text_member(json_file))
        if data is not None and _looks_like_submission(data):
            return True
    return False


def _find_submission_sources(path: Path) -> list[Path]:
    """返回可能的提交根：含 JSON / summary.md 的目录，或含这些文件的 ZIP。"""
    if path.is_file():
        if path.suffix.lower() == ".zip":
            return [path] if _zip_has_submission(path) else []
        if path.suffix.lower() == ".json":
            return [path] if _read_submission_json(path) is not None else []
        if path.suffix.lower() == ".md":
            return [path] if _read_submission_json(path) is not None else []
        return []
    if not path.is_dir():
        return []

    found: list[Path] = []
    if _has_direct_submission(path):
        found.append(path)

    for zip_file in sorted(path.glob("*.zip")):
        if _zip_has_submission(zip_file):
            found.append(zip_file)
    for candidate in sorted(path.rglob("*")):
        if not candidate.is_dir() or candidate == path:
            continue
        # 不深入已经是提交根的目录，避免重复发现
        if any(parent in found for parent in candidate.parents):
            continue
        if _has_direct_submission(candidate):
            found.append(candidate)
    return found


def _submission_key(data: Any, item: Path) -> str:
    """提取可用于去重的提交标识（兼容任意字段命名）。"""
    if isinstance(data, dict):
        for key in ("receiptId", "receipt_id", "submissionId", "submission_id", "id"):
            value = _ci_get(data, (key,))
            text = _as_text(value)
            if text:
                return text
        name, _ = _extract_teacher(data)
        publications = _publication_entries(data)
        if name and publications:
            titles = []
            for publication in publications:
                if isinstance(publication, dict):
                    titles.append(_as_text(_ci_get(publication, _TITLE_KEYS)).lower())
                elif isinstance(publication, str):
                    titles.append(publication.strip().lower())
            return f"{name}|{len(publications)}|{'|'.join(sorted(titles)[:5])}"
    return str(item.resolve())


def _dedupe_submissions(items: list[Path]) -> list[Path]:
    """按 receiptId / 教师名去重（同一提交的 ZIP 与解压目录只保留一个）。"""
    unique: list[Path] = []
    seen: set[str] = set()
    for item in items:
        key = _submission_key(_read_submission_json(item), item)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _materialize_submission(path: Path) -> tuple[dict[str, Any] | None, Path]:
    """返回 (submission 数据, 可访问 PDF 的根目录)。ZIP 会解压到临时目录。"""
    if path.is_dir():
        return _read_submission_json(path), path
    if path.suffix.lower() == ".zip":
        target = Path(tempfile.mkdtemp(prefix="cm_submission_"))
        atexit.register(shutil.rmtree, target, ignore_errors=True)
        try:
            ZipAdapter._safe_extract(path, target)
        except Exception:
            return _read_submission_json(path), target
        # 优先找 submission.json；否则选择最像提交清单的 JSON / summary.md 所在目录
        matches = sorted(target.rglob(SUBMISSION_FILENAME))
        if matches:
            root = matches[0].parent
            return _read_submission_json(root), root
        candidate_roots: list[Path] = []
        for candidate in sorted(target.rglob("*")):
            if not candidate.is_dir():
                continue
            if candidate != target and any(parent in candidate_roots for parent in candidate.parents):
                continue
            if _read_submission_json(candidate) is not None:
                candidate_roots.append(candidate)
        root = candidate_roots[0] if candidate_roots else target
        return _read_submission_json(root), root
    return _read_submission_json(path), path.parent


def _submission_profile_text(
    data: dict[str, Any],
    root: Path | None = None,
    limit: int = 8000,
) -> str:
    """教师提交的课题组 / 研究方向自述，兼容 sections 与常见整文字段。"""
    chunks: list[str] = []
    for section in _as_list(_ci_get(data, _SECTION_LIST_KEYS)):
        if isinstance(section, str):
            text = section.strip()
            cleaned = clean_teacher_text(text, mode="profile")
            if cleaned:
                chunks.append(cleaned)
            continue
        if not isinstance(section, dict):
            continue
        content = _as_text(
            _ci_get(section, ("content", "text", "description", "summary", "items"))
        )
        if not content:
            continue
        cleaned = clean_teacher_text(content, mode="profile")
        if cleaned:
            title = _as_text(_ci_get(section, ("title", "name", "heading")))
            chunks.append((f"### {title}\n\n" if title else "") + cleaned)
    text = "\n\n".join(chunks).strip()

    if not text:
        text = clean_teacher_text(
            _as_text(_ci_get(data, _PROFILE_KEYS)), mode="profile"
        )
    if not text and root is not None:
        for summary in _summary_candidates(root):
            text = clean_teacher_text(_read_text_member(summary), mode="profile")
            if text:
                break
    return text[:limit]


def _publication_role(raw: dict[str, Any]) -> str:
    role = _as_text(_ci_get(raw, _ROLE_KEYS)).lower()
    if role in ROLES:
        return role
    if any(word in role for word in ("ref", "reference", "related", "cited")):
        return "ref1" if "cite" not in role else "cited"
    return "main"


def _publication_date(raw: dict[str, Any]) -> str:
    value = _ci_get(raw, _DATE_KEYS)
    if isinstance(value, dict):
        for key in ("date-parts", "date_parts", "year", "value", "text"):
            nested = _ci_get(value, (key,))
            if nested is not None:
                text = _as_text(nested).strip("[]() ")
                if text:
                    match = re.search(r"(?:19|20)\d{2}", text)
                    return match.group(0) if match else text[:40]
    text = _as_text(value).strip("[]() ")
    match = re.search(r"(?:19|20)\d{2}", text)
    return match.group(0) if match else text[:40]


def _normalize_publication(raw: Any) -> dict[str, Any] | None:
    """把任意命名的论文条目归一化为内部字段。"""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if DOI_RE.search(text) or text.lower().startswith(("http://", "https://")):
            return {"title": "", "url": text}
        return {"title": text}
    if not isinstance(raw, dict):
        return None

    title = _as_text(_ci_get(raw, _TITLE_KEYS))
    url = _as_text(_ci_get(raw, _URL_KEYS))
    doi = _as_text(_ci_get(raw, _DOI_KEYS))
    arxiv_id = _as_text(_ci_get(raw, _ARXIV_KEYS))
    pdf_value = _ci_get(raw, _PDF_KEYS)
    pdf = ""
    if isinstance(pdf_value, dict):
        pdf = _as_text(
            _ci_get(
                pdf_value,
                (
                    "storedName",
                    "stored_name",
                    "originalName",
                    "original_name",
                    "filename",
                    "fileName",
                    "path",
                    "url",
                    "href",
                    "name",
                ),
            )
        )
    else:
        pdf = _as_text(pdf_value)

    # 裸 DOI / arXiv 值兜底
    if not doi:
        doi = extract_doi(url) or extract_doi(title)
    if not arxiv_id:
        arxiv_id = extract_arxiv_id(url) or extract_arxiv_id(title)
    if not url and doi:
        url = f"https://doi.org/{doi}"
    if not url and arxiv_id:
        url = f"https://arxiv.org/abs/{arxiv_id}"
    if not title and url:
        stripped = url.split("?", 1)[0].rstrip("/")
        title = stripped.rsplit("/", 1)[-1].replace("_", " ").replace("-", " ").strip()

    return {
        "title": title,
        "url": url,
        "doi": doi,
        "arxiv_id": arxiv_id,
        "pdf": pdf,
        "importance": _as_text(_ci_get(raw, _IMPORTANCE_KEYS)),
        "notes": _as_text(_ci_get(raw, _NOTES_KEYS)),
        "authors": _split_authors(_ci_get(raw, _AUTHOR_KEYS)),
        "venue": _as_text(_ci_get(raw, _VENUE_KEYS)),
        "publish_date": _publication_date(raw),
        "role": _publication_role(raw),
        "is_core_journal": _ci_get(raw, ("is_core_journal", "core", "isCore")) not in (False, "false", "0", 0),
    }


def _publications_from_data(data: dict[str, Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in _publication_entries(data):
        pub = _normalize_publication(raw)
        if not pub:
            continue
        key = (
            pub.get("doi")
            or pub.get("arxiv_id")
            or pub.get("url")
            or pub.get("title")
            or ""
        ).lower().strip()
        if not key or key in seen:
            continue
        seen.add(key)
        normalized.append(pub)
    return normalized


def _build_publication_context(
    pub: dict[str, Any],
    teacher_name: str,
    institute: str,
    profile: str,
) -> str:
    """把一条 publication 记录转换为可供分析层读取的 Markdown 上下文。"""
    title = _as_text(pub.get("title")) or "Untitled"
    url = _as_text(pub.get("url"))
    importance = _as_text(pub.get("importance"))
    notes = _as_text(pub.get("notes"))
    doi = _as_text(pub.get("doi"))
    arxiv_id = _as_text(pub.get("arxiv_id"))
    venue = _as_text(pub.get("venue"))
    publish_date = _as_text(pub.get("publish_date"))
    authors = pub.get("authors") or []

    parts = [f"# {title}"]
    meta: list[str] = []
    if authors:
        meta.append("**Authors:** " + ", ".join(str(author) for author in authors))
    if venue:
        meta.append(f"**Venue:** {venue}")
    if publish_date:
        meta.append(f"**Year:** {publish_date}")
    if doi:
        meta.append(f"**DOI:** {doi}")
    if arxiv_id:
        meta.append(f"**arXiv:** {arxiv_id}")
    if meta:
        parts.append("\n".join(meta))
    if url:
        parts.append(f"**Source URL:** {url}")
    if importance:
        parts.append("## Importance (provided by the teacher)\n" + importance)
    if notes:
        parts.append("## Notes\n" + notes)
    if profile:
        parts.append("## Research group context\n" + profile)
    contact = " — ".join(part for part in (teacher_name, institute) if part)
    if contact:
        parts.append(f"**Submitted by:** {contact}")
    return "\n\n".join(parts)


def _submission_pdfs(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(
        pdf for pdf in root.rglob("*")
        if pdf.is_file() and pdf.suffix.lower() == ".pdf"
    )


def _resolve_submission_pdf(root: Path, raw: Any, used: set[Path]) -> Path | None:
    """解析 publication 的 pdf 字段（相对提交根目录），兼容字符串 / 字典。"""
    text = _as_text(raw)
    if not text:
        return None
    raw_path = Path(text.replace("\\", "/"))
    if raw_path.is_absolute() or ".." in raw_path.parts:
        return None  # 不接受提交包中的绝对路径 / 目录穿越
    try:
        root_resolved = root.resolve()
    except Exception:
        root_resolved = root

    candidates = [
        root / raw_path,
        root / "papers" / raw_path,
        root / "papers" / raw_path.name,
        root / raw_path.name,
    ]
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except Exception:
            continue
        if (
            resolved.is_file()
            and resolved.suffix.lower() == ".pdf"
            and resolved not in used
            and resolved.is_relative_to(root_resolved)
        ):
            return resolved

    # 文件名大小写不一致时按名称兜底
    wanted = raw_path.name.lower()
    for pdf in _submission_pdfs(root):
        if pdf.name.lower() == wanted and pdf not in used:
            return pdf
    return None


def _cjk_runs(text: str) -> list[str]:
    return [run for run in re.findall(r"[㐀-鿿]{2,}", text or "")]


def _match_submission_pdf(
    root: Path,
    title: str,
    doi: str,
    arxiv_id: str,
    used: set[Path],
) -> Path | None:
    """在整个提交包内按 DOI、arXiv ID 或标题（含中文）匹配 PDF。"""
    pdfs = [pdf for pdf in _submission_pdfs(root) if pdf not in used]
    if not pdfs:
        return None

    doi_slug = re.sub(r"[^0-9a-z]+", "", (doi or "").lower())
    arxiv_slug = re.sub(r"[^0-9a-z]+", "", (arxiv_id or "").lower())
    title_words = [
        word
        for word in re.sub(r"[^0-9a-z]+", " ", (title or "").lower()).split()
        if len(word) > 3
    ][:6]
    cjk_title = "".join(_cjk_runs(title))
    title_slug = re.sub(r"[^0-9a-z㐀-鿿]+", "", (title or "").lower())

    for pdf in pdfs:
        stem = pdf.stem.lower()
        name_slug = re.sub(r"[^0-9a-z]+", "", stem)
        cjk_name = "".join(_cjk_runs(stem))
        if doi_slug and doi_slug in name_slug:
            return pdf
        if arxiv_slug and arxiv_slug in name_slug:
            return pdf
        if len(title_slug) >= 8 and title_slug in re.sub(
            r"[^0-9a-z㐀-鿿]+", "", stem
        ):
            return pdf
        if cjk_title and (
            cjk_title in cjk_name or (len(cjk_name) >= 4 and cjk_name in cjk_title)
        ):
            return pdf
        # 任意一个足够长的中文标题片段命中即可（提交包文件名常被截断）
        if any(len(run) >= 3 and run in cjk_name for run in _cjk_runs(title)):
            return pdf
        if title_words and all(word in name_slug for word in title_words):
            return pdf
    return None


def _papers_from_submission(
    data: dict[str, Any],
    root: Path,
    origin: str,
    fallback_teacher: str = "",
) -> list[SourcePaper]:
    teacher_name, institute = _extract_teacher(data)
    if not teacher_name:
        teacher_name = fallback_teacher
    profile = _submission_profile_text(data, root=root)
    publications = _publications_from_data(data)

    papers: list[SourcePaper] = []
    used_pdfs: set[Path] = set()
    for pub in publications:
        title = _as_text(pub.get("title"))
        url = _as_text(pub.get("url"))
        doi = _as_text(pub.get("doi"))
        arxiv_id = _as_text(pub.get("arxiv_id"))
        hint: dict[str, Any] = {
            "title": title,
            "is_core_journal": bool(pub.get("is_core_journal", True)),
        }
        if url:
            hint["url"] = url
        if doi:
            hint["doi"] = doi
        if arxiv_id:
            hint["arxiv_id"] = arxiv_id
        pdf_value = _as_text(pub.get("pdf"))
        if pdf_value.lower().startswith(("http://", "https://")):
            hint["pdf_url"] = pdf_value
        if pub.get("authors"):
            hint["authors"] = pub["authors"]
        if pub.get("publish_date"):
            hint["publish_date"] = pub["publish_date"]
        if pub.get("venue"):
            hint["venue"] = pub["venue"]

        context = _build_publication_context(pub, teacher_name, institute, profile)
        pdf = _resolve_submission_pdf(root, pub.get("pdf"), used_pdfs)
        if pdf is None:
            pdf = _match_submission_pdf(root, title, doi, arxiv_id, used_pdfs)

        role = str(pub.get("role") or "main")
        if role not in ROLES:
            role = "main"
        if pdf is not None:
            used_pdfs.add(pdf)
            papers.append(
                SourcePaper(
                    path=pdf,
                    role=role,
                    prefix_text=context,
                    metadata_hint=hint,
                    origin=origin,
                )
            )
        elif title or url:
            papers.append(
                SourcePaper(
                    path=None,
                    role=role,
                    inline_text=context,
                    metadata_hint=hint,
                    origin=origin,
                )
            )

    # 提交包内未被 publications 引用的 PDF 也作为代表作处理
    for pdf in _submission_pdfs(root):
        if pdf in used_pdfs:
            continue
        used_pdfs.add(pdf)
        papers.append(SourcePaper(path=pdf, role="main", origin=origin))

    # 只有文字自述、没有论文条目 / PDF 时，仍生成一份最小可分析输入
    if not papers and profile:
        title = f"{teacher_name or '教师'} research profile".strip()
        papers.append(
            SourcePaper(
                path=None,
                role="main",
                inline_text=f"# {title}\n\n{profile}",
                metadata_hint={"title": title, "is_core_journal": True},
                origin=origin,
            )
        )
    return papers


class SubmissionAdapter:
    """教师提交包适配器：``raw_data`` 中的 ZIP / 目录。

    不绑定单一 schema：会扫描任意 JSON 与 ``summary.md``，并归一化常见字段别名
    （``teacher/basicInfo/applicant``、``publications/papers/works``、
    ``title/paperTitle``、``url/link``、``importance/contribution`` 等）。

    支持的结构::

        raw_data/submission-<receipt>.zip
            <receipt>/submission.json    # 或 info.json / data.json / ...
            <receipt>/papers/*.pdf       # 可选，按 DOI/arXiv/标题（含中文）匹配
            <receipt>/summary.md         # 可替代 JSON 提供姓名、单位与论文

        raw_data/<receipt>/summary.md + PDF
    """

    name = "submission-bundle"

    def can_handle(self, path: Path) -> bool:
        return bool(_find_submission_sources(path))

    def discover(self, path: Path) -> list[SourcePaper]:
        roots = _dedupe_submissions(_find_submission_sources(path))
        if not roots:
            return []
        if len(roots) > 1:
            listing = "\n".join(f"  - {root}" for root in roots)
            raise ValueError(
                "发现多个教师提交，请指定其中一个提交文件或目录：\n" + listing
            )
        data, materialized_root = _materialize_submission(roots[0])
        if not isinstance(data, dict):
            raise ValueError(f"无法读取提交文件: {roots[0]}")
        fallback = _teacher_from_summary(materialized_root) or _teacher_from_path(roots[0])
        return _papers_from_submission(
            data,
            materialized_root,
            origin=str(path),
            fallback_teacher=fallback,
        )


def _teacher_from_summary(root: Path) -> str:
    if not root.is_dir():
        return ""
    for summary in _summary_candidates(root):
        parsed = _parse_summary_markdown(_read_text_member(summary))
        name, _ = _extract_teacher(parsed)
        if name:
            return name
    return ""


def _teacher_from_path(path: Path) -> str:
    """从目录名 / ZIP 名推导教师姓名；无法可靠判断时返回空。"""
    name = path.stem if path.is_file() else path.name
    name = re.sub(r"^(submission|submit|teacher|mentor)[-_ ]*", "", name, flags=re.IGNORECASE)
    if not name:
        return ""
    generic = {
        "raw_data", "rawdata", "data", "input", "inputs", "submissions",
        "submission", "papers", "output", "outputs", "temp", "tmp",
        "downloads", "download", "files",
    }
    if name.lower() in generic:
        return ""
    # 回执号 / UUID / 日期之类的名称不是姓名
    if re.fullmatch(r"[\w-]*\d{4,}[\w-]*", name):
        return ""
    if re.fullmatch(r"[0-9a-fA-F-]{16,}", name):
        return ""
    return name if len(name) <= 40 else ""


_REQUIREMENT_KEYS = (
    "requirements", "requirement", "request", "requests", "expectations",
    "expectation", "teacherRequirements", "teacher_requirements", "message",
    "messages", "remarks", "remark", "teacherNotes", "teacher_notes",
)


_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_SUBMISSION_HEADER_RES = (
    re.compile(r"^#\s*导师资料提交\b", re.I),
    re.compile(r"^-\s*提交时间\s*[：:]", re.I),
    re.compile(r"^-\s*姓名\s*[：:]", re.I),
    re.compile(r"^-\s*单位\s*[：:]", re.I),
    re.compile(r"^-\s*联系邮箱\s*[：:]", re.I),
    re.compile(r"^-\s*联系电话\s*[：:]", re.I),
)
# 提交模板里的说明块（“本文档供……直接复制使用”）不是教师自述。
_USAGE_HINT_RE = re.compile(
    r"使用说明|直接复制|提交前建议|提交时直接复制|本文档供", re.I
)
# 论文清单 / 数据来源 / 模板说明等章节不属于教师要求或自述。
_NON_TEACHER_SECTION_RE = re.compile(
    r"(?:代表性?论文|重要论文|论文清单|论文列表|备选论文|论文亮点|论文数据|"
    r"代表性成果|selected\s+publications?|publications?|publication\s+list|"
    r"数据来源|参考来源|参考文献|附录|使用说明|纯文本清单)",
    re.I,
)
# “纯文本版（供表单粘贴）”等是同一内容的模板副本，避免重复展示。
_TEMPLATE_SECTION_RE = re.compile(
    r"(?:纯文本版|供表单|直接粘贴|粘贴版)", re.I
)
_PROFILE_SECTION_RE = re.compile(
    r"(?:个人简介|个人介绍|个人履历|自我介绍|个人自述|自述|课题组介绍|"
    r"研究方向|研究兴趣|研究领域|研究内容|课题组)",
    re.I,
)
_REQUIREMENT_SECTION_RE = re.compile(
    r"(?:研究方向|研究兴趣|研究领域|研究内容|招生|招收|要求|期望|备注|"
    r"本次提交说明|提交说明)",
    re.I,
)
_MESSAGE_SECTION_RE = re.compile(
    r"(?:导师寄语|教授寄语|寄语)", re.I
)
_TEACHER_SECTION_RE = re.compile(
    _PROFILE_SECTION_RE.pattern
    + "|"
    + _REQUIREMENT_SECTION_RE.pattern
    + "|"
    + _MESSAGE_SECTION_RE.pattern,
    re.I,
)
_SECTION_MODE_RES = {
    "all": _TEACHER_SECTION_RE,
    "profile": _PROFILE_SECTION_RE,
    "requirements": _REQUIREMENT_SECTION_RE,
    "message": _MESSAGE_SECTION_RE,
}


def _drop_usage_blockquotes(lines: list[str]) -> list[str]:
    """删除包含“使用说明 / 直接复制”的引用块，保留教师正文引用。"""
    result: list[str] = []
    index = 0
    while index < len(lines):
        if lines[index].lstrip().startswith(">"):
            end = index
            block: list[str] = []
            while end < len(lines) and (
                lines[end].lstrip().startswith(">") or not lines[end].strip()
            ):
                block.append(lines[end])
                end += 1
            if _USAGE_HINT_RE.search("\n".join(block)):
                index = end
                continue
        result.append(lines[index])
        index += 1
    return result


def _strip_markdown_tables(lines: list[str]) -> list[str]:
    """删除 Markdown 表格行；表格内容通常由结构化元数据单独提供。"""
    result: list[str] = []
    in_table = False
    for line in lines:
        if line.strip().startswith("|"):
            in_table = True
            continue
        if in_table:
            in_table = False
        result.append(line)
    return result


def _markdown_sections(lines: list[str]) -> list[dict[str, Any]]:
    """按标题层级把 Markdown 拆成扁平段落，记录父级索引。"""
    sections: list[dict[str, Any]] = [
        {"level": 0, "title": "", "lines": [], "parent": None}
    ]
    stack = [0]
    for line in lines:
        match = _MD_HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            while len(stack) > 1 and sections[stack[-1]]["level"] >= level:
                stack.pop()
            sections.append(
                {
                    "level": level,
                    "title": match.group(2).strip(),
                    "lines": [],
                    "parent": stack[-1],
                }
            )
            stack.append(len(sections) - 1)
        else:
            sections[stack[-1]]["lines"].append(line)
    return sections


def _clean_heading_title(title: str) -> str:
    """去掉标题中的“供表单填写”说明与中文序号，保留可读标题。"""
    value = re.sub(r"[（(][^）)]*供[^）)]*[）)]", "", str(title or ""))
    value = re.sub(r"^[一二三四五六七八九十\d]+[、.．)]\s*", "", value)
    return re.sub(r"\s{2,}", " ", value).strip()


def _section_matches(
    sections: list[dict[str, Any]], index: int, pattern: re.Pattern[str]
) -> bool:
    current: int | None = index
    while current is not None:
        title = str(sections[current]["title"] or "")
        if title and pattern.search(title):
            return True
        current = sections[current]["parent"]
    return False


def clean_teacher_text(text: str, *, mode: str = "all") -> str:
    """清洗教师提交的 Markdown，只保留教师自述、要求与寄语。

    ``mode``：
    - ``all``：自述 + 要求 + 寄语（用于写入 teacher_requirements.md）；
    - ``profile``：个人简介 / 研究方向（用于主页与审核页的教师自述）；
    - ``requirements``：招生 / 要求 / 备注 / 提交说明；
    - ``message``：导师寄语。

    提交模板中的“使用说明”、论文清单、备选论文、数据来源等章节会被删除；
    论文清单后面的导师寄语仍会保留，且不会再因统一截断而丢失。
    """
    raw = str(text or "").replace("\r\n", "\n")
    lines = [
        line
        for line in raw.splitlines()
        if not any(pattern.search(line.strip()) for pattern in _SUBMISSION_HEADER_RES)
    ]
    lines = _drop_usage_blockquotes(lines)
    sections = _markdown_sections(lines)
    include_re = _SECTION_MODE_RES.get(mode, _TEACHER_SECTION_RE)

    included: list[int] = []
    for index in range(1, len(sections)):
        if _section_matches(sections, index, _NON_TEACHER_SECTION_RE):
            continue
        if _section_matches(sections, index, _TEMPLATE_SECTION_RE):
            continue
        if _section_matches(sections, index, include_re):
            included.append(index)

    output_lines: list[str] = []
    # 没有标题的纯文本教师自述保存在 preamble 中；有标题时 preamble 仍可能
    # 包含教师正文（例如“研究兴趣”是一行普通文本而不是标题）。
    preamble = [line for line in sections[0]["lines"]]
    if not included:
        if mode == "message":
            return ""
        # 当前模式没有命中标题时，退回清洗后的全部教师章节，避免把
        # “教师资料”这类中性标题下的正文误删。
        included = [
            index
            for index in range(1, len(sections))
            if not _section_matches(sections, index, _NON_TEACHER_SECTION_RE)
            and not _section_matches(sections, index, _TEMPLATE_SECTION_RE)
        ]
    if included or preamble:
        if preamble:
            output_lines.extend(preamble)
        for index in included:
            section = sections[index]
            raw_title = str(section["title"] or "").strip()
            title = _clean_heading_title(raw_title)
            # 导师寄语卡片自身已有标题，正文里不再重复“导师寄语”大标题；
            # 其下的“我们在做什么”等小标题仍然保留。
            skip_message_heading = (
                mode == "message" and bool(_MESSAGE_SECTION_RE.search(title))
            )
            if title and not skip_message_heading:
                output_lines.append("#" * int(section["level"]) + " " + title)
            output_lines.extend(section["lines"])

    output_lines = _strip_markdown_tables(output_lines)
    output_lines = [
        line
        for line in output_lines
        if not re.fullmatch(r"\s*(?:-{3,}|\*{3,}|_{3,})\s*", line)
    ]
    cleaned = "\n".join(output_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _strip_publication_sections(text: str) -> str:
    """兼容旧调用：返回去掉论文清单后的教师文本。"""
    return clean_teacher_text(text, mode="all")


def extract_teacher_requirements(input_path: str | Path) -> str:
    """读取教师在提交包中填写的要求 / 研究方向 / 招生说明。

    该文本会写入 ``data/<teacher>/teacher_requirements.md``，并以最高优先级
    注入所有分析提示词；论文信息只作为第二优先级的事实依据。
    """
    path = Path(input_path).expanduser()
    if not path.exists():
        return ""

    roots = _dedupe_submissions(_find_submission_sources(path))
    if len(roots) > 1:
        return ""
    data: dict[str, Any] | None = None
    root = path
    if len(roots) == 1:
        data, root = _materialize_submission(roots[0])
    elif path.suffix.lower() == ".md" and (
        path.name.lower() in SUMMARY_FILENAMES
        or "require" in path.name.lower()
        or "要求" in path.name
    ):
        return _requirements_from_text(_read_text_member(path))

    if not isinstance(data, dict):
        return ""

    chunks: list[str] = []
    for section in _as_list(_ci_get(data, _SECTION_LIST_KEYS)):
        if isinstance(section, str):
            text = section.strip()
        elif isinstance(section, dict):
            text = _as_text(
                _ci_get(section, ("content", "text", "description", "summary", "items"))
            )
        else:
            text = ""
        if text:
            title = _as_text(_ci_get(section, ("title", "name", "heading")))
            cleaned = clean_teacher_text(text, mode="all")
            if cleaned:
                chunks.append((f"## {title}\n\n" if title else "") + cleaned)

    for key in _REQUIREMENT_KEYS:
        text = _as_text(_ci_get(data, (key,)))
        if text:
            cleaned = clean_teacher_text(text, mode="all")
            if cleaned:
                chunks.append(cleaned)

    teacher = _ci_get(data, ("teacher", "basicInfo", "applicant", "profile"))
    if isinstance(teacher, dict):
        notes = _as_text(_ci_get(teacher, ("notes", "remarks", "requirements", "message")))
        notes = clean_teacher_text(notes, mode="all")
        if notes:
            chunks.append("## 导师备注\n\n" + notes)

    full_document_value = _ci_get(data, ("fullDocument", "full_document"))
    # fullDocument 在提交清单里可能是文件元数据对象；只有字符串才是正文。
    full_document = (
        full_document_value.strip()
        if isinstance(full_document_value, str)
        else ""
    )
    if full_document and full_document.lower() not in ("none", "null", "nan"):
        cleaned = clean_teacher_text(full_document, mode="all")
        if cleaned:
            chunks.append(cleaned)

    # submission.json 缺少自述时，从 summary.md 提取（去掉论文列表部分）
    if not chunks and root.is_dir():
        for summary in _summary_candidates(root):
            cleaned = clean_teacher_text(_read_text_member(summary), mode="all")
            if cleaned:
                chunks.append(cleaned)

    # 去重并保持顺序；清洗后再限制长度，避免“导师寄语”被论文表挤掉。
    seen: set[str] = set()
    unique: list[str] = []
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk or chunk in seen:
            continue
        seen.add(chunk)
        unique.append(chunk)
    return "\n\n".join(unique)[:16000]


def _requirements_from_text(text: str) -> str:
    return clean_teacher_text(text, mode="all")


_SNAPSHOT_FILE_SUFFIXES = (".pdf", ".md", ".markdown", ".txt", ".json", ".docx")


def _snapshot_files(path: Path, root: Path, limit: int = 300) -> list[str]:
    """记录提交包内的文件相对路径，不暴露 ZIP 解压后的临时绝对路径。"""
    if path.is_file() and path.suffix.lower() != ".zip":
        return [path.name]
    if (
        path.is_file()
        and path.suffix.lower() == ".zip"
        and (not root.is_dir() or root == path.parent)
    ):
        # ZIP 尚未解压时只记录压缩包名；解压后传入临时根目录再展开
        return [path.name]
    if not root.is_dir():
        return []
    files: list[str] = []
    for item in sorted(root.rglob("*")):
        if not item.is_file() or item.suffix.lower() not in _SNAPSHOT_FILE_SUFFIXES:
            continue
        try:
            files.append(str(item.relative_to(root)).replace("\\", "/"))
        except ValueError:
            files.append(item.name)
        if len(files) >= limit:
            break
    return files


def _enrich_snapshot_publications(
    publications: list[dict[str, Any]], root: Path
) -> None:
    """用提交包内 PDF 的内嵌元数据修正“20.pdf”式占位标题与 DOI。"""
    from .title_repair import is_weak_title, normalize_title_text

    used: set[Path] = set()
    for pub in publications:
        if not isinstance(pub, dict):
            continue
        pdf = _resolve_submission_pdf(root, pub.get("pdf"), used)
        if pdf is None:
            continue
        used.add(pdf)
        doc_meta = _pdf_doc_metadata(pdf)
        if not doc_meta:
            continue
        raw_title = pub.get("title")
        doc_title = normalize_title_text(doc_meta.get("title"))
        if doc_title and is_weak_title(doc_title):
            doc_title = ""
        if doc_title and (not raw_title or is_weak_title(raw_title)):
            pub["title"] = doc_title
        if not str(pub.get("doi") or "").strip():
            doc_doi = extract_doi(str(doc_meta.get("subject") or ""))
            if doc_doi:
                pub["doi"] = doc_doi
                if not str(pub.get("url") or "").strip():
                    pub["url"] = f"https://doi.org/{doc_doi}"
        if not pub.get("authors"):
            pub["authors"] = _authors_from_meta(doc_meta)
        if not str(pub.get("pdf") or "").strip():
            pub["pdf"] = str(pdf)


def extract_submission_snapshot(
    input_path: str | Path,
    *,
    teacher: str | None = None,
    requirements: str | None = None,
) -> dict[str, Any]:
    """把教师原始提交中的自述、要求与论文条目保存为可复核快照。

    报告生成后会删除上传的临时文件，而 ``ingestion_manifest.json`` 只保留
    转换后的论文信息。审核页面需要展示“教师提交了什么”，因此这里在入库时
    额外记录一份快照，包含教师填写的论文重要性说明、自述与文件清单。

    Args:
        input_path: 提交包、目录、ZIP 或单个文件。
        teacher: 已知的教师姓名，作为快照中的兜底值。
        requirements: 已提取的教师要求；缺省时重新提取。

    Returns:
        可直接写入 ``data/<teacher>/submission_snapshot.json`` 的字典。
    """
    path = Path(input_path).expanduser()
    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "source": path.name,
        "teacher": (teacher or "").strip(),
        "institute": "",
        "requirements": requirements if requirements is not None else "",
        "profile": "",
        "publications": [],
        "files": _snapshot_files(path, path.parent if path.is_file() else path),
        "notes": "",
    }
    if not path.exists():
        return snapshot

    roots = _dedupe_submissions(_find_submission_sources(path))
    if len(roots) > 1:
        snapshot["notes"] = (
            f"输入中包含 {len(roots)} 份提交；快照只记录第一份，"
            "批量模式会为每份提交单独生成快照。"
        )
    data: dict[str, Any] | None = None
    root = path.parent if path.is_file() else path
    if roots:
        data, root = _materialize_submission(roots[0])
        snapshot["source"] = roots[0].name
    elif path.suffix.lower() in (".json", ".md"):
        data = _read_submission_json(path)
    elif path.is_dir():
        data = _read_submission_json(path)

    if snapshot["requirements"] == "":
        try:
            snapshot["requirements"] = extract_teacher_requirements(path)
        except Exception:
            snapshot["requirements"] = ""

    if isinstance(data, dict):
        name, institute = _extract_teacher(data)
        snapshot["teacher"] = snapshot["teacher"] or name
        snapshot["institute"] = institute
        snapshot["profile"] = _submission_profile_text(data, root)
        snapshot["publications"] = _publications_from_data(data)
        try:
            _enrich_snapshot_publications(snapshot["publications"], root)
        except Exception as exc:
            print(f"[WARN] 提交快照论文元数据补全失败: {exc}")
    snapshot["files"] = _snapshot_files(path, root)

    # 单文件 / 无清单场景：至少保留一个可识别的论文条目
    if not snapshot["publications"] and path.is_file() and path.suffix.lower() == ".pdf":
        snapshot["publications"] = [
            {
                "title": path.stem,
                "url": "",
                "doi": "",
                "arxiv_id": "",
                "pdf": path.name,
                "importance": "",
                "notes": "",
                "authors": [],
                "venue": "",
                "publish_date": "",
                "role": "main",
                "is_core_journal": False,
            }
        ]
    if not snapshot["teacher"]:
        snapshot["teacher"] = (teacher or path.stem or "").strip()
    return snapshot


def list_submission_sources(input_path: str | Path) -> list[Path]:
    """列出输入中识别到的每一份教师提交（已按回执号 / 教师名去重）。"""
    path = Path(input_path).expanduser()
    if not path.exists():
        return []
    return _dedupe_submissions(_find_submission_sources(path))


def _teacher_from_json_input(path: Path) -> str:
    """从普通清单 JSON（ManifestAdapter 场景）中读取教师字段。"""
    candidates: list[Path] = []
    if path.is_file() and path.suffix.lower() == ".json":
        candidates = [path]
    elif path.is_dir():
        candidates = [
            item for item in sorted(path.glob("*.json"))
            if item.name.lower() not in _EXCLUDED_JSON_NAMES
        ]
    names: set[str] = set()
    for candidate in candidates:
        data = _load_json_candidate(_read_text_member(candidate))
        if not isinstance(data, dict):
            continue
        name, _ = _extract_teacher(data)
        if name:
            names.add(name)
    return next(iter(names)) if len(names) == 1 else ""


def discover_submission_teacher(input_path: str | Path) -> str | None:
    """从提交包 / 清单中读取教师姓名（用于自动推导报告对象）。"""
    path = Path(input_path).expanduser()
    roots = _dedupe_submissions(_find_submission_sources(path))
    if len(roots) > 1:
        # 多份提交时无法自动确定单一教师；批量模式会逐份推导。
        return None
    if len(roots) == 1:
        data = _read_submission_json(roots[0])
        if isinstance(data, dict):
            name, _ = _extract_teacher(data)
            if name:
                return name
        materialized, root = _materialize_submission(roots[0])
        if isinstance(materialized, dict):
            name, _ = _extract_teacher(materialized)
            if name:
                return name
        fallback = (
            _teacher_from_summary(root)
            or _teacher_from_path(roots[0])
        )
        if fallback:
            return fallback
    return _teacher_from_json_input(path) or None


class ManifestAdapter:
    """清单 JSON 适配器（便于后续接入任意导出格式）。

    支持三种结构::

        {"teacher": "张三", "papers": [{"path": "a.pdf", "role": "main"}, ...]}
        {"main": ["a.pdf"], "ref1": ["b.pdf"], "cited": ["c.pdf"]}
        ["a.pdf", "b.pdf"]
    """

    name = "manifest-json"

    def can_handle(self, path: Path) -> bool:
        return path.is_file() and path.suffix.lower() == ".json"

    def discover(self, path: Path) -> list[SourcePaper]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
        base = path.parent
        papers: list[SourcePaper] = []

        def add(entry: Any, role: str) -> None:
            if isinstance(entry, str):
                papers.append(SourcePaper(path=(base / entry).resolve(), role=role, origin=str(path)))
            elif isinstance(entry, dict):
                raw = entry.get("path") or entry.get("pdf") or entry.get("file")
                if not raw:
                    return
                papers.append(
                    SourcePaper(
                        path=(base / raw).resolve(),
                        role=entry.get("role", role),
                        metadata_hint=entry.get("metadata", {}) or {},
                        origin=str(path),
                    )
                )

        if isinstance(data, list):
            for entry in data:
                add(entry, "main")
        elif isinstance(data, dict):
            if isinstance(data.get("papers"), list):
                for entry in data["papers"]:
                    add(entry, "main")
            else:
                for role in ROLES:
                    for entry in data.get(role, []) or []:
                        add(entry, role)
        return [p for p in papers if p.path is not None and p.path.exists()]


register_adapter(PdfFileAdapter())
register_adapter(TextFileAdapter())
register_adapter(SubmissionAdapter())
register_adapter(ManifestAdapter())
register_adapter(ZipAdapter())
register_adapter(PdfDirectoryAdapter())
register_adapter(MarkdownDirectoryAdapter())


# ---------------------------------------------------------------------------
# 文件名 / 标识符工具
# ---------------------------------------------------------------------------


def sanitize_stem(value: str, fallback: str = "paper") -> str:
    """生成跨平台安全的文件名 stem（与现有 DOI 命名风格一致）。"""
    cleaned = re.sub(r"[^0-9A-Za-z]+", "_", value or "").strip("_")
    cleaned = re.sub(r"_{2,}", "_", cleaned)
    if not cleaned:
        cleaned = fallback
    return cleaned[:150]


def extract_doi(text: str) -> str:
    """从文本或 URL 中提取第一个 DOI（去掉常见尾随标点）。"""
    match = DOI_RE.search(text or "")
    if match:
        return match.group(0).rstrip(".,;)]}")
    # 出版社文章页 URL：Nature 的 DOI 为 10.1038/<article-id>
    nature = NATURE_ARTICLE_RE.search(text or "")
    if nature:
        return f"10.1038/{nature.group(1)}"
    return ""


def extract_arxiv_id(text: str) -> str:
    match = (
        ARXIV_NEW_RE.search(text or "")
        or ARXIV_OLD_RE.search(text or "")
        or ARXIV_URL_RE.search(text or "")
    )
    return match.group(1) if match else ""


def guess_year(text: str, fallback_year: int | None = None) -> int | None:
    current = datetime.now().year
    years = [int(y) for y in YEAR_RE.findall((text or "")[:6000])]
    years = [y for y in years if 1900 <= y <= current + 1]
    if years:
        return max(years)
    return fallback_year


# ---------------------------------------------------------------------------
# PDF 解析
# ---------------------------------------------------------------------------


def _hash_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha1()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _markdown_with_pymupdf4llm(pdf_path: Path) -> str:
    import pymupdf4llm

    return pymupdf4llm.to_markdown(str(pdf_path), show_progress=False)


def _markdown_with_pymupdf(pdf_path: Path) -> str:
    import fitz

    doc = fitz.open(str(pdf_path))
    parts: list[str] = []
    try:
        for page_num, page in enumerate(doc, 1):
            text = page.get_text("text")
            if text.strip():
                parts.append(f"## Page {page_num}\n\n{text.strip()}")
    finally:
        doc.close()
    return "\n\n".join(parts)


def _pdf_doc_metadata(pdf_path: Path) -> dict[str, Any]:
    try:
        import fitz

        doc = fitz.open(str(pdf_path))
        try:
            return dict(doc.metadata or {})
        finally:
            doc.close()
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# 元数据补全
# ---------------------------------------------------------------------------


def _http_json(url: str, timeout: float = 12.0) -> dict[str, Any] | None:
    try:
        response = requests.get(url, headers=HTTP_HEADERS, timeout=timeout)
        response.raise_for_status()
        return response.json()
    except Exception:
        return None


def _crossref_metadata(doi: str, cache_dir: Path) -> dict[str, Any] | None:
    key = hashlib.sha1(doi.lower().encode("utf-8")).hexdigest()[:16]
    cache_file = cache_dir / f"crossref_{key}.json"
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    payload = _http_json(CROSSREF_URL.format(doi=requests.utils.quote(doi, safe="")))
    if not payload or payload.get("status") != "ok":
        return None
    message = payload.get("message", {})
    titles = message.get("title") or []
    authors = []
    for author in message.get("author", []) or []:
        name = author.get("name") or " ".join(
            part for part in (author.get("given"), author.get("family")) if part
        )
        if name:
            authors.append(name)
    date_parts = (
        (message.get("published-print") or {}).get("date-parts")
        or (message.get("published-online") or {}).get("date-parts")
        or (message.get("issued") or {}).get("date-parts")
        or []
    )
    publish_date = ""
    if date_parts and date_parts[0]:
        parts = date_parts[0]
        publish_date = str(parts[0])
        if len(parts) > 1:
            publish_date = f"{parts[0]}-{int(parts[1]):02d}"
    result = {
        "title": (titles[0] if titles else "").strip(),
        "authors": authors,
        "publish_date": publish_date,
        "venue": (message.get("container-title") or [""])[0],
    }
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return result


def _arxiv_metadata(arxiv_id: str, cache_dir: Path) -> dict[str, Any] | None:
    key = hashlib.sha1(arxiv_id.lower().encode("utf-8")).hexdigest()[:16]
    cache_file = cache_dir / f"arxiv_{key}.json"
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    try:
        response = requests.get(
            ARXIV_API_URL.format(arxiv_id=requests.utils.quote(arxiv_id, safe="")),
            headers=HTTP_HEADERS,
            timeout=12.0,
        )
        response.raise_for_status()
        root = ET.fromstring(response.text)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entry = root.find("atom:entry", ns)
        if entry is None:
            return None
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        authors = [
            (a.findtext("atom:name", default="", namespaces=ns) or "").strip()
            for a in entry.findall("atom:author", ns)
        ]
        published = entry.findtext("atom:published", default="", namespaces=ns) or ""
        result = {
            "title": re.sub(r"\s+", " ", title),
            "authors": [a for a in authors if a],
            "publish_date": published[:10],
            "venue": "arXiv",
        }
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return result
    except Exception:
        return None


def _title_from_text(md_text: str, doc_meta: dict[str, Any]) -> str:
    from .title_repair import is_weak_title

    meta_title = (doc_meta.get("title") or "").strip()
    if (
        meta_title
        and len(meta_title) > 5
        and not is_weak_title(meta_title)
        and not _HEADER_NOISE_RE.match(meta_title)
    ):
        return meta_title

    for raw_line in (md_text or "").splitlines():
        line = raw_line.strip().lstrip("#").strip()
        if not line or len(line) < 8 or len(line) > 300:
            continue
        if _HEADER_NOISE_RE.match(line):
            continue
        if line.startswith(("*", "-", "|", ">")):
            continue
        return line
    return ""


def _authors_from_meta(doc_meta: dict[str, Any]) -> list[str]:
    raw = (doc_meta.get("author") or "").strip()
    if not raw:
        return []
    parts = re.split(r"[;,]\s*|\s+and\s+", raw)
    return [p.strip() for p in parts if p.strip() and len(p.strip()) > 1]


def enrich_metadata(
    md_text: str,
    pdf_path: Path | None,
    metadata_cache_dir: Path,
    hint: dict[str, Any] | None = None,
) -> PaperMetadataInfo:
    """从正文 + PDF 元数据 + Crossref/arXiv 自动补全论文元数据。"""
    from .title_repair import is_weak_title, normalize_title_text

    hint = hint or {}
    doc_meta = (
        _pdf_doc_metadata(pdf_path)
        if pdf_path and pdf_path.suffix.lower() == ".pdf"
        else {}
    )
    doc_title = normalize_title_text(doc_meta.get("title"))
    if doc_title and is_weak_title(doc_title):
        doc_title = ""

    head = (md_text or "")[:30000]
    doc_doi = extract_doi(str(doc_meta.get("subject") or ""))
    doi = (
        str(hint.get("doi") or "").strip()
        or doc_doi
        or extract_doi(head)
    )
    arxiv_id = str(hint.get("arxiv_id") or "").strip() or extract_arxiv_id(head)
    if not doi and arxiv_id:
        doi = f"10.48550/arXiv.{arxiv_id}"

    title = str(hint.get("title") or "").strip()
    if title and is_weak_title(title):
        # "paper85.pdf" / "20.pdf" 这类文件名不是论文标题，交给 PDF 元数据
        # 与正文标题回退，避免把占位符写入 metadata_items.json。
        title = ""
    authors = [str(a).strip() for a in (hint.get("authors") or []) if str(a).strip()]
    publish_date = str(hint.get("publish_date") or hint.get("issued") or "").strip()
    venue = str(hint.get("venue") or "").strip()
    source = "hint" if hint else "heuristic"

    offline = os.getenv("CHECK_MENTOR_OFFLINE", "").lower() in ("1", "true", "yes")
    remote: dict[str, Any] | None = None
    if not offline and doi and not doi.lower().startswith("10.48550/arxiv"):
        remote = _crossref_metadata(doi, metadata_cache_dir)
        if remote:
            source = "crossref"
    if not offline and not remote and arxiv_id:
        remote = _arxiv_metadata(arxiv_id, metadata_cache_dir)
        if remote:
            source = "arxiv"

    if remote:
        title = title or remote.get("title", "")
        authors = authors or remote.get("authors", [])
        publish_date = publish_date or remote.get("publish_date", "")
        venue = venue or remote.get("venue", "")

    title = title or doc_title or _title_from_text(md_text, doc_meta)
    authors = authors or _authors_from_meta(doc_meta)
    if not publish_date and arxiv_id:
        # 新式 arXiv ID 的 YYMM 前缀可推断年份（如 2411.xxxxx -> 2024）
        match = re.match(r"(\d{2})(\d{2})\.", arxiv_id)
        if match and 1 <= int(match.group(2)) <= 12:
            publish_date = str(2000 + int(match.group(1)))
    if not publish_date:
        fallback_year = None
        created = doc_meta.get("creationDate") or ""
        year_match = YEAR_RE.search(str(created))
        if year_match:
            fallback_year = int(year_match.group(1))
        year = guess_year(head, fallback_year)
        publish_date = str(year) if year else ""

    # 用户提供的语料默认视为核心来源，保证报告附录能列出数据来源。
    is_core = bool(hint.get("is_core_journal", True))

    return PaperMetadataInfo(
        title=re.sub(r"\s+", " ", title).strip(),
        authors=authors,
        doi=doi,
        arxiv_id=arxiv_id,
        publish_date=publish_date,
        venue=venue,
        is_core_journal=is_core,
        metadata_source=source,
    )


# ---------------------------------------------------------------------------
# 规范化流水线
# ---------------------------------------------------------------------------


class IngestionPipeline:
    """把输入 PDF（或其它受支持格式）规范化为分析层的数据布局。"""

    def __init__(
        self,
        teacher: str,
        workspace_root: str | Path | None = None,
        *,
        use_mineru: str = "auto",  # auto | always | never
        force: bool = False,
        data_root: str | Path | None = None,
    ) -> None:
        self.teacher = teacher
        self.workspace_root = (
            Path(workspace_root) if workspace_root else Path.cwd()
        ).resolve()
        self.use_mineru = use_mineru
        self.force = force
        self.cache_dir = self.workspace_root / "cache" / "ingest"
        self.metadata_cache_dir = self.cache_dir / "metadata"
        self.data_root = (
            Path(data_root) if data_root else self.workspace_root / "data" / teacher
        ).resolve()

    # -- 论文获取 ---------------------------------------------------------
    def _ensure_local_pdf(self, source: SourcePaper) -> SourcePaper:
        """没有本地 PDF 时，按 DOI / arXiv / 链接下载开放获取全文。

        成功后将 ``source.path`` 指向下载的 PDF 并清空 ``inline_text``，
        后续仍走同一套 PDF -> Markdown 解析；失败时保留提交说明作为回退。
        """
        if source.path is not None and source.path.exists():
            return source

        hint = source.metadata_hint or {}
        inline = source.inline_text or ""
        doi = str(hint.get("doi") or "").strip() or extract_doi(inline)
        arxiv_id = str(hint.get("arxiv_id") or "").strip() or extract_arxiv_id(inline)
        url = str(hint.get("url") or "").strip()
        pdf_url = str(hint.get("pdf_url") or "").strip()
        if not (doi or arxiv_id or url or pdf_url):
            return source

        label = doi or arxiv_id or hint.get("title") or source.label()
        print(f"  -> 尝试获取论文全文: {label}")
        pdf = fetch_paper_pdf(
            doi=doi,
            arxiv_id=arxiv_id,
            url=url,
            pdf_url=pdf_url,
            dest_dir=self.cache_dir / "fetched",
        )
        if pdf is None:
            # 无开放获取全文时，至少补充公开摘要，保证分析包含原论文内容
            abstract = fetch_paper_abstract(doi=doi, arxiv_id=arxiv_id)
            if abstract and abstract not in (source.inline_text or ""):
                base = source.inline_text or f"# {hint.get('title') or label}"
                source.inline_text = (
                    f"{base}\n\n## Abstract (public metadata)\n{abstract}"
                )
                hint["abstract_source"] = "openalex/crossref"
            return source

        # 原先只有提交说明时，它同时充当正文；下载成功后应作为前缀保留
        if not source.prefix_text and source.inline_text:
            source.prefix_text = source.inline_text
        source.path = pdf
        source.inline_text = None
        hint["fetched_pdf"] = str(pdf)
        if doi and not hint.get("doi"):
            hint["doi"] = doi
        if arxiv_id and not hint.get("arxiv_id"):
            hint["arxiv_id"] = arxiv_id
        return source

    # -- 单篇解析 ---------------------------------------------------------
    def _load_markdown(self, source: SourcePaper) -> tuple[str, str, str]:
        """返回 (markdown, converter, content_hash)。"""
        if source.inline_text is not None:
            text = source.inline_text
            digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
            return text, "inline", digest

        assert source.path is not None
        digest = _hash_file(source.path)
        cached_md = self.cache_dir / f"{digest}.md"
        cached_meta = self.cache_dir / f"{digest}.json"
        if cached_md.exists() and not self.force:
            try:
                meta = json.loads(cached_meta.read_text(encoding="utf-8"))
                return cached_md.read_text(encoding="utf-8"), meta.get("converter", "cache"), digest
            except Exception:
                pass

        if self.use_mineru == "always":
            return "", "mineru-pending", digest

        converter = "pymupdf4llm"
        try:
            text = _markdown_with_pymupdf4llm(source.path)
        except Exception as exc:
            print(f"  [WARN] pymupdf4llm 解析失败 ({source.label()}): {exc}")
            text = ""

        if len(text.strip()) < MIN_USABLE_CHARS:
            converter = "pymupdf"
            try:
                text = _markdown_with_pymupdf(source.path)
            except Exception as exc:
                print(f"  [WARN] PyMuPDF 解析失败 ({source.label()}): {exc}")
                text = text or ""

        if len(text.strip()) < MIN_USABLE_CHARS:
            converter = "mineru-pending"
            if self.use_mineru == "never":
                converter = "pymupdf-lowtext"

        self._write_cache(digest, text, converter)
        return text, converter, digest

    def _local_fallback(self, source: SourcePaper, current: str) -> tuple[str, str]:
        """MinerU 不可用时，尽最大努力用本地引擎抽取文本。"""
        if source.path is None:
            return current, "inline"
        best_text, best_converter = current, "pymupdf-lowtext"
        for converter, func in (
            ("pymupdf4llm", _markdown_with_pymupdf4llm),
            ("pymupdf", _markdown_with_pymupdf),
        ):
            try:
                text = func(source.path)
            except Exception:
                continue
            if len(text.strip()) > len(best_text.strip()):
                best_text, best_converter = text, converter
        if best_text and source.path is not None:
            try:
                self._write_cache(_hash_file(source.path), best_text, best_converter)
            except Exception:
                pass
        return best_text, best_converter

    def _write_cache(self, digest: str, text: str, converter: str) -> None:
        # 解析失败/未完成的结果不写入缓存，避免下次运行永久复用空文档
        if converter in ("mineru-pending", "pymupdf-lowtext") and len(text.strip()) < MIN_USABLE_CHARS:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            (self.cache_dir / f"{digest}.md").write_text(text, encoding="utf-8")
            (self.cache_dir / f"{digest}.json").write_text(
                json.dumps(
                    {
                        "converter": converter,
                        "chars": len(text),
                        "cached_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    # -- MinerU 批处理 ----------------------------------------------------
    def _mineru_batch(self, pending: list[tuple[SourcePaper, str]]) -> dict[str, str]:
        token = os.getenv("MINERU_TOKEN", "")
        if not token or not pending:
            return {}
        try:
            from pdf2md.module import convert_pdfs_to_md
        except Exception as exc:
            print(f"  [WARN] 无法加载 MinerU 转换器: {exc}")
            return {}

        batch_id = hashlib.sha1(
            "|".join(sorted(h for _, h in pending)).encode("utf-8")
        ).hexdigest()[:16]
        work = self.cache_dir / "_mineru" / batch_id
        teacher = "_batch"
        in_root = work / "in"
        out_root = work / "out"
        in_dir = in_root / teacher
        in_dir.mkdir(parents=True, exist_ok=True)

        mapping: list[tuple[str, Path]] = []
        for source, digest in pending:
            assert source.path is not None
            target = in_dir / f"{digest[:12]}_{source.path.name}"
            if not target.exists():
                shutil.copy2(source.path, target)
            mapping.append((digest, out_root / teacher / f"{target.stem}.md"))

        print(f"  -> 使用 MinerU 转换 {len(mapping)} 个低文本量 PDF ...")
        cwd = Path.cwd()
        try:
            # convert_pdfs_to_md 会在当前目录写 task.json/duplicates.json，
            # 切到工作目录避免污染仓库根目录
            os.chdir(work)
            convert_pdfs_to_md(teacher, in_root, out_root, token)
        except Exception as exc:
            print(f"  [WARN] MinerU 转换异常: {exc}")
        finally:
            os.chdir(cwd)

        results: dict[str, str] = {}
        for digest, md_path in mapping:
            if md_path.exists():
                text = md_path.read_text(encoding="utf-8", errors="replace")
                self._write_cache(digest, text, "mineru")
                results[digest] = text
        return results

    @staticmethod
    def _apply_prefix(source: SourcePaper, text: str) -> str:
        """把教师填写的说明（prefix_text）附到解析正文之前。"""
        prefix = (source.prefix_text or "").strip()
        if not prefix or not text.strip() or text.startswith(prefix):
            return text
        return f"{prefix}\n\n---\n\n{text}"

    # -- 主流程 -----------------------------------------------------------
    def run(self, input_path: str | Path) -> dict[str, Any]:
        sources = resolve_sources(input_path)
        if not sources:
            raise ValueError(f"输入中没有发现可处理的论文: {input_path}")
        print(f"[INFO] 输入解析完成: {len(sources)} 个来源 <- {input_path}")

        # 内容去重（相同 PDF 只保留一份，main 优先）
        role_priority = {"main": 0, "ref1": 1, "cited": 2}
        sources.sort(key=lambda s: role_priority.get(s.role, 9))

        # 只有提交说明 / DOI 的来源先尝试下载原论文 PDF（并发，受超时保护）
        missing = [s for s in sources if s.path is None]
        if missing:
            with ThreadPoolExecutor(max_workers=min(4, len(missing))) as pool:
                list(pool.map(self._ensure_local_pdf, missing))

        prepared: list[tuple[SourcePaper, str, str, str]] = []  # source, text, converter, hash
        seen_hashes: set[str] = set()
        pending_mineru: list[tuple[SourcePaper, str]] = []

        for source in sources:
            text, converter, digest = self._load_markdown(source)
            if converter != "mineru-pending":
                text = self._apply_prefix(source, text)
            if digest in seen_hashes:
                print(f"  - 跳过重复内容: {source.label()}")
                continue
            seen_hashes.add(digest)
            if converter == "mineru-pending":
                pending_mineru.append((source, digest))
            prepared.append((source, text, converter, digest))

        mineru_results = self._mineru_batch(pending_mineru)
        refreshed: list[tuple[SourcePaper, str, str, str]] = []
        for source, text, converter, digest in prepared:
            if digest in mineru_results:
                refreshed.append(
                    (source, self._apply_prefix(source, mineru_results[digest]), "mineru", digest)
                )
                continue
            if converter in ("mineru-pending", "pymupdf-lowtext") and len(text.strip()) < MIN_USABLE_CHARS:
                # MinerU 不可用或失败时，回到本地解析，避免写出空文档
                text, converter = self._local_fallback(source, text)
                text = self._apply_prefix(source, text)
            refreshed.append((source, text, converter, digest))
        usable: list[tuple[SourcePaper, str, str, str]] = []
        for item in refreshed:
            source, text = item[0], item[1]
            if len(text.strip()) < 50:
                print(f"  [WARN] 未能提取有效文本，跳过: {source.label()}")
                continue
            usable.append(item)
        prepared = usable
        if not prepared:
            raise ValueError(
                "所有输入都无法提取有效文本（可能是扫描件）。"
                "请配置 MINERU_TOKEN 后重试，或提供可复制文本的 PDF。"
            )

        # 生成元数据与最终文件名（网络补全并发执行，显著缩短批量输入的等待时间）
        def _enrich(item: tuple[SourcePaper, str, str, str]) -> PaperMetadataInfo:
            source, text, _converter, _digest = item
            return enrich_metadata(
                text,
                source.path,
                self.metadata_cache_dir,
                hint=source.metadata_hint,
            )

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(prepared)))) as pool:
            enriched_metadata = list(pool.map(_enrich, prepared))

        papers: list[IngestedPaper] = []
        used_stems: dict[str, str] = {}
        seen_dois: set[str] = set()
        for (source, text, converter, digest), metadata in zip(prepared, enriched_metadata):
            doi_key = metadata.doi.lower()
            if doi_key and doi_key in seen_dois:
                print(f"  - 跳过重复 DOI: {metadata.doi} ({source.label()})")
                continue
            if doi_key:
                seen_dois.add(doi_key)

            base = metadata.doi or metadata.title or (
                source.path.stem if source.path else "paper"
            )
            stem = sanitize_stem(base, fallback=f"paper_{digest[:8]}")
            if stem in used_stems and used_stems[stem] != digest:
                stem = f"{stem}_{digest[:8]}"
            used_stems[stem] = digest
            papers.append(
                IngestedPaper(
                    stem=stem,
                    role=source.role if source.role in ROLES else "main",
                    md_text=text,
                    metadata=metadata,
                    source=str(source.path) if source.path else "inline",
                    converter=converter,
                    content_hash=digest,
                )
            )

        manifest = self._write_outputs(papers)
        # 元数据写入后立即修复 DOI / 文件名式弱标题，避免主页和后续报告
        # 继续使用 "paper85"、"20" 这类占位标题。
        try:
            from .title_repair import repair_metadata_titles

            repaired = repair_metadata_titles(self.data_root)
            if repaired.get("changed"):
                print(
                    f"[OK] 已修复 {repaired['changed']} 个论文标题"
                )
        except Exception as exc:
            print(f"[WARN] 标题修复失败（继续使用现有标题）: {exc}")
        print(
            f"[OK] 规范化完成: main={manifest['counts']['main']}, "
            f"ref1={manifest['counts']['ref1']}, cited={manifest['counts']['cited']}"
        )
        return manifest

    def ingest_supplement_sources(
        self,
        sources: list[SourcePaper],
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """把公开记录补充论文入库到 ``main/``，并写入补充标记。

        与 :meth:`run` 不同，这里只追加新文件，不删除既有论文，也不重写
        完整的 ingestion manifest。返回可直接追加到 ``main_papers`` 的
        记录；调用方负责按 DOI / 标题去重。
        """
        if not sources or limit <= 0:
            return []

        missing = [source for source in sources if source.path is None]
        if missing:
            with ThreadPoolExecutor(max_workers=min(4, len(missing))) as pool:
                list(pool.map(self._ensure_local_pdf, missing))

        metadata_path = self.data_root / "metadata_items.json"
        metadata_items: dict[str, Any] = {}
        if metadata_path.exists():
            try:
                loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    metadata_items = loaded
            except Exception:
                metadata_items = {}

        manifest_path = self.data_root / "ingestion_manifest.json"
        manifest: dict[str, Any] = {}
        if manifest_path.exists():
            try:
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    manifest = loaded
            except Exception:
                manifest = {}
        records_by_stem: dict[str, dict[str, Any]] = {
            str(item.get("stem")): item
            for item in manifest.get("papers") or []
            if isinstance(item, dict) and item.get("stem")
        }
        generated_files = {
            str(item) for item in manifest.get("generated_files") or [] if item
        }
        used_stems = {Path(name).stem for name in metadata_items}

        added: list[dict[str, Any]] = []
        for source in sources:
            if len(added) >= limit:
                break
            if source.path is None and source.inline_text is None:
                print(
                    "  [WARN] 补充论文既无全文也无公开摘要，跳过: "
                    f"{source.metadata_hint.get('title') or source.label()}"
                )
                continue
            text, converter, digest = self._load_markdown(source)
            text = self._apply_prefix(source, text)
            if len(text.strip()) < 50:
                print(f"  [WARN] 补充论文未能提取有效文本，跳过: {source.label()}")
                continue

            metadata = enrich_metadata(
                text,
                source.path,
                self.metadata_cache_dir,
                hint=source.metadata_hint,
            )
            title = metadata.title or str(
                source.metadata_hint.get("title") or ""
            ).strip()
            if not title:
                continue
            metadata.title = title
            base = metadata.doi or title or source.label()
            stem = sanitize_stem(base, fallback=f"paper_{digest[:8]}")
            if stem in used_stems:
                stem = f"{stem}_{digest[:8]}"
            used_stems.add(stem)

            md_file = self.data_root / "main" / f"{stem}.md"
            md_file.parent.mkdir(parents=True, exist_ok=True)
            md_file.write_text(text, encoding="utf-8")

            status = (
                "pdf"
                if source.path is not None
                and source.path.suffix.lower() == ".pdf"
                else "abstract"
            )
            note = str(source.metadata_hint.get("supplement_note") or "").strip()
            supplement_source = str(
                source.metadata_hint.get("supplement_source") or "public_catalog"
            ).strip()
            added_at = datetime.now(timezone.utc).isoformat()

            metadata_item = metadata.to_metadata_items()
            metadata_item.update(
                {
                    "role": source.role if source.role in ROLES else "main",
                    "supplemented": True,
                    "supplement_source": supplement_source,
                    "supplement_status": status,
                    "supplement_note": note,
                    "supplement_added_at": added_at,
                }
            )
            if metadata.arxiv_id:
                metadata_item["arxiv_id"] = metadata.arxiv_id
            metadata_items[f"{stem}.md"] = metadata_item

            record = {
                "stem": stem,
                "role": "main",
                "title": title,
                "doi": metadata.doi,
                "publish_date": metadata.publish_date,
                "venue": metadata.venue,
                "authors": metadata.authors,
                "converter": converter,
                "content_hash": digest,
                "source": str(source.path) if source.path else "public abstract",
                "md_path": str(md_file),
                "supplemented": True,
                "supplement_source": supplement_source,
                "supplement_status": status,
                "supplement_note": note,
                "supplement_added_at": added_at,
            }
            records_by_stem[stem] = record
            generated_files.add(str(md_file))
            added.append(
                {
                    **record,
                    "metadata": metadata_item,
                }
            )

        if not added:
            return []

        metadata_path.write_text(
            json.dumps(metadata_items, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        papers = list(records_by_stem.values())
        counts = {role: 0 for role in ROLES}
        for record in papers:
            role = str(record.get("role") or "main")
            counts[role] = counts.get(role, 0) + 1
        manifest.update(
            {
                "teacher": self.teacher,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "data_root": str(self.data_root),
                "counts": counts,
                "papers": papers,
                "generated_files": sorted(generated_files),
                "supplemented_count": sum(
                    1 for record in papers if record.get("supplemented")
                ),
            }
        )
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return added

    def _write_outputs(self, papers: list[IngestedPaper]) -> dict[str, Any]:
        self.data_root.mkdir(parents=True, exist_ok=True)
        manifest_path = self.data_root / "ingestion_manifest.json"

        # 清理上一次本流水线生成、但本次不再出现的文件（不触碰人工文件）。
        # 自动补充论文属于增量数据，必须跨重新入库保留。
        previous_files: list[Path] = []
        supplement_records: list[dict[str, Any]] = []
        supplement_files: set[str] = set()
        if manifest_path.exists():
            try:
                previous = json.loads(manifest_path.read_text(encoding="utf-8"))
                supplement_records = [
                    item
                    for item in previous.get("papers") or []
                    if isinstance(item, dict) and item.get("supplemented")
                ]
                supplement_files = {
                    str(item.get("md_path"))
                    for item in supplement_records
                    if item.get("md_path")
                }
                previous_files = [
                    Path(p)
                    for p in previous.get("generated_files", [])
                    if str(p) not in supplement_files
                ]
            except Exception:
                previous_files = []
                supplement_records = []
                supplement_files = set()
        current_files = {
            self.data_root / paper.role / f"{paper.stem}.md" for paper in papers
        }
        previous_set = set(previous_files) | {Path(p) for p in supplement_files}
        for old in previous_files:
            if old not in current_files and old.exists():
                try:
                    old.unlink()
                except Exception:
                    pass

        counts = {role: 0 for role in ROLES}
        metadata_items: dict[str, Any] = {}
        generated_files: list[str] = sorted(supplement_files)
        records_by_stem: dict[str, dict[str, Any]] = {
            str(item.get("stem")): item
            for item in supplement_records
            if item.get("stem")
        }

        # 读取已有的 metadata_items.json，保留非本次生成的人工条目
        existing_meta_path = self.data_root / "metadata_items.json"
        if existing_meta_path.exists():
            try:
                metadata_items.update(json.loads(existing_meta_path.read_text(encoding="utf-8")))
            except Exception:
                pass
        for old in previous_files:
            metadata_items.pop(old.name, None)

        preserved = 0
        for paper in papers:
            role_dir = self.data_root / paper.role
            role_dir.mkdir(parents=True, exist_ok=True)
            md_file = role_dir / f"{paper.stem}.md"
            # 不覆盖未经本流水线生成的人工文件（除非显式 --force）
            if md_file.exists() and md_file not in previous_set and not self.force:
                preserved += 1
            else:
                md_file.write_text(paper.md_text, encoding="utf-8")
                generated_files.append(str(md_file))
            metadata_items[f"{paper.stem}.md"] = paper.metadata.to_metadata_items()
            records_by_stem[paper.stem] = {
                "stem": paper.stem,
                "role": paper.role,
                "title": paper.metadata.title,
                "doi": paper.metadata.doi,
                "publish_date": paper.metadata.publish_date,
                "authors": paper.metadata.authors,
                "converter": paper.converter,
                "content_hash": paper.content_hash,
                "source": paper.source,
                "md_path": str(md_file),
            }

        paper_records = list(records_by_stem.values())
        for record in paper_records:
            role = str(record.get("role") or "main")
            counts[role] = counts.get(role, 0) + 1

        existing_meta_path.write_text(
            json.dumps(metadata_items, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        if preserved:
            print(
                f"  [INFO] 保留 {preserved} 个已存在的人工 Markdown 文件"
                "（如需用本次 PDF 解析结果覆盖，请加 --force）"
            )

        manifest = {
            "teacher": self.teacher,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "data_root": str(self.data_root),
            "counts": counts,
            "papers": paper_records,
            "generated_files": sorted(set(generated_files)),
            "supplemented_count": sum(
                1 for record in paper_records if record.get("supplemented")
            ),
        }
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return manifest
