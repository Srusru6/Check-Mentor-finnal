"""最终报告写作层：把结构化分析结果直接写成目标语言报告。

报告面向本科生介绍导师的研究方向，而不是论文清单：

- 正文不出现论文标题、作者姓名或 DOI，只用 ``[^n]`` 上标引用；
- 文末由确定性代码生成带编号的参考文献表（Markdown 脚注）；
- 正文每次提到教师都使用“姓名 + 敬称”（如“乔宏教授”），或改用中性称呼；
- 只介绍已完成并发表的工作，不写“未完成的工作 / 尚待解决 / 未来方向”；
- 不生成本科生项目推荐部分。

与旧的“三段英文摘要 + 逐句翻译”不同，这里把论文级分析、教师要求、
论文元数据和公开记录整理成一份结构化材料，交给最终模型直接写作。
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

from .title_repair import is_weak_title, normalize_title_text

MAX_MAIN_PAPERS = 40
MAX_PUBLIC_PAPERS = 30
MAX_REFERENCE_ITEMS = 24
MAX_FIELD_REFERENCES = 8
MIN_REPORT_PAPERS = 10
TEACHER_HONORIFIC = (
    os.getenv("CHECK_MENTOR_TEACHER_HONORIFIC", "教授").strip() or "教授"
)


def _is_english_language(language: str | None) -> bool:
    return str(language or "").strip().lower().startswith(("english", "en"))


def teacher_display_name(teacher: str, language: str = "Chinese") -> str:
    """返回报告使用的“姓名 + 敬称”；已带敬称的姓名不重复追加。"""
    name = str(teacher or "").strip()
    if not name:
        return "the researcher" if _is_english_language(language) else "研究者"
    if _is_english_language(language):
        if name.lower().startswith(("professor ", "prof. ")):
            return name
        return f"Professor {name}"
    if name.endswith(("教授", "老师", "研究员", "先生", "女士", "院士")):
        return name
    return f"{name}{TEACHER_HONORIFIC}"


def add_teacher_honorific(
    text: str, teacher: str, language: str = "Chinese"
) -> str:
    """给叙述文本中每次出现的教师姓名补上敬称。

    已经带有敬称的写法（“乔宏教授”“Professor Qiao Hong”）保持不变，
    避免重复追加；教师姓名本身已含敬称时原样返回。
    """
    value = str(text or "")
    name = str(teacher or "").strip()
    if not value or not name:
        return value
    display = teacher_display_name(name, language)
    if display == name:
        return value
    # 拉丁字母姓名容易作为子串出现在普通单词中（如 Li / An），用 ASCII
    # 字母数字边界限制匹配；中文姓名在中文句子里没有这种边界可用。
    prefix = r"(?<![A-Za-z0-9])" if name.isascii() else ""
    suffix = r"(?![A-Za-z0-9])" if name.isascii() else ""
    if _is_english_language(language):
        pattern = re.compile(
            rf"(?<!professor )(?<!prof\. ){prefix}{re.escape(name)}{suffix}"
            r"(?!\s*(?:professor|prof\.|dr\.))",
            re.I,
        )
    else:
        pattern = re.compile(
            rf"{prefix}{re.escape(name)}{suffix}"
            r"(?!\s*(?:教授|老师|研究员|先生|女士|院士))"
        )
    return pattern.sub(display, value)


def _norm(value: Any) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(value or "").lower())


def _year(value: Any) -> int | None:
    match = re.search(r"(19\d{2}|20\d{2})", str(value or ""))
    return int(match.group(1)) if match else None


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _analysis_maps(group: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_doi: dict[str, dict[str, Any]] = {}
    by_title: dict[str, dict[str, Any]] = {}

    for key in ("analyzed_papers", "rated_papers"):
        for item in group.get(key) or []:
            if not isinstance(item, dict):
                continue
            doi = str(item.get("doi") or "").strip().lower()
            title = _norm(item.get("title"))
            if doi:
                by_doi.setdefault(doi, {}).update(item)
            if title:
                by_title.setdefault(title, {}).update(item)
    return by_doi, by_title


def _match(
    by_doi: dict[str, dict[str, Any]],
    by_title: dict[str, dict[str, Any]],
    doi: str,
    title: str,
) -> dict[str, Any]:
    key = str(doi or "").strip().lower()
    if key and key in by_doi:
        return by_doi[key]
    norm = _norm(title)
    if norm and norm in by_title:
        return by_title[norm]
    if len(norm) >= 8:
        for candidate, item in by_title.items():
            if candidate and (norm in candidate or candidate in norm) and min(len(norm), len(candidate)) >= 8:
                return item
    return {}


def _paper_title(paper: dict[str, Any]) -> str:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    return normalize_title_text(metadata.get("title") or paper.get("title"))


def _paper_doi(paper: dict[str, Any], analysis: dict[str, Any]) -> str:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    return str(analysis.get("doi") or metadata.get("doi") or "").strip()


def _paper_venue(paper: dict[str, Any], analysis: dict[str, Any]) -> str:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    return normalize_title_text(analysis.get("venue") or metadata.get("venue") or "")


def _paper_year(paper: dict[str, Any], analysis: dict[str, Any]) -> int | None:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    return _year(analysis.get("year")) or _year(metadata.get("publish_date"))


def _scores(analysis: dict[str, Any]) -> dict[str, float]:
    result: dict[str, float] = {}
    for key in (
        "significance_score",
        "novelty_score",
        "clarity_score",
        "potential_score",
        "weighted_score",
        "score",
    ):
        value = analysis.get(key)
        try:
            if value is not None:
                result[key] = round(float(value), 3)
        except (TypeError, ValueError):
            continue
    return result


def _entry(
    paper: dict[str, Any],
    contribution: dict[str, Any],
    field: dict[str, Any],
    *,
    representative: bool,
) -> dict[str, Any]:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    merged = {**field, **contribution}
    raw_title = str(metadata.get("title") or paper.get("title") or "")
    non_academic = raw_title.startswith("我写的") or "公众号文章" in raw_title
    entry: dict[str, Any] = {
        "title": _paper_title(paper),
        "venue": _paper_venue(paper, merged),
        "year": _paper_year(paper, merged),
        "doi": _paper_doi(paper, merged),
        "representative": representative,
        "submitted": representative,
        "type": "other" if non_academic else "paper",
        "core_journal": bool(metadata.get("is_core_journal")),
    }
    for key in ("research_area", "core_contribution"):
        value = contribution.get(key)
        if isinstance(value, str) and value.strip():
            entry[key] = value.strip()
    problem = field.get("identified_problem")
    if isinstance(problem, str) and problem.strip():
        entry["identified_problem"] = problem.strip()
    field_justification = field.get("justification")
    if isinstance(field_justification, str) and field_justification.strip():
        entry["field_justification"] = field_justification.strip()
    field_scores = _scores(field)
    if field_scores:
        entry["field_scores"] = field_scores
    return entry


def _snapshot(data_root: Path) -> dict[str, Any]:
    return _load_json(data_root / "submission_snapshot.json")


def _clean_requirements(text: str) -> str:
    """去掉提交包自动生成的表头，只保留教师真正填写的内容。"""
    if not text.strip():
        return ""
    drop = (
        r"^#\s*导师资料提交",
        r"^-\s*提交时间[：:]",
        r"^-\s*姓名[：:]",
        r"^-\s*单位[：:]",
        r"^-\s*联系邮箱[：:]",
        r"^-\s*联系电话[：:]",
        r"^##\s*本次提交说明",
        r"^[（(]\s*无\s*[)）]$",
    )
    kept = []
    for line in text.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if any(re.search(pattern, stripped, flags=re.I) for pattern in drop):
            continue
        kept.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


_INTERNAL_NOTE_HEADING_RE = re.compile(
    r"(?:导师备注|内部备注|维护备注|内部说明|维护说明)", re.I
)
_INTERNAL_NOTE_LINE_RE = re.compile(
    r"仅供维护人员参考|仅供内部参考|内部使用", re.I
)


def _strip_internal_notes(text: str) -> str:
    """删除提交模板中的维护备注，避免把内部联系方式写进报告附件。"""
    lines = str(text or "").replace("\r\n", "\n").splitlines()
    output: list[str] = []
    index = 0
    while index < len(lines):
        heading = re.match(r"^(#{1,6})\s*(.*?)\s*$", lines[index])
        if (
            heading
            and len(heading.group(1)) >= 2
            and _INTERNAL_NOTE_HEADING_RE.search(heading.group(2))
        ):
            level = len(heading.group(1))
            end = index + 1
            while end < len(lines):
                next_heading = re.match(r"^(#{1,6})\s*", lines[end])
                if next_heading and len(next_heading.group(1)) <= level:
                    break
                end += 1
            index = end
            continue
        if _INTERNAL_NOTE_LINE_RE.search(lines[index]):
            index += 1
            continue
        output.append(lines[index])
        index += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(output)).strip()


def _requirements(data_root: Path) -> str:
    try:
        text = (data_root / "teacher_requirements.md").read_text(
            encoding="utf-8", errors="replace"
        ).strip()
    except OSError:
        return ""
    return _clean_requirements(text)


def build_report_payload(
    *,
    teacher: str,
    main_papers: list[dict[str, Any]],
    output_language: str,
    data_root: str | Path,
    contribution: dict[str, Any] | None = None,
    field: dict[str, Any] | None = None,
    undergrad: dict[str, Any] | None = None,
    publication_catalog: dict[str, Any] | None = None,
    bohrium_profile: dict[str, Any] | None = None,
    teacher_requirements: str = "",
    field_evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把工作流结果整理成最终写作模型可直接使用的 JSON 材料。

    ``undergrad`` 仅为向后兼容保留，不再进入报告材料。
    """
    data_root = Path(data_root)
    contribution = contribution or {}
    field = field or {}
    catalog = publication_catalog or {}
    bohrium = bohrium_profile or {}
    snapshot = _snapshot(data_root)
    raw_requirements = (
        teacher_requirements
        or _requirements(data_root)
        or str(snapshot.get("requirements") or "")
    )
    requirements = _clean_requirements(str(raw_requirements))
    profile = normalize_title_text(
        _clean_requirements(str(snapshot.get("profile") or ""))
    )
    affiliation = normalize_title_text(
        snapshot.get("institute")
        or bohrium.get("institution_zh")
        or bohrium.get("institution_en")
        or ""
    )

    contrib_doi, contrib_title = _analysis_maps(contribution)
    field_doi, field_title = _analysis_maps(field)

    catalog_by_doi = {
        str(paper.get("doi") or "").strip().lower(): paper
        for paper in catalog.get("papers") or []
        if isinstance(paper, dict) and str(paper.get("doi") or "").strip()
    }

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_entry(paper: dict[str, Any], representative: bool) -> None:
        title = _paper_title(paper)
        metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
        doi = str(metadata.get("doi") or "").strip().lower()
        key = f"doi:{doi}" if doi else f"title:{_norm(title)}"
        if key in seen:
            return
        seen.add(key)
        contribution_item = _match(contrib_doi, contrib_title, doi, title)
        field_item = _match(field_doi, field_title, doi, title)
        entry = _entry(
            paper,
            contribution_item,
            field_item,
            representative=representative,
        )
        catalog_paper = catalog_by_doi.get(doi)
        if catalog_paper:
            if not entry.get("venue"):
                entry["venue"] = normalize_title_text(catalog_paper.get("venue"))
            if not entry.get("year"):
                entry["year"] = _year(catalog_paper.get("year"))
        if entry.get("title"):
            entries.append(entry)

    for paper in main_papers[:MAX_MAIN_PAPERS]:
        add_entry(paper, True)

    # 公开记录作为广度补充；不重复教师提交清单中的论文。
    public_entries: list[dict[str, Any]] = []
    for paper in catalog.get("papers") or []:
        if not isinstance(paper, dict):
            continue
        title = normalize_title_text(paper.get("title"))
        doi = str(paper.get("doi") or "").strip().lower()
        if not title or is_weak_title(title):
            continue
        key = f"doi:{doi}" if doi else f"title:{_norm(title)}"
        if key in seen:
            continue
        seen.add(key)
        entry = {
            "title": title,
            "venue": normalize_title_text(paper.get("venue")),
            "year": _year(paper.get("year")),
            "doi": str(paper.get("doi") or ""),
            "citation_count": _as_int(paper.get("citation_count")),
            "representative": bool(paper.get("representative")),
            "submitted": False,
            "type": "paper",
            "core_journal": bool(paper.get("core")),
        }
        if entry["title"]:
            public_entries.append(entry)
    public_entries.sort(
        key=lambda item: (item.get("citation_count") or 0, item.get("year") or 0),
        reverse=True,
    )
    entries.extend(public_entries[:MAX_PUBLIC_PAPERS])

    hot_topics = []
    for topic in field.get("hot_topics") or []:
        if not isinstance(topic, dict):
            continue
        name = normalize_title_text(topic.get("topic_name"))
        challenge = normalize_title_text(topic.get("challenge"))
        if name:
            hot_topics.append({"topic_name": name, "challenge": challenge})

    detected_areas: list[str] = []
    for entry in entries:
        area = normalize_title_text(entry.get("research_area"))
        if area and area.lower() not in {value.lower() for value in detected_areas}:
            detected_areas.append(area)
    for topic in hot_topics:
        name = topic["topic_name"]
        if name.lower() not in {value.lower() for value in detected_areas}:
            detected_areas.append(name)

    stats = catalog.get("stats") if isinstance(catalog.get("stats"), dict) else {}
    scholar_profile = {
        "affiliation": affiliation,
        "education": bohrium.get("education") or [],
        "work_experience": bohrium.get("work_experience") or [],
        "research_directions": bohrium.get("research_directions") or [],
        "h_index": _as_int(bohrium.get("h_index")),
        "citation_count": _as_int(bohrium.get("citation_count")),
        "paper_count": _as_int(bohrium.get("paper_count")),
    }

    field_items: list[dict[str, Any]] = []
    for item in field_evidence or []:
        if not isinstance(item, dict):
            continue
        title = normalize_title_text(item.get("title"))
        summary = normalize_title_text(item.get("summary") or item.get("snippet"))
        url = str(item.get("url") or "").strip()
        if not title or not (summary or url):
            continue
        field_items.append(
            {
                "title": title,
                "summary": summary,
                "url": url,
                "doi": str(item.get("doi") or "").strip().lower(),
                "venue": normalize_title_text(item.get("venue")),
                "year": _year(item.get("year")),
                "authors": [
                    str(author).strip()
                    for author in item.get("authors") or []
                    if str(author).strip()
                ][:6],
            }
        )
        if len(field_items) >= MAX_FIELD_REFERENCES:
            break

    def eligible(entry: dict[str, Any]) -> bool:
        return bool(
            entry.get("type") != "other"
            and entry.get("title")
            and not is_weak_title(entry.get("title"))
        )

    submitted_works = [
        entry for entry in entries if entry.get("submitted") and eligible(entry)
    ]
    public_works = [
        entry for entry in entries if not entry.get("submitted") and eligible(entry)
    ]
    representative_works = submitted_works[:MAX_REFERENCE_ITEMS]
    # 教师提交的论文少于 10 篇时，用公开记录中确认属于本人的论文补齐。
    if len(representative_works) < MIN_REPORT_PAPERS:
        selected_ids = {id(entry) for entry in representative_works}
        for entry in public_works:
            if id(entry) in selected_ids:
                continue
            representative_works.append(entry)
            selected_ids.add(id(entry))
            if len(representative_works) >= MIN_REPORT_PAPERS:
                break
    representative_works = representative_works[:MAX_REFERENCE_ITEMS]
    for index, entry in enumerate(representative_works, 1):
        entry["reference_id"] = index

    # 领域调研文献沿用同一套脚注编号，接在教师论文之后。
    next_reference_id = len(representative_works) + 1
    for offset, item in enumerate(field_items):
        item["reference_id"] = next_reference_id + offset

    return {
        "teacher": teacher,
        "language": output_language,
        "affiliation": affiliation,
        "profile": profile,
        "teacher_requirements": requirements[:6000],
        # 完整教师提交原文，仅用于报告末尾附件，不送入写作模型。
        "original_submission": _strip_internal_notes(requirements)[:20000],
        "statistics": {
            "total_publications": _as_int(stats.get("total")) or len(entries),
            "representative_count": _as_int(stats.get("representative"))
            or len(representative_works),
            "external_count": _as_int(stats.get("external")),
            "year_min": stats.get("year_min"),
            "year_max": stats.get("year_max"),
            "h_index": scholar_profile["h_index"],
            "citation_count": scholar_profile["citation_count"],
            "paper_count": scholar_profile["paper_count"],
        },
        "detected_research_areas": detected_areas[:12],
        "hot_topics": hot_topics[:8],
        "field_evidence": field_items,
        "papers": entries,
        "representative_works": representative_works,
        "reference_count": len(representative_works),
        "field_reference_count": len(field_items),
        "total_reference_count": len(representative_works) + len(field_items),
        "scholar_profile": scholar_profile,
    }


