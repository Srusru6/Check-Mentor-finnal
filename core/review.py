"""教师提交内容与生成报告的对比审核。

报告生成链路只保留转换后的 Markdown 与元数据，教师原始自述、论文重要性
说明等并不会进入 ``ingestion_manifest.json``。本模块：

- 优先读取 ``data/<teacher>/submission_snapshot.json``（由入库阶段保存）；
- 历史数据没有快照时，退化为读取 ``metadata_items.json`` + 教师要求；
- 用 DOI / 标题 / 关键词、要求条目关键词覆盖率，估计报告是否覆盖了教师
  提交的内容，列出可能遗漏的条目；
- 输出报告正文 HTML，供审核页面左右对照。

关键词覆盖只是人工复核的提示，不是严格的语义蕴含判断。
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SNAPSHOT_FILENAME = "submission_snapshot.json"
REPORT_SUFFIX = "_final_report.md"
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s<>\"'，。；;、\]\)）]+", re.IGNORECASE)
_DOI_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((?:https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/[^)\s]+)\)",
    re.IGNORECASE,
)
_LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-]{2,}")
_CJK_RUN_RE = re.compile(r"[一-鿿]+")
_HEADING_RE = re.compile(r"^##\s+\S", re.MULTILINE)
_STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
    "研究", "工作", "论文", "以及", "通过", "进行", "相关", "我们", "课题", "方向",
    "包括", "及其", "中的", "具有", "发展", "探索", "理解", "问题",
}


# ---------------------------------------------------------------------------
# 归一化与覆盖检查
# ---------------------------------------------------------------------------


def normalize_doi(value: str) -> str:
    text = (value or "").strip().lower()
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text)
    return text.rstrip(".,;:，。；：、)）]").strip()


def normalize_text(value: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (value or "").lower())


def _cjk_terms(text: str, size: int = 4) -> set[str]:
    terms: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        if len(run) <= size:
            if len(run) >= 2:
                terms.add(run)
            continue
        for index in range(len(run) - size + 1):
            terms.add(run[index:index + size])
    return terms


def _latin_terms(text: str) -> set[str]:
    return {
        word.lower()
        for word in _LATIN_WORD_RE.findall(text or "")
        if word.lower() not in _STOP_WORDS
    }


def _concepts(text: str) -> set[str]:
    concepts = _latin_terms(text) | _cjk_terms(text)
    return {item for item in concepts if item not in _STOP_WORDS}


def _coverage_ratio(concepts: set[str], report_norm: str) -> tuple[float, list[str]]:
    if not concepts:
        return 1.0, []
    matched = sorted(term for term in concepts if term in report_norm)
    return len(matched) / len(concepts), matched[:8]


def _split_requirement_lines(text: str) -> list[str]:
    """把要求文本拆成可逐条核对的单元。"""
    units: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        line = re.sub(r"^(?:[-*•·]|\d+[.、)]|[（(]\d+[）)])\s*", "", line).strip()
        if not line or line.startswith("#") or len(line) < 6:
            continue
        if len(line) <= 220:
            units.append(line)
            continue
        parts = re.split(r"(?<=[。！？!?；;])", line)
        buffer = ""
        for part in parts:
            paragraph = (buffer + part).strip()
            if len(paragraph) >= 80:
                units.append(paragraph)
                buffer = ""
            else:
                buffer = paragraph
        if buffer.strip():
            units.append(buffer.strip())
    # 去重并保持顺序
    seen: set[str] = set()
    unique: list[str] = []
    for unit in units:
        key = normalize_text(unit)
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(unit)
    return unique


def _requirement_check(text: str, report_norm: str) -> dict[str, Any]:
    concepts = _concepts(text)
    ratio, matched = _coverage_ratio(concepts, report_norm)
    exact = bool(normalize_text(text)) and normalize_text(text) in report_norm
    if exact:
        ratio = 1.0
    # 短条目概念少，阈值更高，避免一两个常见词就判定覆盖
    threshold = 0.5 if len(concepts) <= 6 else 0.3
    covered = exact or ratio >= threshold
    return {
        "text": text,
        "coverage": round(ratio, 3),
        "covered": covered,
        "matched_terms": matched,
        "concept_count": len(concepts),
    }


def _publication_check(pub: dict[str, Any], report_norm: str,
                       report_dois: set[str]) -> dict[str, Any]:
    title = str(pub.get("title") or "").strip()
    doi = normalize_doi(str(pub.get("doi") or ""))
    url = str(pub.get("url") or "")
    if not doi:
        match = _DOI_RE.search(url)
        doi = normalize_doi(match.group(0)) if match else ""

    result = {
        **pub,
        "title": title,
        "doi": doi or pub.get("doi") or "",
        "covered": False,
        "match": None,
        "coverage": 0.0,
    }
    if doi and doi in report_dois:
        result.update(covered=True, match="DOI", coverage=1.0)
        return result

    title_norm = normalize_text(title)
    if title_norm and len(title_norm) >= 12 and title_norm in report_norm:
        result.update(covered=True, match="标题", coverage=1.0)
        return result

    concepts = _concepts(title)
    if concepts:
        ratio, matched = _coverage_ratio(concepts, report_norm)
    else:
        ratio, matched = 0.0, []
    threshold = 0.8 if len(concepts) <= 3 else 0.6
    result["coverage"] = round(ratio, 3)
    result["matched_terms"] = matched
    if concepts and ratio >= threshold:
        result.update(covered=True, match="关键词")
    elif title_norm and len(title_norm) >= 24 and title_norm[:24] in report_norm:
        result.update(covered=True, match="标题片段", coverage=1.0)
    return result


def _report_dois(report: str) -> set[str]:
    return {normalize_doi(item) for item in _DOI_RE.findall(report or "") if item}


def _extra_dois(report: str, submitted: set[str], limit: int = 20) -> list[dict[str, str]]:
    """报告中出现、但教师提交列表未包含的 DOI（通常为引用文献）。"""
    extras: list[dict[str, str]] = []
    seen: set[str] = set()
    titled: dict[str, str] = {}
    for title, doi in _DOI_LINK_RE.findall(report or ""):
        titled.setdefault(normalize_doi(doi), title.strip())
    for match in _DOI_RE.finditer(report or ""):
        doi = normalize_doi(match.group(0))
        if not doi or doi in submitted or doi in seen:
            continue
        seen.add(doi)
        extras.append({"doi": doi, "title": titled.get(doi, "")})
        if len(extras) >= limit:
            break
    return extras


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _normalize_publication(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        raw = {"title": raw}
    if not isinstance(raw, dict):
        return None
    authors = raw.get("authors") or []
    if isinstance(authors, str):
        authors = [part.strip() for part in re.split(r"[;,、，]", authors) if part.strip()]
    title = str(raw.get("title") or "").strip()
    doi = str(raw.get("doi") or "").strip()
    url = str(raw.get("url") or "").strip()
    if not doi and url:
        match = _DOI_RE.search(url)
        doi = match.group(0) if match else ""
    if not title and not doi and not url:
        return None
    return {
        "title": title,
        "doi": doi,
        "url": url,
        "arxiv_id": str(raw.get("arxiv_id") or raw.get("arxiv") or ""),
        "pdf": str(raw.get("pdf") or ""),
        "importance": str(raw.get("importance") or ""),
        "notes": str(raw.get("notes") or ""),
        "authors": [str(item) for item in authors if str(item).strip()],
        "venue": str(raw.get("venue") or ""),
        "publish_date": str(raw.get("publish_date") or raw.get("date") or ""),
        "role": str(raw.get("role") or "main"),
    }


def _submission_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    publications = [
        pub for pub in (
            _normalize_publication(item) for item in snapshot.get("publications") or []
        )
        if pub
    ]
    return {
        "available": True,
        "captured_at": snapshot.get("captured_at"),
        "source": str(snapshot.get("source") or ""),
        "teacher": str(snapshot.get("teacher") or ""),
        "institute": str(snapshot.get("institute") or ""),
        "profile": str(snapshot.get("profile") or ""),
        "requirements": str(snapshot.get("requirements") or ""),
        "publications": publications,
        "files": [str(item) for item in snapshot.get("files") or []],
        "notes": str(snapshot.get("notes") or ""),
        "origin": "snapshot",
    }


def _submission_from_workspace(teacher: str, data_root: Path) -> dict[str, Any]:
    """历史运行没有快照时，从元数据与教师要求还原可核对的信息。"""
    requirements = ""
    req_file = data_root / "teacher_requirements.md"
    if req_file.is_file():
        requirements = req_file.read_text(encoding="utf-8", errors="replace").strip()

    publications: list[dict[str, Any]] = []
    metadata = _load_json(data_root / "metadata_items.json")
    if isinstance(metadata, dict):
        for filename, item in metadata.items():
            if not isinstance(item, dict):
                continue
            pub = _normalize_publication(
                {
                    **item,
                    "title": item.get("title") or Path(filename).stem,
                    "role": item.get("role") or "main",
                }
            )
            if pub:
                publications.append(pub)
    if not publications:
        manifest = _load_json(data_root / "ingestion_manifest.json")
        if isinstance(manifest, dict):
            for item in manifest.get("papers") or []:
                pub = _normalize_publication(item)
                if pub:
                    publications.append(pub)

    files: list[str] = []
    manifest = _load_json(data_root / "ingestion_manifest.json")
    if isinstance(manifest, dict):
        for item in manifest.get("papers") or []:
            md_path = str((item or {}).get("md_path") or "")
            if md_path:
                files.append(Path(md_path).name)

    return {
        "available": False,
        "captured_at": None,
        "source": "历史运行（未保存原始提交快照）",
        "teacher": teacher,
        "institute": "",
        "profile": "",
        "requirements": requirements,
        "publications": publications,
        "files": files,
        "notes": "此数据在提交快照功能上线前生成，论文重要性说明与教师自述可能缺失。",
        "origin": "workspace",
    }


def load_submission(teacher: str, workspace_root: str | Path) -> dict[str, Any]:
    root = Path(workspace_root)
    data_root = root / "data" / teacher
    snapshot = _load_json(data_root / SNAPSHOT_FILENAME)
    if not isinstance(snapshot, dict):
        return _submission_from_workspace(teacher, data_root)

    submission = _submission_from_snapshot(snapshot)
    fallback = _submission_from_workspace(teacher, data_root)
    # 多文件上传 / 单 PDF 场景，快照可能没有可识别的提交清单；
    # 用入库后的元数据补全论文列表，避免审核页显示 0 篇。
    if fallback["publications"] and (
        not submission["publications"]
        or all(
            not pub.get("doi") and not pub.get("authors")
            for pub in submission["publications"]
        )
    ):
        submission["publications"] = fallback["publications"]
        if submission["origin"] == "snapshot":
            submission["origin"] = "snapshot+metadata"
    if not submission["requirements"]:
        submission["requirements"] = fallback["requirements"]
    if not submission["files"]:
        submission["files"] = fallback["files"]
    return submission


# ---------------------------------------------------------------------------
# 报告渲染与汇总
# ---------------------------------------------------------------------------


def render_markdown_html(text: str) -> str:
    # 报告可能包含教师提供的原文，先转义尖括号，禁止注入原始 HTML
    safe_text = (text or "").replace("<", "&lt;").replace(">", "&gt;")
    try:
        import markdown as markdown_lib

        return markdown_lib.markdown(
            safe_text, extensions=["tables", "fenced_code", "sane_lists"]
        )
    except Exception:
        return f"<pre>{html.escape(safe_text)}</pre>"


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def build_review(teacher: str, workspace_root: str | Path) -> dict[str, Any]:
    """构造审核页面所需的提交 / 报告对比数据。"""
    root = Path(workspace_root)
    submission = load_submission(teacher, root)

    report_path = root / "output" / f"{teacher}{REPORT_SUFFIX}"
    report_text = ""
    report_exists = report_path.is_file()
    report_updated = None
    if report_exists:
        report_text = report_path.read_text(encoding="utf-8", errors="replace")
        report_updated = _iso(report_path.stat().st_mtime)

    report_norm = normalize_text(report_text)
    report_dois = _report_dois(report_text)

    publications = [
        _publication_check(pub, report_norm, report_dois)
        for pub in submission["publications"]
    ]
    submitted_dois = {
        normalize_doi(str(pub.get("doi") or ""))
        for pub in publications
        if normalize_doi(str(pub.get("doi") or ""))
    }
    requirements = [
        _requirement_check(line, report_norm)
        for line in _split_requirement_lines(submission["requirements"])
    ]

    covered_papers = sum(1 for pub in publications if pub["covered"])
    covered_requirements = sum(1 for item in requirements if item["covered"])
    heading_count = len(_HEADING_RE.findall(report_text))
    extras = _extra_dois(report_text, submitted_dois) if report_exists else []

    stats = {
        "submitted_publications": len(publications),
        "covered_publications": covered_papers,
        "publication_coverage": (
            round(covered_papers / len(publications), 3) if publications else None
        ),
        "requirement_lines": len(requirements),
        "covered_requirements": covered_requirements,
        "requirement_coverage": (
            round(covered_requirements / len(requirements), 3) if requirements else None
        ),
        "report_chars": len(report_text),
        "report_sections": heading_count,
        "submission_files": len(submission["files"]),
    }

    return {
        "teacher": teacher,
        "can_regenerate": (root / "data" / teacher).is_dir(),
        "submission": submission,
        "report": {
            "exists": report_exists,
            "path": str(report_path),
            "chars": len(report_text),
            "updated_at": report_updated,
            "html": render_markdown_html(report_text),
            "download_url": f"/report/{teacher}/download",
            "view_url": f"/report/{teacher}",
        },
        "checks": {
            "publications": publications,
            "missing_publications": [pub for pub in publications if not pub["covered"]],
            "requirements": requirements,
            "missing_requirements": [
                item for item in requirements if not item["covered"]
            ],
            "extra_dois": extras,
        },
        "stats": stats,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
