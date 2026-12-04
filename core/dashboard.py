"""生成自包含的可视化 HTML Dashboard。

数据来源（均在本地产出，不发起网络请求）：

- ``data/<teacher>/metadata_items.json``：教师提交的论文、年份、期刊、DOI、核心标记
- ``data/<teacher>/publication_catalog.json``：公开学术记录（OpenAlex / Crossref /
  Semantic Scholar / ORCID / Bohrium），用于“全部论文”统计；教师提交清单中的论文标记为
  “重要代表作”
- ``data/<teacher>/bohrium_profile.json``：Bohrium 公开学者档案（单位、引用、
  h-index、研究方向、教育/工作经历）
- ``data/<teacher>/teacher_requirements.md``：课题组定位与招生期望
- ``log/<teacher>_contribution_output.json``：研究方向与逐篇贡献
- ``log/<teacher>_field_problems_output.json``：热点问题与论文四维评分
- ``data/<teacher>/dashboard_i18n.json``：报告流程生成的叙述字段翻译（可选；
  存在时覆盖日志中的英文内容，使 Dashboard 与报告语言一致）
- ``output/<teacher>_final_report.md``：完整报告链接

输出为单个 ``output/<teacher>_dashboard.html``，样式与图形全部内联，
不依赖外部字体、脚本或 CDN，可直接分享或离线打开。
"""
from __future__ import annotations

import html
import json
import math
import re
import webbrowser
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .report_writer import strip_meta_discourse

_ACCENTS = ("#3056d3", "#0e9f8a", "#e08b2d", "#7c5cd6", "#d4547a")

# 报告流程末尾写入的 Dashboard 翻译文件；Dashboard 构建时优先使用其中
# 的中文叙述字段，静态标签本身已经是中文。
DASHBOARD_I18N_FILENAME = "dashboard_i18n.json"