def writer_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """构造写作模型输入：删除论文标题、DOI、项目推荐与参考表。

    论文只保留可写作的内容字段和 ``reference_id``，让模型能把论述与
    文末参考文献表中的编号对应起来，而不会看到论文标题。教师姓名保留，
    供正文开头自然介绍。
    """
    data = copy.deepcopy(payload)
    data.pop("representative_works", None)
    data.pop("project_ideas", None)
    data.pop("original_submission", None)
    teacher_name = str(payload.get("teacher") or "")
    data["teacher"] = teacher_name
    data["teacher_display"] = teacher_display_name(
        teacher_name, str(payload.get("language") or "Chinese")
    )
    reference_ids: dict[str, int] = {}
    titles: list[str] = []
    for item in payload.get("representative_works") or []:
        if not isinstance(item, dict):
            continue
        title = normalize_title_text(item.get("title"))
        if title:
            titles.append(title)
        try:
            ref_id = int(item.get("reference_id"))
        except (TypeError, ValueError):
            continue
        doi = str(item.get("doi") or "").strip().lower()
        if doi:
            reference_ids[f"doi:{doi}"] = ref_id
        if title:
            reference_ids[f"title:{_norm(title)}"] = ref_id

    def scrub(value: str) -> str:
        text = str(value or "")
        for title in titles:
            if len(title) >= 10:
                text = re.sub(re.escape(title), "相关研究", text, flags=re.I)
        return text

    data["teacher_requirements"] = scrub(data.get("teacher_requirements") or "")
    data["profile"] = scrub(data.get("profile") or "")
    data["hot_topics"] = [
        {
            "topic_name": item.get("topic_name"),
            "challenge": item.get("challenge"),
        }
        for item in data.get("hot_topics") or []
        if isinstance(item, dict)
    ]

    papers = []
    for item in data.get("papers") or []:
        if not isinstance(item, dict):
            continue
        doi = str(item.get("doi") or "").strip().lower()
        title = _norm(item.get("title"))
        ref_id = reference_ids.get(f"doi:{doi}") if doi else None
        if ref_id is None and title:
            ref_id = reference_ids.get(f"title:{title}")
        clean = {
            key: value
            for key, value in item.items()
            if key
            not in {
                "title",
                "doi",
                "project_idea",
                "undergrad_justification",
                "undergrad_scores",
            }
        }
        clean.pop("reference_id", None)
        if ref_id is not None:
            clean["reference_id"] = ref_id
        clean["has_analysis"] = bool(
            str(clean.get("core_contribution") or "").strip()
            or str(clean.get("identified_problem") or "").strip()
        )
        papers.append(clean)
    data["papers"] = papers
    return data


