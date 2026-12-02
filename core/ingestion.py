"""PDF 输入适配与规范化（Ingestion Layer）。

目标：把"格式待定"的输入统一成分析层可直接消费的规范结构：

    data/<teacher>/
        main/*.md            # 教授代表作
        ref1/*.md            # 领域参考（可选）
        cited/*.md           # 本科生项目候选（可选）
        metadata_items.json  # 文件名 -> {authors, publish_date, doi, is_core_journal}
        ingestion_manifest.json

设计要点
--------
1. **适配器注册表**：``resolve_sources`` 按优先级尝试已注册的 ``InputAdapter``。
   目前内置 PDF 文件 / PDF 目录 / ZIP / 清单 JSON / Markdown 等适配器；
   后续新增格式（docx、扫描件清单、机构导出包等）只需实现 ``InputAdapter``
   并调用 ``register_adapter``，无需改动分析层。
2. **结构化 PDF 解析**：优先使用 ``pymupdf4llm`` 保留标题层级、表格与阅读顺序，
   文本过少时回退 PyMuPDF 原始抽取；配置 ``MINERU_TOKEN`` 时可对扫描件走
   MinerU 批处理。
3. **自动元数据**：正则提取 DOI / arXiv ID，再用 Crossref / arXiv API 补全
   标题、作者与发表时间；全部网络请求失败也能给出可用的本地启发式结果。
4. **幂等缓存**：按 PDF 内容 SHA-1 缓存转换结果；重复输入秒级返回。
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


def _zip_has_submission(path: Path) -> bool:
    """ZIP 中是否包含 submission.json（不落盘）。"""
    try:
        with zipfile.ZipFile(path) as zf:
            return any(Path(name).name == SUBMISSION_FILENAME for name in zf.namelist())
    except Exception:
        return False


def _read_submission_json(path: Path) -> dict[str, Any] | None:
    """读取 submission.json：支持目录、ZIP 或 JSON 文件本身。"""
    try:
        if path.is_dir():
            file = path / SUBMISSION_FILENAME
            if not file.is_file():
                return None
            return json.loads(file.read_text(encoding="utf-8-sig"))
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as zf:
                members = [
                    name for name in zf.namelist()
                    if Path(name).name == SUBMISSION_FILENAME and not name.endswith("/")
                ]
                if not members:
                    return None
                member = min(members, key=lambda name: name.count("/"))
                return json.loads(zf.read(member).decode("utf-8-sig"))
        if path.name == SUBMISSION_FILENAME:
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    return None


def _find_submission_sources(path: Path) -> list[Path]:
    """返回提交根：包含 submission.json 的目录，或含该文件的 ZIP。"""
    if path.is_file():
        if path.suffix.lower() == ".zip":
            return [path] if _zip_has_submission(path) else []
        if path.name == SUBMISSION_FILENAME:
            return [path.parent]
        return []
    if not path.is_dir():
        return []
    if (path / SUBMISSION_FILENAME).is_file():
        return [path]

    found: list[Path] = []
    for zip_file in sorted(path.glob("*.zip")):
        if _zip_has_submission(zip_file):
            found.append(zip_file)
    for submission_file in sorted(path.rglob(SUBMISSION_FILENAME)):
        parent = submission_file.parent
        if parent != path and parent not in found:
            found.append(parent)
    return found


def _dedupe_submissions(items: list[Path]) -> list[Path]:
    """按 receiptId 去重（同一提交的 ZIP 与解压目录只保留一个）。"""
    unique: list[Path] = []
    seen: set[str] = set()
    for item in items:
        data = _read_submission_json(item)
        key = ""
        if isinstance(data, dict):
            key = str(data.get("receiptId") or "")
        key = key or str(item.resolve())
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
        matches = sorted(target.rglob(SUBMISSION_FILENAME))
        root = matches[0].parent if matches else target
        return _read_submission_json(root), root
    return _read_submission_json(path), path.parent


def _submission_profile_text(data: dict[str, Any], limit: int = 4000) -> str:
    """教师提交的课题组/研究方向自述。"""
    chunks: list[str] = []
    for section in data.get("sections") or []:
        if not isinstance(section, dict):
            continue
        content = str(section.get("content") or "").strip()
        if not content:
            continue
        title = str(section.get("title") or "").strip()
        chunks.append((f"### {title}\n" if title else "") + content)
    text = "\n\n".join(chunks).strip()
    if not text and isinstance(data.get("fullDocument"), str):
        text = data["fullDocument"].strip()
    return text[:limit]


def _build_publication_context(
    pub: dict[str, Any],
    teacher_name: str,
    institute: str,
    profile: str,
) -> str:
    """把一条 publication 记录转换为可供分析层读取的 Markdown 上下文。"""
    title = str(pub.get("title") or "").strip() or "Untitled"
    url = str(pub.get("url") or "").strip()
    importance = str(pub.get("importance") or "").strip()
    notes = str(pub.get("notes") or "").strip()

    parts = [f"# {title}"]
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


def _resolve_submission_pdf(root: Path, raw: Any, used: set[Path]) -> Path | None:
    """解析 publication.pdf 字段（相对提交根目录）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw_path = Path(raw.strip())
    if raw_path.is_absolute():
        return None  # 不接受提交包中的绝对路径
    candidates = [root / raw_path, root / "papers" / raw_path.name]
    try:
        root_resolved = root.resolve()
    except Exception:
        root_resolved = root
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
    return None


