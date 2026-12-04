"""生成教师「个人主页」——非官方、AI 自主整理版本。

与官方报告完全分离：

- 输入只来自 ``data/<teacher>/`` 下的原始材料：教师提交的论文元数据、
  公开学术记录、Bohrium 公开档案、教师要求 / 自我介绍，以及可选的公开
  网络信息；
- AI 生成内容只读取 ``data/<teacher>/``，**不读取**
  ``log/<teacher>_{contribution,field_problems,underground_projects}_output.json``
  或 ``dashboard_i18n.json``，因此报告结论不会混入主页的 AI 叙述；
- 如果 ``output/<teacher>_final_report.md`` 已存在，主页会在结尾的
  “官方报告” 区块中嵌入这份报告（只读展示，不参与 AI 生成），方便访客
  直接阅读正式版本；
- 主页内容缓存到 ``data/<teacher>/homepage_content.json``，HTML 输出到
  ``output/<teacher>_homepage.html``；
- 主页面是“非官方版本”，可以出现公开网络信息；官方报告由报告流水线单独
  生成，并遵守更严格的正式表述约束。

没有模型或模型调用失败时使用确定性回退内容，保证已有教师随时可以重建
主页。
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import webbrowser
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urlsplit

from . import config
from .prompt_config import get_messages, get_value
from .report_writer import (
    add_teacher_honorific,
    extract_teacher_message,
    strip_meta_discourse,
    teacher_display_name,
)
from .teacher_departments import load_teacher_departments

HOMEPAGE_SUFFIX = "_homepage.html"
HOMEPAGE_CONTENT_FILENAME = "homepage_content.json"
REPORT_SUFFIX = "_final_report.md"
SCHEMA_VERSION = 3

MAX_PROMPT_PAPERS = 60
MAX_SELECTED_WORKS = 10
MAX_WEB_HIGHLIGHTS = 6
MAX_RESEARCH_AREAS = 6
MAX_FIELD_FRONTIERS = 5
MAX_INTRO_CHARS = 4200
MAX_CORE_CONTRIBUTION_CHARS = 3200
MAX_PROFILE_CHARS = 6000
MAX_WEB_EVIDENCE = 10

_ACCENTS = ("#3056d3", "#0e9f8a", "#d97b29", "#7c5cd6", "#c74d74")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return ""


def _split_chars(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    return "".join(
        f'<span class="char" style="--i:{index}">{_esc(ch if ch != " " else " ")}</span>'
        for index, ch in enumerate(text)
    )


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_year(value: Any) -> int | None:
    match = re.search(r"(19\d{2}|20\d{2})", str(value or ""))
    return int(match.group(1)) if match else None


def _norm_title(value: Any) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(value or "").lower())


def _is_english(language: str | None) -> bool:
    return str(language or "").strip().lower().startswith(("english", "en"))


def _clean_text(value: Any, limit: int = 0) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if limit and len(text) > limit:
        return text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _safe_http_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https"):
        return ""
    return text


def _paragraphs(text: Any) -> str:
    """把纯文本渲染为安全段落（不解释 HTML / Markdown）。"""
    raw = str(text or "").replace("\r\n", "\n").strip()
    if not raw:
        return ""
    blocks = [block.strip() for block in re.split(r"\n\s*\n", raw) if block.strip()]
    if len(blocks) <= 1:
        blocks = [line.strip() for line in raw.split("\n") if line.strip()]
    return "".join(f"<p>{_esc(block)}</p>" for block in blocks)


def _is_homepage_llm_enabled() -> bool:
    raw = os.getenv("HOMEPAGE_LLM", "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off")


def _homepage_web_enabled(include_web: bool | None) -> bool:
    if include_web is not None:
        return bool(include_web)
    raw = os.getenv("HOMEPAGE_WEB", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "no", "off")
    return bool(config.WEB_RESEARCH_ENABLED)


# ---------------------------------------------------------------------------
# 材料收集（只读 data/<teacher>，不碰报告产物）
# ---------------------------------------------------------------------------


def _paper_url(doi: str, url: str = "") -> str:
    if doi:
        return f"https://doi.org/{doi}"
    return _safe_http_url(url)


def _humanize_title(value: Any) -> str:
    """把下划线分隔的文件名式标题还原为可读标题。"""
    text = str(value or "").strip()
    if not text:
        return text
    text = re.sub(r"^我写的公众号文章[：:]\s*", "", text)
    if not text.isascii():
        return text
    if re.match(r"^10[._]", text):
        return text
    if re.fullmatch(r"[A-Za-z0-9+]+(?:_[A-Za-z0-9+.\-]+){2,}", text):
        return text.replace("_", " ")
    return text


def _title_is_weak(value: Any) -> bool:
    """判断标题是否只是 DOI / 文件名占位符（公开记录里通常有完整标题）。"""
    text = str(value or "").strip()
    if not text:
        return True
    if re.match(
        r"^(?:10\.\d{4,}|s\d{4,}\s|PhysRev|arXiv|PRL|PRX|[a-z]{2,}\.\d"
        r"|\d{4}\.\d{4,}|\d{4}[a-z]?[-_\s])",
        text,
        flags=re.I,
    ):
        return True
    if not text.isascii():
        return False
    if len(text) >= 40 or " " in text and len(text) >= 24:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._/\- ]{1,45}", text))


def _catalog_year(item: dict[str, Any]) -> int | None:
    """公开记录常用 1970 表示缺失日期；此时尝试从会议/期刊名中提取年份。"""
    year = _parse_year(item.get("year"))
    if year == 1970:
        venue_years = re.findall(r"(?:19|20)\d{2}", str(item.get("venue") or ""))
        if venue_years:
            return int(venue_years[-1])
    return year


def _collect_papers(
    metadata: dict[str, Any], catalog: dict[str, Any]
) -> list[dict[str, Any]]:
    """合并教师提交清单与公开记录，按 DOI / 标题去重。"""
    papers: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}

    for filename, info in metadata.items():
        if not isinstance(info, dict):
            continue
        doi = str(info.get("doi") or "").strip()
        raw_authors = info.get("authors") or []
        if isinstance(raw_authors, str):
            raw_authors = [raw_authors]
        paper = {
            "file": filename,
            "title": _humanize_title(info.get("title") or Path(filename).stem),
            "authors": [str(a).strip() for a in raw_authors if str(a).strip()],
            "doi": doi,
            "url": _paper_url(doi, str(info.get("url") or "")),
            "venue": _clean_text(info.get("venue"), 200),
            "year": _parse_year(info.get("publish_date")),
            "core": bool(info.get("is_core_journal", False)),
            "representative": True,
            "source": "submission",
            "citation_count": _as_int(info.get("citation_count")),
            "sources": ["submission"],
            "type": "",
        }
        papers.append(paper)
        for key in _paper_keys(paper):
            index[key] = paper

    for item in catalog.get("papers") or []:
        if not isinstance(item, dict):
            continue
        title = _humanize_title(_clean_text(item.get("title"), 400))
        doi = str(item.get("doi") or "").strip()
        if not title and not doi:
            continue
        candidate = {"title": title, "doi": doi}
        existing = next(
            (index[key] for key in _paper_keys(candidate) if key in index), None
        )
        citations = _as_int(item.get("citation_count"))
        sources = [
            str(source) for source in item.get("sources") or [] if str(source).strip()
        ]
        if existing is not None:
            if citations is not None:
                current = existing.get("citation_count")
                if current is None or citations > current:
                    existing["citation_count"] = citations
            existing["sources"] = sorted(set(existing.get("sources") or []) | set(sources))
            if item.get("representative"):
                existing["representative"] = True
            if title and _title_is_weak(existing.get("title")) and not _title_is_weak(title):
                existing["title"] = title
            if not existing.get("venue") and item.get("venue"):
                existing["venue"] = _clean_text(item.get("venue"), 200)
            if not existing.get("authors") and item.get("authors"):
                existing["authors"] = [
                    str(author).strip()
                    for author in item.get("authors") or []
                    if str(author).strip()
                ]
            if not existing.get("year"):
                existing["year"] = _catalog_year(item)
            if not existing.get("url"):
                existing["url"] = _paper_url(
                    existing.get("doi") or doi, str(item.get("url") or "")
                )
            for key in _paper_keys(existing):
                index[key] = existing
            continue

        paper = {
            "file": "",
            "title": title or doi,
            "authors": [
                str(author).strip()
                for author in item.get("authors") or []
                if str(author).strip()
            ],
            "doi": doi,
            "url": _paper_url(doi, str(item.get("url") or "")),
            "venue": _clean_text(item.get("venue"), 200),
            "year": _catalog_year(item),
            "core": bool(item.get("core") or item.get("is_core_journal")),
            "representative": bool(item.get("representative")),
            "source": "external",
            "citation_count": citations,
            "sources": sources or ["external"],
            "type": _clean_text(item.get("type"), 80),
        }
        papers.append(paper)
        for key in _paper_keys(paper):
            index[key] = paper

    papers.sort(
        key=lambda paper: (
            paper.get("year") or 0,
            paper.get("citation_count") or 0,
            paper.get("title") or "",
        ),
        reverse=True,
    )
    return papers


def _paper_keys(paper: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    doi = str(paper.get("doi") or "").strip().lower()
    if doi:
        keys.append(f"doi:{doi}")
    title = _norm_title(paper.get("title"))
    if len(title) >= 8 or len(re.findall(r"[一-鿿]", title)) >= 4:
        keys.append(f"title:{title}")
    return keys


def _clean_profile_text(text: str) -> str:
    """移除提交包自动生成的表头，只保留教师真正填写的介绍。"""
    if not text.strip():
        return ""
    drop_patterns = (
        r"^#\s*导师资料提交",
        r"^-\s*提交时间[：:]",
        r"^-\s*姓名[：:]",
        r"^-\s*单位[：:]",
        r"^-\s*联系邮箱[：:]",
        r"^-\s*联系电话[：:]",
        r"^##\s*本次提交说明",
        r"^[（(]\s*无\s*[)）]$",
    )
    kept: list[str] = []
    for line in text.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if not stripped:
            kept.append("")
            continue
        if any(re.search(pattern, stripped, flags=re.I) for pattern in drop_patterns):
            continue
        kept.append(line.rstrip())
    cleaned = "\n".join(kept)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:MAX_PROFILE_CHARS]


def _extract_email(text: str) -> str:
    normalized = text.replace("\\.", ".")
    match = _EMAIL_RE.search(normalized)
    return match.group(0).strip("_") if match else ""


def _email_matches_aliases(email: str, aliases: list[str]) -> bool:
    local = re.sub(r"[^a-z0-9]+", "", email.split("@", 1)[0].lower())
    if not local:
        return False
    for alias in aliases:
        tokens = re.findall(r"[a-z0-9]+", str(alias or "").lower())
        if not tokens:
            continue
        if all(token in local for token in tokens):
            return True
    return False


def _find_teacher_email(
    data_root: Path, aliases: list[str]
) -> str:
    """从论文 Markdown 中查找与教师姓名匹配的完整邮箱。"""
    candidates: set[str] = set()
    for path in sorted((data_root / "main").glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        candidates.update(_EMAIL_RE.findall(text.replace("\\.", ".")))
    for email in sorted(candidates):
        if _email_matches_aliases(email, aliases):
            return email.strip("_")
    return ""


def _split_author_topics(value: Any) -> list[str]:
    text = str(value or "").strip()
    if not text:
        return []
    parts = re.split(r"[;；|]+", text)
    result = []
    for part in parts:
        cleaned = _clean_text(part, 120)
        if cleaned and cleaned.lower() not in {"", "unknown"}:
            result.append(cleaned)
    return result


def _requirements_directions(text: str) -> list[str]:
    """从教师要求中提取简短的研究方向候选（规则回退用）。"""
    directions: list[str] = []
    for line in text.replace("\r\n", "\n").splitlines():
        cleaned = re.sub(r"^\s*(?:[-*•]|\(?\d+\)?[.、）]|[（(]\d+[)）])\s*", "", line).strip()
        if not cleaned or len(cleaned) > 80:
            continue
        if any(keyword in cleaned for keyword in ("研究方向", "研究兴趣", "聚焦", "探索", "研究")):
            directions.append(_clean_text(cleaned, 80))
        if len(directions) >= MAX_RESEARCH_AREAS:
            break
    return directions


def _affiliation(
    snapshot: dict[str, Any],
    catalog_author: dict[str, Any],
    bohrium: dict[str, Any],
) -> str:
    institute = _clean_text(snapshot.get("institute"), 200)
    if institute:
        return institute
    for key in ("institution_zh", "institution_en"):
        value = _clean_text(bohrium.get(key), 200)
        if value:
            return value
    institutions = [
        _clean_text(item, 200)
        for item in catalog_author.get("institutions") or []
        if _clean_text(item)
    ]
    return "、".join(institutions[:2])


_KEYWORD_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "their",
    "using", "based", "study", "studies", "new", "via", "under", "over",
    "between", "through", "toward", "towards", "research", "paper", "papers",
    "work", "works", "results", "effect", "effects", "role", "case", "analysis",
    "proceedings", "journal", "physics", "physical", "science", "sciences",
    "letter", "letters", "review", "reviews", "applied", "nature", "advanced",
}

_CJK_STOPWORDS = (
    "研究", "论文", "工作", "方法", "结果", "分析", "物理", "科学", "学报",
    "期刊", "及其", "中的", "基于", "一种", "问题", "应用", "影响",
)


def _research_keywords(materials: dict[str, Any]) -> set[str]:
    texts = list(materials.get("directions") or [])
    for paper in (materials.get("papers") or [])[:80]:
        if not _title_is_weak(paper.get("title")):
            texts.append(str(paper.get("title") or ""))
        if paper.get("venue"):
            texts.append(str(paper.get("venue")))
    words: set[str] = set()
    for text in texts:
        for word in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", str(text)):
            word = word.lower().strip("-")
            if len(word) >= 4 and word not in _KEYWORD_STOPWORDS:
                words.add(word)
    return words


def _name_variants(materials: dict[str, Any]) -> list[str]:
    bohrium = materials.get("bohrium") or {}
    author = materials.get("catalog_author") or {}
    values = [
        materials.get("teacher"),
        bohrium.get("name_zh"),
        bohrium.get("name_en"),
        author.get("title"),
    ]
    values.extend(bohrium.get("aliases") or [])
    result: list[str] = []
    for value in values:
        key = _norm_title(value)
        if len(key) >= (4 if key.isascii() else 2) and key not in result:
            result.append(key)
    return result


def _evidence_haystack(item: dict[str, Any]) -> str:
    parts = [
        item.get("title"),
        item.get("snippet"),
        " ".join(str(a) for a in item.get("authors") or []),
        " ".join(str(i) for i in item.get("institutions") or []),
        item.get("venue"),
    ]
    return " ".join(str(part or "") for part in parts)


def _filter_web_evidence(
    evidence: Iterable[dict[str, Any]],
    materials: dict[str, Any],
) -> list[dict[str, Any]]:
    """只保留与教师姓名或已有论文相关的公开证据。

    OpenAlex 的主题检索可能返回同名作者或完全不相关的结果。主页允许展示
    公开网络信息，但必须与教师有关，因此这里做保守过滤：
    - 论文证据：DOI / 标题必须命中教师提交或公开记录中的论文；
    - 作者证据：姓名必须出现；
    - 主题 / 网页证据：姓名出现且至少命中一个研究关键词，或论文标题 / DOI
      已命中教师论文。
    """
    papers = materials.get("papers") or []
    doi_keys = {
        str(paper.get("doi") or "").strip().lower()
        for paper in papers
        if str(paper.get("doi") or "").strip()
    }
    title_keys = {
        _norm_title(paper.get("title"))
        for paper in papers
        if not _title_is_weak(paper.get("title"))
    }
    names = _name_variants(materials)
    keywords = _research_keywords(materials)

    result: list[dict[str, Any]] = []
    for item in evidence:
        if not isinstance(item, dict):
            continue
        doi = str(item.get("doi") or "").strip().lower()
        title_key = _norm_title(item.get("title"))
        paper_match = bool(
            (doi and doi in doi_keys)
            or (title_key and any(
                title and (title_key == title or (min(len(title_key), len(title)) >= 20
                                                 and (title_key in title or title in title_key)))
                for title in title_keys
            ))
        )
        haystack = _evidence_haystack(item)
        name_match = any(name in _norm_title(haystack) for name in names)
        kind = str(item.get("kind") or "")
        if kind == "paper":
            keep = paper_match or name_match
        elif kind == "author":
            keep = name_match
        else:
            item_words = set(
                word.lower()
                for word in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", haystack)
                if len(word) >= 4 and word.lower() not in _KEYWORD_STOPWORDS
            )
            keep = paper_match or (name_match and bool(item_words & keywords))
        if keep:
            result.append(item)
    return result


def _seed_directions(
    requirements: str,
    bohrium: dict[str, Any],
    catalog_author: dict[str, Any],
) -> list[str]:
    directions: list[str] = []
    for item in bohrium.get("research_directions") or []:
        cleaned = _clean_text(item, 80)
        if cleaned:
            directions.append(cleaned)
    if not directions:
        directions.extend(_split_author_topics(catalog_author.get("snippet")))
    if not directions:
        directions.extend(_requirements_directions(requirements))
    # 去重并限制数量
    seen: set[str] = set()
    result: list[str] = []
    for item in directions:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
        if len(result) >= MAX_RESEARCH_AREAS:
            break
    return result


def _stats(papers: list[dict[str, Any]], bohrium: dict[str, Any], catalog_author: dict[str, Any]) -> dict[str, Any]:
    representative = sum(1 for paper in papers if paper.get("representative"))
    years = [paper["year"] for paper in papers if paper.get("year")]
    citations = [
        paper["citation_count"]
        for paper in papers
        if isinstance(paper.get("citation_count"), int)
    ]
    return {
        "total": len(papers),
        "representative": representative,
        "external": max(0, len(papers) - representative),
        "year_min": min(years) if years else None,
        "year_max": max(years) if years else None,
        "citation_sum": sum(citations) if citations else None,
        "citation_max": max(citations) if citations else None,
        "bohrium_paper_count": _as_int(bohrium.get("paper_count")),
        "bohrium_citation_count": _as_int(bohrium.get("citation_count")),
        "h_index": _as_int(bohrium.get("h_index")),
        "author_works": _as_int(catalog_author.get("works_count")),
        "author_citations": _as_int(catalog_author.get("citation_count")),
    }


def collect_materials(
    teacher: str,
    workspace_root: str | Path | None = None,
    *,
    include_web: bool | None = None,
    query_llm: Any = None,
) -> dict[str, Any]:
    """读取生成主页所需的全部原始材料（不包含任何报告分析结果）。"""
    root = (
        Path(workspace_root) if workspace_root
        else Path(__file__).resolve().parent.parent
    ).expanduser().resolve()
    data_root = root / "data" / teacher

    metadata = _load_json(data_root / "metadata_items.json")
    catalog = _load_json(data_root / "publication_catalog.json")
    bohrium = _load_json(data_root / "bohrium_profile.json")
    snapshot = _load_json(data_root / "submission_snapshot.json")
    requirements = _read_text(data_root / "teacher_requirements.md")

    catalog_author = catalog.get("author") if isinstance(catalog.get("author"), dict) else {}
    profile = _clean_profile_text(str(snapshot.get("profile") or requirements or ""))
    papers = _collect_papers(metadata, catalog)
    stats = _stats(papers, bohrium, catalog_author)
    departments = load_teacher_departments(config.BASE_DIR)
    departments.update(load_teacher_departments(root))
    department = departments.get(teacher, "").strip()
    affiliation = department or _affiliation(snapshot, catalog_author, bohrium)
    directions = _seed_directions(requirements, bohrium, catalog_author)
    email = _extract_email(requirements)
    if not email:
        email = _find_teacher_email(
            data_root,
            [
                teacher,
                str(bohrium.get("name_en") or ""),
                str(bohrium.get("name_zh") or ""),
                str((catalog_author or {}).get("title") or ""),
            ],
        )
    if not email:
        email = _clean_text(bohrium.get("email"), 160)
    if email and ("@" not in email or "*" in email or "＊" in email):
        # 公开学者档案常返回打码邮箱；主页只展示完整可用的地址。
        email = ""

    web: dict[str, Any] = {"enabled": False, "evidence": [], "stats": {}, "author": None}
    want_web = _homepage_web_enabled(include_web)
    if want_web and papers:
        try:
            from .web_research import WebResearcher

            selected = sorted(
                (paper for paper in papers if paper.get("representative")),
                key=lambda paper: (
                    paper.get("citation_count") or 0,
                    paper.get("year") or 0,
                ),
                reverse=True,
            )[:10]
            if not selected:
                selected = papers[:10]
            if query_llm is None and config.OPENAI_API_KEY:
                try:
                    from .llm import create_front_llm

                    query_llm = create_front_llm()
                except Exception:
                    query_llm = None
            researcher = WebResearcher(
                teacher,
                cache_dir=config.CACHE_DIR / "web_research",
                enabled=True,
                tavily_api_key=config.TAVILY_API_KEY,
                mailto=config.OPENALEX_MAILTO,
                openalex_api_key=config.OPENALEX_API_KEY,
                timeout=config.WEB_RESEARCH_TIMEOUT,
                max_papers=config.WEB_RESEARCH_MAX_PAPERS,
                max_queries=config.WEB_RESEARCH_MAX_QUERIES,
            )
            collected = researcher.collect(selected, query_llm=query_llm)
            prepared = {
                "teacher": teacher,
                "papers": papers,
                "bohrium": bohrium,
                "catalog_author": catalog_author,
                "directions": directions,
            }
            filtered = _filter_web_evidence(
                collected.get("evidence") or [], prepared
            )
            # 公开网络检索的统计只描述检索本身，不能覆盖论文统计，
            # 否则主页上的引用合计、h-index 与年份跨度会变成空值。
            web_stats = dict(collected.get("stats") or {})
            web_stats["raw_evidence"] = web_stats.get("evidence")
            web_stats["evidence"] = len(filtered)
            web = {
                "enabled": True,
                "evidence": filtered[:MAX_WEB_EVIDENCE],
                "stats": web_stats,
                "author": collected.get("author"),
                "queries": collected.get("queries") or [],
            }
        except Exception as exc:  # 网络失败不影响主页
            web["error"] = _clean_text(exc, 300)

    materials = {
        "teacher": teacher,
        "root": str(root),
        "data_root": str(data_root),
        "papers": papers,
        "stats": stats,
        "metadata_count": len(metadata),
        "catalog": catalog,
        "catalog_author": catalog_author,
        "bohrium": bohrium,
        "snapshot": snapshot,
        "requirements": requirements,
        "profile": profile,
        "affiliation": affiliation,
        "department": department,
        "email": email,
        "directions": directions,
        "web": web,
    }
    materials["material_hash"] = _material_hash(materials)
    return materials


def _material_hash(materials: dict[str, Any]) -> str:
    papers = []
    for paper in (materials.get("papers") or [])[:400]:
        papers.append(
            {
                key: paper.get(key)
                for key in (
                    "title",
                    "doi",
                    "venue",
                    "year",
                    "citation_count",
                    "representative",
                    "core",
                )
            }
        )
    bohrium = materials.get("bohrium") or {}
    core = {
        "teacher": materials.get("teacher"),
        "profile": materials.get("profile"),
        "requirements": materials.get("requirements"),
        "affiliation": materials.get("affiliation"),
        "directions": materials.get("directions"),
        "papers": papers,
        "bohrium": {
            key: bohrium.get(key)
            for key in (
                "scholar_id",
                "name_en",
                "name_zh",
                "institution_zh",
                "institution_en",
                "paper_count",
                "citation_count",
                "h_index",
                "research_directions",
                "education",
                "work_experience",
            )
        },
        "catalog_author": materials.get("catalog_author"),
    }
    encoded = json.dumps(core, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# AI 内容生成
# ---------------------------------------------------------------------------


# 向后兼容：旧代码可能引用该常量；实际内容来自 config/prompts.yaml。
_SCHEMA_HINT = get_value("templates.homepage.schema_hint")


def _materials_payload(materials: dict[str, Any]) -> str:
    papers = []
    representative = [p for p in materials.get("papers") or [] if p.get("representative")]
    others = [p for p in materials.get("papers") or [] if not p.get("representative")]
    ordered = representative + others
    selectable = [p for p in ordered if not _title_is_weak(p.get("title"))]
    selected: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for paper in (selectable or ordered)[:MAX_PROMPT_PAPERS]:
        if id(paper) in seen_ids:
            continue
        seen_ids.add(id(paper))
        selected.append(paper)
    for paper in selected:
        papers.append(
            {
                "title": _clean_text(paper.get("title"), 300),
                "authors": [str(a) for a in (paper.get("authors") or [])[:6]],
                "venue": _clean_text(paper.get("venue"), 160),
                "year": paper.get("year"),
                "doi": paper.get("doi") or "",
                "citations": paper.get("citation_count"),
                "representative": bool(paper.get("representative")),
                "core": bool(paper.get("core")),
            }
        )
    bohrium = materials.get("bohrium") or {}
    catalog_author = materials.get("catalog_author") or {}
    payload: dict[str, Any] = {
        "teacher": materials.get("teacher"),
        "affiliation": materials.get("affiliation"),
        "teacher_provided_profile": materials.get("profile"),
        "teacher_requirements": _clean_text(materials.get("requirements"), MAX_PROFILE_CHARS),
        "detected_directions": materials.get("directions"),
        "statistics": materials.get("stats"),
        "papers": papers,
        "public_scholar_profile": {
            "name_en": bohrium.get("name_en") or catalog_author.get("title"),
            "institution": bohrium.get("institution_zh")
            or bohrium.get("institution_en")
            or "",
            "research_directions": bohrium.get("research_directions") or [],
            "education": bohrium.get("education") or [],
            "work_experience": bohrium.get("work_experience") or [],
            "paper_count": bohrium.get("paper_count"),
            "citation_count": bohrium.get("citation_count"),
            "h_index": bohrium.get("h_index"),
            "author_works": catalog_author.get("works_count"),
            "author_citations": catalog_author.get("citation_count"),
        },
    }
    web = materials.get("web") or {}
    if web.get("enabled") and web.get("evidence"):
        try:
            from .web_research import format_evidence_context

            payload["public_web_evidence"] = format_evidence_context(web, max_chars=8000)
        except Exception:
            payload["public_web_evidence"] = ""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _homepage_prompt(materials: dict[str, Any], language: str) -> list[tuple[str, str]]:
    return get_messages(
        "messages.homepage.generation",
        language=language,
        teacher_display=teacher_display_name(
            str(materials.get("teacher") or ""), language
        ),
        max_selected_works=MAX_SELECTED_WORKS,
        max_web_highlights=MAX_WEB_HIGHLIGHTS,
        schema_hint=get_value("templates.homepage.schema_hint"),
        materials=_materials_payload(materials),
    )


def _result_text(result: Any) -> str:
    content = getattr(result, "content", result)
    return content if isinstance(content, str) else str(content)


def _parse_json_object(raw: Any) -> dict[str, Any] | None:
    text = _result_text(raw).strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except (json.JSONDecodeError, TypeError):
            return None
    return data if isinstance(data, dict) else None


def _candidate_llms(preferred: Any = None) -> list[Any]:
    candidates: list[Any] = []
    if preferred is not None:
        candidates.append(preferred)
    if not config.OPENAI_API_KEY:
        return candidates
    try:
        from .llm import create_final_llm, create_front_llm

        for factory in (create_final_llm, create_front_llm):
            try:
                llm = factory()
            except Exception:
                continue
            if llm is not None:
                candidates.append(llm)
    except Exception:
        pass
    # 去重（同一配置下 final/front 可能指向同一模型）
    seen: set[tuple[str, str]] = set()
    result = []
    for llm in candidates:
        key = (
            str(getattr(llm, "model_name", "") or getattr(llm, "model", "")),
            str(getattr(llm, "openai_api_base", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(llm)
    return result


def _generate_with_llm(
    materials: dict[str, Any], language: str, preferred: Any = None
) -> tuple[dict[str, Any] | None, list[str]]:
    warnings: list[str] = []
    try:
        from langchain_core.prompts import ChatPromptTemplate
    except Exception as exc:
        return None, [f"LangChain prompt unavailable: {exc}"]

    messages = _homepage_prompt(materials, language)
    prompt = ChatPromptTemplate.from_messages(messages)
    for llm in _candidate_llms(preferred):
        label = str(
            getattr(llm, "model_name", "") or getattr(llm, "model", "") or type(llm).__name__
        )
        try:
            result = (prompt | llm).invoke({})
            content = _parse_json_object(result)
            if content:
                return content, warnings
            warnings.append(f"{label}: response was not valid JSON")
        except Exception as exc:
            warnings.append(f"{label}: {_clean_text(exc, 240)}")
    return None, warnings


def _resolve_title(title: Any, papers: list[dict[str, Any]]) -> dict[str, Any] | None:
    key = _norm_title(title)
    if not key:
        return None
    exact = {_norm_title(paper.get("title")): paper for paper in papers}
    if key in exact:
        return exact[key]
    if len(key) >= 8:
        for norm, paper in exact.items():
            if norm and (key in norm or norm in key) and min(len(key), len(norm)) >= 8:
                return paper
    return None


def _work_reason(paper: dict[str, Any], language: str) -> str:
    english = _is_english(language)
    bits = []
    if paper.get("venue"):
        bits.append(str(paper["venue"]))
    if paper.get("year"):
        bits.append(str(paper["year"]))
    if isinstance(paper.get("citation_count"), int):
        bits.append(
            f"{paper['citation_count']} citations"
            if english
            else f"引用 {paper['citation_count']} 次"
        )
    return " · ".join(bits)


def _validate_content(
    raw: dict[str, Any], materials: dict[str, Any], language: str
) -> dict[str, Any]:
    papers = materials.get("papers") or []
    fallback = _fallback_content(materials, language)

    def string(key: str, limit: int) -> str:
        value = raw.get(key)
        if not isinstance(value, str):
            return ""
        return strip_meta_discourse(_clean_text(value, limit))

    content: dict[str, Any] = {
        "headline": string("headline", 200) or fallback["headline"],
        "tagline": string("tagline", 240) or fallback["tagline"],
        "affiliation": string("affiliation", 240) or materials.get("affiliation") or "",
        "intro": string("intro", MAX_INTRO_CHARS) or fallback["intro"],
        "core_contributions": string("core_contributions", MAX_CORE_CONTRIBUTION_CHARS)
        or fallback["core_contributions"],
        "student_message": (
            string("student_message", 1600)
            if extract_teacher_message(
                materials.get("requirements"), materials.get("profile")
            )
            else ""
        ),
        "research_areas": [],
        "field_frontiers": [],
        "selected_works": [],
        "web_highlights": [],
    }

    frontiers = raw.get("field_frontiers")
    if isinstance(frontiers, list):
        seen_topics: set[str] = set()
        for item in frontiers:
            if not isinstance(item, dict):
                continue
            topic = _clean_text(item.get("topic"), 160)
            description = strip_meta_discourse(
                _clean_text(item.get("description"), 600)
            )
            key = _norm_title(topic)
            if not topic or not description or key in seen_topics:
                continue
            seen_topics.add(key)
            content["field_frontiers"].append(
                {"topic": topic, "description": description}
            )
            if len(content["field_frontiers"]) >= MAX_FIELD_FRONTIERS:
                break
    if not content["field_frontiers"]:
        content["field_frontiers"] = fallback["field_frontiers"]

    areas = raw.get("research_areas")
    if isinstance(areas, list):
        for item in areas:
            if not isinstance(item, dict):
                continue
            name = _clean_text(item.get("name"), 80)
            description = strip_meta_discourse(
                _clean_text(item.get("description"), 520)
            )
            if name:
                content["research_areas"].append(
                    {"name": name, "description": description}
                )
            if len(content["research_areas"]) >= MAX_RESEARCH_AREAS:
                break
    if not content["research_areas"]:
        content["research_areas"] = fallback["research_areas"]

    works = raw.get("selected_works")
    if isinstance(works, list):
        seen: set[str] = set()
        for item in works:
            if not isinstance(item, dict):
                continue
            paper = _resolve_title(item.get("title"), papers)
            if paper is None:
                continue
            key = _norm_title(paper.get("title"))
            if not key or key in seen:
                continue
            seen.add(key)
            reason = strip_meta_discourse(
                _clean_text(item.get("reason"), 320)
            ) or _work_reason(paper, language)
            content["selected_works"].append(
                {
                    "title": str(paper.get("title") or ""),
                    "reason": reason,
                }
            )
            if len(content["selected_works"]) >= MAX_SELECTED_WORKS:
                break
    if not content["selected_works"]:
        content["selected_works"] = fallback["selected_works"]
    # 少于 10 篇时，从教师论文列表中补齐，保证主页至少展示 10 篇（若可用）。
    target = min(MAX_SELECTED_WORKS, len(papers))
    if len(content["selected_works"]) < target:
        seen_titles = {
            _norm_title(item.get("title")) for item in content["selected_works"]
        }
        ordered = sorted(
            papers,
            key=lambda paper: (
                bool(paper.get("representative")),
                paper.get("citation_count") or 0,
                paper.get("year") or 0,
            ),
            reverse=True,
        )
        for paper in ordered:
            title = str(paper.get("title") or "").strip()
            key = _norm_title(title)
            if not title or not key or key in seen_titles or _title_is_weak(title):
                continue
            seen_titles.add(key)
            content["selected_works"].append(
                {"title": title, "reason": _work_reason(paper, language)}
            )
            if len(content["selected_works"]) >= target:
                break

    evidence = (materials.get("web") or {}).get("evidence") or []
    by_url: dict[str, dict[str, Any]] = {}
    by_title: dict[str, dict[str, Any]] = {}
    for item in evidence:
        if not isinstance(item, dict):
            continue
        url = _safe_http_url(item.get("url"))
        if url:
            by_url[url.rstrip("/")] = item
        title_key = _norm_title(item.get("title"))
        if title_key:
            by_title[title_key] = item

    highlights = raw.get("web_highlights")
    if isinstance(highlights, list):
        seen_urls: set[str] = set()
        for item in highlights:
            if not isinstance(item, dict):
                continue
            url = _safe_http_url(item.get("url"))
            matched = by_url.get(url.rstrip("/")) if url else None
            if matched is None:
                matched = by_title.get(_norm_title(item.get("title")))
                url = _safe_http_url((matched or {}).get("url"))
            if matched is None or not url:
                continue
            key = url.rstrip("/")
            if key in seen_urls:
                continue
            seen_urls.add(key)
            content["web_highlights"].append(
                {
                    "title": _clean_text(item.get("title"), 240)
                    or _clean_text(matched.get("title"), 240),
                    "summary": strip_meta_discourse(
                        _clean_text(item.get("summary"), 600)
                    ),
                    "url": url,
                }
            )
            if len(content["web_highlights"]) >= MAX_WEB_HIGHLIGHTS:
                break
    if not content["web_highlights"]:
        content["web_highlights"] = fallback["web_highlights"]

    teacher = str(materials.get("teacher") or "")
    for key in (
        "headline",
        "tagline",
        "intro",
        "core_contributions",
        "student_message",
    ):
        content[key] = add_teacher_honorific(
            str(content.get(key) or ""), teacher, language
        )
    for area in content["research_areas"]:
        if isinstance(area, dict):
            area["description"] = add_teacher_honorific(
                str(area.get("description") or ""), teacher, language
            )
    for item in content["field_frontiers"]:
        if isinstance(item, dict):
            item["description"] = add_teacher_honorific(
                str(item.get("description") or ""), teacher, language
            )
    for work in content["selected_works"]:
        if isinstance(work, dict):
            work["reason"] = add_teacher_honorific(
                str(work.get("reason") or ""), teacher, language
            )
    for item in content["web_highlights"]:
        if isinstance(item, dict):
            item["summary"] = add_teacher_honorific(
                str(item.get("summary") or ""), teacher, language
            )

    return content


def _fallback_content(materials: dict[str, Any], language: str) -> dict[str, Any]:
    teacher = str(materials.get("teacher") or "")
    display_name = teacher_display_name(teacher, language)
    english = _is_english(language)
    profile = str(materials.get("profile") or "").strip()
    affiliation = str(materials.get("affiliation") or "").strip()
    directions = [str(item) for item in materials.get("directions") or [] if str(item).strip()]
    papers = materials.get("papers") or []
    representative = [p for p in papers if p.get("representative")]
    top_papers = sorted(
        papers,
        key=lambda paper: (
            bool(paper.get("representative")),
            paper.get("citation_count") or 0,
            paper.get("year") or 0,
        ),
        reverse=True,
    )

    if profile:
        intro = profile[:1200].strip()
    elif english:
        intro = (
            f"{display_name} works on {', '.join(directions[:4])}."
            if directions
            else f"{display_name} conducts research in the affiliated department."
        )
    else:
        intro = (
            f"{display_name}的研究方向包括{'、'.join(directions[:4])}。"
            if directions
            else f"{display_name}在所属院系从事研究工作。"
        )

    areas = []
    for index, name in enumerate(directions[:MAX_RESEARCH_AREAS]):
        venues = [
            str(paper.get("venue") or "").strip()
            for paper in top_papers[index * 2 : index * 2 + 2]
            if str(paper.get("venue") or "").strip()
        ]
        if english:
            description = (
                "Representative works in this area appear in "
                + "、".join(venues)
                + "."
                if venues
                else "This direction is part of the group's ongoing research."
            )
        else:
            description = (
                "该方向的代表性工作发表于 " + "、".join(venues) + "。"
                if venues
                else "该方向是课题组持续关注的研究主题。"
            )
        areas.append({"name": name, "description": description})
    if not areas:
        areas = [
            {
                "name": "Research" if english else "研究工作",
                "description": (
                    "The research covers several related directions."
                    if english
                    else "研究工作围绕相关方向展开。"
                ),
            }
        ]

    works = []
    selectable_papers = [
        paper for paper in top_papers if not _title_is_weak(paper.get("title"))
    ] or top_papers
    for paper in selectable_papers[:MAX_SELECTED_WORKS]:
        works.append(
            {
                "title": str(paper.get("title") or ""),
                "reason": _work_reason(paper, language),
            }
        )

    highlights = []
    for item in (materials.get("web") or {}).get("evidence") or []:
        if not isinstance(item, dict):
            continue
        url = _safe_http_url(item.get("url"))
        if not url:
            continue
        summary = _clean_text(item.get("snippet"), 420)
        if not summary:
            bits = []
            if item.get("venue"):
                bits.append(str(item["venue"]))
            if item.get("year"):
                bits.append(str(item["year"]))
            if item.get("citation_count") is not None:
                bits.append(
                    f"{item['citation_count']} citations"
                    if english
                    else f"引用 {item['citation_count']} 次"
                )
            summary = " · ".join(bits)
        highlights.append(
            {
                "title": _clean_text(item.get("title"), 240) or url,
                "summary": summary,
                "url": url,
            }
        )
        if len(highlights) >= MAX_WEB_HIGHLIGHTS:
            break

    tagline = ""
    if directions:
        tagline = directions[0]
    if not tagline and affiliation:
        tagline = affiliation
    if not tagline:
        tagline = "Research Homepage" if english else "学术研究主页"

    student_message = extract_teacher_message(
        materials.get("requirements"), materials.get("profile")
    )

    # 回退模式不重复“研究方向”文案；该节仍会展示教师提交的代表作。
    core_contributions = ""
    field_frontiers = [
        {"topic": item["title"], "description": item["summary"]}
        for item in highlights[:MAX_FIELD_FRONTIERS]
    ] or [
        {"topic": area["name"], "description": area["description"]}
        for area in areas[:MAX_FIELD_FRONTIERS]
        if area.get("name") and area.get("description")
    ]

    return {
        "headline": (
            f"{display_name} · Research Homepage"
            if english
            else f"{display_name} 的研究主页"
        ),
        "tagline": tagline,
        "affiliation": affiliation,
        "intro": intro,
        "core_contributions": core_contributions,
        "research_areas": areas,
        "field_frontiers": field_frontiers,
        "selected_works": works,
        "web_highlights": highlights,
        "student_message": student_message,
    }


def _cached_payload(
    existing: dict[str, Any], materials: dict[str, Any]
) -> dict[str, Any]:
    """返回缓存内容，并用当前论文统计修复旧缓存中缺失的指标。"""
    payload = dict(existing)
    stats = materials.get("stats")
    if isinstance(stats, dict) and stats:
        payload["stats"] = stats
    return payload


def generate_homepage_content(
    teacher: str,
    workspace_root: str | Path | None = None,
    *,
    refresh: bool = False,
    include_web: bool | None = None,
    llm: Any = None,
    language: str = "Chinese",
    use_llm: bool | None = None,
    materials: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """生成并缓存主页内容，返回 ``(payload, materials)``。

    内容与报告无关；缓存命中时不会重新调用模型或网络检索。
    """
    root = (
        Path(workspace_root) if workspace_root
        else Path(__file__).resolve().parent.parent
    ).expanduser().resolve()
    language = (language or "Chinese").strip()[:40] or "Chinese"
    content_path = root / "data" / teacher / HOMEPAGE_CONTENT_FILENAME

    if materials is None:
        # 先检查缓存里的材料哈希，避免为了判断缓存而发起网络检索。
        existing = _load_json(content_path)
        if (
            not refresh
            and isinstance(existing.get("content"), dict)
            and existing.get("language") == language
            and existing.get("schema_version") == SCHEMA_VERSION
        ):
            # 仍需计算本地材料哈希；网络证据不参与哈希。
            materials = collect_materials(
                teacher,
                root,
                include_web=False,
                query_llm=None,
            )
            if existing.get("material_hash") == materials.get("material_hash"):
                return _cached_payload(existing, materials), materials
        if _homepage_web_enabled(include_web):
            materials = collect_materials(
                teacher, root, include_web=True, query_llm=None
            )
        else:
            materials = collect_materials(
                teacher, root, include_web=False, query_llm=None
            )
    else:
        existing = _load_json(content_path)
        if (
            not refresh
            and isinstance(existing.get("content"), dict)
            and existing.get("language") == language
            and existing.get("schema_version") == SCHEMA_VERSION
            and existing.get("material_hash") == materials.get("material_hash")
        ):
            return _cached_payload(existing, materials), materials

    want_llm = _is_homepage_llm_enabled() if use_llm is None else bool(use_llm)
    raw: dict[str, Any] | None = None
    warnings: list[str] = []
    if want_llm:
        raw, warnings = _generate_with_llm(materials, language, preferred=llm)

    if raw:
        content = _validate_content(raw, materials, language)
        source = "llm"
    else:
        content = _fallback_content(materials, language)
        source = "fallback"

    payload = {
        "schema_version": SCHEMA_VERSION,
        "teacher": teacher,
        "language": language,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "material_hash": materials.get("material_hash"),
        "source": source,
        "unofficial": True,
        "content": content,
        "stats": materials.get("stats") or {},
        "directions": materials.get("directions") or [],
        "affiliation": (
            materials.get("department")
            or content.get("affiliation")
            or materials.get("affiliation")
            or ""
        ),
        "department": materials.get("department") or "",
        "email": materials.get("email") or "",
        "web": {
            "enabled": bool((materials.get("web") or {}).get("enabled")),
            "stats": (materials.get("web") or {}).get("stats") or {},
            "evidence": (materials.get("web") or {}).get("evidence") or [],
            "error": (materials.get("web") or {}).get("error") or "",
        },
        "warnings": warnings,
    }
    try:
        content_path.parent.mkdir(parents=True, exist_ok=True)
        content_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass
    return payload, materials


# ---------------------------------------------------------------------------
# HTML 渲染
# ---------------------------------------------------------------------------


_CSS = """
:root{
  --ink:#13213c;--muted:#66718a;--line:#e3e8f2;--bg:#f3f6fb;--card:#fff;
  --accent:#3056d3;--accent-2:#0e9f8a;--warm:#d97b29;--radius:20px;
  --shadow:0 18px 46px rgba(19,33,60,.08);
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);line-height:1.7;
font-family:"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1180px;margin:0 auto;padding:0 clamp(16px,4vw,34px)}
.topbar{position:sticky;top:0;z-index:20;background:rgba(255,255,255,.9);
backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.topbar .wrap{display:flex;align-items:center;justify-content:space-between;
gap:16px;min-height:62px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:11px;font-weight:800}
.avatar{width:38px;height:38px;border-radius:12px;display:grid;place-items:center;
background:linear-gradient(135deg,#3056d3,#0e9f8a);color:#fff;font-size:16px;
letter-spacing:.02em;box-shadow:0 8px 18px rgba(48,86,211,.24)}
.brand small{display:block;font-weight:500;color:var(--muted);font-size:11.5px;letter-spacing:.06em}
.nav{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;font-weight:600}
.nav a{color:#3d4b66}
.hero{position:relative;overflow:hidden;color:#fff;
background:
 radial-gradient(900px 360px at 12% -10%,rgba(83,122,255,.55) 0,transparent 60%),
 radial-gradient(760px 340px at 92% 4%,rgba(14,159,138,.42) 0,transparent 56%),
 linear-gradient(135deg,#0d1730 0%,#172554 100%)}
.hero::after{content:"";position:absolute;inset:0;pointer-events:none;
background-image:linear-gradient(rgba(255,255,255,.045) 1px,transparent 1px),
linear-gradient(90deg,rgba(255,255,255,.045) 1px,transparent 1px);
background-size:52px 52px;mask-image:linear-gradient(to bottom,#000,transparent 78%)}
.hero .wrap{position:relative;z-index:1;display:grid;grid-template-columns:1.35fr .65fr;
gap:36px;padding-top:58px;padding-bottom:54px;align-items:start}
.eyebrow{font-size:11.5px;letter-spacing:.24em;text-transform:uppercase;
color:#a9bdf5;font-weight:800}
.hero h1{margin:12px 0 8px;font-size:clamp(36px,5.2vw,58px);line-height:1.08;
letter-spacing:-.02em}
.hero .affiliation{color:#c9d7ff;font-size:15px;margin:0 0 4px}
.hero .tagline{margin:10px 0 0;color:#e2e9ff;font-size:17px;max-width:640px}
.badges{display:flex;gap:9px;flex-wrap:wrap;margin-top:18px}
.badge{display:inline-flex;align-items:center;gap:6px;padding:4px 11px;border-radius:999px;
font-size:11.5px;font-weight:800;letter-spacing:.02em}
.badge.unofficial{background:rgba(255,190,92,.18);color:#ffd99a;
border:1px solid rgba(255,190,92,.35)}
.badge.ai{background:rgba(255,255,255,.12);color:#dbe4ff;border:1px solid rgba(255,255,255,.22)}
.actions{display:flex;gap:11px;flex-wrap:wrap;margin-top:24px}
.btn{display:inline-flex;align-items:center;gap:8px;padding:11px 18px;border-radius:11px;
background:#fff;color:#172554;font-weight:800;font-size:13.5px;
box-shadow:0 12px 26px rgba(0,0,0,.18)}
.btn:hover{text-decoration:none;filter:brightness(1.03)}
.btn.ghost{background:rgba(255,255,255,.12);color:#fff;box-shadow:none;
border:1px solid rgba(255,255,255,.3)}
.quick-card{background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.18);
border-radius:18px;padding:20px;backdrop-filter:blur(8px)}
.quick-card h3{margin:0 0 4px;font-size:13px;letter-spacing:.14em;text-transform:uppercase;
color:#a9bdf5}
.quick-card p{margin:8px 0;color:#e2e9ff;font-size:13px;word-break:break-word}
.quick-card b{color:#fff}
.quick-card .mail{color:#c9d7ff}
main{padding-bottom:64px}
.section{margin-top:34px}
.section-head{display:flex;align-items:baseline;justify-content:space-between;gap:14px;
margin-bottom:14px}
.section-head h2{margin:0;font-size:23px;letter-spacing:-.01em}
.section-head .hint{color:var(--muted);font-size:12.5px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:13px;
margin-top:-26px;position:relative;z-index:2}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px 17px;
box-shadow:var(--shadow)}
.kpi .value{font-size:26px;font-weight:900;line-height:1.1;letter-spacing:-.02em;white-space:nowrap}
.kpi .label{color:var(--muted);font-size:12px;margin-top:5px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
padding:24px;box-shadow:var(--shadow)}
.grid-2{display:grid;grid-template-columns:1.25fr .75fr;gap:18px;align-items:start}
.grid-3{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:16px}
.prose p{margin:0 0 14px;font-size:15px;color:#2b3852}
.prose p:last-child{margin-bottom:0}
.notice{padding:13px 16px;border-radius:13px;font-size:12.8px;line-height:1.65;
background:#fff8ea;border:1px solid #f2dfb9;color:#7a5012;margin:0 0 18px}
.notice b{color:#5f3b06}
.area{border:1px solid var(--line);border-radius:16px;padding:18px 19px;background:#fbfcff;
transition:transform .15s ease,box-shadow .15s ease}
.area:hover{transform:translateY(-2px);box-shadow:0 14px 30px rgba(19,33,60,.09)}
.area h3{margin:0 0 7px;font-size:16px}
.area p{margin:0;color:#3a4762;font-size:13.8px}
.work{display:grid;grid-template-columns:34px 1fr;gap:13px;padding:14px 0;
border-bottom:1px dashed var(--line)}
.work:last-child{border-bottom:0;padding-bottom:0}
.work .rank{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;
background:#eef2ff;color:#3353c7;font-weight:900;font-size:12.5px}
.work h3{margin:0 0 4px;font-size:14.5px;line-height:1.5}
.work p{margin:0;color:var(--muted);font-size:12.8px}
.work .venue{color:#0b7f6f;font-weight:700}
.tag{display:inline-block;padding:3px 9px;border-radius:999px;font-size:11px;
font-weight:800;background:#eef2ff;color:#3353c7;margin:0 5px 5px 0}
.tag.green{background:#e6f7f3;color:#0b7f6f}
.tag.warm{background:#fdf1e2;color:#a46200}
.chart{display:flex;align-items:flex-end;gap:clamp(5px,1.3vw,13px);height:172px;padding:8px 2px 0}
.col{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;
height:100%;min-width:0}
.col .count{font-size:11px;color:var(--muted);font-weight:800;margin-bottom:4px}
.bar{width:100%;max-width:40px;border-radius:7px 7px 3px 3px;display:flex;flex-direction:column;
gap:2px;overflow:hidden;min-height:3px}
.seg{min-height:2px;border-radius:3px}
.seg.rep{background:linear-gradient(180deg,#5b7cf0,#3056d3)}
.seg.ext{background:linear-gradient(180deg,#3cc7b0,#0e9f8a)}
.col .year{font-size:11px;color:var(--muted);margin-top:6px;white-space:nowrap}
.legend{display:flex;gap:16px;flex-wrap:wrap;color:var(--muted);font-size:12px;margin-top:12px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px}
.venue-row{display:grid;grid-template-columns:minmax(80px,38%) 1fr 30px;gap:9px;
align-items:center;margin:10px 0;font-size:12.5px}
.venue-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.track{display:block;height:8px;border-radius:99px;background:#edf1f8;overflow:hidden}
.fill{display:block;height:100%;border-radius:99px;
background:linear-gradient(90deg,#0e9f8a,#3cc7b0)}
.venue-count{text-align:right;color:var(--muted);font-weight:800}
.web-item{border:1px solid var(--line);border-radius:15px;padding:16px 17px;background:#fbfcff;
margin-top:11px}
.web-item:first-child{margin-top:0}
.web-item h3{margin:0 0 5px;font-size:14.5px;line-height:1.5}
.web-item p{margin:0;color:#3a4762;font-size:13px}
.web-item .src{margin-top:8px;font-size:11.5px;color:var(--muted);word-break:break-all}
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:10px 11px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.05em}
tbody tr:hover{background:#f8faff}
td .sub{color:var(--muted);font-size:11.5px;margin-top:3px}
details{margin-top:18px}
summary{cursor:pointer;color:var(--accent);font-weight:800;font-size:12.5px}
.msg{border-left:4px solid var(--accent-2);background:#f4fbf9;border-radius:0 14px 14px 0;
padding:16px 20px;color:#29453f;font-size:14px;white-space:pre-line}
.msg p{margin:0 0 10px}.msg p:last-child{margin:0}
.footer{margin-top:44px;border-top:1px solid var(--line);padding-top:20px;
color:var(--muted);font-size:12px;line-height:1.75}
.footer a{color:#3353c7}
.empty{color:var(--muted);font-size:13.5px;padding:12px 0}
@media(max-width:900px){
 .hero .wrap{grid-template-columns:1fr;gap:24px}
 .grid-2{grid-template-columns:1fr}
}
@media print{
 body{background:#fff}.topbar,.actions{display:none}
 .hero{color:#111;background:#fff;border-bottom:2px solid #111}
 .hero .affiliation,.hero .tagline,.eyebrow{color:#333}
 .card,.kpi,.area{box-shadow:none}
}

/* ============================================================
   Editorial dark homepage theme — original implementation.
   ============================================================ */
:root{
  --ink:#f3efe6;--muted:#98938a;--line:rgba(243,239,230,.15);
  --bg:#050505;--card:#0b0b0c;--accent:#f3efe6;--accent-2:#9fc4b5;
  --warm:#c9a46b;--radius:22px;--shadow:0 34px 80px rgba(0,0,0,.42);
  --serif:"Iowan Old Style","Palatino Linotype","Noto Serif SC","Songti SC","STSong",serif;
  --sans:"Inter","Helvetica Neue","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
}
html{scroll-behavior:smooth;scrollbar-color:rgba(243,239,230,.3) #050505}
[id]{scroll-margin-top:96px}
::selection{background:#f3efe6;color:#050505}
body{background:var(--bg);color:var(--ink);font-family:var(--sans);font-size:15px;-webkit-font-smoothing:antialiased}
body::before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
  background:radial-gradient(900px 620px at 12% 0%,rgba(255,255,255,.06),transparent 68%),
  radial-gradient(720px 520px at 88% 16%,rgba(201,164,107,.06),transparent 66%),
  linear-gradient(180deg,#050505 0%,#080808 100%)}
.wrap,main,.topbar,.hero,footer{position:relative;z-index:1}
a{color:var(--ink);text-decoration:none}
a:hover{text-decoration:none}
.topbar{position:fixed;top:0;left:0;right:0;z-index:40;background:rgba(5,5,5,.82);
  backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}
.topbar .wrap{min-height:72px}
.brand{font-family:var(--serif);font-weight:400}
.avatar{background:transparent;border:1px solid var(--line);color:var(--ink);
  font-family:var(--serif);font-size:18px;border-radius:50%;box-shadow:none}
.brand small{color:var(--muted);font-size:9.5px;letter-spacing:.18em;text-transform:uppercase;font-weight:500}
.nav{gap:22px;font-size:10px;letter-spacing:.16em;text-transform:uppercase;font-weight:500}
.nav a{position:relative;color:var(--muted);padding:4px 0}
.nav a::after{content:"";position:absolute;left:0;bottom:0;width:100%;height:1px;background:var(--ink);
  transform:scaleX(0);transform-origin:right;transition:transform .45s cubic-bezier(.2,.7,.2,1)}
.nav a:hover{color:var(--ink)}.nav a:hover::after{transform:scaleX(1);transform-origin:left}
.hero{min-height:94svh;display:flex;align-items:center;background:none;color:var(--ink);
  padding:150px 0 90px;overflow:hidden}
.hero::before{content:"";position:absolute;width:60vw;height:60vw;max-width:780px;max-height:780px;
  right:-18vw;top:-16vw;border-radius:50%;pointer-events:none;
  background:radial-gradient(circle at 50% 50%,rgba(255,255,255,.09),rgba(255,255,255,0) 66%);
  filter:blur(10px);animation:orbDrift 18s ease-in-out infinite alternate}
.hero::after{content:"";position:absolute;left:-16vw;bottom:-24vw;width:54vw;height:54vw;
  max-width:660px;max-height:660px;border-radius:50%;pointer-events:none;
  background:radial-gradient(circle at 50% 50%,rgba(201,164,107,.08),rgba(201,164,107,0) 68%);
  background-size:auto;mask-image:none;-webkit-mask-image:none;
  filter:blur(12px);animation:orbDrift 22s ease-in-out infinite alternate-reverse}
.hero .wrap{position:relative;z-index:1;grid-template-columns:1.35fr .65fr;gap:48px;
  padding-top:0;padding-bottom:0;align-items:end}
.eyebrow{color:var(--muted);font-size:10.5px;letter-spacing:.28em;font-weight:500}
.hero h1{font-family:var(--serif);font-weight:400;font-size:clamp(58px,10vw,132px);line-height:.9;
  letter-spacing:-.045em;margin:18px 0 18px}
.hero .affiliation{color:var(--muted);font-size:11px;letter-spacing:.18em;text-transform:uppercase}
.hero .tagline{color:#c9c5bc;font-size:clamp(15px,1.3vw,18px);line-height:1.85;max-width:620px;margin-top:22px}
.badges{gap:8px;margin-top:26px}
.badge{border-radius:999px;font-weight:500;font-size:9.5px;letter-spacing:.08em}
.badge.unofficial{background:rgba(201,164,107,.1);color:#d8b77e;border:1px solid rgba(201,164,107,.25)}
.badge.ai{background:rgba(255,255,255,.04);color:var(--muted);border:1px solid var(--line)}
.actions{margin-top:34px;gap:10px}
.btn{background:rgba(243,239,230,.08);color:var(--ink);border:1px solid var(--line);
  border-radius:999px;font-weight:600;font-size:12px;letter-spacing:.04em;
  padding:12px 22px;box-shadow:none;transition:transform .3s,background .3s,border-color .3s}
.btn:hover{background:rgba(243,239,230,.16);border-color:rgba(243,239,230,.34);
  filter:none;transform:translateY(-1px);text-decoration:none}
.btn.ghost{background:transparent;color:var(--ink);border:1px solid var(--line)}
.btn.ghost:hover{background:rgba(255,255,255,.06)}
.quick-card{background:rgba(255,255,255,.025);border:1px solid var(--line);border-radius:20px;
  padding:24px;backdrop-filter:blur(10px)}
.quick-card h3{font-family:var(--sans);color:var(--muted);font-size:9.5px;letter-spacing:.22em;font-weight:500}
.quick-card p{color:#c9c5bc;font-size:12px;line-height:1.8}
.quick-card b{color:var(--ink);font-weight:500;letter-spacing:.05em}
.quick-card .mail{color:var(--ink)}
main{padding-bottom:90px;counter-reset:section}
.section{margin-top:84px}
.section-head{align-items:flex-end;margin-bottom:22px;padding-bottom:16px;border-bottom:1px solid var(--line)}
.section-head h2{font-family:var(--serif);font-weight:400;font-size:clamp(32px,4.2vw,56px);
  letter-spacing:-.03em;line-height:1}
.section-head h2::before{display:block;counter-increment:section;content:"0" counter(section);
  font-family:var(--sans);font-size:9px;letter-spacing:.24em;color:var(--muted);margin-bottom:12px}
.section-head .hint{color:var(--muted);font-size:9.5px;letter-spacing:.16em;text-transform:uppercase}
.kpis{margin-top:-30px;gap:0;border:1px solid var(--line);border-radius:18px;overflow:hidden;
  backdrop-filter:blur(12px);background:rgba(5,5,5,.72)}
.kpi{background:transparent;border:0;border-right:1px solid var(--line);border-radius:0;
  box-shadow:none;padding:20px 22px}
.kpi:last-child{border-right:0}
.kpi .value{font-family:var(--serif);font-weight:400;font-size:clamp(26px,2.6vw,38px);line-height:1}
.kpi .label{color:var(--muted);font-size:9.5px;letter-spacing:.14em;text-transform:uppercase;margin-top:8px}
.kpi>div:first-child{opacity:.5}
.card{background:linear-gradient(165deg,rgba(255,255,255,.045),rgba(255,255,255,.012));
  border:1px solid var(--line);border-radius:var(--radius);box-shadow:0 28px 70px rgba(0,0,0,.3);
  backdrop-filter:blur(10px)}
.grid-2,.grid-3{gap:18px}
.prose p{color:#c9c5bc;font-size:14.5px;line-height:1.95}
.notice{background:rgba(201,164,107,.08);border:1px solid rgba(201,164,107,.22);color:#d8b77e;border-radius:12px}
.notice b{color:#e8cf9f}
.area{background:rgba(255,255,255,.025);border:1px solid var(--line);border-radius:18px;
  transition:transform .5s cubic-bezier(.2,.7,.2,1),border-color .5s,background .5s}
.area:hover{transform:translateY(-5px);border-color:rgba(243,239,230,.32);background:rgba(255,255,255,.045);
  box-shadow:0 28px 60px rgba(0,0,0,.36)}
.area h3{font-family:var(--serif);font-weight:400;font-size:21px;letter-spacing:-.01em}
.area p{color:#b8b3aa;font-size:13px;line-height:1.85}
.work{border-bottom:1px solid rgba(243,239,230,.09);grid-template-columns:42px 1fr;gap:16px;padding:18px 0}
.work .rank{width:42px;height:42px;border-radius:50%;background:transparent;border:1px solid var(--line);
  color:var(--muted);font-family:var(--serif);font-weight:400;font-size:13px}
.work h3{font-family:var(--serif);font-weight:400;font-size:19px;line-height:1.4}
.work p{color:var(--muted);font-size:11.5px;line-height:1.75}
.work .venue{color:#b9d6cb}
.tag{background:transparent;border:1px solid var(--line);color:var(--muted);font-weight:500;
  font-size:9.5px;letter-spacing:.05em;border-radius:999px}
.tag.green{color:#b9d6cb;border-color:rgba(159,196,181,.28)}
.tag.warm{color:#d8b77e;border-color:rgba(201,164,107,.28)}
.chart{height:190px}
.col .count,.col .year{color:var(--muted)}
.bar{background:rgba(255,255,255,.06)}
.seg.rep{background:linear-gradient(180deg,#f3efe6,#a9a49a)}
.seg.ext{background:linear-gradient(180deg,#c9a46b,#7d6542)}
.legend{color:var(--muted);font-size:10px;letter-spacing:.08em}
.track{background:rgba(255,255,255,.06)}
.fill{background:linear-gradient(90deg,#c9a46b,#f3efe6)}
.venue-name,.venue-count{color:var(--muted);font-size:11px}
.web-item{background:rgba(255,255,255,.025);border:1px solid var(--line);border-radius:16px}
.web-item h3{font-family:var(--serif);font-weight:400;font-size:18px;line-height:1.45}
.web-item h3 a{color:var(--ink)}
.web-item p{color:#b8b3aa;font-size:12.5px;line-height:1.8}
.web-item .src{color:var(--muted);font-size:9.5px;letter-spacing:.04em}
table{font-size:12px}
th{color:var(--muted);font-size:9px;letter-spacing:.18em;border-bottom:1px solid var(--line)}
td{border-bottom:1px solid rgba(243,239,230,.08);color:#d7d3ca}
tbody tr:hover{background:rgba(255,255,255,.03)}
td .sub{color:var(--muted);font-size:10.5px}
summary{color:var(--muted);font-weight:500;font-size:10px;letter-spacing:.1em;text-transform:uppercase}
.msg{border-left:0;border:1px solid var(--line);border-radius:18px;background:rgba(255,255,255,.025);
  color:#c9c5bc;font-size:14px;line-height:1.95;padding:24px 28px;position:relative}
.msg::before{content:"“";font-family:var(--serif);font-size:56px;line-height:1;color:var(--warm);
  opacity:.45;position:absolute;left:16px;top:8px}
.footer{margin-top:90px;border-top:1px solid var(--line);color:var(--muted);font-size:10px;
  letter-spacing:.06em;line-height:1.9;padding-top:26px}
.footer a{color:var(--ink)}
.empty{color:var(--muted)}
.report-body{font-size:14.5px;line-height:1.95;color:#c9c5bc}
.report-body h3,.report-body h4,.report-body h5{font-family:var(--serif);font-weight:400;
  color:var(--ink);letter-spacing:-.01em;line-height:1.35;margin:30px 0 12px}
.report-body h3:first-child,.report-body h4:first-child{margin-top:0}
.report-body p{margin:0 0 15px}
.report-body strong{color:var(--ink);font-weight:600}
.report-body a{color:#d8b77e;border-bottom:1px solid rgba(201,164,107,.35)}
.report-body a:hover{border-bottom-color:#d8b77e}
.report-body ul,.report-body ol{padding-left:22px;margin:0 0 16px}
.report-body li{margin:7px 0}
.report-body sup.fn a{color:var(--warm);border:0;font-size:.75em;margin-left:2px}
.report-body .report-footnotes{margin-top:10px;font-size:11.5px;color:var(--muted)}
.report-body code{background:rgba(255,255,255,.06);padding:2px 6px;border-radius:4px;font-size:.9em}
.report-actions{display:flex;gap:10px;flex-wrap:wrap;margin:28px 0 0!important;
  padding-top:20px;border-top:1px solid var(--line)}
.report-body .report-actions a{border-bottom:0;color:var(--ink)}
.hero-scroll{position:absolute;left:clamp(16px,4vw,34px);bottom:30px;display:flex;align-items:center;gap:12px;
  font-size:9px;letter-spacing:.3em;text-transform:uppercase;color:var(--muted);z-index:2}
.hero-scroll i{display:block;width:58px;height:1px;background:linear-gradient(90deg,var(--muted),transparent);
  transform-origin:left;animation:scrollLine 2.8s ease-in-out infinite}
.hero-scroll::before{content:"";display:block;width:1px;height:36px;
  background:linear-gradient(180deg,transparent,var(--muted));animation:scrollDrop 2.8s ease-in-out infinite}
.split-title .char{display:inline-block;opacity:0;transform:translateY(1.05em);
  animation:charRise 1s cubic-bezier(.19,1,.22,1) forwards;animation-delay:calc(var(--i)*70ms)}
@keyframes charRise{to{opacity:1;transform:translateY(0)}}
@keyframes orbDrift{from{transform:translate3d(0,0,0) scale(1)}to{transform:translate3d(-4vw,3vw,0) scale(1.08)}}
@keyframes scrollLine{0%,100%{transform:scaleX(.3);opacity:.4}50%{transform:scaleX(1);opacity:1}}
@keyframes scrollDrop{0%{transform:scaleY(.2);opacity:.2}50%{transform:scaleY(1);opacity:1}100%{transform:scaleY(.2);opacity:.2}}
@supports(animation-timeline:view()){
  .section{animation:sectionRise both;animation-timeline:view();animation-range:entry 4% cover 26%}
  .kpi{animation:kpiRise both;animation-timeline:view();animation-range:entry 0% cover 30%}
}
@keyframes sectionRise{from{opacity:0;transform:translateY(34px)}to{opacity:1;transform:none}}
@keyframes kpiRise{from{opacity:0;transform:translateY(18px)}to{opacity:1;transform:none}}
@media(max-width:900px){
  .hero{min-height:88svh;padding-top:120px}
  .hero .wrap{grid-template-columns:1fr;gap:34px;align-items:start}
  .hero h1{font-size:clamp(46px,13vw,76px)}
  .nav{gap:12px;font-size:9px}
  .section{margin-top:64px}
  .section-head h2{font-size:32px}
}
@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{animation-duration:.001ms!important;animation-iteration-count:1!important;
    transition-duration:.001ms!important}
  .section,.kpi{animation:none}
}
@media print{
  body{background:#fff;color:#111}
  body::before,.topbar,.actions,.footer{display:none}
  .hero{min-height:auto;color:#111;background:#fff;border-bottom:2px solid #111;padding:20px 0}
  .hero .affiliation,.hero .tagline,.eyebrow,.kpi .label,.prose p,.area p,.work p,
  .report-body,.report-body p,.report-body li,.report-body .report-footnotes{color:#333}
  .report-body h3,.report-body h4,.report-body h5,.report-body strong{color:#111}
  .card,.kpi,.area{box-shadow:none;border-color:#ddd;background:#fff}
  .hero-scroll{display:none}
  .section,.kpi{opacity:1!important;transform:none!important;animation:none!important}
}

"""


def _kpi(value: Any, label: str, accent: str) -> str:
    return (
        f'<div class="kpi"><div style="height:4px;width:32px;border-radius:99px;'
        f'background:{accent};margin-bottom:11px"></div>'
        f'<div class="value">{_esc(value)}</div><div class="label">{_esc(label)}</div></div>'
    )


def _year_chart(papers: list[dict[str, Any]]) -> str:
    years = [paper["year"] for paper in papers if paper.get("year")]
    if not years:
        return '<div class="empty">暂无年份数据。</div>'
    total_counter = Counter(years)
    representative_counter = Counter(
        paper["year"]
        for paper in papers
        if paper.get("year") and paper.get("representative")
    )
    low, high = min(years), max(years)
    if high - low > 15:
        low = high - 15
    maximum = max(total_counter.values()) or 1
    columns = []
    for year in range(low, high + 1):
        total = total_counter.get(year, 0)
        representative = representative_counter.get(year, 0)
        external = max(0, total - representative)
        height = max(3.0, total / maximum * 100) if total else 2.0
        segments = []
        if external:
            segments.append(f'<div class="seg ext" style="flex:{external}"></div>')
        if representative:
            segments.append(f'<div class="seg rep" style="flex:{representative}"></div>')
        columns.append(
            f'<div class="col" title="{year} 年：共 {total} 篇">'
            f'<div class="count">{total or ""}</div>'
            f'<div class="bar" style="height:{height:.1f}%">'
            + "".join(segments)
            + "</div>"
            f'<div class="year">{year}</div></div>'
        )
    legend = (
        '<div class="legend"><span><i style="background:#3056d3"></i>重要代表作</span>'
        '<span><i style="background:#0e9f8a"></i>公开来源补充</span></div>'
    )
    return '<div class="chart">' + "".join(columns) + "</div>" + legend


def _venue_chart(papers: list[dict[str, Any]]) -> str:
    venues = Counter((paper.get("venue") or "未标注期刊") for paper in papers)
    if not venues:
        return '<div class="empty">暂无期刊数据。</div>'
    maximum = max(venues.values()) or 1
    rows = []
    for name, count in venues.most_common(8):
        width = count / maximum * 100
        rows.append(
            f'<div class="venue-row"><span class="venue-name" title="{_esc(name)}">'
            f"{_esc(name)}</span><span class=\"track\">"
            f'<span class="fill" style="width:{width:.1f}%"></span></span>'
            f'<span class="venue-count">{count}</span></div>'
        )
    return "".join(rows)


def _paper_table(papers: list[dict[str, Any]], limit: int = 0) -> str:
    if not papers:
        return '<div class="empty">暂无论文数据。</div>'
    rows = []
    selected = papers if limit <= 0 else papers[:limit]
    for paper in selected:
        title = _esc(paper.get("title"))
        url = _safe_http_url(paper.get("url"))
        if url:
            title = f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">{title}</a>'
        badges = []
        if paper.get("representative"):
            badges.append('<span class="tag green">重要代表作</span>')
        else:
            badges.append('<span class="tag">公开来源</span>')
        if paper.get("core"):
            badges.append('<span class="tag warm">核心期刊</span>')
        authors = paper.get("authors") or []
        author_line = ""
        if authors:
            author_line = (
                '<div class="sub">'
                + _esc("、".join(str(a) for a in authors[:3]))
                + (" 等" if len(authors) > 3 else "")
                + "</div>"
            )
        citations = paper.get("citation_count")
        rows.append(
            f'<tr><td style="white-space:nowrap">{paper.get("year") or "—"}</td>'
            f"<td>{title}{author_line}</td>"
            f'<td>{_esc(paper.get("venue") or "—")}</td>'
            f'<td style="white-space:nowrap">{_esc(citations if citations is not None else "—")}</td>'
            f'<td style="white-space:nowrap">{"".join(badges)}</td></tr>'
        )
    return (
        '<div class="table-wrap"><table><thead><tr><th>年份</th><th>论文</th>'
        "<th>期刊 / 会议</th><th>引用</th><th>标识</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div>"
    )


def _resolve_work_paper(
    title: str, papers: list[dict[str, Any]]
) -> dict[str, Any] | None:
    return _resolve_title(title, papers)


def _render_research_areas(content: dict[str, Any]) -> str:
    areas = content.get("research_areas") or []
    if not areas:
        return '<div class="empty">暂无研究方向信息。</div>'
    blocks = []
    for area in areas:
        blocks.append(
            f'<article class="area"><h3>{_esc(area.get("name"))}</h3>'
            f'<p>{_esc(area.get("description"))}</p></article>'
        )
    return '<div class="grid-3">' + "".join(blocks) + "</div>"


def _render_core_contributions(content: dict[str, Any]) -> str:
    text = str(content.get("core_contributions") or "").strip()
    if not text:
        return ""
    return (
        '<div class="card" style="margin-bottom:14px"><div class="prose">'
        + _paragraphs(text)
        + "</div></div>"
    )


def _render_field_frontiers(content: dict[str, Any]) -> str:
    items = content.get("field_frontiers") or []
    if not items:
        items = [
            {"topic": item.get("title"), "description": item.get("summary")}
            for item in content.get("web_highlights") or []
            if isinstance(item, dict)
        ]
    blocks = []
    for item in items:
        if not isinstance(item, dict):
            continue
        topic = _esc(item.get("topic") or item.get("title"))
        description = _esc(item.get("description") or item.get("summary"))
        if not topic:
            continue
        blocks.append(
            f'<article class="area"><h3>{topic}</h3><p>{description}</p></article>'
        )
    if not blocks:
        return '<div class="empty">暂无领域前沿信息。</div>'
    return '<div class="grid-3">' + "".join(blocks) + "</div>"


def _render_selected_works(
    content: dict[str, Any], papers: list[dict[str, Any]]
) -> str:
    works = content.get("selected_works") or []
    if not works:
        return '<div class="empty">暂无代表性论文。</div>'
    blocks = []
    for index, work in enumerate(works, 1):
        paper = _resolve_work_paper(str(work.get("title") or ""), papers) or {}
        url = _safe_http_url(paper.get("url"))
        title = _esc(work.get("title"))
        if url:
            title = f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">{title}</a>'
        bits = []
        if paper.get("venue"):
            bits.append(f'<span class="venue">{_esc(paper["venue"])}</span>')
        if paper.get("year"):
            bits.append(_esc(paper["year"]))
        reason = _esc(work.get("reason"))
        meta = " · ".join(bits)
        if reason:
            meta = f"{meta} · {reason}" if meta else reason
        blocks.append(
            f'<div class="work"><div class="rank">{index:02d}</div>'
            f'<div><h3>{title}</h3><p>{meta}</p></div></div>'
        )
    return "".join(blocks)


def _render_web_highlights(content: dict[str, Any], web: dict[str, Any]) -> str:
    highlights = content.get("web_highlights") or []
    if not highlights:
        if web.get("enabled") and web.get("error"):
            return f'<div class="empty">公开信息检索暂不可用：{_esc(web["error"])}</div>'
        return '<div class="empty">暂无公开网络信息。</div>'
    blocks = []
    for item in highlights:
        url = _safe_http_url(item.get("url"))
        if not url:
            continue
        title = _esc(item.get("title") or url)
        blocks.append(
            f'<article class="web-item"><h3>'
            f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">{title}</a>'
            f"</h3><p>{_esc(item.get('summary'))}</p>"
            f'<div class="src">{_esc(url)}</div></article>'
        )
    return "".join(blocks) or '<div class="empty">暂无公开网络信息。</div>'


_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_MD_LIST_ITEM_RE = re.compile(r"^\s*[-*]\s+(.*)$")
_MD_ORDERED_ITEM_RE = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_MD_FOOTNOTE_DEF_RE = re.compile(r"^\[\^(\d+)\]:\s*(.*)$")
_MD_FOOTNOTE_REF_RE = re.compile(r"\[\^(\d+)\]")


def _report_inline(value: str) -> str:
    """渲染报告正文中的行内 Markdown（输入已做 HTML 转义）。"""
    value = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", value)
    value = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", value)
    value = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", value)
    value = _MD_FOOTNOTE_REF_RE.sub(
        lambda match: (
            f'<sup class="fn"><a href="#fn-{match.group(1)}">'
            f"{match.group(1)}</a></sup>"
        ),
        value,
    )
    # 链接最后处理，避免 URL 中的 * / ` 被行内格式规则改写。
    value = _MD_LINK_RE.sub(
        lambda match: (
            f'<a href="{match.group(2)}" target="_blank" '
            f'rel="noopener noreferrer">{match.group(1)}</a>'
        ),
        value,
    )
    return value


def _report_markdown_to_html(text: str) -> str:
    """把官方报告 Markdown 渲染为安全的 HTML 片段。

    报告由本项目确定性生成，格式只涉及标题、段落、列表、粗体、链接和
    脚注；这里用轻量转换器渲染，避免为主页引入额外的运行时依赖。
    """
    # 报告可能包含教师提交的原文，先转义 HTML 特殊字符，禁止注入原始标签。
    safe = html.escape(str(text or "").replace("\r\n", "\n"))
    lines = safe.split("\n")
    output: list[str] = []
    paragraph: list[str] = []
    list_items: list[str] = []
    list_tag = "ul"
    footnotes: list[tuple[str, str]] = []
    footnote_index: int | None = None

    def flush_paragraph() -> None:
        if paragraph:
            output.append("<p>" + " ".join(paragraph).strip() + "</p>")
            paragraph.clear()

    def flush_list() -> None:
        if list_items:
            output.append(
                f"<{list_tag}>"
                + "".join(f"<li>{item}</li>" for item in list_items)
                + f"</{list_tag}>"
            )
            list_items.clear()

    for line in lines:
        heading = _MD_HEADING_RE.match(line)
        if heading:
            flush_paragraph()
            flush_list()
            level = min(len(heading.group(1)) + 2, 6)
            output.append(
                f"<h{level}>{_report_inline(heading.group(2))}</h{level}>"
            )
            continue
        footnote = _MD_FOOTNOTE_DEF_RE.match(line.strip())
        if footnote:
            flush_paragraph()
            flush_list()
            if footnote_index is None:
                footnote_index = len(output)
            footnotes.append((footnote.group(1), footnote.group(2).strip()))
            continue
        item = _MD_LIST_ITEM_RE.match(line) or _MD_ORDERED_ITEM_RE.match(line)
        if item:
            flush_paragraph()
            tag = "ul" if _MD_LIST_ITEM_RE.match(line) else "ol"
            if list_items and tag != list_tag:
                flush_list()
            list_tag = tag
            list_items.append(_report_inline(item.group(1).strip()))
            continue
        if not line.strip():
            flush_paragraph()
            flush_list()
            continue
        flush_list()
        paragraph.append(_report_inline(line.strip()))

    flush_paragraph()
    flush_list()
    if footnotes:
        # 报告自身以“参考文献 / References”标题引出脚注，这里不再重复标题；
        # 脚注表保持在原文定义的位置，不因后续章节被推到文末。
        block = (
            '<div class="report-footnotes"><ol>'
            + "".join(
                f'<li id="fn-{number}">{_report_inline(content)}</li>'
                for number, content in footnotes
            )
            + "</ol></div>"
        )
        output.insert(footnote_index or 0, block)
    return "".join(output)


def _load_official_report(
    teacher: str, materials: dict[str, Any]
) -> tuple[str, str]:
    """读取已生成的官方报告，返回 ``(Markdown 原文, 渲染后 HTML)``。"""
    root = str(materials.get("root") or "").strip()
    if not root:
        return "", ""
    path = Path(root) / "output" / f"{teacher}{REPORT_SUFFIX}"
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "", ""
    if not text:
        return "", ""
    return text, _report_markdown_to_html(text)


def _render_official_report(
    teacher: str,
    report_html: str,
    language: str,
) -> str:
    if not report_html:
        return ""
    english = _is_english(language)
    report_url = f"/report/{quote(teacher)}"
    download_url = f"/report/{quote(teacher)}/download"
    heading = "Official report" if english else "官方报告"
    hint = (
        "Formal version generated by the report pipeline"
        if english
        else "正式版 · 由报告流水线生成"
    )
    notice = (
        "The full official report is reproduced below. Its text is generated "
        "separately from the AI-written sections above."
        if english
        else "以下为官方报告全文，内容由报告流水线单独生成，与上方 AI 介绍相互独立。"
    )
    open_label = "Open standalone page" if english else "打开独立页面"
    download_label = "Download Markdown" if english else "下载 Markdown"
    return (
        '<section class="section" id="report">'
        f'<div class="section-head"><h2>{heading}</h2>'
        f'<span class="hint">{hint}</span></div>'
        f'<p class="notice">{notice}</p>'
        f'<div class="card report-body">{report_html}'
        '<p class="report-actions">'
        f'<a class="btn ghost" href="{_esc(report_url)}">{open_label}</a>'
        f'<a class="btn ghost" href="{_esc(download_url)}">{download_label}</a>'
        "</p></div></section>"
    )


def _render_bohrium(materials: dict[str, Any]) -> str:
    bohrium = materials.get("bohrium") or {}
    if not bohrium.get("scholar_id"):
        return ""
    education = [str(item) for item in bohrium.get("education") or [] if str(item).strip()]
    work = [str(item) for item in bohrium.get("work_experience") or [] if str(item).strip()]
    if not education and not work:
        return ""
    blocks = []
    if education:
        blocks.append(
            "<div><b>教育经历</b><ul>"
            + "".join(f"<li>{_esc(item)}</li>" for item in education)
            + "</ul></div>"
        )
    if work:
        blocks.append(
            "<div><b>工作经历</b><ul>"
            + "".join(f"<li>{_esc(item)}</li>" for item in work)
            + "</ul></div>"
        )
    return (
        '<section class="section"><div class="section-head"><h2>教育与工作经历</h2>'
        '<span class="hint">来自 Bohrium 公开学者档案，仅供参考</span></div>'
        '<div class="card"><div class="grid-2" style="gap:28px">'
        + "".join(blocks)
        + "</div></div></section>"
    )


def render_homepage(
    teacher: str,
    materials: dict[str, Any],
    payload: dict[str, Any],
) -> str:
    """把材料与 AI 内容渲染为自包含的主页 HTML。"""
    content = payload.get("content") if isinstance(payload.get("content"), dict) else {}
    papers = materials.get("papers") or []
    stats = materials.get("stats") or payload.get("stats") or {}
    web = payload.get("web") if isinstance(payload.get("web"), dict) else {}
    language = str(payload.get("language") or "Chinese")
    english = _is_english(language)
    display_name = teacher_display_name(teacher, language)

    representative = [p for p in papers if p.get("representative")]
    external = [p for p in papers if not p.get("representative")]
    year_min = stats.get("year_min")
    year_max = stats.get("year_max")
    year_range = (
        f"{year_min}–{year_max}" if year_min and year_max else "—"
    )
    citation_sum = stats.get("citation_sum")
    h_index = stats.get("h_index") or stats.get("bohrium_h_index")
    affiliation = str(
        payload.get("department")
        or materials.get("department")
        or content.get("affiliation")
        or materials.get("affiliation")
        or ""
    )
    email = str(payload.get("email") or materials.get("email") or "")
    tagline = str(content.get("tagline") or "")
    headline = str(content.get("headline") or teacher)
    intro = str(content.get("intro") or "")
    initial = (teacher or "?")[:1]

    generated = str(payload.get("generated_at") or "")[:16].replace("T", " ")
    source_label = "AI 生成" if payload.get("source") == "llm" else "规则整理"
    if english:
        source_label = "AI generated" if payload.get("source") == "llm" else "Rule-based"

    report_url = f"/report/{quote(teacher)}"
    report_download = f"/report/{quote(teacher)}/download"
    review_url = f"/review/{quote(teacher)}"
    report_text, report_html = _load_official_report(teacher, materials)
    has_report = bool(report_text)
    report_actions = ""
    if has_report:
        report_actions = (
            f'<a class="btn" href="{_esc(report_url)}">'
            + ("Official report" if english else "查看官方报告")
            + "</a>"
            f'<a class="btn ghost" href="{_esc(report_download)}">'
            + ("Download Markdown" if english else "下载 Markdown")
            + "</a>"
        )
    report_nav_href = "#report" if report_html else report_url

    nav_items = (
        [
            ("研究方向", "#areas"),
            ("核心研究贡献", "#works"),
            ("领域前沿", "#frontiers"),
            ("公开信息", "#web"),
            ("论文清单", "#papers"),
            ("官方报告", report_nav_href),
        ]
        if not english
        else [
            ("Research", "#areas"),
            ("Core contributions", "#works"),
            ("Field frontiers", "#frontiers"),
            ("Public info", "#web"),
            ("Publications", "#papers"),
            ("Official report", report_nav_href),
        ]
    )
    nav_parts = []
    for label, href in nav_items:
        link_attrs = (
            ' target="_blank" rel="noopener noreferrer"'
            if href.startswith("/report/")
            else ""
        )
        nav_parts.append(
            f'<a href="{_esc(href)}"{link_attrs}>{_esc(label)}</a>'
        )
    nav_html = "".join(nav_parts)

    disclaimer = (
        "本页为非官方介绍主页，由 AI 根据教师提交材料与公开网络信息自动生成，"
        "可能包含未经教师本人确认的内容；正式信息请以官方报告或教师本人确认为准。"
        if not english
        else "This is an unofficial homepage compiled automatically by AI from "
        "teacher-submitted materials and public information. It has not been "
        "confirmed by the teacher; refer to the official report or the teacher "
        "for authoritative information."
    )
    web_notice = (
        "以下内容来自公开学术数据库 / 网页，可能存在同名作者、时效性偏差或遗漏；"
        "仅作为非官方主页的补充信息。"
        if not english
        else "The items below come from public databases and web pages. They may "
        "refer to a different person with the same name, may be outdated, or may "
        "be incomplete; treat them as supplementary unofficial information."
    )

    works_count = len(papers)
    representative_count = stats.get("representative") or len(representative)
    external_count = stats.get("external") or len(external)
    kpis = [
        _kpi(works_count, "全部论文" if not english else "All works", _ACCENTS[0]),
        _kpi(representative_count, "重要代表作" if not english else "Representative", _ACCENTS[1]),
        _kpi(citation_sum if citation_sum is not None else "—", "公开引用合计" if not english else "Citations", _ACCENTS[2]),
        _kpi(h_index if h_index is not None else "—", "h-index", _ACCENTS[3]),
        _kpi(year_range, "年份跨度" if not english else "Year span", _ACCENTS[4]),
    ]

    student_block = ""
    student_message = str(content.get("student_message") or "").strip()
    if student_message:
        student_block = (
            '<section class="section"><div class="section-head"><h2>'
            + ("教授寄语" if not english else "Message to Students")
            + '</h2><span class="hint">'
            + ("整理自教师提交的招生 / 研究方向说明" if not english else "From teacher-provided requirements")
            + '</span></div><div class="card"><div class="msg">'
            + _paragraphs(student_message)
            + "</div></div></section>"
        )

    if representative:
        pub_blocks = (
            '<h3 style="margin:0 0 4px">重要代表作</h3>'
            '<div class="hint" style="margin-bottom:8px">教师提交清单中的论文</div>'
            + _paper_table(representative)
        )
    else:
        pub_blocks = ""
    if external:
        external_table = _paper_table(external)
        if pub_blocks:
            pub_blocks += (
                f'<details><summary>展开其余 {len(external)} 篇公开来源论文</summary>'
                f'<div style="margin-top:12px">{external_table}</div></details>'
            )
        else:
            pub_blocks = external_table
    if not pub_blocks:
        pub_blocks = _paper_table([], 0)

    contact_rows = []
    if affiliation:
        contact_rows.append(
            f"<p><b>{'单位' if not english else 'Affiliation'}</b> · {_esc(affiliation)}</p>"
        )
    if email:
        contact_rows.append(
            f'<p><b>{"邮箱" if not english else "Email"}</b> · '
            f'<a class="mail" href="mailto:{_esc(email)}">{_esc(email)}</a></p>'
        )
    if not contact_rows:
        contact_rows.append(
            f"<p><b>{'单位' if not english else 'Affiliation'}</b> · "
            + ("暂无公开信息" if not english else "Not provided") + "</p>"
        )

    web_stats = web.get("stats") or {}
    web_count = web_stats.get("evidence") or len(web.get("evidence") or [])
    web_hint = (
        f"公开证据 {web_count} 条 · 非官方补充"
        if not english and web.get("enabled")
        else ("Public evidence: " + str(web_count) if web.get("enabled") else "未启用公开网络检索" if not english else "Public web research disabled")
    )

    title = f"{display_name} · {'个人主页' if not english else 'Homepage'}"
    html_doc = f"""<!doctype html>
<html lang="{'zh-CN' if not english else 'en'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>{_esc(title)}</title>
<style>{_CSS}</style>
</head>
<body>
<header class="topbar">
  <div class="wrap">
    <div class="brand"><span class="avatar">{_esc(initial)}</span>
      <span>{_esc(display_name)}<small>{_esc(affiliation or ('教师主页' if not english else 'Faculty homepage'))}</small></span>
    </div>
    <nav class="nav">{nav_html}</nav>
  </div>
</header>
<section class="hero">
  <div class="wrap">
    <div>
      <div class="eyebrow">{'UNOFFICIAL FACULTY HOMEPAGE' if not english else 'UNOFFICIAL FACULTY HOMEPAGE'}</div>
      <h1 class="split-title" aria-label="{_esc(display_name)}">{_split_chars(display_name)}</h1>
      <p class="affiliation">{_esc(affiliation)}</p>
      <p class="tagline">{_esc(tagline)}</p>
      <div class="badges">
        <span class="badge unofficial">非官方 · 未经教师确认</span>
        <span class="badge ai">{_esc(source_label)}</span>
        <span class="badge ai">{_esc(generated)}</span>
      </div>
      <div class="actions">
        {report_actions}
        <a class="btn ghost" href="#papers">{'浏览论文清单' if not english else 'Browse publications'}</a>
      </div>
    </div>
    <aside class="quick-card">
      <h3>{'快速信息' if not english else 'At a glance'}</h3>
      {''.join(contact_rows)}
      <p><b>{'论文' if not english else 'Works'}</b> · {works_count} / {'代表作' if not english else 'representative'} {representative_count}</p>
      <p><b>{'公开来源' if not english else 'Public sources'}</b> · {external_count}</p>
      <p><b>{'主页生成' if not english else 'Generated'}</b> · {_esc(generated)}</p>
    </aside>
  </div>
  <div class="hero-scroll"><i></i><span>Scroll to explore</span></div>
</section>
<main class="wrap">
  <div class="kpis">{''.join(kpis)}</div>

  <p class="notice"><b>{'非官方版本' if not english else 'Unofficial version'}：</b>{_esc(disclaimer)}</p>

  <section class="section" id="about">
    <div class="section-head"><h2>{'关于' if not english else 'About'}</h2>
    <span class="hint">{'自动整理的研究介绍' if not english else 'Automatically compiled introduction'}</span></div>
    <div class="card"><div class="prose">{_paragraphs(intro)}</div></div>
  </section>

  <section class="section" id="areas">
    <div class="section-head"><h2>{'研究方向' if not english else 'Research areas'}</h2>
    <span class="hint">{'根据论文与教师材料整理' if not english else 'From papers and teacher materials'}</span></div>
    {_render_research_areas(content)}
  </section>

  <section class="section" id="works">
    <div class="section-head"><h2>{'核心研究贡献' if not english else 'Core research contributions'}</h2>
    <span class="hint">{'基于教师提交论文整理' if not english else 'From teacher-submitted papers'}</span></div>
    {_render_core_contributions(content)}
    <div class="card">{_render_selected_works(content, papers)}</div>
  </section>

  <section class="section" id="frontiers">
    <div class="section-head"><h2>{'领域前沿与热点问题' if not english else 'Field frontiers and hot topics'}</h2>
    <span class="hint">{'基于公开论文与网络信息整理' if not english else 'From public papers and web evidence'}</span></div>
    {_render_field_frontiers(content)}
  </section>

  <section class="section" id="web">
    <div class="section-head"><h2>{'公开网络信息' if not english else 'Public web information'}</h2>
    <span class="hint">{_esc(web_hint)}</span></div>
    <p class="notice">{_esc(web_notice)}</p>
    <div class="card">{_render_web_highlights(content, web)}</div>
  </section>

  {_render_bohrium(materials)}

  {student_block}

  <section class="section">
    <div class="section-head"><h2>{'发表概况' if not english else 'Publication profile'}</h2>
    <span class="hint">{'全部公开记录统计' if not english else 'All public records'}</span></div>
    <div class="grid-2">
      <div class="card"><h3 style="margin:0 0 4px">{'论文年度分布' if not english else 'Works by year'}</h3>
        <div class="hint" style="margin-bottom:10px">{'颜色区分重要代表作与公开来源' if not english else 'Representative vs. public sources'}</div>
        {_year_chart(papers)}
      </div>
      <div class="card"><h3 style="margin:0 0 4px">{'主要发表平台' if not english else 'Main venues'}</h3>
        <div class="hint" style="margin-bottom:10px">{'按全部公开记录统计' if not english else 'All public records'}</div>
        {_venue_chart(papers)}
      </div>
    </div>
  </section>

  <section class="section" id="papers">
    <div class="section-head"><h2>{'论文清单' if not english else 'Publications'}</h2>
    <span class="hint">{'共 ' + str(works_count) + ' 篇' if not english else str(works_count) + ' works'}</span></div>
    <div class="card">{pub_blocks}</div>
  </section>

  {_render_official_report(teacher, report_html, language)}

  <footer class="footer">
    <p>{_esc(disclaimer)}</p>
    <p>{'数据来源：教师提交材料 · 公开学术记录' + (' · 公开网络检索' if web.get('enabled') else '') if not english else 'Sources: teacher-submitted materials, public academic records' + (', public web research' if web.get('enabled') else '')}
    · {_esc(generated)} · <a href="{_esc(report_url)}">{'官方报告' if not english else 'Official report'}</a>
    · <a href="{_esc(review_url)}">{'审核对比' if not english else 'Review'}</a></p>
  </footer>
</main>
</body>
</html>
"""
    return html_doc


def build_homepage(
    teacher: str,
    workspace_root: str | Path | None = None,
    output_path: str | Path | None = None,
    *,
    refresh: bool = False,
    include_web: bool | None = None,
    llm: Any = None,
    language: str = "Chinese",
    use_llm: bool | None = None,
    open_browser: bool = False,
) -> Path:
    """生成 ``output/<teacher>_homepage.html`` 并返回路径。

    ``use_llm=False`` 时只使用确定性回退内容（用于按需渲染 / 离线环境）；
    显式生成主页（CLI、后台任务）默认尝试 AI。
    """
    root = (
        Path(workspace_root) if workspace_root
        else Path(__file__).resolve().parent.parent
    ).expanduser().resolve()
    payload, materials = generate_homepage_content(
        teacher,
        root,
        refresh=refresh,
        include_web=include_web,
        llm=llm,
        language=language,
        use_llm=use_llm,
    )
    content = render_homepage(teacher, materials, payload)

    target = (
        Path(output_path)
        if output_path
        else root / "output" / f"{teacher}{HOMEPAGE_SUFFIX}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    if open_browser:
        try:
            webbrowser.open(target.resolve().as_uri())
        except Exception:
            pass
    return target


def load_homepage_content(
    teacher: str, workspace_root: str | Path | None = None
) -> dict[str, Any]:
    root = (
        Path(workspace_root) if workspace_root
        else Path(__file__).resolve().parent.parent
    ).expanduser().resolve()
    return _load_json(root / "data" / teacher / HOMEPAGE_CONTENT_FILENAME)


def list_homepage_teachers(workspace_root: str | Path | None = None) -> list[str]:
    """列出拥有入库材料、可重建主页的教师。"""
    root = (
        Path(workspace_root) if workspace_root
        else Path(__file__).resolve().parent.parent
    ).expanduser().resolve()
    data_dir = root / "data"
    if not data_dir.is_dir():
        return []
    names: list[str] = []
    for child in data_dir.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if any(
            (child / marker).exists()
            for marker in (
                "metadata_items.json",
                "teacher_requirements.md",
                "publication_catalog.json",
                "ingestion_manifest.json",
                "main",
            )
        ):
            names.append(child.name)
    return sorted(names)