def renumber_citations(
    text: str, representative_works: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    """按正文首次出现的顺序重排引用编号，并返回对应的参考文献。

    Markdown 脚注的列表序号由定义出现顺序决定，因此删除未引用条目后必须
    同时重排正文上标，否则 ``[^3]`` 可能跳到列表第 2 项。
    """
    order: list[int] = []
    for match in re.findall(r"\[\^(\d+)\]", str(text or "")):
        old_id = int(match)
        if old_id not in order:
            order.append(old_id)
    if not order:
        return text, []

    mapping = {old_id: new_id for new_id, old_id in enumerate(order, 1)}
    renumbered = re.sub(
        r"\[\^(\d+)\]",
        lambda match: (
            f"[^{mapping[int(match.group(1))]}]"
            if int(match.group(1)) in mapping
            else ""
        ),
        str(text or ""),
    )

    by_id: dict[int, dict[str, Any]] = {}
    for entry in representative_works:
        if not isinstance(entry, dict):
            continue
        try:
            ref_id = int(entry.get("reference_id"))
        except (TypeError, ValueError):
            continue
        by_id.setdefault(ref_id, entry)

    ordered: list[dict[str, Any]] = []
    for old_id in order:
        entry = by_id.get(old_id)
        if entry is None:
            continue
        item = copy.deepcopy(entry)
        item["reference_id"] = mapping[old_id]
        ordered.append(item)
    return renumbered, ordered


def _reference_key(entry: dict[str, Any]) -> str:
    """参考文献去重键：优先 DOI，其次规范化标题。"""
    doi = str(entry.get("doi") or "").strip().lower()
    if doi:
        return f"doi:{doi}"
    title = normalize_title_text(entry.get("title"))
    return f"title:{_norm(title)}" if title else ""


def _reference_item(entry: dict[str, Any], language: str) -> str:
    title = normalize_title_text(entry.get("title"))
    if not title:
        return ""
    # 标题来自外部检索时可能含方括号，避免破坏 Markdown 链接语法。
    title = title.replace("[", "(").replace("]", ")")
    venue = normalize_title_text(entry.get("venue"))
    year = entry.get("year")
    doi = str(entry.get("doi") or "").strip()
    url = str(entry.get("url") or "").strip()
    bits = []
    if venue:
        bits.append(f"*{venue}*" if language.lower().startswith(("english", "en")) else venue)
    if year:
        bits.append(str(year))
    suffix = f" ({', '.join(bits)})" if bits else ""
    if doi:
        link = doi if doi.startswith("http") else f"https://doi.org/{doi}"
        return f"**{title}**{suffix}. [DOI]({link})"
    if url:
        label = "Link" if language.lower().startswith(("english", "en")) else "链接"
        return f"**{title}**{suffix}. [{label}]({url})"
    return f"**{title}**{suffix}."


def render_reference_appendix(
    representative_works: list[dict[str, Any]],
    language: str = "Chinese",
    only_ids: set[int] | None = None,
) -> str:
    """生成 Markdown 脚注形式的参考文献表。

    教师论文与领域调研文献共用同一套脚注编号。正文使用 ``[^n]`` 引用，
    Python-Markdown 的 footnotes 扩展会渲染为上标编号，点击后跳到文末
    对应条目。``only_ids`` 可限定为正文实际引用的编号，使参考表与上标
    一一对应。
    """
    english = str(language or "").lower().startswith(("english", "en"))
    seen: set[str] = set()
    items: list[tuple[int, dict[str, Any]]] = []
    for index, entry in enumerate(representative_works, 1):
        if not isinstance(entry, dict):
            continue
        title = normalize_title_text(entry.get("title"))
        if not title:
            continue
        key = _reference_key(entry)
        if key in seen:
            continue
        seen.add(key)
        ref_id = entry.get("reference_id")
        try:
            ref_id = int(ref_id) if ref_id is not None else index
        except (TypeError, ValueError):
            ref_id = index
        if only_ids is not None and ref_id not in only_ids:
            continue
        items.append((ref_id, entry))
    items = items[:MAX_REFERENCE_ITEMS + MAX_FIELD_REFERENCES]
    if not items:
        return ""
    heading = "## References" if english else "## 参考文献"
    lines = [heading, ""]
    for ref_id, entry in items:
        line = _reference_item(entry, language)
        if line:
            lines.append(f"[^{ref_id}]: {line}")
    return "\n".join(lines).strip()


def include_uncited_references(
    cited_works: list[dict[str, Any]],
    extras: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把正文未引用但需要展示的文献追加到脚注表。

    Markdown 会渲染未在正文出现的脚注定义，因此领域调研文献即使没有被
    模型点名引用，也会保留在文末注释中，编号接在已引用条目之后。
    """
    result = list(cited_works)
    seen = {_reference_key(item) for item in result if isinstance(item, dict)}
    next_id = max(
        (
            int(item.get("reference_id"))
            for item in result
            if isinstance(item, dict) and str(item.get("reference_id") or "").isdigit()
        ),
        default=0,
    ) + 1
    for item in extras or []:
        if not isinstance(item, dict):
            continue
        key = _reference_key(item)
        if not key or key in seen:
            continue
        clone = dict(item)
        clone["reference_id"] = next_id
        next_id += 1
        result.append(clone)
        seen.add(key)
    return result


def _strip_model_reference_section(content: str) -> str:
    return re.split(
        r"\n##+\s*(?:参考文献|参考资料|代表性论文|references)\s*\n",
        content,
        maxsplit=1,
        flags=re.I,
    )[0]


def _strip_undergrad_section(content: str) -> str:
    lines = content.splitlines()
    output: list[str] = []
    skipping = False
    for line in lines:
        if re.match(r"^##+\s*", line):
            heading = line.lstrip("#").strip().lower()
            if re.search(r"本科|项目建议|项目推荐|undergraduate|project", heading):
                skipping = True
                continue
            skipping = False
        if skipping:
            continue
        output.append(line)
    return "\n".join(output).strip()


_UNFINISHED_HEADING_RE = re.compile(
    r"^(?:"
    r".*(?:尚待|待解|待回答|待解决|待完成|未完成|没完成|尚未完成|开放问题|遗留问题|局限|不足|下一步).*"
    r"|(?:未来|后续)(?:的)?(?:工作|方向|研究|计划|问题|展望).*"
    r"|(?:研究)?展望|不足与展望"
    r"|open (?:questions?|issues?)|future (?:work|directions?|research|plans?)"
    r"|remaining (?:limitations?|questions?|work)|outstanding questions?"
    r"|unfinished work|work in progress|next steps|limitations?"
    r")$",
    re.I,
)


_PROTECTED_SECTION_RE = re.compile(
    r"领域前沿|热点问题|field frontiers?|hot topics?", re.I
)


def _is_protected_section_heading(heading: str) -> bool:
    """“领域前沿与热点问题”允许讨论领域级开放问题，不做未完成过滤。"""
    return bool(_PROTECTED_SECTION_RE.search(heading))


def _strip_unfinished_sections(content: str) -> str:
    """删除教师未完成工作类章节；“领域前沿与热点问题”章节除外。"""
    lines = content.splitlines()
    output: list[str] = []
    skipping_level: int | None = None
    protected_level: int | None = None
    for line in lines:
        match = re.match(r"^(#+)\s*(.*?)\s*$", line)
        if match:
            level = len(match.group(1))
            heading = match.group(2).strip()
            if skipping_level is not None and level <= skipping_level:
                skipping_level = None
            if protected_level is not None and level <= protected_level:
                protected_level = None
            if protected_level is not None:
                output.append(line)
                continue
            if (
                skipping_level is None
                and level >= 2
                and _is_protected_section_heading(heading)
            ):
                protected_level = level
                output.append(line)
                continue
            if (
                skipping_level is None
                and level >= 2
                and _UNFINISHED_HEADING_RE.match(heading)
            ):
                skipping_level = level
                continue
        if skipping_level is not None:
            continue
        output.append(line)
    return "\n".join(output).strip()


_UNFINISHED_SENTENCE_RE = re.compile(
    r"未完成的工作|没完成的工作|尚未完成的工作|待完成的工作|未完成|没完成|尚未完成|还未完成"
    r"|后续工作|后续计划|未来工作|未来计划|未来研究方向|未来方向|下一步工作|下一步计划"
    r"|仍需|尚需|有待|尚待"
    r"|future work|future directions?|future plans?|open questions?|next steps?"
    r"|remaining work|work in progress|unfinished",
    re.I,
)
_SENTENCE_RE = re.compile(
    r"[^。！？!?\n]+?(?:"
    r"[。！？!?](?:\s*\[\^\d+\])*"
    r"|\.(?=\s|$)(?:\s*\[\^\d+\])*"
    r"|$"
    r")"
)


def _strip_unfinished_sentences(content: str) -> str:
    """按句删除“未完成 / 仍需 / 有待”等表述，保留已完成工作的叙述。

    “领域前沿与热点问题”章节允许讨论领域级开放问题，因此整节跳过该过滤。
    """
    lines: list[str] = []
    protected_level: int | None = None
    for line in content.splitlines():
        heading = re.match(r"^(#+)\s*(.*?)\s*$", line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            if protected_level is not None and level <= protected_level:
                protected_level = None
            if (
                protected_level is None
                and level >= 2
                and _is_protected_section_heading(title)
            ):
                protected_level = level
            lines.append(line)
            continue
        if protected_level is not None:
            lines.append(line)
            continue
        stripped = line.lstrip()
        if (
            not stripped
            or stripped.startswith("#")
            or re.match(r"^\[\^\d+\]:", stripped)
        ):
            lines.append(line)
            continue
        chunks = _SENTENCE_RE.findall(line)
        if not chunks:
            lines.append(line)
            continue
        lines.append(
            "".join(
                chunk
                for chunk in chunks
                if not _UNFINISHED_SENTENCE_RE.search(chunk)
            )
        )
    return "\n".join(lines).strip()


# 这些句子描述的是“模型看到了什么材料 / 材料里缺什么”，而不是教师的研究内容。
# 它们来自分析阶段对元数据不足的自我说明，必须从最终成稿中剔除。
_META_DISCOURSE_RE = re.compile(
    r"(?:"
    r"所提供|所列|所提交|提交论文|提交的(?:论文|材料|资料)|教师提供的|上述(?:材料|资料)"
    r"|现有(?:资料|材料)|论文元数据|公开学者资料|公开(?:资料|摘要)"
    r"|论文(?:摘要|题目|元数据|列表)|题目|以论文题目|标记为(?:代表性|重要)"
    r"|代表性论文|提交的[^。！？]{0,12}论文"
    r"|OpenAlex|元数据|本页|非官方(?:介绍|页面|学术简介|简介)"
    r"|欢迎来到这页|这些条目|仅有发表信息"
    r"|据(?:所提供|现有资料)|这里需要区分"
    r"|(?:公开|论文)?记录(?:显示|表明|包括|中(?:还|只|有)|统计|见于)"
    r"|(?:资料|材料|信息|元数据|记录|证据)[^。！？]{0,16}(?:不足以|无法|不能)"
    r"|(?:不足以|无法|不能)[^。！？]{0,16}(?:说明|判断|推断|概括)"
    r"[^。！？]{0,12}(?:其|具体|研究|内容|发表信息)"
    r")"
    r"|\b(?:provided|supplied|available|listed|submitted)\s+"
    r"(?:materials?|metadata|information|records?|papers?|articles?|descriptions?|analys[ie]s|abstracts?)\b"
    r"|\bpublic(?:ly)?\s+(?:available\s+)?(?:abstracts?|records?|information)\b"
    r"|\bpaper titles?\b|\brepresentative papers?\b|\bpaper list\b"
    r"|\bsubmitted\s+[^.!?\n]{0,20}\bpapers?\b"
    r"|\b(?:does not|doesn't|did not|do not)\s+"
    r"(?:specify|provide|describe|establish|offer)\b"
    r"|\b(?:insufficient|limited)\s+(?:information|metadata|details?)\b"
    r"|\bcannot be (?:inferred|determined|established|assessed)\b"
    r"|\bthe\s+(?:paper|article)'?s?\s+(?:title|metadata)\b"
    r"|\bthe title (?:suggests|indicates|shows)\b",
    re.I,
)


def strip_meta_discourse(text: str) -> str:
    """删除描写材料缺口或写作过程的句子，只保留研究内容本身。"""
    lines: list[str] = []
    for line in str(text or "").splitlines():
        stripped = line.lstrip()
        if (
            not stripped
            or stripped.startswith("#")
            or re.match(r"^\[\^\d+\]:", stripped)
        ):
            lines.append(line)
            continue
        chunks = _SENTENCE_RE.findall(line)
        if not chunks:
            lines.append(line)
            continue
        kept = "".join(
            chunk for chunk in chunks if not _META_DISCOURSE_RE.search(chunk)
        )
        cleaned = re.sub(r"[ \t]{2,}", " ", kept).strip()
        indent = line[: len(line) - len(stripped)]
        lines.append(indent + cleaned if cleaned else "")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_TEACHER_REF = r"(?:该老师|该教师|该导师|该教授|这位老师|这位导师|这位教师)"
_TEACHER_OPENING_RE = re.compile(
    rf"^(?:{_TEACHER_REF}|研究者|导师|课题组|团队|研究组|研究团队"
    r"|the (?:teacher|researcher|professor|author|group))",
    re.I,
)


_TEACHER_MESSAGE_HEADING_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.．]\s*)?(?:三[、.．]\s*)?"
    r"(?:教授寄语|导师寄语|寄语|message to students?|a message to students?)$",
    re.I,
)
_PLACEHOLDER_MESSAGE_RE = re.compile(
    r"^(?:无|暂无|未提供|没有|未提供相关内容|教师未提供.*|none|n/?a|—|-|（无）|\(none\))$",
    re.I,
)


def _strip_empty_teacher_message_section(content: str) -> str:
    """删除没有实际内容的“教授寄语”章节，避免留下空标题。"""
    lines = content.splitlines()
    output: list[str] = []
    index = 0
    while index < len(lines):
        heading = re.match(r"^(#+)\s*(.*?)\s*$", lines[index])
        if (
            heading
            and len(heading.group(1)) >= 2
            and _TEACHER_MESSAGE_HEADING_RE.match(heading.group(2).strip())
        ):
            level = len(heading.group(1))
            end = index + 1
            while end < len(lines):
                next_heading = re.match(r"^(#+)\s*", lines[end])
                if next_heading and len(next_heading.group(1)) >= level:
                    break
                end += 1
            body = "\n".join(lines[index + 1 : end]).strip()
            plain = re.sub(r"^[\s>*_`#-]+|[\s*_`]+$", "", body).strip()
            if not plain or _PLACEHOLDER_MESSAGE_RE.match(plain):
                index = end
                continue
            output.extend(lines[index:end])
            index = end
            continue
        output.append(lines[index])
        index += 1
    return "\n".join(output).strip()


def _ensure_teacher_opening(
    content: str, *, teacher: str, language: str
) -> str:
    """确保正文第一段自然以“姓名 + 敬称”介绍教师。"""
    name = str(teacher or "").strip()
    if not name:
        return content
    display = teacher_display_name(name, language)
    lines = content.splitlines()
    heading = next(
        (line[2:].strip() for line in lines if line.startswith("# ")), ""
    )
    first_index = next(
        (
            index
            for index, line in enumerate(lines)
            if line.strip() and not line.startswith("#")
        ),
        None,
    )
    if first_index is None:
        return content

    line = lines[first_index].strip()
    new = line
    if new.startswith(name):
        new = re.sub(
            rf"^{re.escape(name)}(?:教授|老师|研究员|先生|女士|院士)?",
            display,
            new,
            count=1,
        )
    if new == line and _TEACHER_OPENING_RE.match(new):
        new = _TEACHER_OPENING_RE.sub(display, new, count=1)
    english = _is_english_language(language)
    if new == line and not english and re.match(r"^(?:相关)?研究", new):
        new = f"{display}的{new}"
    elif new == line and not english and new.startswith("在"):
        new = display + new
    if new == line and display not in new:
        if english:
            intro = (
                f"{display} works on {heading}."
                if heading
                else f"{display} conducts academic research."
            )
        else:
            intro = (
                f"{display}的研究围绕{heading}展开。"
                if heading
                else f"{display}从事学术研究。"
            )
        new = intro + ("\n\n" + new if new else "")

    lines[first_index] = new
    return "\n".join(lines).strip()


def clean_report_output(
    text: str,
    *,
    teacher: str,
    language: str,
    requirements: str = "",
    titles: list[str] | None = None,
    reference_count: int = 0,
) -> str:
    """清理模型输出：去代码围栏、删除项目推荐与自建参考表，规范开头与教师敬称。"""
    content = str(text or "").strip()
    fenced = re.search(r"```(?:markdown)?\s*([\s\S]*?)\s*```", content)
    if fenced:
        content = fenced.group(1).strip()
    lines = content.splitlines()
    start = 0
    for index, line in enumerate(lines):
        if line.strip().startswith("# "):
            start = index
            break
    content = "\n".join(lines[start:]).strip()
    content = _strip_model_reference_section(content)
    content = _strip_undergrad_section(content)
    content = _strip_unfinished_sections(content)
    content = _strip_unfinished_sentences(content)
    content = strip_meta_discourse(content)
    content = _strip_empty_teacher_message_section(content)
    content = re.sub(r"[；;]\s*$", "。", content, flags=re.M)
    content = re.sub(r"^\[\^\d+\]:.*$", "", content, flags=re.M)

    for title in titles or []:
        clean_title = normalize_title_text(title)
        if len(clean_title) >= 10:
            content = re.sub(
                re.escape(clean_title), "相关研究", content, flags=re.I
            )
    content = _ensure_teacher_opening(
        content, teacher=str(teacher or ""), language=language
    )
    # 正文再次提到教师时同样使用“姓名 + 敬称”，不留下裸姓名。
    content = add_teacher_honorific(
        content, str(teacher or ""), language
    )

    if not content.startswith("# "):
        content = (
            "# 导师学术研究概况"
            if not str(language).lower().startswith(("english", "en"))
            else "# Academic Research Overview"
        ) + "\n\n" + content
    else:
        first, _, rest = content.partition("\n")
        if "该教师" in first:
            first = first.replace("该教师", "导师")
            content = first + ("\n" + rest if rest else "")

    if reference_count > 0:
        content = re.sub(
            r"\[\^(\d+)\]",
            lambda match: match.group(0)
            if 1 <= int(match.group(1)) <= reference_count
            else "",
            content,
        )
    content = re.sub(r"\n{3,}", "\n\n", content).strip()
    return content


def _citation_suffix(entries: list[dict[str, Any]], limit: int = 2) -> str:
    ids = []
    for entry in entries:
        try:
            ref_id = int(entry.get("reference_id"))
        except (TypeError, ValueError):
            continue
        if ref_id not in ids:
            ids.append(ref_id)
        if len(ids) >= limit:
            break
    return "".join(f"[^{ref_id}]" for ref_id in ids)


_MESSAGE_HEADING_SEARCH_RE = re.compile(
    r"(?:导师寄语|教授寄语|寄语|message to students?|a message to students?)",
    re.I,
)


def _looks_like_student_message(text: str) -> bool:
    """判断段落是否在直接面向学生说话，避免把个人简介误当寄语。"""
    value = str(text or "")
    patterns = (
        r"(?:欢迎|诚邀|邀请)[^。！？\n]{0,80}(?:加入|报考|联系|申请|同学|本科生|研究生)",
        r"招生|招收",
        r"(?:本科生|研究生|同学们|同学)[^。！？\n]{0,80}(?:加入|课题组|感兴趣|欢迎|联系)",
        r"(?:希望|期待)[^。！？\n]{0,40}(?:你|同学|本科生|研究生)"
        r"[^。！？\n]{0,100}(?:加入|课题组|兴趣|好奇|实验|学习|探索)",
    )
    return any(re.search(pattern, value) for pattern in patterns)


def _explicit_teacher_message(text: str) -> str:
    """优先从“导师寄语”章节原样取出正文；没有该章节时返回空。"""
    lines = str(text or "").replace("\r\n", "\n").splitlines()
    for index, line in enumerate(lines):
        heading = re.match(r"^(#{1,6})\s*(.*?)\s*$", line)
        if (
            not heading
            or len(heading.group(1)) < 2
            or not _MESSAGE_HEADING_SEARCH_RE.search(heading.group(2))
        ):
            continue
        level = len(heading.group(1))
        end = index + 1
        while end < len(lines):
            next_heading = re.match(r"^(#{1,6})\s*", lines[end])
            if next_heading and len(next_heading.group(1)) <= level:
                break
            end += 1
        body = "\n".join(lines[index + 1 : end]).strip()
        if body and not _PLACEHOLDER_MESSAGE_RE.match(body):
            return body
    return ""


def extract_teacher_message(*texts: str) -> str:
    """直接复制教师提交的寄语/说明段落，不做改写。

    优先取显式的“导师寄语 / 教授寄语”章节；没有时退回最后一个面向学生的
    段落。与旧实现不同，不再把所有含关键词的段落拼接起来，避免混入个人
    简介或研究方向。
    """
    for text in texts:
        message = _explicit_teacher_message(text)
        if message:
            return message
    for text in texts:
        blocks = [
            block.strip()
            for block in re.split(r"\n\s*\n", str(text or ""))
            if block.strip()
        ]
        candidates = [
            block for block in blocks if _looks_like_student_message(block)
        ]
        if candidates:
            return candidates[-1]
    return ""


def strip_teacher_message_section(content: str) -> str:
    """删除报告中任何“教授寄语”章节，由系统统一追加教师原文。"""
    lines = str(content or "").splitlines()
    output: list[str] = []
    index = 0
    while index < len(lines):
        heading = re.match(r"^(#+)\s*(.*?)\s*$", lines[index])
        if (
            heading
            and len(heading.group(1)) >= 2
            and _MESSAGE_HEADING_SEARCH_RE.search(heading.group(2))
        ):
            level = len(heading.group(1))
            end = index + 1
            while end < len(lines):
                next_heading = re.match(r"^(#+)\s*", lines[end])
                if next_heading and len(next_heading.group(1)) <= level:
                    break
                end += 1
            index = end
            continue
        output.append(lines[index])
        index += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(output)).strip()


def _meaningful_original(text: str) -> bool:
    plain = re.sub(r"^#{1,6}\s*", "", str(text or ""), flags=re.M)
    plain = re.sub(r"\s+", "", plain)
    return len(plain) >= 10 and plain not in ("初次建立", "无", "暂无", "未提供")


def finalize_report_with_teacher_text(
    report: str, payload: dict[str, Any], language: str = "Chinese"
) -> str:
    """用教师原文替换通用寄语，并在报告末尾追加提交原文附件。"""
    english = _is_english_language(language)
    content = strip_teacher_message_section(report)
    message = extract_teacher_message(
        str(payload.get("teacher_requirements") or ""),
        str(payload.get("profile") or ""),
    )
    if message:
        heading = "## 3. Message to Students" if english else "## 三、教授寄语"
        message_block = f"{heading}\n\n{message}"
        # 教授寄语属于正文，应放在参考文献之前、原文附件之前。
        reference_heading = re.search(
            r"^##\s*(?:参考文献|References)",
            content,
            flags=re.I | re.M,
        )
        if reference_heading:
            content = (
                content[: reference_heading.start()].rstrip()
                + "\n\n"
                + message_block
                + "\n\n"
                + content[reference_heading.start() :].lstrip()
            )
        else:
            content = content.rstrip() + "\n\n" + message_block

    original = _strip_internal_notes(
        str(
            payload.get("original_submission")
            or payload.get("teacher_requirements")
            or ""
        )
    ).strip()
    if _meaningful_original(original):
        heading = (
            "## Appendix: Teacher Submission"
            if english
            else "## 附录：教师提交原文"
        )
        content = (
            content.rstrip()
            + f"\n\n---\n\n{heading}\n\n{original}\n"
        )
    return content.strip() + "\n"


def build_fallback_report(
    payload: dict[str, Any], language: str = "Chinese"
) -> str:
    """在模型不可用时生成一份符合官方报告约束的确定性报告。

    只使用研究方向、教师要求和已分配引用编号的论文；不包含论文标题、
    作者、DOI 或任何本研项目推荐，开头使用教师姓名和敬称。
    """
    teacher_name = str(payload.get("teacher") or "").strip()
    display = teacher_display_name(teacher_name, language)
    english = str(language or "").lower().startswith(("english", "en"))
    areas = [
        normalize_title_text(item)
        for item in payload.get("detected_research_areas") or []
        if normalize_title_text(item)
    ][:4]
    topics = [
        normalize_title_text(item.get("topic_name"))
        for item in payload.get("hot_topics") or []
        if isinstance(item, dict) and normalize_title_text(item.get("topic_name"))
    ][:4]
    if not areas:
        areas = topics
    area_text = "、".join(areas) if areas else ("相关研究方向" if not english else "related research areas")
    entries = [
        item
        for item in payload.get("papers") or []
        if isinstance(item, dict) and item.get("reference_id")
    ]
    field_entries = [
        item
        for item in payload.get("field_evidence") or []
        if isinstance(item, dict) and item.get("reference_id")
    ]
    field_citations = _citation_suffix(field_entries)

    topic_items = []
    for item in payload.get("hot_topics") or []:
        if not isinstance(item, dict):
            continue
        name = normalize_title_text(item.get("topic_name"))
        challenge = normalize_title_text(item.get("challenge"))
        if name:
            topic_items.append({"name": name, "challenge": challenge})
    topic_items = topic_items[:6]
    message = extract_teacher_message(
        str(payload.get("teacher_requirements") or ""),
        str(payload.get("profile") or ""),
    )

    if english:
        title = "Academic Profile Report"
        first = _citation_suffix(entries)
        intro = (
            f"{display} works on {area_text}."
            if teacher_name
            else f"The documented work focuses on {area_text}."
        ) + (
            " The introduction below is based on the submitted research directions, "
            "paper records, and public academic information"
            f"{first}."
        )
        methods = (
            "The published record shows a focus on well-defined research questions, "
            "reproducible measurements or calculations, and comparison with existing "
            "results. Work in these areas typically combines model building, data "
            "analysis, and validation against independent evidence"
            + _citation_suffix(entries[1:] or entries)
            + "."
        )
        if topic_items:
            frontier = (
                "Combining the public publication record with the field analysis, "
                "the active questions include:\n\n"
                + "\n".join(
                    f"- **{item['name']}**"
                    + (f": {item['challenge']}" if item["challenge"] else "")
                    for item in topic_items
                )
            )
        else:
            frontier = (
                f"The public record shows active work around {area_text}; comparisons "
                "across systems, the scope of measurement and modelling methods, and "
                "tests under new conditions remain active research directions."
            )
        if field_citations:
            frontier += (
                "\n\nRecent field literature also discusses these questions"
                f"{field_citations}."
            )
        body = [
            f"# {title}",
            "",
            "## 1. Core Research Contributions",
            "",
            intro,
            "",
            methods,
            "",
            "## 2. Field Frontiers and Hot Topics",
            "",
            frontier,
        ]
        if message:
            body += ["", "## 3. Message to Students", "", message]
    else:
        title = "导师学术画像报告"
        intro = (
            (
                f"{display}的研究工作主要围绕{area_text}展开。"
                if teacher_name
                else f"研究工作主要围绕{area_text}展开。"
            )
            + "以下内容依据提交材料中的"
            "研究方向、论文记录与公开学术信息整理。"
        )
        first = _citation_suffix(entries)
        if first:
            intro += first
        direction = (
            "课题组围绕上述方向开展研究，通常从具体问题出发，把理论模型、"
            "实验测量或数据分析结合起来，并通过可重复的结果检验判断。"
            + _citation_suffix(entries[1:] or entries)
        )
        methods = (
            "从论文记录看，相关工作重视问题定义、数据质量和结果的可检验性。"
            "常见做法包括建立简化模型、比较不同条件下的测量或计算结果，以及"
            "评估误差和背景影响。"
            + _citation_suffix(entries[2:] or entries)
        )
        if topic_items:
            frontier = (
                "结合公开论文记录与领域分析，当前受到关注的问题包括：\n\n"
                + "\n".join(
                    f"- **{item['name']}**"
                    + (f"：{item['challenge']}" if item["challenge"] else "")
                    for item in topic_items
                )
            )
        else:
            frontier = (
                f"公开论文记录显示，相关领域的研究围绕{area_text}持续展开；"
                "不同体系之间的比较、测量与建模方法的适用范围，以及新条件下的"
                "检验，仍是活跃的研究方向。"
            )
        if field_citations:
            frontier += (
                "\n\n近期领域文献也围绕这些问题展开讨论"
                f"{field_citations}。"
            )
        body = [
            f"# {title}",
            "",
            "## 一、核心研究贡献",
            "",
            intro,
            "",
            direction,
            "",
            methods,
            "",
            "## 二、领域前沿与热点问题",
            "",
            frontier,
        ]
        if message:
            body += ["", "## 三、教授寄语", "", message]
    return clean_report_output(
        "\n".join(body),
        teacher=str(payload.get("teacher") or ""),
        language=language,
        titles=[
            normalize_title_text(item.get("title"))
            for item in (
                list(payload.get("representative_works") or [])
                + list(payload.get("field_evidence") or [])
            )
            if isinstance(item, dict) and normalize_title_text(item.get("title"))
        ],
        reference_count=int(
            payload.get("total_reference_count")
            or payload.get("reference_count")
            or 0
        ),
    )


def citation_ids(text: str) -> set[int]:
    return {
        int(match)
        for match in re.findall(r"\[\^(\d+)\]", str(text or ""))
    }


def citation_count(text: str) -> int:
    return len(re.findall(r"\[\^\d+\]", str(text or "")))