def _match_submission_pdf(
    papers_dir: Path,
    title: str,
    doi: str,
    arxiv_id: str,
    used: set[Path],
) -> Path | None:
    """在 papers/ 中按 DOI、arXiv ID 或标题关键词匹配 PDF。"""
    if not papers_dir.is_dir():
        return None
    doi_slug = re.sub(r"[^0-9a-z]+", "", doi.lower())
    arxiv_slug = re.sub(r"[^0-9a-z]+", "", arxiv_id.lower())
    title_words = [
        word
        for word in re.sub(r"[^0-9a-z]+", " ", title.lower()).split()
        if len(word) > 3
    ][:6]

    for pdf in sorted(papers_dir.rglob("*.pdf")):
        if pdf in used:
            continue
        name_slug = re.sub(r"[^0-9a-z]+", "", pdf.name.lower())
        if doi_slug and doi_slug in name_slug:
            return pdf
        if arxiv_slug and arxiv_slug in name_slug:
            return pdf
        if title_words and all(word in name_slug for word in title_words):
            return pdf
    return None


def _papers_from_submission(
    data: dict[str, Any],
    root: Path,
    origin: str,
) -> list[SourcePaper]:
    teacher = data.get("teacher") or {}
    teacher_name = str(teacher.get("name") or "").strip()
    institute = str(teacher.get("institute") or "").strip()
    profile = _submission_profile_text(data)
    papers_dir = root / "papers"

    papers: list[SourcePaper] = []
    used_pdfs: set[Path] = set()
    for pub in data.get("publications") or []:
        if not isinstance(pub, dict):
            continue
        title = str(pub.get("title") or "").strip()
        url = str(pub.get("url") or "").strip()
        doi = str(pub.get("doi") or "").strip() or extract_doi(url)
        arxiv_id = str(pub.get("arxiv_id") or "").strip() or extract_arxiv_id(url)
        hint: dict[str, Any] = {"title": title, "is_core_journal": True}
        if doi:
            hint["doi"] = doi
        if arxiv_id:
            hint["arxiv_id"] = arxiv_id

        context = _build_publication_context(pub, teacher_name, institute, profile)
        pdf = _resolve_submission_pdf(root, pub.get("pdf"), used_pdfs)
        if pdf is None:
            pdf = _match_submission_pdf(papers_dir, title, doi, arxiv_id, used_pdfs)

        if pdf is not None:
            used_pdfs.add(pdf)
            papers.append(
                SourcePaper(
                    path=pdf,
                    role="main",
                    prefix_text=context,
                    metadata_hint=hint,
                    origin=origin,
                )
            )
        else:
            papers.append(
                SourcePaper(
                    path=None,
                    role="main",
                    inline_text=context,
                    metadata_hint=hint,
                    origin=origin,
                )
            )

    # papers/ 中未被 publications 引用的 PDF 也作为代表作处理
    if papers_dir.is_dir():
        for pdf in sorted(papers_dir.rglob("*.pdf")):
            if pdf in used_pdfs:
                continue
            papers.append(SourcePaper(path=pdf, role="main", origin=origin))
    return papers


