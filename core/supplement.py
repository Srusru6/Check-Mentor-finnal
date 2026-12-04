"""教师提交论文不足时的公开论文补充。

当教师提交的论文少于 ``MIN_ANALYSIS_PAPERS``（默认 20 篇）时，从已汇总的
公开发表记录（OpenAlex / Crossref / Bohrium 等）中按年份从新到旧挑选尚未
入库的论文，下载开放获取全文；没有全文时至少使用公开摘要，补足分析样本。

补充论文与教师提交论文一样进入 ``main/`` 并参与分析，但会：

- 在 ``metadata_items.json`` 与 ``ingestion_manifest.json`` 中标记
  ``supplemented: true``；
- 写入 ``data/<teacher>/supplement_manifest.json``；
- 在审核页单独列出，方便维护人员核对作者身份与相关性。

网络失败、作者消歧置信度低或离线模式下都会静默跳过，不影响主流程。
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config
from .ingestion import IngestionPipeline, SourcePaper
from .metadata_manager import PaperMetadata
from .paper_fetch import fetch_enabled

SUPPLEMENT_FILENAME = "supplement_manifest.json"
SCHEMA_VERSION = 1
# 低于该字符数的 main 文件通常只有标题/教师说明（例如公众号链接），
# 不应计入“已有论文数”，否则会少补论文。
MIN_MAIN_CONTENT_CHARS = 800


def _norm_doi(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text)
    return text.rstrip(".,;:，。；：、)）]").strip()


def _norm_title(value: Any) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(value or "").lower())


def _paper_key(doi: str = "", title: str = "") -> str:
    doi = _norm_doi(doi)
    if doi:
        return f"doi:{doi}"
    key = _norm_title(title)
    return f"title:{key}" if key else ""


def _year_int(value: Any) -> int:
    match = re.search(r"(?:19|20)\d{2}", str(value or ""))
    return int(match.group(0)) if match else 0


def _int_value(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _extract_arxiv_id(doi: str, url: str) -> str:
    text = f"{doi or ''} {url or ''}"
    match = re.search(
        r"(?:arxiv[.:/ ]+)(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7})",
        text,
        re.IGNORECASE,
    )
    return match.group(1) if match else ""


def _workspace_root(data_root: str | Path) -> Path:
    root = Path(data_root).resolve()
    if root.parent.name == "data":
        return root.parent.parent
    return Path.cwd()


def load_supplement_manifest(data_root: str | Path) -> dict[str, Any]:
    path = Path(data_root) / SUPPLEMENT_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def usable_main_paper_count(papers: list[dict[str, Any]]) -> int:
    """统计可用于分析的 main 论文数。

    只有标题、链接或教师说明的 Markdown 不计入，避免把“我写的公众号文章”
    这类占位条目算成有效论文。
    """
    count = 0
    for paper in papers:
        if not isinstance(paper, dict):
            continue
        # 已经自动补充过的论文始终计入，避免公开摘要较短时反复补充。
        if paper.get("supplemented"):
            count += 1
            continue
        path = str(paper.get("md_filename") or "").strip()
        if not path:
            count += 1
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            # 文件不可读时按有效论文计，避免重复补充。
            count += 1
            continue
        if len(text.strip()) >= MIN_MAIN_CONTENT_CHARS:
            count += 1
    return count


def _manifest_entries(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in manifest.get("papers") or []
        if isinstance(item, dict) and item.get("stem")
    ]


def _entry_key(item: dict[str, Any]) -> str:
    return _paper_key(
        str(item.get("doi") or ""),
        str(item.get("title") or ""),
    ) or f"stem:{item.get('stem')}"


def apply_supplement_marks(
    papers: list[dict[str, Any]],
    data_root: str | Path,
) -> list[dict[str, Any]]:
    """把补充清单中的标记同步到已加载的 main_papers。"""
    manifest = load_supplement_manifest(data_root)
    entries = _manifest_entries(manifest)
    if not entries:
        return papers
    by_stem = {str(item.get("stem")): item for item in entries}
    by_key = {_entry_key(item): item for item in entries}

    for paper in papers:
        if not isinstance(paper, dict):
            continue
        metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
        stem = Path(str(paper.get("md_filename") or "")).stem
        key = _paper_key(
            str(metadata.get("doi") or paper.get("doi") or ""),
            str(metadata.get("title") or paper.get("title") or ""),
        )
        entry = by_stem.get(stem) or by_key.get(key)
        if not entry:
            continue
        paper["supplemented"] = True
        paper["supplement_source"] = entry.get("supplement_source") or "public_catalog"
        paper["supplement_status"] = entry.get("supplement_status") or ""
        paper["supplement_note"] = entry.get("supplement_note") or ""
        metadata["supplemented"] = True
        metadata["supplement_source"] = paper["supplement_source"]
        metadata["supplement_status"] = paper["supplement_status"]
    return papers


def _catalog_source(paper: dict[str, Any]) -> str:
    sources = [str(item) for item in paper.get("sources") or [] if str(item).strip()]
    for preferred in ("bohrium", "openalex", "crossref", "semantic_scholar", "orcid"):
        if preferred in sources:
            return preferred
    return sources[0] if sources else "public_catalog"


def _catalog_candidates(
    catalog: dict[str, Any],
    existing_keys: set[str],
) -> list[dict[str, Any]]:
    raw: list[dict[str, Any]] = []
    seen_keys = set(existing_keys)
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        title = str(paper.get("title") or "").strip()
        doi = str(paper.get("doi") or "").strip()
        url = str(paper.get("url") or "").strip()
        if not title or not (doi or url):
            continue
        key = _paper_key(doi, title)
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        raw.append(paper)

    # 先按年份/引用排序，再做标题去重，确保预印本与正式版并存时优先保留
    # 更新、通常也是正式发表的那一条。
    raw.sort(
        key=lambda item: (
            _year_int(item.get("year")),
            _int_value(item.get("citation_count")),
        ),
        reverse=True,
    )
    candidates: list[dict[str, Any]] = []
    seen_titles: list[str] = []
    for paper in raw:
        normalized = _norm_title(str(paper.get("title") or ""))
        if len(normalized) >= 20 and any(
            len(other) >= 20
            and (normalized in other or other in normalized)
            and min(len(normalized), len(other)) / max(len(normalized), len(other))
            >= 0.75
            for other in seen_titles
        ):
            continue
        seen_titles.append(normalized)
        candidates.append(paper)
    return candidates


def _source_from_catalog(paper: dict[str, Any]) -> SourcePaper:
    year = _year_int(paper.get("year"))
    source = _catalog_source(paper)
    doi = str(paper.get("doi") or "").strip()
    url = str(paper.get("url") or "").strip()
    hint = {
        "title": str(paper.get("title") or "").strip(),
        "doi": doi,
        "url": url,
        "arxiv_id": _extract_arxiv_id(doi, url),
        "authors": [
            str(item) for item in paper.get("authors") or [] if str(item).strip()
        ],
        "venue": str(paper.get("venue") or "").strip(),
        "publish_date": str(year) if year else "",  # integer year, not full date
        "is_core_journal": True,
        "supplement_source": source,
        "supplement_note": (
            "教师提交清单中的论文未成功入库，系统自动下载补齐。"
            if source == "submission"
            else f"公开发表记录自动补充（{source}）。"
        ),
    }
    return SourcePaper(
        path=None,
        role="main",
        metadata_hint=hint,
        origin="supplement",
    )


def _added_paper(record: dict[str, Any], teacher: str) -> dict[str, Any]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    title = str(record.get("title") or metadata.get("title") or record.get("stem") or "")
    authors = [
        str(item) for item in metadata.get("authors") or [] if str(item).strip()
    ] or [teacher]
    recency = PaperMetadata.from_dict(metadata).get_recency_score()
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, str(record.get("md_path")))),
        "title": title,
        "authors": authors,
        "md_filename": str(record.get("md_path") or ""),
        "source_type": "supplement",
        "supplemented": True,
        "supplement_source": record.get("supplement_source") or "public_catalog",
        "supplement_status": record.get("supplement_status") or "",
        "supplement_note": record.get("supplement_note") or "",
        "metadata": metadata,
        "recency_score": recency,
    }


def _save_manifest(
    teacher: str,
    data_root: str | Path,
    records: list[dict[str, Any]],
    target: int,
) -> None:
    root = Path(data_root)
    existing = load_supplement_manifest(root)
    merged: dict[str, dict[str, Any]] = {}
    for item in _manifest_entries(existing):
        stem = str(item.get("stem") or "")
        if stem and (root / "main" / f"{stem}.md").is_file():
            merged[_entry_key(item)] = item
    for record in records:
        entry = {
            key: record.get(key)
            for key in (
                "stem",
                "title",
                "doi",
                "publish_date",
                "venue",
                "authors",
                "supplement_source",
                "supplement_status",
                "supplement_note",
                "supplement_added_at",
            )
        }
        merged[_entry_key(entry)] = entry
    payload = {
        "schema_version": SCHEMA_VERSION,
        "teacher": teacher,
        "target": target,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "papers": list(merged.values()),
    }
    try:
        (root / SUPPLEMENT_FILENAME).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"  ⚠️ 补充论文清单保存失败: {exc}")


def supplement_main_papers(
    teacher: str,
    data_root: str | Path,
    main_papers: list[dict[str, Any]],
    publication_catalog: dict[str, Any] | None,
    *,
    target: int | None = None,
    max_attempts: int | None = None,
    pipeline: IngestionPipeline | None = None,
    current_count: int | None = None,
) -> list[dict[str, Any]]:
    """补足公开论文到 ``target`` 篇，返回新增的 paper 记录。"""
    if not config.SUPPLEMENT_ENABLED or not fetch_enabled():
        return []
    if not isinstance(publication_catalog, dict):
        return []
    target = config.MIN_ANALYSIS_PAPERS if target is None else int(target)
    if target <= 0:
        return []
    current = len(main_papers) if current_count is None else int(current_count)
    if current >= target:
        return []

    stats = publication_catalog.get("stats") or {}
    confidence = str(publication_catalog.get("author_confidence") or "").lower()
    if stats.get("author_matched") is False and confidence not in ("high", "medium"):
        print("  -> 公开作者匹配置信度不足，跳过自动补充论文。")
        return []

    existing_keys = {
        _paper_key(
            str((paper.get("metadata") or {}).get("doi") or paper.get("doi") or ""),
            str((paper.get("metadata") or {}).get("title") or paper.get("title") or ""),
        )
        for paper in main_papers
        if isinstance(paper, dict)
    }
    manifest = load_supplement_manifest(data_root)
    main_root = Path(data_root) / "main"
    for item in _manifest_entries(manifest):
        stem = str(item.get("stem") or "")
        if stem and (main_root / f"{stem}.md").is_file():
            existing_keys.add(_entry_key(item))
    existing_keys.discard("")

    remaining = target - current
    attempts = max(
        remaining,
        int(max_attempts if max_attempts is not None else config.SUPPLEMENT_MAX_ATTEMPTS),
    )
    candidates = _catalog_candidates(publication_catalog, existing_keys)[:attempts]
    if not candidates:
        print("  -> 公开记录中没有可补充的新论文。")
        return []

    sources = [_source_from_catalog(item) for item in candidates]
    pipeline = pipeline or IngestionPipeline(
        teacher,
        workspace_root=_workspace_root(data_root),
        data_root=data_root,
    )
    records = pipeline.ingest_supplement_sources(sources, limit=remaining)
    if not records:
        print("  -> 未能下载到可用的补充论文。")
        return []

    added = [_added_paper(record, teacher) for record in records]
    _save_manifest(teacher, data_root, records, target)
    print(
        f"  -> 自动补充论文: {len(added)} 篇 "
        f"（原有可用 {current} 篇，目标 {target} 篇；来自公开发表记录）"
    )
    return added
