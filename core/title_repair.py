"""论文标题修复：把 DOI / 文件名式标题换成真实标题。

处理顺序：

1. 公开发表记录（``publication_catalog.json``）中同一 DOI 的真实标题；
2. 论文 Markdown 正文中的标题（跳过提交说明、期刊页眉、作者行等）；
3. OpenAlex / Crossref（按 DOI）或 arXiv API（按 arXiv ID）查询；
4. 都没有时保留原值，由报告层决定是否用“期刊 + 年份 + DOI”代替。

修复结果会写回 ``metadata_items.json`` 与 ``publication_catalog.json``，并同步
更新论文级分析缓存与工作流日志中的 ``title`` 字段，避免旧缓存把弱标题带进
最终报告。
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from pathlib import Path
from typing import Any, Iterable

import requests

from . import config

USER_AGENT = "Check-Mentor/1.0 (+https://github.com/Srusru6/Check-Mentor-finnal)"
TITLE_CACHE_DIR = config.CACHE_DIR / "title_repair"
REQUEST_TIMEOUT = 12.0

_JOURNAL_NAMES = {
    "nature",
    "science",
    "physical review",
    "physical review letters",
    "physical review b",
    "physical review x",
    "physical review applied",
    "physical review research",
    "physics reports",
    "journal of high energy physics",
    "nano letters",
    "nature communications",
    "nature physics",
    "nature photonics",
    "nature materials",
    "nature machine intelligence",
    "nature computational science",
    "communications physics",
    "progress in particle and nuclear physics",
    "reports on progress in physics",
    "review of modern physics",
    "proceedings of the national academy of sciences",
    "science bulletin",
    "chinese physics letters",
}

_WEAK_PREFIX = re.compile(
    r"^(?:10\.\d{4,}/|s\d{4,}[\s._-]|PhysRev|arXiv:?\s*\d|PRL\b|PRX\b"
    r"|\d{4}\.\d{4,}(?:v\d+)?$|\d{4}[a-z]?[\s._-]|\d{4}[a-z][A-Z])",
    flags=re.I,
)

_AUTHOR_YEAR_PREFIX = re.compile(
    r"^[A-Z][A-Za-z'’\-]+(?:\s+et\s+al\.?)?\s*(?:等)?\s*[-_–—]?\s*"
    r"(?:19|20)\d{2}\s*[-_–—:]?\s*\S"
)

_DANGLING_ENDINGS = (
    " and a", " and", " by", " of", " for", " from", " with a", " with",
    " in", " on", " to", " the",
)

_BOILERPLATE_EXACT = {
    "article",
    "letter",
    "review",
    "access",
    "abstract",
    "contents",
    "introduction",
    "references",
    "acknowledgements",
    "acknowledgments",
    "keywords",
    "results",
    "discussion",
    "methods",
    "conclusion",
    "research group context",
    "abstract (public metadata)",
    "摘要",
    "引言",
    "结论",
    "参考文献",
    "目录",
    "致谢",
    "附录",
}

_BOILERPLATE_SUBSTR = (
    "journal homepage",
    "contents lists",
    "physical review",
    "week ending",
    "doi:",
    "http",
    "arxiv",
    "copyright",
    "open access",
    "e-mail",
    "submitted by",
    "received:",
    "published:",
    "dated:",
    "received ",
    "revised ",
    "accepted ",
    "published ",
    "supplemental material",
    "pacs",
    "导师资料提交",
    "本次提交说明",
    "重要论文",
    "自定义介绍",
    "完整页面原稿",
    "article history",
    "available online",
    "availability of data",
    "data availability",
    "competing interests",
    "author contributions",
    "keywords",
    "supplementary materials",
    "all rights reserved",
    "elsevier",
    "©",
)


def _is_boilerplate(text: str) -> bool:
    low = text.lower().strip()
    if low in _BOILERPLATE_EXACT:
        return True
    if re.search(r"\b(?:figure|fig|table|appendix)\b", low):
        return True
    return any(part in low for part in _BOILERPLATE_SUBSTR)


def normalize_title_text(value: Any) -> str:
    """清理标题中的 HTML / Markdown 标记与多余空白。"""
    text = str(value or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[`*_~]+", " ", text)
    text = re.sub(r"^\s*#{1,6}\s*", "", text)
    text = re.sub(r"^\s*>\s*", "", text)
    text = re.sub(r"^我写的公众号文章[：:]\s*", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    # 修复 PDF 断词造成的 “parity- violating” / “long- range” 空格。
    text = re.sub(r"(?<=\S)-\s+", "-", text)
    text = text.strip(" -–—:;")
    return text


def strip_author_year_prefix(value: Any) -> str:
    """去掉 ``Su et al_2021_`` / ``Ji 等 - 2026 - `` 这类作者-年份前缀。"""
    text = normalize_title_text(value)
    match = re.match(
        r"^[A-Z][A-Za-z'’\-]+(?:\s+et\s+al\.?)?\s*(?:等)?\s*"
        r"[-_–—]?\s*(?:19|20)\d{2}\s*[-_–—:]?\s*(.+)$",
        text,
    )
    if not match:
        return ""
    remainder = normalize_title_text(match.group(1))
    if len(remainder) < 15 or is_weak_title(remainder):
        return ""
    return remainder


def is_weak_title(value: Any) -> bool:
    """判断标题是否只是 DOI / 文件名 / 期刊名等占位符。"""
    raw = str(value or "").strip()
    if raw:
        # MathML / HTML 标签或实体说明标题来自元数据转义，需要重新检索。
        if "<" in raw or re.search(r"&[A-Za-z]+;", raw):
            return True
        # 01_2026_EES_Ligand... / paper_eafbbc0a 这类文件名式标题。
        if "_" in raw and not re.search(r"\s", raw) and re.search(r"\d", raw):
            return True
        if re.match(r"^(?:paper|article|manuscript|file|doc)[ _-]*\d+$", raw, re.I):
            return True
        # Nat. Mater.-s41563-026-02750-z / s41567 025 03027 z 这类期刊缩写+文章号
        if re.search(r"\bs\d{5}[-_ ]?\d{3,}", raw, re.I):
            return True
        if re.fullmatch(r"\d{1,4}", raw):
            return True
    text = normalize_title_text(value)
    if not text:
        return True
    low = text.lower().strip()
    if low in _JOURNAL_NAMES:
        return True
    if low in {
        "article", "letter", "review", "abstract", "contents", "introduction",
        "science journals — aaas", "science journals - aaas", "science journals",
        "research group context", "abstract (public metadata)",
        "supplementary materials", "supplementary material",
        "摘要", "引言", "结论", "参考文献", "目录", "致谢", "附录",
    }:
        return True
    if low.startswith("science journals") and "aaas" in low:
        return True
    if _WEAK_PREFIX.search(text):
        return True
    if _AUTHOR_YEAR_PREFIX.match(text):
        return True
    if len(text) > 30 and low.rstrip().endswith(_DANGLING_ENDINGS):
        return True
    if text.isupper():
        return True
    if re.match(r"^\(?(?:received|revised|accepted|published)\b", low):
        return True
    if len(text) > 200 and text.count(";") >= 2:
        return True
    if re.match(r"^\([a-z]+\)", low) or text.startswith("("):
        return True
    if (
        len(text) > 120
        and text.endswith(".")
        and re.search(r"\b(it|we|our|this|these|is|are|was|were)\b", low)
    ):
        return True
    if text.lower().endswith((".pdf", ".md")):
        return True
    if re.fullmatch(r"[A-Za-z0-9._/\-+ ]{1,60}", text) and " " not in text:
        return True
    words = re.findall(r"[A-Za-z][A-Za-z\-]{1,}", text)
    cjk = len(re.findall(r"[一-鿿]", text))
    if cjk >= 4:
        return False
    if len(words) < 2:
        return True
    if len(text) > 400:
        return True
    return False


def _clean_line(raw: str) -> str:
    return normalize_title_text(raw)


def _body_start(lines: list[str]) -> int:
    """跳过提交说明 / 期刊封面，定位论文正文起点。"""
    for index, line in enumerate(lines[:500]):
        if "完整页面原稿" in line:
            return index + 1
    seen_front = False
    submitted_at = -1
    for index, line in enumerate(lines[:500]):
        if "Submitted by" in line:
            submitted_at = index
        if any(
            marker in line
            for marker in ("Research group context", "Submitted by", "导师资料提交")
        ):
            seen_front = True
        if seen_front and line.strip() == "---":
            return index + 1
    if submitted_at >= 0:
        return submitted_at + 1
    return 0


def _looks_like_title(line: str, *, heading: bool = False, bold: bool = False) -> bool:
    text = _clean_line(line)
    if not text or is_weak_title(text):
        return False
    low = text.lower()
    if _is_boilerplate(text):
        return False
    if any(low.startswith(name) for name in _JOURNAL_NAMES):
        return False
    if "@" in text or "http" in low:
        return False
    if "[" in text or "]" in text or "|" in text:
        return False
    if "...." in text or "…" in text:
        return False
    if "et al" in low:
        return False
    if re.search(r"\b(is|are|was|were|has been|have been|we|our)\b", low) and len(text) > 40:
        return False
    if not heading and not bold:
        if re.match(
            r"^(the|this|these|we|our|here|in|for|when|if|it|as|using|based|"
            r"compared|however|although|because|while|after|before|under|with)\b",
            low,
        ):
            return False
        if re.search(
            r"\b(can be|shown in|shown that|as follows|in this|this paper|"
            r"this work|the lagrangian)\b",
            low,
        ):
            return False
    if text.count(",") >= 3:
        return False
    if text.count(",") >= 2 and re.search(r"\band\b", text, flags=re.I):
        return False
    if re.match(r"^(?:>|\d+[.)、]|\d+\s+[A-Z]|[IVXLC]+\.\s|\([a-z]\))", text):
        return False
    if re.match(r"^[a-z]", text) and text.endswith("."):
        return False
    if len(re.findall(r"[A-Za-z]", text)) > 0 and re.fullmatch(r"[A-Z0-9 .()\-]+", text):
        return False
    words = re.findall(r"[A-Za-z][A-Za-z\-]{1,}", text)
    cjk = len(re.findall(r"[一-鿿]", text))
    if len(words) < 2 and cjk < 6:
        return False
    if len(text) > 300:
        return False
    return True


def extract_title_from_markdown(text: str) -> str:
    """从论文 Markdown 正文中提取最可能的标题。"""
    lines = str(text or "").replace("\r\n", "\n").splitlines()
    start = _body_start(lines)
    candidates: list[tuple[int, int, str]] = []
    skip_context = False
    for index in range(start, min(len(lines), start + 600)):
        raw = lines[index]
        if not raw.strip():
            continue
        if "Research group context" in raw:
            skip_context = True
            continue
        if skip_context:
            skip_context = False
            continue
        heading = bool(re.match(r"^\s{0,3}#{1,4}\s+", raw))
        bold = bool(re.fullmatch(r"\s*\*\*.*\*\*\s*", raw))
        text_line = _clean_line(raw)
        if not _looks_like_title(text_line, heading=heading, bold=bold):
            continue
        words = len(re.findall(r"[A-Za-z][A-Za-z\-]{1,}", text_line))
        score = 0
        if heading:
            score += 4
        if bold:
            score += 2
        if 4 <= words <= 25:
            score += 2
        if 8 <= words <= 20:
            score += 1
        if 25 <= len(text_line) <= 180:
            score += 1
        if ":" in text_line:
            score += 1
        score += max(0, 3 - (index - start) // 80)
        candidates.append((score, index, text_line))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (-item[0], item[1]))
    best = candidates[0][2]
    return best if not is_weak_title(best) else ""


def _cache_path(kind: str, value: str) -> Path:
    key = hashlib.sha256(f"{kind}:{value}".encode("utf-8")).hexdigest()
    return TITLE_CACHE_DIR / f"{key}.json"


def _cached_lookup(kind: str, value: str) -> str:
    path = _cache_path(kind, value)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        title = normalize_title_text(data.get("title"))
        return title if title and not is_weak_title(title) else ""
    except Exception:
        return ""


def _store_lookup(kind: str, value: str, title: str, source: str) -> None:
    if not title or is_weak_title(title):
        return
    try:
        TITLE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(kind, value).write_text(
            json.dumps({"title": title, "source": source}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _request_json(url: str) -> dict[str, Any] | None:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, application/atom+xml;q=0.9",
    }
    mailto = (config.OPENALEX_MAILTO or "").strip()
    if mailto:
        headers["User-Agent"] = f"{USER_AGENT} (mailto:{mailto})"
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT, headers=headers)
        if response.status_code != 200:
            return None
        data = response.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _lookup_openalex(doi: str) -> str:
    if not doi:
        return ""
    cached = _cached_lookup("doi", doi.lower())
    if cached:
        return cached
    url = (
        doi
        if doi.lower().startswith("http")
        else f"https://api.openalex.org/works/https://doi.org/{doi}"
    )
    data = _request_json(url)
    title = normalize_title_text((data or {}).get("title"))
    if title and not is_weak_title(title):
        _store_lookup("doi", doi.lower(), title, "openalex")
        return title
    return ""


def _lookup_crossref(doi: str) -> str:
    if not doi:
        return ""
    cached = _cached_lookup("doi", doi.lower())
    if cached:
        return cached
    data = _request_json(f"https://api.crossref.org/works/{doi}")
    message = (data or {}).get("message") or {}
    titles = message.get("title") or []
    title = normalize_title_text(titles[0] if isinstance(titles, list) and titles else "")
    if title and not is_weak_title(title):
        _store_lookup("doi", doi.lower(), title, "crossref")
        return title
    return ""


def _lookup_arxiv(arxiv_id: str) -> str:
    arxiv_id = str(arxiv_id or "").strip()
    if not arxiv_id:
        return ""
    cached = _cached_lookup("arxiv", arxiv_id)
    if cached:
        return cached
    headers = {"User-Agent": USER_AGENT, "Accept": "application/atom+xml"}
    try:
        response = requests.get(
            f"https://export.arxiv.org/api/query?id_list={arxiv_id}",
            timeout=REQUEST_TIMEOUT,
            headers=headers,
        )
        if response.status_code != 200:
            return ""
        match = re.search(r"<entry>.*?<title>(.*?)</title>", response.text, re.S)
        title = normalize_title_text(re.sub(r"\s+", " ", match.group(1))) if match else ""
    except Exception:
        return ""
    if title and not is_weak_title(title):
        _store_lookup("arxiv", arxiv_id, title, "arxiv")
        return title
    return ""


def lookup_title_online(doi: str = "", arxiv_id: str = "") -> str:
    """按 DOI / arXiv ID 查询真实标题；离线或失败时返回空字符串。"""
    if config.CHECK_MENTOR_OFFLINE:
        return ""
    return (
        _lookup_openalex(doi)
        or _lookup_crossref(doi)
        or _lookup_arxiv(arxiv_id)
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _paper_files(data_root: Path, filename: str) -> Iterable[Path]:
    name = Path(str(filename)).name
    for role in ("main", "ref1", "cited", "ref2"):
        candidate = data_root / role / name
        if candidate.is_file():
            yield candidate


def _find_markdown_title(data_root: Path, filename: str) -> str:
    for path in _paper_files(data_root, filename):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        title = extract_title_from_markdown(text)
        if title:
            return title
    return ""


def _catalog_title(catalog: dict[str, Any], doi: str, weak_title: str) -> str:
    key = doi.strip().lower()
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        raw_candidate = paper.get("title")
        candidate = normalize_title_text(raw_candidate)
        if not candidate or is_weak_title(raw_candidate):
            continue
        if key and str(paper.get("doi") or "").strip().lower() == key:
            return candidate
    # 同一弱标题的公开记录有时已经带有真实标题
    normalized_weak = normalize_title_text(weak_title).lower()
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        raw_candidate = paper.get("title")
        candidate = normalize_title_text(raw_candidate)
        if candidate and not is_weak_title(raw_candidate):
            if normalize_title_text(paper.get("title")).lower() == normalized_weak:
                return candidate
    return ""


def _update_catalog_titles(
    catalog: dict[str, Any], title_by_doi: dict[str, str], title_by_weak: dict[str, str]
) -> int:
    changed = 0
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        raw_current = paper.get("title")
        current = normalize_title_text(raw_current)
        doi = str(paper.get("doi") or "").strip().lower()
        replacement = title_by_doi.get(doi) if doi else ""
        if not replacement and is_weak_title(raw_current):
            replacement = title_by_weak.get(current.lower()) or ""
        if replacement and replacement != current:
            paper["title"] = replacement
            changed += 1
    return changed


def _update_title_fields(
    value: Any, title_by_doi: dict[str, str], title_by_weak: dict[str, str]
) -> int:
    changed = 0
    if isinstance(value, dict):
        doi = str(value.get("doi") or "").strip().lower()
        raw_current = value.get("title")
        current = normalize_title_text(raw_current)
        replacement = title_by_doi.get(doi) if doi else ""
        if not replacement and current and is_weak_title(raw_current):
            replacement = title_by_weak.get(current.lower()) or ""
        if replacement and replacement != current:
            value["title"] = replacement
            changed += 1
        for child in value.values():
            changed += _update_title_fields(child, title_by_doi, title_by_weak)
    elif isinstance(value, list):
        for child in value:
            changed += _update_title_fields(child, title_by_doi, title_by_weak)
    return changed


def _propagate_to_caches(
    teacher: str,
    title_by_doi: dict[str, str],
    title_by_weak: dict[str, str],
) -> int:
    changed = 0
    for path in sorted(config.CACHE_DIR.glob(f"{teacher}_*_analysis_cache.json")):
        data = _read_json(path)
        if not data:
            continue
        count = _update_title_fields(data, title_by_doi, title_by_weak)
        if count:
            _write_json(path, data)
            changed += count
    return changed


def _propagate_to_logs(
    teacher: str,
    title_by_doi: dict[str, str],
    title_by_weak: dict[str, str],
) -> int:
    changed = 0
    roots = {Path.cwd() / "log", config.BASE_DIR / "log"}
    data_root = config.BASE_DIR / "data" / teacher
    roots.add(data_root.parent.parent / "log")
    for log_dir in roots:
        if not log_dir.is_dir():
            continue
        for path in sorted(log_dir.glob(f"{teacher}_*_output.json")):
            data = _read_json(path)
            if not data:
                continue
            count = _update_title_fields(data, title_by_doi, title_by_weak)
            # hot_topics.related_papers 是标题字符串列表
            for topic in data.get("hot_topics") or []:
                if not isinstance(topic, dict):
                    continue
                related = []
                for title in topic.get("related_papers") or []:
                    old = normalize_title_text(title)
                    text = title_by_weak.get(old.lower()) or old
                    if text and text != title:
                        count += 1
                    related.append(text)
                if related:
                    topic["related_papers"] = related
            if count:
                _write_json(path, data)
                changed += count
    return changed


def repair_submission_snapshot_titles(data_root: str | Path) -> int:
    """用已修复的元数据 / 公开记录补齐提交快照中的弱论文标题。"""
    data_root = Path(data_root)
    snapshot_path = data_root / "submission_snapshot.json"
    snapshot = _read_json(snapshot_path)
    if not snapshot:
        return 0
    metadata = _read_json(data_root / "metadata_items.json")
    catalog = _read_json(data_root / "publication_catalog.json")
    by_doi: dict[str, str] = {}
    by_title: dict[str, str] = {}
    by_stem: dict[str, dict[str, str]] = {}
    for filename, info in metadata.items():
        if not isinstance(info, dict):
            continue
        title = normalize_title_text(info.get("title"))
        if not title or is_weak_title(title):
            continue
        doi = str(info.get("doi") or "").strip()
        if doi:
            by_doi[doi.lower()] = title
        by_title[title.lower()] = title
        by_stem[Path(str(filename)).stem.lower()] = {"title": title, "doi": doi}
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        title = normalize_title_text(paper.get("title"))
        if not title or is_weak_title(title):
            continue
        doi = str(paper.get("doi") or "").strip().lower()
        if doi:
            by_doi.setdefault(doi, title)
    manifest = _read_json(data_root / "ingestion_manifest.json")
    by_source: dict[str, dict[str, str]] = {}
    for record in manifest.get("papers") or []:
        if not isinstance(record, dict):
            continue
        source = Path(str(record.get("source") or "")).name.lower()
        info = by_stem.get(str(record.get("stem") or "").lower())
        if source and info:
            by_source[source] = info
    changed = 0
    for pub in snapshot.get("publications") or []:
        if not isinstance(pub, dict):
            continue
        old = str(pub.get("title") or "").strip()
        if not is_weak_title(old):
            continue
        doi = str(pub.get("doi") or "").strip().lower()
        new_title = by_doi.get(doi, "") if doi else ""
        if not new_title:
            new_title = by_title.get(normalize_title_text(old).lower(), "")
        info: dict[str, str] | None = None
        if not new_title:
            pdf_name = Path(str(pub.get("pdf") or "")).name.lower()
            info = by_source.get(pdf_name)
            if info:
                new_title = info.get("title", "")
        if not new_title or is_weak_title(new_title):
            continue
        pub["title"] = new_title
        if info and not str(pub.get("doi") or "").strip() and info.get("doi"):
            pub["doi"] = info["doi"]
        doi = str(pub.get("doi") or "").strip()
        if doi and not str(pub.get("url") or "").strip():
            pub["url"] = f"https://doi.org/{doi}"
        changed += 1
    if changed:
        _write_json(snapshot_path, snapshot)
    return changed


def repair_metadata_titles(
    data_root: str | Path,
    *,
    use_network: bool = True,
) -> dict[str, Any]:
    """修复一位教师数据目录中的弱标题，并同步缓存 / 日志。"""
    data_root = Path(data_root)
    metadata_path = data_root / "metadata_items.json"
    catalog_path = data_root / "publication_catalog.json"
    metadata = _read_json(metadata_path)
    catalog = _read_json(catalog_path)
    if not metadata and not catalog:
        return {"teacher": data_root.name, "changed": 0, "changes": []}

    title_by_doi: dict[str, str] = {}
    title_by_weak: dict[str, str] = {}
    changes: list[dict[str, str]] = []

    for filename, info in metadata.items():
        if not isinstance(info, dict):
            continue
        raw_old = info.get("title")
        old = normalize_title_text(raw_old)
        if not is_weak_title(raw_old):
            continue
        doi = str(info.get("doi") or "").strip()
        new_title = _catalog_title(catalog, doi, old)
        source = "catalog" if new_title else ""
        if not new_title:
            new_title = _find_markdown_title(data_root, filename)
            source = "markdown" if new_title else ""
        if not new_title:
            stripped = strip_author_year_prefix(old) or strip_author_year_prefix(
                Path(str(filename)).stem
            )
            if stripped:
                new_title = stripped
                source = "prefix"
        if not new_title and use_network:
            arxiv_id = str(info.get("arxiv_id") or "").strip()
            if not arxiv_id and re.fullmatch(r"\d{4}\.\d{4,}(?:v\d+)?", old):
                arxiv_id = old
            new_title = lookup_title_online(doi, arxiv_id)
            source = "online" if new_title else ""
        if not new_title:
            continue
        new_title = normalize_title_text(new_title)
        if not new_title or is_weak_title(new_title):
            continue
        info["title"] = new_title
        if doi:
            title_by_doi[doi.lower()] = new_title
        if old:
            title_by_weak[old.lower()] = new_title
        changes.append(
            {"file": filename, "old": old, "new": new_title, "source": source}
        )

    # 公开记录中也有弱标题，用已修复映射或网络结果补齐
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        raw_old = paper.get("title")
        old = normalize_title_text(raw_old)
        if not is_weak_title(raw_old):
            continue
        doi = str(paper.get("doi") or "").strip()
        new_title = title_by_doi.get(doi.lower()) if doi else ""
        if not new_title:
            new_title = title_by_weak.get(old.lower()) or ""
        if not new_title and use_network:
            arxiv_id = old if re.fullmatch(r"\d{4}\.\d{4,}(?:v\d+)?", old) else ""
            new_title = lookup_title_online(doi, arxiv_id)
        if new_title and not is_weak_title(new_title):
            paper["title"] = new_title
            if doi:
                title_by_doi[doi.lower()] = new_title
            if old:
                title_by_weak[old.lower()] = new_title

    changed_catalog = _update_catalog_titles(catalog, title_by_doi, title_by_weak)
    if metadata and changes:
        _write_json(metadata_path, metadata)
    if catalog and (changed_catalog or title_by_doi or title_by_weak):
        _write_json(catalog_path, catalog)

    teacher = data_root.name
    changed_cache = _propagate_to_caches(teacher, title_by_doi, title_by_weak)
    changed_logs = _propagate_to_logs(teacher, title_by_doi, title_by_weak)
    changed_submission = repair_submission_snapshot_titles(data_root)

    return {
        "teacher": teacher,
        "changed": len(changes),
        "cache_fields": changed_cache,
        "log_fields": changed_logs,
        "submission_fields": changed_submission,
        "changes": changes,
    }