_CSS = """
:root {
  --ink: #14203a;
  --muted: #64708a;
  --line: #e4e9f2;
  --bg: #f4f6fb;
  --card: #ffffff;
  --accent: #3056d3;
  --accent-2: #0e9f8a;
  --warm: #e08b2d;
  --radius: 18px;
  --shadow: 0 10px 30px rgba(20, 32, 58, .07);
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif;
  line-height: 1.65; -webkit-font-smoothing: antialiased;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.hero {
  background: radial-gradient(1200px 400px at 15% -10%, #2c4bb3 0%, transparent 60%),
              radial-gradient(900px 380px at 88% 0%, #0e9f8a 0%, transparent 52%),
              linear-gradient(135deg, #0f172a 0%, #172554 100%);
  color: #fff; padding: 56px clamp(20px, 6vw, 76px) 46px;
}
.eyebrow {
  font-size: 12px; letter-spacing: .22em; text-transform: uppercase;
  color: #9fb4ef; font-weight: 700;
}
.hero h1 { margin: 10px 0 6px; font-size: clamp(32px, 5vw, 52px); line-height: 1.15; }
.hero h1 span {
  display: block; margin-top: 6px; font-size: clamp(15px, 1.8vw, 20px);
  font-weight: 500; color: #c8d6ff; letter-spacing: .08em;
}
.hero-meta { display: flex; flex-wrap: wrap; gap: 10px 22px; margin-top: 18px; color: #dbe4ff; font-size: 14px; }
.hero-meta b { color: #fff; font-weight: 600; }
.hero-actions { margin-top: 24px; display: flex; gap: 12px; flex-wrap: wrap; }
.btn {
  display: inline-flex; align-items: center; gap: 8px; padding: 10px 18px;
  border-radius: 999px; background: #fff; color: #172554; font-weight: 700; font-size: 14px;
  box-shadow: 0 8px 22px rgba(0, 0, 0, .18);
}
.btn.ghost { background: rgba(255,255,255,.12); color: #fff; box-shadow: none; border: 1px solid rgba(255,255,255,.28); }
main { max-width: 1240px; margin: 0 auto; padding: 30px clamp(16px, 4vw, 34px) 60px; }
section { margin-top: 30px; }
.section-head { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; margin-bottom: 14px; }
.section-head h2 { margin: 0; font-size: 22px; letter-spacing: .01em; }
.section-head .hint { color: var(--muted); font-size: 13px; }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 14px; margin-top: 0; }
.kpi {
  background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
  padding: 18px 18px 16px; box-shadow: var(--shadow);
}
.kpi .value { font-size: 28px; font-weight: 800; line-height: 1.1; letter-spacing: -.02em; white-space: nowrap; }
.kpi .label { margin-top: 6px; color: var(--muted); font-size: 13px; }
.kpi .accent { height: 4px; width: 34px; border-radius: 99px; margin-bottom: 12px; background: var(--accent); }
.grid { display: grid; gap: 16px; }
.two { grid-template-columns: 1.35fr .9fr; }
.split { grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); align-items: start; }
.summary-note {
  margin: 0 0 16px; padding: 13px 16px; border-radius: 12px;
  background: #f4f7ff; color: #33405c; font-size: 13.5px;
}
.card {
  background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
  padding: 20px 22px; box-shadow: var(--shadow);
}
.card h3 { margin: 0 0 4px; font-size: 17px; }
.card .sub { color: var(--muted); font-size: 13px; margin-bottom: 16px; }
.year-chart { display: flex; align-items: flex-end; gap: clamp(6px, 1.4vw, 16px); height: 190px; padding: 8px 4px 0; }
.year-col { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: flex-end; height: 100%; min-width: 0; }
.year-count { font-size: 12px; color: var(--muted); margin-bottom: 5px; font-weight: 700; }
.year-bar {
  width: 100%; max-width: 46px; border-radius: 8px 8px 4px 4px;
  display: flex; flex-direction: column; gap: 2px; overflow: hidden;
  min-height: 3px; transition: filter .15s ease;
}
.year-seg { width: 100%; min-height: 2px; border-radius: 4px; }
.year-seg.rep { background: linear-gradient(180deg, #5b7cf0 0%, #3056d3 100%); }
.year-seg.ext { background: linear-gradient(180deg, #3cc7b0 0%, #0e9f8a 100%); }
.year-col:hover .year-bar { filter: brightness(1.08); }
.year-label { font-size: 12px; color: var(--muted); margin-top: 8px; white-space: nowrap; }
.year-legend { display: flex; flex-wrap: wrap; gap: 8px 18px; margin-top: 12px; color: var(--muted); font-size: 12.5px; }
.year-legend span { display: inline-flex; align-items: center; gap: 7px; }
.year-legend i { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
.year-legend i.rep { background: #3056d3; }
.year-legend i.ext { background: #0e9f8a; }
.venue-row { display: grid; grid-template-columns: minmax(90px, 34%) 1fr 34px; align-items: center; gap: 10px; margin: 11px 0; font-size: 13px; }
.venue-name { color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.venue-track { display: block; height: 9px; border-radius: 99px; background: #eef1f8; overflow: hidden; }
.venue-fill { display: block; height: 100%; border-radius: 99px; background: linear-gradient(90deg, #0e9f8a, #3cc7b0); }
.venue-count { text-align: right; color: var(--muted); font-weight: 700; }
.donut-wrap { display: flex; align-items: center; gap: 22px; }
.donut {
  --pct: 0; width: 132px; height: 132px; border-radius: 50%; flex: 0 0 auto;
  background: conic-gradient(var(--accent) calc(var(--pct) * 1%), #d9f2ec 0);
  display: grid; place-items: center; position: relative;
}
.donut::after { content: ""; position: absolute; inset: 14px; background: #fff; border-radius: 50%; }
.donut .hole { position: relative; z-index: 1; text-align: center; }
.donut .hole b { display: block; font-size: 24px; line-height: 1.1; }
.donut .hole span { color: var(--muted); font-size: 11px; }
.legend { font-size: 13px; color: var(--muted); }
.legend span { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 7px; }
.legend p { margin: 6px 0; }
.direction, .topic {
  border: 1px solid var(--line); border-radius: 14px; padding: 16px 18px; background: #fbfcff;
}
.direction + .direction, .topic + .topic { margin-top: 12px; }
.direction h4, .topic h4 { margin: 0 0 6px; font-size: 15px; }
.direction p, .topic p { margin: 0; color: #33405c; font-size: 14px; }
.tag {
  display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 11px;
  font-weight: 700; letter-spacing: .03em; background: #eef2ff; color: #3353c7;
}
.tag.green { background: #e6f7f3; color: #0b7f6f; }
.tag.warm { background: #fdf1e2; color: #a46210; }
.tag.blue { background: #eef2ff; color: #3353c7; }
.related { margin-top: 9px; font-size: 12.5px; color: var(--muted); }
.related a { color: #3353c7; }
.papers { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 14px; }
.paper-card {
  border: 1px solid var(--line); border-radius: 14px; padding: 16px; background: #fbfcff;
  display: flex; flex-direction: column; gap: 8px;
}
.paper-card .rank { font-size: 11px; font-weight: 800; color: var(--accent); letter-spacing: .08em; }
.paper-card h4 { margin: 0; font-size: 14px; line-height: 1.45; min-height: 40px; }
.paper-card .score { font-size: 13px; color: var(--muted); }
.paper-card .score b { color: var(--ink); font-size: 18px; }
.radar { display: grid; place-items: center; }
.radar svg { width: 100%; max-width: 200px; height: auto; }
.bars { display: grid; gap: 7px; margin-top: 4px; }
.mini-bar { display: grid; grid-template-columns: 64px 1fr 30px; gap: 8px; align-items: center; font-size: 11.5px; color: var(--muted); }
.mini-track { display: block; height: 6px; border-radius: 99px; background: #e9eef8; overflow: hidden; }
.mini-fill { display: block; height: 100%; border-radius: 99px; background: var(--accent); }
.req {
  border-left: 4px solid var(--accent); background: #f7f9ff; border-radius: 0 14px 14px 0;
  padding: 16px 20px; color: #2b3854; font-size: 14px; white-space: pre-line;
}
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
th, td { text-align: left; padding: 11px 12px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .05em; }
tbody tr:hover { background: #f8faff; }
.empty { color: var(--muted); font-size: 14px; padding: 18px 0; }
footer { max-width: 1240px; margin: 0 auto; padding: 0 34px 46px; color: var(--muted); font-size: 12.5px; }
@media (max-width: 860px) {
  .two { grid-template-columns: 1fr; }
  .hero { padding-top: 42px; }
}
@media print {
  body { background: #fff; }
  .hero { color: #111; background: #fff; border-bottom: 2px solid #111; }
  .hero h1 span, .hero-meta, .eyebrow { color: #333; }
  .btn { display: none; }
  .card, .kpi { box-shadow: none; break-inside: avoid; }
}

/* Editorial dark dashboard — original implementation. */
:root {
  --ink: #f3efe6; --muted: #98938a; --line: rgba(243,239,230,.15);
  --bg: #050505; --card: #0b0b0c; --accent: #f3efe6; --accent-2: #9fc4b5;
  --warm: #c9a46b; --radius: 22px; --shadow: 0 30px 70px rgba(0,0,0,.34);
  --serif: "Iowan Old Style","Palatino Linotype","Noto Serif SC","Songti SC","STSong",serif;
  --sans: "Inter","Helvetica Neue","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
}
body { background: var(--bg); color: var(--ink); font-family: var(--sans); font-size: 14px; }
body::before { content:""; position:fixed; inset:0; pointer-events:none; z-index:-1;
  background: radial-gradient(820px 520px at 10% 0%, rgba(255,255,255,.055), transparent 68%),
  radial-gradient(620px 440px at 92% 18%, rgba(201,164,107,.05), transparent 66%); }
a { color: var(--ink); }
.hero { background: none; color: var(--ink); border-bottom: 1px solid var(--line);
  padding: 86px clamp(20px,6vw,76px) 46px; position: relative; overflow: hidden; }
.hero::before { content:""; position:absolute; right:-14vw; top:-18vw; width:52vw; height:52vw;
  border-radius:50%; background: radial-gradient(circle, rgba(255,255,255,.08), transparent 66%);
  filter: blur(12px); pointer-events:none; }
.eyebrow { color: var(--muted); font-size: 10px; letter-spacing: .26em; font-weight: 500; }
.hero h1 { font-family: var(--serif); font-weight: 400; font-size: clamp(42px,6.4vw,84px);
  letter-spacing: -.04em; line-height: .98; }
.hero h1 span { color: var(--muted); font-family: var(--sans); font-size: 12px;
  letter-spacing: .18em; text-transform: uppercase; }
.hero-meta { color: var(--muted); font-size: 11px; letter-spacing: .05em; }
.hero-meta b { color: var(--ink); font-weight: 500; }
.btn { background: rgba(243,239,230,.08); color: var(--ink); border: 1px solid var(--line);
  border-radius: 999px; font-weight: 600; letter-spacing: .04em; }
.btn:hover { background: rgba(243,239,230,.16); border-color: rgba(243,239,230,.34); }
.btn.ghost { background: transparent; color: var(--ink); border: 1px solid var(--line); }
.btn.ghost:hover { background: rgba(255,255,255,.06); border-color: rgba(243,239,230,.34); }
main { max-width: 1280px; }
section { margin-top: 58px; }
.section-head { border-bottom: 1px solid var(--line); padding-bottom: 14px; }
.section-head h2 { font-family: var(--serif); font-weight: 400; font-size: clamp(28px,3.6vw,46px);
  letter-spacing: -.03em; line-height: 1; }
.section-head .hint { color: var(--muted); font-size: 9.5px; letter-spacing: .16em; text-transform: uppercase; }
.kpi, .card, .summary-note, .direction, .topic, .paper-card { background: rgba(255,255,255,.025) !important;
  border-color: var(--line) !important; box-shadow: 0 24px 60px rgba(0,0,0,.28) !important; }
.kpi .value { font-family: var(--serif); font-weight: 400; }
.kpi .label, .card .sub, .direction p, .topic p, .paper-card .score, .empty, footer { color: var(--muted); }
.card h3, .direction h4, .topic h4, .paper-card h4 { font-family: var(--serif); font-weight: 400; color: var(--ink); }
.summary-note { color: #d7d3ca !important; }
.year-track, .mini-track, .venue-track { background: rgba(255,255,255,.07); }
.year-seg.rep { background: linear-gradient(180deg,#f3efe6,#a9a49a); }
.year-seg.ext { background: linear-gradient(180deg,#c9a46b,#7d6542); }
.venue-fill, .mini-fill { background: linear-gradient(90deg,#c9a46b,#f3efe6); }
.year-label, .year-count, .year-legend, .venue-name, .venue-count, .mini-bar, .legend, .related { color: var(--muted); }
.donut { background: conic-gradient(var(--warm) calc(var(--pct) * 1%), rgba(255,255,255,.07) 0); }
.donut::after { background: #0b0b0c; }
.tag { background: transparent; border: 1px solid var(--line); color: var(--muted); font-weight: 500; }
.tag.green { color: #b9d6cb; border-color: rgba(159,196,181,.28); }
.tag.warm { color: #d8b77e; border-color: rgba(201,164,107,.28); }
.tag.blue { color: var(--ink); border-color: var(--line); }
.req { background: rgba(255,255,255,.03); border-left: 2px solid var(--warm); color: #d7d3ca; }
th { color: var(--muted); font-size: 9.5px; letter-spacing: .16em; }
td { border-bottom-color: rgba(243,239,230,.08); color: #d7d3ca; }
tbody tr:hover { background: rgba(255,255,255,.03); }
footer { border-top: 1px solid var(--line); margin-top: 64px; padding-top: 22px; font-size: 10px; letter-spacing: .06em; }
@media (prefers-reduced-motion: reduce) { * { animation: none !important; transition: none !important; } }

"""


