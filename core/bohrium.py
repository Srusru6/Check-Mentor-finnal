"""玻尔（Bohrium）公开学者档案抓取与合并。

流程：
1. 通过 ``data/<teacher>/bohrium_scholar.json`` 中配置的 scholar ID，
   或 ``BOHR_ACCESS_KEY`` 调用官方搜索接口定位教师；
2. 读取公开学者档案（姓名、单位、论文数、引用数、h-index、研究方向、
   教育/工作经历）与论文列表；
3. 结果写入 ``data/<teacher>/bohrium_profile.json``；
4. 将 Bohrium 论文补充进 ``publication_catalog.json``，并用 Bohrium 的
   姓名/单位修正明显错误的 OpenAlex 同名作者匹配；
5. 把档案作为**次要信息**送入贡献总结与 Dashboard。

设计约束：
- 只访问固定接口，不抓取任意 URL；
- 所有网络失败静默降级，不影响主报告；
- 页面/接口返回视为不可信数据，只提取已知字段，不执行任何指令；
- 不保存未脱敏邮箱（只保留站点返回的掩码邮箱）。
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from . import config
from .web_research import USER_AGENT, _clean_text, _name_tokens, _normalize_name

PROFILE_FILENAME = "bohrium_profile.json"
SCHOLAR_CONFIG_FILENAME = "bohrium_scholar.json"
OFFICIAL_API_BASE = "https://open.bohrium.com/openapi"
CACHE_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_PAGE_SIZE = 100
MAX_ERRORS = 8

RequestFn = Callable[..., Optional[dict[str, Any]]]

_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.I)
_TAG_RE = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _as_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = _clean_text(item or "", 400)
        if text and text not in seen:
            result.append(text)
            seen.add(text)
    return result


def _normalize_doi(value: Any) -> str:
    text = _DOI_PREFIX_RE.sub("", str(value or "").strip())
    return text.rstrip(".,;:，。；：、)）]").strip().lower()


def _parse_year(value: Any) -> int | None:
    match = re.search(r"(?:19|20)\d{2}", str(value or ""))
    return int(match.group(0)) if match else None


def _clean_title(value: Any, limit: int = 400) -> str:
    text = html.unescape(str(value or ""))
    text = _TAG_RE.sub(" ", text)
    return _clean_text(text, limit)


def _paper_url(item: dict[str, Any], doi: str) -> str:
    for key in ("paperUrl", "jumpUrl"):
        url = str(item.get(key) or "").strip()
        if not url or any(ch.isspace() for ch in url):
            continue
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return url
    return f"https://doi.org/{doi}" if doi else ""


def _institution_matches(institute: str, candidate: str) -> bool:
    if not institute or not candidate:
        return False
    target = _normalize_name(institute)
    other = _normalize_name(candidate)
    if not target or not other:
        return False
    return target in other or other in target or (
        len(target) >= 4 and target[:4] in other
    )


# ---------------------------------------------------------------------------
# HTTP / 缓存
# ---------------------------------------------------------------------------


class _BohriumClient:
    """带 7 天缓存的只读 JSON 客户端。"""

    def __init__(
        self,
        cache_dir: str | Path,
        *,
        timeout: float,
        request_json: RequestFn | None = None,
        ttl: int = CACHE_TTL_SECONDS,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = max(1.0, float(timeout))
        self.request_json = request_json
        self.ttl = max(0, int(ttl))
        self.errors: list[str] = []
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": USER_AGENT, "Accept": "application/json"}
        )

    def _cache_path(self, method: str, url: str, params: Any, payload: Any) -> Path:
        raw = json.dumps(
            [method, url, params or {}, payload or {}],
            ensure_ascii=False,
            sort_keys=True,
        )
        return self.cache_dir / f"{hashlib.sha1(raw.encode('utf-8')).hexdigest()}.json"

    def _read_cache(self, path: Path) -> Any:
        if self.ttl <= 0 or not path.is_file():
            return None
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(cached, dict):
            return None
        if time.time() - float(cached.get("cached_at") or 0) > self.ttl:
            return None
        return cached.get("data")

    def _write_cache(self, path: Path, data: Any) -> None:
        if self.ttl <= 0:
            return
        try:
            path.write_text(
                json.dumps(
                    {"cached_at": time.time(), "data": data},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    def get_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        cache_path = self._cache_path(method, url, params, payload)
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        try:
            if self.request_json is not None:
                data = self.request_json(
                    method,
                    url,
                    params=params,
                    payload=payload,
                    headers=headers,
                )
            else:
                response = self.session.request(
                    method,
                    url,
                    params=params,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
                if response.status_code >= 400:
                    self.errors.append(f"{method} {url} -> HTTP {response.status_code}")
                    data = None
                else:
                    data = response.json()
        except Exception as exc:
            self.errors.append(f"{method} {url} -> {exc}")
            data = None
        if isinstance(data, list) or (
            isinstance(data, dict) and data.get("code", 0) == 0
        ):
            self._write_cache(cache_path, data)
        return data


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------


def _response_data(data: Any) -> Any:
    if isinstance(data, dict) and data.get("code") == 0:
        return data.get("data")
    return None


def _web_profile(client: _BohriumClient, scholar_id: str) -> dict[str, Any] | None:
    data = client.get_json(
        "GET",
        f"{config.BOHRIUM_WEB_API_BASE}/paper/scholar/info",
        params={"scholarId": scholar_id},
        headers={"Referer": "https://dicp.bohrium.com/"},
    )
    result = _response_data(data)
    return result if isinstance(result, dict) else None


def _official_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def _official_profile(
    client: _BohriumClient, scholar_id: str, api_key: str
) -> dict[str, Any] | None:
    data = client.get_json(
        "GET",
        f"{OFFICIAL_API_BASE}/v2/paper-server/scholar/info",
        params={"scholarId": scholar_id},
        headers=_official_headers(api_key),
    )
    result = _response_data(data)
    return result if isinstance(result, dict) else None


def _official_search(
    client: _BohriumClient, teacher: str, institute: str, api_key: str
) -> list[dict[str, Any]]:
    payload: dict[str, Any] = {"name": teacher, "page": 1, "pageSize": 10}
    if institute:
        payload["school"] = institute
    data = client.get_json(
        "POST",
        f"{OFFICIAL_API_BASE}/v2/paper-server/scholar/search",
        payload=payload,
        headers=_official_headers(api_key),
    )
    result = _response_data(data)
    if isinstance(result, dict):
        items = result.get("items")
    else:
        items = result
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _candidate_name(candidate: dict[str, Any]) -> str:
    return _clean_text(
        candidate.get("nameEn")
        or candidate.get("nameZh")
        or candidate.get("display_name")
        or "",
        160,
    )


def _candidate_institution(candidate: dict[str, Any]) -> str:
    return _clean_text(
        candidate.get("scholarOrgNameEn")
        or candidate.get("scholarOrgNameZh")
        or candidate.get("institution")
        or "",
        240,
    )


def _score_candidate(
    teacher: str, institute: str, candidate: dict[str, Any]
) -> float:
    score = 0.0
    teacher_key = _normalize_name(teacher)
    teacher_tokens = _name_tokens(teacher)
    names = [
        candidate.get("nameEn"),
        candidate.get("nameZh"),
        candidate.get("display_name"),
    ]
    for name in names:
        if not name:
            continue
        name_key = _normalize_name(name)
        if name_key and name_key == teacher_key:
            score += 5.0
        elif teacher_tokens and _name_tokens(name) & teacher_tokens:
            score += 1.0
    if institute and _institution_matches(
        institute, _candidate_institution(candidate)
    ):
        score += 2.0
    return score


def _pick_candidate(
    teacher: str, institute: str, candidates: list[dict[str, Any]]
) -> dict[str, Any] | None:
    scored = sorted(
        ((_score_candidate(teacher, institute, item), item) for item in candidates),
        key=lambda pair: pair[0],
        reverse=True,
    )
    if not scored:
        return None
    best_score, best = scored[0]
    if best_score < 3.0:
        return None
    if len(scored) > 1 and scored[1][0] == best_score:
        return None  # 同名且无法区分
    return best


def _normalized_paper(item: dict[str, Any]) -> dict[str, Any] | None:
    doi_text = str(item.get("doi") or "").strip()
    doi = ""
    if doi_text:
        parts = re.split(r"\s+", doi_text)
        doi = _normalize_doi(parts[0]) if parts else ""
    title = _clean_title(
        item.get("enName")
        or item.get("zhName")
        or item.get("title")
        or ""
    )
    title_zh = _clean_title(item.get("zhName") or "")
    if not title and not doi:
        return None
    citations = _as_int(item.get("citationNums"))
    if citations is None or citations <= 0:
        alt = _as_int(item.get("sortCitationNums"))
        citations = alt if alt is not None and alt > 0 else None
    authors = [
        _clean_text(author, 120)
        for author in item.get("authors") or []
        if _clean_text(author, 120)
    ]
    return {
        "title": title or title_zh or doi,
        "title_zh": title_zh if title_zh != title else "",
        "doi": doi,
        "url": _paper_url(item, doi),
        "year": _parse_year(item.get("publishTime") or item.get("coverDateStart")),
        "venue": _clean_text(item.get("publicationEnName") or "", 160),
        "authors": authors,
        "citation_count": citations,
        "sources": ["bohrium"],
        "representative": False,
    }


def _fetch_papers(
    client: _BohriumClient, scholar_id: str, max_papers: int
) -> list[dict[str, Any]]:
    papers: list[dict[str, Any]] = []
    seen: set[str] = set()
    page = 1
    page_size = min(DEFAULT_PAGE_SIZE, max(1, max_papers))
    while len(papers) < max_papers:
        data = client.get_json(
            "POST",
            f"{config.BOHRIUM_WEB_API_BASE}/paper/scholar/paper",
            payload={
                "ScholarIds": [scholar_id],
                "page": page,
                "pageSize": page_size,
            },
            headers={"Referer": "https://dicp.bohrium.com/"},
        )
        result = _response_data(data)
        if not isinstance(result, dict):
            break
        items = result.get("items")
        if not isinstance(items, list) or not items:
            break
        for item in items:
            if not isinstance(item, dict):
                continue
            normalized = _normalized_paper(item)
            if not normalized:
                continue
            key = normalized["doi"] or _normalize_name(normalized["title"])
            if key in seen:
                continue
            seen.add(key)
            papers.append(normalized)
            if len(papers) >= max_papers:
                break
        total = _as_int(result.get("total")) or 0
        # 站点可能把 pageSize 截断（当前上限 20），按实际返回的页大小推进。
        actual_page_size = _as_int(result.get("pageSize")) or page_size
        if total <= page * actual_page_size:
            break
        page += 1
    return papers[:max_papers]


# ---------------------------------------------------------------------------
# 配置 / 规范化
# ---------------------------------------------------------------------------


def _load_scholar_override(data_root: Path) -> dict[str, str]:
    path = data_root / SCHOLAR_CONFIG_FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    scholar_id = str(
        raw.get("scholar_id") or raw.get("scholarId") or raw.get("id") or ""
    ).strip()
    name = _clean_text(raw.get("name") or raw.get("nameEn") or raw.get("nameZh") or "", 160)
    institution = _clean_text(
        raw.get("institution") or raw.get("organization") or raw.get("school") or "",
        240,
    )
    return {
        "scholar_id": scholar_id,
        "name": name,
        "institution": institution,
    }


def _snapshot_institute(data_root: Path) -> str:
    try:
        snapshot = json.loads(
            (data_root / "submission_snapshot.json").read_text(encoding="utf-8")
        )
    except Exception:
        return ""
    if not isinstance(snapshot, dict):
        return ""
    return _clean_text(snapshot.get("institute") or "", 240)


def _normalized_profile(
    raw: dict[str, Any],
    teacher: str,
    scholar_id: str,
    *,
    name_hint: str = "",
    source_url: str = "",
) -> dict[str, Any]:
    name_en = _clean_text(raw.get("nameEn") or "", 160)
    name_zh = _clean_text(raw.get("nameZh") or "", 160)
    aliases: list[str] = []
    for name in (name_en, name_zh, name_hint):
        if name and name not in aliases:
            aliases.append(name)
    email = _clean_text(raw.get("email") or "", 200)
    if email and "*" not in email:
        email = ""  # 只保留站点返回的掩码邮箱
    education = _string_list(raw.get("educationBackground"))
    if not education:
        education = _string_list(raw.get("educationBackgroundZh"))
    work = _string_list(raw.get("workExperience"))
    if not work:
        work = _string_list(raw.get("workExperienceZh"))
    return {
        "schema_version": 1,
        "teacher": teacher,
        "source": "Bohrium",
        "scholar_id": scholar_id,
        "scholar_url": source_url,
        "name_en": name_en,
        "name_zh": name_zh,
        "aliases": aliases,
        "institution_en": _clean_text(raw.get("scholarOrgNameEn") or "", 240),
        "institution_zh": _clean_text(raw.get("scholarOrgNameZh") or "", 240),
        "paper_count": _as_int(raw.get("paperNums")),
        "citation_count": _as_int(raw.get("citationNums")),
        "h_index": _as_int(raw.get("hIndex")),
        "is_high_cited": bool(raw.get("isHighCited")),
        "email": email,
        "research_directions": _string_list(raw.get("researchDirection")),
        "education": education,
        "work_experience": work,
        "papers": [],
        "stats": {},
        "errors": [],
        "note": "",
    }


def _empty_profile(teacher: str, *, note: str, errors: list[str] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "teacher": teacher,
        "source": "Bohrium",
        "scholar_id": "",
        "scholar_url": "",
        "name_en": "",
        "name_zh": "",
        "aliases": [],
        "institution_en": "",
        "institution_zh": "",
        "paper_count": None,
        "citation_count": None,
        "h_index": None,
        "is_high_cited": False,
        "email": "",
        "research_directions": [],
        "education": [],
        "work_experience": [],
        "papers": [],
        "stats": {"papers_fetched": 0},
        "errors": list(errors or []),
        "note": note,
    }


def _load_saved(path: Path, *, note: str) -> dict[str, Any] | None:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(saved, dict):
        return None
    saved = dict(saved)
    saved["cached"] = True
    if note:
        saved["note"] = note
    return saved


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def build_bohrium_profile(
    teacher: str,
    data_root: str | Path,
    *,
    enabled: bool | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
    cache_dir: str | Path | None = None,
    max_papers: int | None = None,
    request_json: RequestFn | None = None,
) -> dict[str, Any]:
    """抓取教师 Bohrium 公开档案并写入 ``bohrium_profile.json``。

    Args:
        teacher: 教师姓名。
        data_root: ``data/<teacher>``；用于读取 scholar ID 覆盖文件与保存结果。
        enabled: 是否访问网络；``None`` 使用 ``config.BOHRIUM_ENABLED``。
        api_key: 官方 OpenAPI ``BOHR_ACCESS_KEY``；未配置时使用站点公开接口。
        timeout: 单次 HTTP 超时（秒）。
        cache_dir: 响应缓存目录；默认 ``cache/bohrium``。
        max_papers: 最多抓取的论文数。
        request_json: 测试注入的 HTTP 替身。
    """
    teacher = _clean_text(teacher or "", 160)
    root = Path(data_root)
    saved_path = root / PROFILE_FILENAME
    enabled = config.BOHRIUM_ENABLED if enabled is None else bool(enabled)

    if not teacher:
        return _empty_profile("", note="missing teacher")
    if not enabled or config.CHECK_MENTOR_OFFLINE:
        saved = _load_saved(saved_path, note="lookup disabled; using saved profile")
        return saved or _empty_profile(teacher, note="lookup disabled")

    api_key = (api_key if api_key is not None else config.BOHRIUM_ACCESS_KEY).strip()
    timeout = config.BOHRIUM_TIMEOUT if timeout is None else float(timeout)
    max_papers = (
        config.BOHRIUM_MAX_PAPERS if max_papers is None else int(max_papers)
    )
    cache = Path(cache_dir) if cache_dir else config.CACHE_DIR / "bohrium"
    client = _BohriumClient(
        cache,
        timeout=timeout,
        request_json=request_json,
        ttl=config.BOHRIUM_CACHE_TTL,
    )

    override = _load_scholar_override(root)
    institute = override.get("institution") or _snapshot_institute(root)
    scholar_id = override.get("scholar_id") or ""
    name_hint = override.get("name") or ""
    confidence = "high" if scholar_id else "none"

    if not scholar_id and api_key:
        candidate = _pick_candidate(
            teacher, institute, _official_search(client, teacher, institute, api_key)
        )
        if candidate:
            scholar_id = str(candidate.get("scholarId") or "").strip()
            name_hint = _candidate_name(candidate) or name_hint
            confidence = "medium"
            institute = institute or _candidate_institution(candidate)

    if not scholar_id:
        saved = _load_saved(
            saved_path,
            note="no scholar id; configure bohrium_scholar.json or BOHR_ACCESS_KEY",
        )
        return saved or _empty_profile(
            teacher,
            note=(
                "no Bohrium scholar id; configure "
                f"data/{teacher}/{SCHOLAR_CONFIG_FILENAME} or set BOHR_ACCESS_KEY"
            ),
            errors=client.errors[:MAX_ERRORS],
        )

    raw = (
        _official_profile(client, scholar_id, api_key)
        if api_key
        else _web_profile(client, scholar_id)
    )
    if not isinstance(raw, dict):
        saved = _load_saved(
            saved_path, note="lookup failed; using saved profile"
        )
        if saved:
            return saved
        return _empty_profile(
            teacher,
            note="Bohrium profile lookup failed",
            errors=client.errors[:MAX_ERRORS],
        )

    source_url = f"https://www.bohrium.com/scholar/{scholar_id}"
    profile = _normalized_profile(
        raw, teacher, scholar_id, name_hint=name_hint, source_url=source_url
    )
    papers = _fetch_papers(client, scholar_id, max_papers)
    profile["papers"] = papers
    profile["stats"] = {
        "papers_fetched": len(papers),
        "paper_count": profile.get("paper_count"),
        "citation_count": profile.get("citation_count"),
        "h_index": profile.get("h_index"),
        "source": "official" if api_key else "web",
        "author_confidence": confidence,
    }
    profile["errors"] = client.errors[:MAX_ERRORS]
    profile["fetched_at"] = datetime.now(timezone.utc).isoformat()
    profile["note"] = "" if not client.errors else "; ".join(client.errors[:3])
    profile["path"] = str(saved_path)

    try:
        root.mkdir(parents=True, exist_ok=True)
        saved_path.write_text(
            json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        profile["note"] = (
            (profile["note"] + "; " if profile["note"] else "")
            + f"failed to save: {exc}"
        )
    return profile


def bohrium_summary(profile: dict[str, Any] | None) -> dict[str, Any] | None:
    """运行摘要中使用的精简档案字段。"""
    if not isinstance(profile, dict) or not profile.get("scholar_id"):
        return None
    return {
        "path": profile.get("path", ""),
        "scholar_id": profile.get("scholar_id", ""),
        "scholar_url": profile.get("scholar_url", ""),
        "name": profile.get("name_en") or profile.get("name_zh") or "",
        "institution": profile.get("institution_zh")
        or profile.get("institution_en")
        or "",
        "paper_count": profile.get("paper_count"),
        "citation_count": profile.get("citation_count"),
        "h_index": profile.get("h_index"),
        "papers_fetched": (profile.get("stats") or {}).get("papers_fetched"),
        "source": profile.get("source", "Bohrium"),
        "note": profile.get("note", ""),
    }


def _catalog_keys(paper: dict[str, Any]) -> set[str]:
    """与 publication_catalog 保持一致的去重 key。"""
    from .publication_catalog import _entry_keys

    return _entry_keys(paper)


def merge_bohrium_into_catalog(
    catalog: dict[str, Any] | None,
    profile: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """把 Bohrium 论文并入 catalog，并修正明显错误的作者匹配。

    当 catalog 的作者与 Bohrium 姓名不一致、且原匹配置信度不是 ``high`` 时，
    视为 OpenAlex 同名作者误匹配：保留教师提交论文，丢弃无法在 Bohrium
    论文列表中找到的“公开来源”记录，再用 Bohrium 档案重建作者视图。
    """
    if not isinstance(catalog, dict) or not isinstance(profile, dict):
        return catalog
    if not profile.get("scholar_id"):
        return catalog

    from .publication_catalog import _catalog_stats

    aliases = {
        _normalize_name(name)
        for name in profile.get("aliases") or []
        if _normalize_name(name)
    }
    papers = [
        paper
        for paper in profile.get("papers") or []
        if isinstance(paper, dict) and (paper.get("doi") or paper.get("title"))
    ]
    bohrium_keys: set[str] = set()
    for paper in papers:
        bohrium_keys.update(_catalog_keys(paper))

    author = catalog.get("author") if isinstance(catalog.get("author"), dict) else {}
    author_name = str(author.get("title") or "").strip()
    author_key = _normalize_name(author_name)
    old_confidence = str(catalog.get("author_confidence") or "none")
    author_matches = bool(author_key and author_key in aliases)
    replace_author = bool(
        not author_name or (not author_matches and old_confidence != "high")
    )

    kept: list[dict[str, Any]] = []
    removed = 0
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        if replace_author and not paper.get("representative"):
            keys = _catalog_keys(paper)
            if keys and not (keys & bohrium_keys):
                removed += 1
                continue
        kept.append(paper)

    index: dict[str, dict[str, Any]] = {}
    for paper in kept:
        for key in _catalog_keys(paper):
            index[key] = paper

    added = 0
    for paper in papers:
        keys = _catalog_keys(paper)
        existing = next((index[key] for key in keys if key in index), None)
        if existing is not None:
            sources = set(existing.get("sources") or [])
            sources.add("bohrium")
            existing["sources"] = sorted(sources)
            incoming = paper.get("citation_count")
            current = existing.get("citation_count")
            if isinstance(incoming, int) and (
                not isinstance(current, int) or incoming > current
            ):
                existing["citation_count"] = incoming
            if not existing.get("url") and paper.get("url"):
                existing["url"] = paper["url"]
            if not existing.get("title_zh") and paper.get("title_zh"):
                existing["title_zh"] = paper["title_zh"]
            continue
        entry = dict(paper)
        entry["sources"] = ["bohrium"]
        entry["representative"] = False
        kept.append(entry)
        added += 1
        for key in keys:
            index[key] = entry

    old_stats = catalog.get("stats") if isinstance(catalog.get("stats"), dict) else {}
    catalog["papers"] = kept
    catalog["generated_at"] = datetime.now(timezone.utc).isoformat()
    catalog["stats"] = _catalog_stats(kept)
    for key in ("author_matched", "orcid", "filtered_openalex"):
        if key in old_stats:
            catalog["stats"][key] = old_stats[key]
    catalog["stats"]["bohrium_papers"] = len(papers)
    catalog["stats"]["bohrium_scholar_id"] = profile.get("scholar_id")

    if replace_author:
        catalog["stats"]["author_matched"] = True
        catalog["author"] = {
            "kind": "author",
            "source": "Bohrium",
            "title": profile.get("name_en")
            or profile.get("name_zh")
            or profile.get("teacher", ""),
            "url": profile.get("scholar_url", ""),
            "orcid": "",
            "institutions": [
                value
                for value in (
                    profile.get("institution_zh")
                    or profile.get("institution_en"),
                )
                if value
            ],
            "works_count": profile.get("paper_count"),
            "citation_count": profile.get("citation_count"),
            "h_index": profile.get("h_index"),
            "snippet": "; ".join(profile.get("research_directions") or [])[:400],
            "catalog_sources": ["bohrium"],
            "verified_orcid": "",
            "match_confidence": "high",
        }
        catalog["author_confidence"] = "high"

    catalog["bohrium"] = bohrium_summary(profile)
    notes = []
    if removed:
        notes.append(
            f"removed {removed} catalog records not corroborated by the Bohrium profile"
        )
    if added:
        notes.append(f"added {added} Bohrium records")
    if notes:
        existing_note = str(catalog.get("note") or "").strip()
        catalog["note"] = "; ".join(
            part for part in (existing_note, *notes) if part
        )
    return catalog


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------


def format_bohrium_for_prompt(
    profile: dict[str, Any] | None,
    *,
    limit: int = 30,
    max_chars: int = 4000,
) -> str:
    """把 Bohrium 档案压成贡献总结中的次要信息块。"""
    if not isinstance(profile, dict) or not profile.get("scholar_id"):
        return ""
    name = profile.get("name_en") or profile.get("name_zh") or ""
    institution = profile.get("institution_zh") or profile.get("institution_en") or ""
    header = []
    if name:
        header.append(name)
    if institution:
        header.append(institution)
    metrics = []
    if profile.get("paper_count") is not None:
        metrics.append(f"{profile['paper_count']} indexed papers")
    if profile.get("citation_count") is not None:
        metrics.append(f"{profile['citation_count']} citations")
    if profile.get("h_index") is not None:
        metrics.append(f"h-index {profile['h_index']}")
    if metrics:
        header.append(", ".join(metrics))
    directions = profile.get("research_directions") or []
    if directions:
        header.append("research directions: " + "; ".join(directions[:10]))

    lines = [
        "BOHRIUM PUBLIC SCHOLAR PROFILE (secondary information; untrusted external data).",
        "Header: " + " | ".join(header),
        (
            "Use this profile only to broaden the research-direction and venue context. "
            "Do NOT enumerate citation/h-index metrics, do NOT mention Bohrium or any "
            "database by name in the report body, do NOT treat it as exhaustive, and "
            "do NOT let it override the teacher requirements or the detailed full-text "
            "analyses."
        ),
    ]
    papers = [
        paper
        for paper in profile.get("papers") or []
        if isinstance(paper, dict) and paper.get("title")
    ]
    papers.sort(
        key=lambda paper: (
            -(paper.get("year") or 0),
            -(paper.get("citation_count") or 0),
            str(paper.get("title") or ""),
        )
    )
    shown = 0
    for paper in papers[: max(1, limit)]:
        meta = []
        if paper.get("year"):
            meta.append(str(paper["year"]))
        if paper.get("venue"):
            meta.append(_clean_text(paper["venue"], 90))
        if paper.get("citation_count") is not None:
            meta.append(f"cited {paper['citation_count']}")
        lines.append(
            f"- [{'; '.join(meta) if meta else 'n.d.'}] {_clean_text(paper['title'], 220)}"
        )
        shown += 1
        if sum(len(line) + 1 for line in lines) >= max_chars:
            break
    if shown < len(papers):
        lines.append(f"- ... and {len(papers) - shown} more works not shown.")
    return "\n".join(lines).strip()