class SubmissionAdapter:
    """教师提交包适配器：``raw_data`` 中的 ZIP / 目录，核心是 submission.json。

    支持的结构::

        raw_data/submission-<receipt>.zip
            <receipt>/submission.json
            <receipt>/papers/*.pdf       # 可选
            <receipt>/summary.md

        raw_data/<receipt>/submission.json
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
        return _papers_from_submission(data, materialized_root, origin=str(path))


def discover_submission_teacher(input_path: str | Path) -> str | None:
    """从提交包中读取教师姓名（用于自动推导报告对象）。"""
    path = Path(input_path).expanduser()
    roots = _dedupe_submissions(_find_submission_sources(path))
    if len(roots) != 1:
        return None
    data = _read_submission_json(roots[0])
    if not isinstance(data, dict):
        return None
    teacher = data.get("teacher") or {}
    name = str(teacher.get("name") or "").strip()
    return name or None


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
    meta_title = (doc_meta.get("title") or "").strip()
    if meta_title and len(meta_title) > 5 and not _HEADER_NOISE_RE.match(meta_title):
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
    hint = hint or {}
    doc_meta = _pdf_doc_metadata(pdf_path) if pdf_path and pdf_path.suffix.lower() == ".pdf" else {}

    head = (md_text or "")[:30000]
    doi = str(hint.get("doi") or "").strip() or extract_doi(head)
    arxiv_id = str(hint.get("arxiv_id") or "").strip() or extract_arxiv_id(head)
    if not doi and arxiv_id:
        doi = f"10.48550/arXiv.{arxiv_id}"

    title = str(hint.get("title") or "").strip()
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

    title = title or _title_from_text(md_text, doc_meta)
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
        print(
            f"[OK] 规范化完成: main={manifest['counts']['main']}, "
            f"ref1={manifest['counts']['ref1']}, cited={manifest['counts']['cited']}"
        )
        return manifest

    def _write_outputs(self, papers: list[IngestedPaper]) -> dict[str, Any]:
        self.data_root.mkdir(parents=True, exist_ok=True)
        manifest_path = self.data_root / "ingestion_manifest.json"

        # 清理上一次本流水线生成、但本次不再出现的文件（不触碰人工文件）
        previous_files: list[Path] = []
        if manifest_path.exists():
            try:
                previous = json.loads(manifest_path.read_text(encoding="utf-8"))
                previous_files = [Path(p) for p in previous.get("generated_files", [])]
            except Exception:
                previous_files = []
        current_files = {
            self.data_root / paper.role / f"{paper.stem}.md" for paper in papers
        }
        previous_set = set(previous_files)
        for old in previous_files:
            if old not in current_files and old.exists():
                try:
                    old.unlink()
                except Exception:
                    pass

        counts = {role: 0 for role in ROLES}
        metadata_items: dict[str, Any] = {}
        generated_files: list[str] = []
        paper_records: list[dict[str, Any]] = []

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
            counts[paper.role] += 1
            metadata_items[f"{paper.stem}.md"] = paper.metadata.to_metadata_items()
            paper_records.append(
                {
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
            )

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
            "generated_files": generated_files,
        }
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return manifest