# ---------------------------------------------------------------------------
# 数据收集
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_log(root: Path, filename: str) -> dict[str, Any]:
    """优先工作区 ``log/``，其次当前目录 ``log/``（兼容 --workspace-root）。"""
    candidates = [root / "log" / filename, Path.cwd() / "log" / filename]
    for path in candidates:
        if path.is_file():
            return _load_json(path)
    return {}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return ""


def _parse_year(value: Any) -> int | None:
    match = re.search(r"(19\d{2}|20\d{2})", str(value or ""))
    return int(match.group(1)) if match else None


def _norm_title(value: Any) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(value or "").lower())


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _paper_url(doi: str, url: str = "") -> str:
    if doi:
        return f"https://doi.org/{doi}"
    return url or ""


def _collect_papers(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    papers: list[dict[str, Any]] = []
    for filename, info in metadata.items():
        if not isinstance(info, dict):
            continue
        doi = str(info.get("doi") or "")
        url = _paper_url(doi, str(info.get("url") or ""))
        raw_authors = info.get("authors") or []
        if isinstance(raw_authors, str):
            raw_authors = [raw_authors]
        papers.append(
            {
                "file": filename,
                "title": str(info.get("title") or Path(filename).stem),
                "authors": [str(a) for a in raw_authors if str(a).strip()],
                "doi": doi,
                "url": url,
                "venue": str(info.get("venue") or ""),
                "year": _parse_year(info.get("publish_date")),
                "core": bool(info.get("is_core_journal", False)),
                # 教师提交清单中的全部论文都是“重要代表作”
                "representative": True,
                "source": "submission",
                "citation_count": _as_int(info.get("citation_count")),
                "sources": ["submission"],
            }
        )
    papers.sort(key=lambda p: (p["year"] or 0, p["title"]), reverse=True)
    return papers


def _paper_index_keys(paper: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    doi = str(paper.get("doi") or "").strip().lower()
    if doi:
        keys.append(f"doi:{doi}")
    title_key = _norm_title(paper.get("title"))
    if len(title_key) >= 8:
        keys.append(f"title:{title_key}")
    return keys


def _merge_catalog_papers(
    papers: list[dict[str, Any]], catalog: dict[str, Any]
) -> list[dict[str, Any]]:
    """把公开发表记录合并进教师提交论文，并按 DOI / 标题去重。

    - 教师提交清单中的论文：``representative=True``（重要代表作）；
    - 记录中额外出现的论文：``representative=False``（公开来源补充）；
    - 同一篇论文在多个来源出现时合并引用量与来源标签。
    """
    merged = list(papers)
    index: dict[str, dict[str, Any]] = {}
    for paper in merged:
        for key in _paper_index_keys(paper):
            index[key] = paper

    for item in catalog.get("papers") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        doi = str(item.get("doi") or "").strip()
        if not title and not doi:
            continue
        candidate_keys = _paper_index_keys({"doi": doi, "title": title})
        existing = next(
            (index[key] for key in candidate_keys if key in index), None
        )
        incoming_citations = _as_int(item.get("citation_count"))
        incoming_sources = [
            str(source) for source in item.get("sources") or [] if str(source).strip()
        ]
        if existing is not None:
            if incoming_citations is not None:
                current = existing.get("citation_count")
                if current is None or incoming_citations > current:
                    existing["citation_count"] = incoming_citations
            sources = set(existing.get("sources") or [])
            sources.update(incoming_sources)
            existing["sources"] = sorted(sources)
            if item.get("representative"):
                existing["representative"] = True
            if not existing.get("venue") and item.get("venue"):
                existing["venue"] = str(item["venue"])
            if not existing.get("authors") and item.get("authors"):
                existing["authors"] = [
                    str(author) for author in item["authors"] if str(author).strip()
                ]
            continue

        year = _parse_year(item.get("year"))
        external = {
            "file": "",
            "title": title or doi,
            "authors": [
                str(author) for author in item.get("authors") or [] if str(author).strip()
            ],
            "doi": doi,
            "url": str(item.get("url") or _paper_url(doi)),
            "venue": str(item.get("venue") or ""),
            "year": year,
            "core": bool(item.get("core") or item.get("is_core_journal")),
            "representative": bool(item.get("representative")),
            "source": "external",
            "citation_count": incoming_citations,
            "sources": incoming_sources or ["external"],
        }
        merged.append(external)
        for key in _paper_index_keys(external):
            index[key] = external

    merged.sort(key=lambda p: (p["year"] or 0, p["title"]), reverse=True)
    return merged


def _summarize(teacher: str, root: Path) -> dict[str, Any]:
    data_root = root / "data" / teacher

    metadata = _load_json(data_root / "metadata_items.json")
    papers = _collect_papers(metadata)
    catalog = _load_json(data_root / "publication_catalog.json")
    papers = _merge_catalog_papers(papers, catalog)
    bohrium = _load_json(data_root / "bohrium_profile.json")
    representative_count = sum(1 for paper in papers if paper.get("representative"))
    external_count = max(0, len(papers) - representative_count)
    by_title = {_norm_title(p["title"]): p for p in papers}

    contribution = _load_log(root, f"{teacher}_contribution_output.json")
    field = _load_log(root, f"{teacher}_field_problems_output.json")

    def find_paper(title: str) -> dict[str, Any] | None:
        key = _norm_title(title)
        if key in by_title:
            return by_title[key]
        for norm, paper in by_title.items():
            if key and (key in norm or norm in key) and min(len(key), len(norm)) >= 8:
                return paper
        return None

    raw_directions = contribution.get("research_directions") or []
    if isinstance(raw_directions, str):
        raw_directions = [raw_directions]
    directions = [str(item) for item in raw_directions if str(item).strip()]
    hot_topics = [item for item in (field.get("hot_topics") or []) if isinstance(item, dict)]

    rated_field = [item for item in (field.get("rated_papers") or []) if isinstance(item, dict)]
    rated_field.sort(key=lambda p: _as_float(p.get("weighted_score")), reverse=True)

    contribution_summary = str(contribution.get("contribution_summary") or "")
    field_summary = str(field.get("summary") or "")

    # 报告流程末尾写入的翻译结果：只覆盖 AI 生成的叙述字段，
    # 论文标题、作者、期刊、DOI 等保持原文。
    i18n = _load_json(data_root / DASHBOARD_I18N_FILENAME)
    translated = i18n.get("content") if isinstance(i18n, dict) else None
    if isinstance(translated, dict):
        translated_directions = translated.get("research_directions")
        if (
            isinstance(translated_directions, list)
            and len(translated_directions) == len(directions)
        ):
            directions = [str(item) for item in translated_directions]

        for key in ("contribution_summary", "field_summary"):
            value = translated.get(key)
            if isinstance(value, str) and value.strip():
                if key == "contribution_summary":
                    contribution_summary = value
                else:
                    field_summary = value

        translated_topics = translated.get("hot_topics")
        if isinstance(translated_topics, list) and len(translated_topics) == len(hot_topics):
            for topic, item in zip(hot_topics, translated_topics):
                if not isinstance(item, dict):
                    continue
                name = item.get("topic_name")
                challenge = item.get("challenge")
                if isinstance(name, str) and name.strip():
                    topic["topic_name"] = name
                if isinstance(challenge, str) and challenge.strip():
                    topic["challenge"] = challenge

    # 分析阶段可能把“材料不足/元数据未说明”等自我说明写进叙述字段，
    # Dashboard 不应把这些模型思考痕迹展示给读者。
    directions = [
        cleaned
        for item in directions
        if (cleaned := strip_meta_discourse(str(item)).strip())
    ]
    contribution_summary = strip_meta_discourse(contribution_summary)
    field_summary = strip_meta_discourse(field_summary)
    for topic in hot_topics:
        if not isinstance(topic, dict):
            continue
        for key in ("topic_name", "challenge"):
            value = topic.get(key)
            if isinstance(value, str) and value.strip():
                topic[key] = strip_meta_discourse(value)

    report = root / "output" / f"{teacher}_final_report.md"
    requirements = _read_text(data_root / "teacher_requirements.md")

    return {
        "teacher": teacher,
        "papers": papers,
        "representative_count": representative_count,
        "external_count": external_count,
        "catalog": catalog,
        "catalog_author": catalog.get("author") if isinstance(catalog.get("author"), dict) else {},
        "catalog_stats": catalog.get("stats") if isinstance(catalog.get("stats"), dict) else {},
        "bohrium": bohrium,
        "directions": directions,
        "contribution_summary": contribution_summary,
        "hot_topics": hot_topics,
        "field_summary": field_summary,
        "rated_field": rated_field,
        "requirements": requirements,
        "report": report if report.exists() else None,
        "find_paper": find_paper,
    }


# ---------------------------------------------------------------------------
# HTML 片段
# ---------------------------------------------------------------------------


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _kpi(value: Any, label: str, accent: str) -> str:
    return (
        f'<div class="kpi"><div class="accent" style="background:{accent}"></div>'
        f'<div class="value">{_esc(value)}</div><div class="label">{_esc(label)}</div></div>'
    )


def _summary_note(text: str) -> str:
    if not text.strip():
        return ""
    return f'<p class="summary-note">{_esc(text.strip())}</p>'


def _year_chart(papers: list[dict[str, Any]]) -> str:
    years = [p["year"] for p in papers if p.get("year")]
    if not years:
        return '<div class="empty">暂无年份数据</div>'
    total_counter = Counter(years)
    representative_counter = Counter(
        p["year"] for p in papers if p.get("year") and p.get("representative")
    )
    low, high = min(years), max(years)
    if high - low > 15:
        low = high - 15
    max_count = max(total_counter.values()) or 1
    columns = []
    for year in range(low, high + 1):
        total = total_counter.get(year, 0)
        representative = representative_counter.get(year, 0)
        external = max(0, total - representative)
        height = max(3.0, total / max_count * 100) if total else 2.0
        segments = []
        if external:
            segments.append(
                f'<div class="year-seg ext" style="flex:{external}"></div>'
            )
        if representative:
            segments.append(
                f'<div class="year-seg rep" style="flex:{representative}"></div>'
            )
        title = f"{year} 年：共 {total} 篇（重要代表作 {representative}，公开来源 {external}）"
        columns.append(
            f'<div class="year-col" title="{title}">'
            f'<div class="year-count">{total or ""}</div>'
            f'<div class="year-bar" style="height:{height:.1f}%">'
            + "".join(segments)
            + "</div>"
            f'<div class="year-label">{year}</div></div>'
        )
    legend = (
        '<div class="year-legend">'
        '<span><i class="rep"></i>重要代表作</span>'
        '<span><i class="ext"></i>公开来源补充</span>'
        "</div>"
    )
    return '<div class="year-chart">' + "".join(columns) + "</div>" + legend


def _venue_chart(papers: list[dict[str, Any]]) -> str:
    venues = Counter((p.get("venue") or "未标注期刊") for p in papers)
    if not venues:
        return '<div class="empty">暂无期刊数据</div>'
    maximum = max(venues.values()) or 1
    rows = []
    for name, count in venues.most_common(8):
        width = count / maximum * 100
        rows.append(
            f'<div class="venue-row"><span class="venue-name" title="{_esc(name)}">{_esc(name)}</span>'
            f'<span class="venue-track"><span class="venue-fill" style="width:{width:.1f}%"></span></span>'
            f'<span class="venue-count">{count}</span></div>'
        )
    return "".join(rows)


def _donut(representative: int, total: int) -> str:
    pct = (representative / total * 100) if total else 0
    external = max(total - representative, 0)
    return (
        f'<div class="donut-wrap"><div class="donut" style="--pct:{pct:.1f}">'
        f'<div class="hole"><b>{representative}</b><span>重要代表作</span></div></div>'
        f'<div class="legend"><p><span style="background:#3056d3"></span>重要代表作 {representative} 篇</p>'
        f'<p><span style="background:#d9f2ec"></span>公开来源补充 {external} 篇</p>'
        f'<p>代表作占比 <b>{pct:.0f}%</b></p></div></div>'
    )


def _split_direction(text: str, index: int) -> tuple[str, str]:
    match = re.split(r"[：:]", text, maxsplit=1)
    if len(match) == 2 and 2 <= len(match[0].strip()) <= 26:
        return match[0].strip(), match[1].strip()
    return f"研究方向 {index}", text.strip()


def _directions_html(directions: list[str]) -> str:
    if not directions:
        return '<div class="empty">尚未生成研究方向，请先运行报告流程。</div>'
    blocks = []
    for index, text in enumerate(directions, 1):
        title, body = _split_direction(text, index)
        blocks.append(
            f'<div class="direction"><h4>{_esc(title)}</h4><p>{_esc(body)}</p></div>'
        )
    return "".join(blocks)


def _topics_html(topics: list[dict[str, Any]], find_paper) -> str:
    if not topics:
        return '<div class="empty">尚未生成热点问题，请先运行报告流程。</div>'
    blocks = []
    for index, topic in enumerate(topics, 1):
        links = []
        for title in topic.get("related_papers") or []:
            paper = find_paper(str(title))
            url = (paper or {}).get("url") or ""
            label = _esc(title)
            links.append(f'<a href="{_esc(url)}" target="_blank" rel="noopener">{label}</a>' if url else label)
        related = "、".join(links) if links else "—"
        blocks.append(
            f'<div class="topic"><span class="tag warm">热点 {index:02d}</span>'
            f'<h4 style="margin-top:8px">{_esc(topic.get("topic_name") or f"热点问题 {index}")}</h4>'
            f'<p>{_esc(topic.get("challenge") or "")}</p>'
            f'<div class="related">相关论文：{related}</div></div>'
        )
    return "".join(blocks)


def _radar(values: list[float], labels: list[str]) -> str:
    size = 190
    center = size / 2
    radius = 52
    angles = [-90, 0, 90, 180]
    rings = []
    for ratio in (0.25, 0.5, 0.75, 1.0):
        points = []
        for angle in angles:
            rad = math.radians(angle)
            points.append(
                f"{center + radius * ratio * math.cos(rad):.1f},"
                f"{center + radius * ratio * math.sin(rad):.1f}"
            )
        rings.append(
            f'<polygon points="{" ".join(points)}" fill="none" stroke="#e4e9f2" stroke-width="1"/>'
        )
    axes = []
    for angle in angles:
        rad = math.radians(angle)
        axes.append(
            f'<line x1="{center}" y1="{center}" x2="{center + radius * math.cos(rad):.1f}" '
            f'y2="{center + radius * math.sin(rad):.1f}" stroke="#e4e9f2" stroke-width="1"/>'
        )
    points = []
    for value, angle in zip(values, angles):
        clamped = max(0.0, min(1.0, value))
        rad = math.radians(angle)
        points.append(
            f"{center + radius * clamped * math.cos(rad):.1f},"
            f"{center + radius * clamped * math.sin(rad):.1f}"
        )
    label_html = []
    offsets = [(0, -radius - 14), (radius + 14, 0), (0, radius + 14), (-radius - 14, 0)]
    anchors = ["middle", "start", "middle", "end"]
    for label, (dx, dy), anchor in zip(labels, offsets, anchors):
        label_html.append(
            f'<text x="{center + dx:.1f}" y="{center + dy:.1f}" text-anchor="{anchor}" '
            f'dominant-baseline="middle" font-size="9.5" fill="#64708a">{_esc(label)}</text>'
        )
    return (
        f'<svg viewBox="0 0 {size} {size}" role="img" aria-label="论文维度评分">'
        + "".join(rings)
        + "".join(axes)
        + f'<polygon points="{" ".join(points)}" fill="rgba(48,86,211,.18)" '
        'stroke="#3056d3" stroke-width="2" stroke-linejoin="round"/>'
        + "".join(label_html)
        + "</svg>"
    )


def _mini_bars(items: list[tuple[str, float]]) -> str:
    rows = []
    for label, value in items:
        pct = max(0.0, min(1.0, value)) * 100
        rows.append(
            f'<div class="mini-bar"><span>{_esc(label)}</span>'
            f'<span class="mini-track"><span class="mini-fill" style="width:{pct:.0f}%"></span></span>'
            f'<span>{value:.2f}</span></div>'
        )
    return '<div class="bars">' + "".join(rows) + "</div>"


def _field_papers_html(papers: list[dict[str, Any]], find_paper) -> str:
    if not papers:
        return '<div class="empty">暂无领域评分数据。</div>'
    cards = []
    for rank, paper in enumerate(papers[:4], 1):
        values = [
            _as_float(paper.get("significance_score")),
            _as_float(paper.get("novelty_score")),
            _as_float(paper.get("clarity_score")),
            _as_float(paper.get("potential_score")),
        ]
        matched = find_paper(str(paper.get("title") or ""))
        url = (matched or {}).get("url") or ""
        title = _esc(paper.get("title") or "未命名论文")
        title_html = (
            f'<a href="{_esc(url)}" target="_blank" rel="noopener">{title}</a>' if url else title
        )
        cards.append(
            f'<article class="paper-card"><span class="rank">TOP {rank:02d}</span>'
            f"<h4>{title_html}</h4>"
            f'<div class="score">领域综合评分 <b>{_as_float(paper.get("weighted_score")):.2f}</b></div>'
            f'<div class="radar">{_radar(values, ["重要性", "新颖性", "清晰度", "潜力"])}</div>'
            + _mini_bars(
                [
                    ("重要性", values[0]),
                    ("新颖性", values[1]),
                    ("清晰度", values[2]),
                    ("潜力", values[3]),
                ]
            )
            + "</article>"
        )
    return '<div class="papers">' + "".join(cards) + "</div>"


def _paper_table(papers: list[dict[str, Any]]) -> str:
    if not papers:
        return '<div class="empty">暂无论文数据。</div>'
    rows = []
    for paper in papers:
        title = _esc(paper["title"])
        if paper["url"]:
            title = f'<a href="{_esc(paper["url"])}" target="_blank" rel="noopener">{title}</a>'
        authors = paper["authors"]
        author_line = ""
        if authors:
            author_line = f'<div class="sub" style="margin:3px 0 0">{_esc("、".join(authors[:3]))}'
            author_line += " 等" if len(authors) > 3 else ""
            author_line += "</div>"
        badges = []
        if paper.get("representative"):
            badges.append('<span class="tag green">重要代表作</span>')
        else:
            badges.append('<span class="tag blue">公开来源</span>')
        if paper.get("core"):
            badges.append('<span class="tag warm">核心</span>')
        citations = paper.get("citation_count")
        citation_text = str(citations) if isinstance(citations, int) else "—"
        rows.append(
            f'<tr><td style="white-space:nowrap">{paper["year"] or "—"}</td>'
            f"<td>{title}{author_line}</td>"
            f'<td>{_esc(paper["venue"] or "—")}</td>'
            f'<td style="white-space:nowrap">{citation_text}</td>'
            f'<td style="white-space:nowrap">{"".join(badges)}</td></tr>'
        )
    return (
        '<div class="table-wrap"><table><thead><tr><th>年份</th><th>论文</th>'
        "<th>期刊 / 会议</th><th>引用</th><th>标识</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div>"
    )


# ---------------------------------------------------------------------------
# 页面组装
# ---------------------------------------------------------------------------


def render_dashboard(data: dict[str, Any]) -> str:
    teacher = data["teacher"]
    papers = data["papers"]
    representative_papers = [p for p in papers if p.get("representative")]
    external_papers = [p for p in papers if not p.get("representative")]
    representative_count = data.get(
        "representative_count", len(representative_papers)
    )
    external_count = data.get("external_count", len(external_papers))
    years = [p["year"] for p in papers if p.get("year")]
    core = sum(1 for p in representative_papers if p["core"])
    year_range = f"{min(years)}–{max(years)}" if years else "—"
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")

    catalog_author = data.get("catalog_author") or {}
    author_name = str(catalog_author.get("title") or "").strip()
    author_institutions = [
        str(item) for item in catalog_author.get("institutions") or [] if str(item).strip()
    ]
    author_meta = ""
    if author_name:
        institution_text = "、".join(author_institutions[:2])
        author_meta = (
            f"<span>公开学术档案 <b>{_esc(author_name)}</b>"
            + (f" · {_esc(institution_text)}" if institution_text else "")
            + "</span>"
        )

    if representative_papers:
        paper_blocks = [
            '<h3>重要代表作</h3>'
            '<div class="sub">教师提交清单中的全部论文</div>'
            + _paper_table(representative_papers)
        ]
    else:
        paper_blocks = []
    if external_papers:
        external_table = _paper_table(external_papers)
        if representative_papers:
            paper_blocks.append(
                '<details style="margin-top:20px"><summary style="cursor:pointer;'
                'color:var(--accent);font-weight:700;font-size:13px">'
                f"展开 {len(external_papers)} 篇公开来源补充论文</summary>"
                f'<div style="margin-top:12px">{external_table}</div></details>'
            )
        else:
            paper_blocks.append(
                '<h3>公开来源补充论文</h3>' + external_table
            )
    if not paper_blocks:
        paper_blocks.append(_paper_table([]))
    paper_list_block = "".join(paper_blocks)

    bohrium = data.get("bohrium") if isinstance(data.get("bohrium"), dict) else {}
    bohrium_block = ""
    if bohrium.get("scholar_id"):
        b_name = bohrium.get("name_zh") or bohrium.get("name_en") or teacher
        b_inst = bohrium.get("institution_zh") or bohrium.get("institution_en") or ""
        b_url = str(bohrium.get("scholar_url") or "").strip() or (
            f"https://www.bohrium.com/scholar/{bohrium['scholar_id']}"
        )
        b_metrics = []
        for value, label in (
            (bohrium.get("paper_count"), "Bohrium 收录论文"),
            (bohrium.get("citation_count"), "引用"),
            (bohrium.get("h_index"), "h-index"),
        ):
            if value is not None:
                b_metrics.append(
                    '<div><div class="value" style="font-size:24px;font-weight:800">'
                    f"{_esc(value)}</div>"
                    f'<div class="sub" style="margin:0">{label}</div></div>'
                )
        b_tags = "".join(
            f'<span class="tag blue">{_esc(item)}</span>'
            for item in (bohrium.get("research_directions") or [])[:12]
        )
        b_edu = "".join(
            f"<li>{_esc(item)}</li>" for item in (bohrium.get("education") or [])
        )
        b_work = "".join(
            f"<li>{_esc(item)}</li>"
            for item in (bohrium.get("work_experience") or [])
        )
        experience_html = ""
        if b_edu:
            experience_html += f"<b>教育</b><ul>{b_edu}</ul>"
        if b_work:
            experience_html += f"<b>工作</b><ul>{b_work}</ul>"
        if not experience_html:
            experience_html = '<div class="empty">Bohrium 未提供教育/工作经历。</div>'
        bohrium_block = f"""
  <section>
    <div class="section-head"><h2>公开学术档案 · Bohrium</h2>
    <span class="hint">外部公开数据，仅作补充</span></div>
    <div class="grid split">
      <div class="card">
        <h3>{_esc(b_name)}</h3>
        <div class="sub">{_esc(b_inst)} · Bohrium ID {_esc(bohrium.get('scholar_id'))}</div>
        <div style="display:flex;gap:28px;flex-wrap:wrap;margin:6px 0 16px">
          {''.join(b_metrics)}
        </div>
        <div>{b_tags}</div>
        <p style="margin:16px 0 0"><a href="{_esc(b_url)}" target="_blank" rel="noopener">查看 Bohrium 档案 →</a></p>
      </div>
      <div class="card">
        <h3>教育与工作经历</h3>
        <div class="sub">Bohrium 公开档案</div>
        {experience_html}
      </div>
    </div>
  </section>
"""

    source_parts = ["教师提交的论文与课题组说明"]
    if external_count:
        source_parts.append(
            "公开学术记录（OpenAlex / Crossref / Semantic Scholar / ORCID）"
        )
    if bohrium.get("scholar_id"):
        source_parts.append("Bohrium 公开学者档案")
    source_note = (
        "数据来源：" + " · ".join(source_parts)
        + f" · 生成时间 {_esc(generated)} · 本页面为静态文件，不加载外部脚本。"
    )
    external_disclaimer = (
        '<p class="summary-note" style="margin-top:14px">公开来源论文来自公开学术数据库，'
        "可能包含同名作者；重要代表作以教师提交清单为准。"
        + (" Bohrium 数据为公开档案快照。" if bohrium.get("scholar_id") else "")
        + "</p>"
        if external_count
        else ""
    )

    report_link = ""
    if data["report"] is not None:
        report_link = (
            f'<a class="btn" href="{_esc(quote(data["report"].name))}">查看完整报告 →</a>'
        )

    requirement_block = (
        '<section><div class="section-head"><h2>课题组定位与招生期望</h2>'
        '<span class="hint">教师提交的要求</span></div>'
        f'<div class="req">{_esc(data["requirements"])}</div></section>'
        if data["requirements"]
        else ""
    )

    hot_topics = data["hot_topics"]

    html_doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(teacher)} · 学术画像 Dashboard</title>
<style>{_CSS}</style>
</head>
<body>
<header class="hero">
  <div class="eyebrow">ACADEMIC PROFILE · DASHBOARD</div>
  <h1>{_esc(teacher)}<span>教授学术画像</span></h1>
  <div class="hero-meta">
    <span>全部论文 <b>{len(papers)}</b> 篇</span>
    <span>重要代表作 <b>{representative_count}</b> 篇</span>
    <span>公开来源补充 <b>{external_count}</b> 篇</span>
    <span>年份跨度 <b>{_esc(year_range)}</b></span>
    {author_meta}
  </div>
  <div class="hero-actions">
    {report_link}
    <a class="btn ghost" href="#papers">浏览论文清单</a>
  </div>
</header>
<main>
  <section class="kpis">
    {_kpi(len(papers), "全部论文", _ACCENTS[0])}
    {_kpi(representative_count, "重要代表作", _ACCENTS[1])}
    {_kpi(external_count, "公开来源补充", _ACCENTS[2])}
    {_kpi(core, "核心期刊代表作", _ACCENTS[3])}
    {_kpi(year_range, "发表年份跨度", _ACCENTS[4])}
    {_kpi(len(data["directions"]), "主要研究方向", _ACCENTS[1])}
    {_kpi(len(hot_topics), "领域热点问题", _ACCENTS[4])}
  </section>

  {requirement_block}

  {bohrium_block}

  <section>
    <div class="section-head"><h2>研究方向</h2>
    <span class="hint">基于代表作提炼</span></div>
    <div class="grid split">
      <div class="card">
        {_summary_note(data["contribution_summary"])}
        {_directions_html(data["directions"])}
      </div>
      <div class="card">
        <h3>重要代表作</h3>
        <div class="sub">按发表时间排序，点击标题查看原文</div>
        {_paper_table(representative_papers[:6] or papers[:6])}
      </div>
    </div>
  </section>

  <section class="grid two">
    <div class="card">
      <h3>论文年度分布</h3>
      <div class="sub">全部论文按发表年份统计，颜色区分来源</div>
      {_year_chart(papers)}
    </div>
    <div class="card">
      <h3>论文来源结构</h3>
      <div class="sub">教师提交清单与公开学术记录</div>
      {_donut(representative_count, len(papers))}
      <div style="margin-top:18px">
        <div class="sub" style="margin-bottom:8px">主要发表平台（全部论文）</div>
        {_venue_chart(papers)}
      </div>
    </div>
  </section>

  <section>
    <div class="section-head"><h2>领域前沿与热点问题</h2>
    <span class="hint">从高分论文中综合</span></div>
    <div class="grid split">
      <div class="card">
        {_summary_note(data["field_summary"])}
        {_topics_html(hot_topics, data["find_paper"])}
      </div>
      <div class="card">
        <h3>重点论文四维评估</h3>
        <div class="sub">重要性 · 新颖性 · 清晰度 · 潜力</div>
        {_field_papers_html(data["rated_field"], data["find_paper"])}
      </div>
    </div>
  </section>

  <section id="papers">
    <div class="section-head"><h2>全部论文清单</h2>
    <span class="hint">共 {len(papers)} 篇 · 重要代表作 {representative_count} 篇 · 公开来源补充 {external_count} 篇 · DOI 链接可直达原文</span></div>
    <div class="card">{paper_list_block}{external_disclaimer}</div>
  </section>
</main>
<footer>
  {source_note}
</footer>
</body>
</html>
"""
    return html_doc


def build_dashboard(
    teacher: str,
    workspace_root: str | Path | None = None,
    output_path: str | Path | None = None,
    *,
    open_browser: bool = False,
) -> Path:
    """收集本地分析结果并写出 ``<teacher>_dashboard.html``。"""
    root = Path(workspace_root) if workspace_root else Path(__file__).resolve().parent.parent
    data = _summarize(teacher, root)
    content = render_dashboard(data)

    target = (
        Path(output_path)
        if output_path
        else root / "output" / f"{teacher}_dashboard.html"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    if open_browser:
        try:
            webbrowser.open(target.resolve().as_uri())
        except Exception:
            pass
    return target
