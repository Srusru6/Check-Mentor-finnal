"""把单个教师的报告生成知识打包成可下载的 Agent Skill。

打包内容：
- ``SKILL.md``：面向 AI 的编辑 / 审核说明；
- ``references/``：教师提交原文、报告、发表记录、分析日志与论文 Markdown；
- ``manifest.json``：文件清单、大小与 SHA-256，便于后续开发与校验。

``build_skill_context`` 使用同一批知识构造较小的 AI 协同编辑上下文。
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .report_versions import ReportVersionStore
from .report_writer import _clean_requirements, _strip_internal_notes

MAX_PAPER_FILES = 200
MAX_PAPER_BYTES = 60 * 1024 * 1024
MAX_CONTEXT_CHARS = 30_000


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_text(path: Path, limit: int = 0) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[:limit] if limit else text


def _slug(value: str) -> str:
    text = re.sub(r"[^0-9A-Za-z._-]+", "-", str(value or "")).strip("-")
    return text or hashlib.sha1(str(value).encode("utf-8")).hexdigest()[:10]


def _log_dir(workspace_root: Path) -> Path | None:
    candidates = [
        workspace_root / "log",
        Path.cwd() / "log",
        Path(__file__).resolve().parent.parent / "log",
    ]
    for path in candidates:
        if path.is_dir():
            return path
    return None


def _analysis_files(workspace_root: Path, teacher: str) -> list[Path]:
    log_dir = _log_dir(workspace_root)
    if log_dir is None:
        return []
    return sorted(log_dir.glob(f"{teacher}_*_output.json"))


def _teacher_texts(data_root: Path) -> tuple[str, str]:
    snapshot = _load_json(data_root / "submission_snapshot.json")
    requirements = _clean_requirements(
        str(snapshot.get("requirements") or "")
    )
    profile = _clean_requirements(str(snapshot.get("profile") or ""))
    if not requirements:
        requirements = _clean_requirements(
            _read_text(data_root / "teacher_requirements.md")
        )
    return _strip_internal_notes(requirements), _strip_internal_notes(profile)


def _skill_markdown(
    teacher: str,
    requirements: str,
    report: str,
    analysis_names: list[str],
) -> str:
    name = f"check-mentor-{_slug(teacher)}"
    return f"""---
name: {name}
description: Edit and review the official academic profile report for {teacher} using the submitted papers and analysis. Use when revising, fact-checking, or extending this report.
---

# Check-Mentor 报告编辑 Skill · {teacher}

这个 Skill 打包了生成 {teacher} 学术画像报告时使用的原始提交说明、论文
Markdown、公开发表记录、分析日志和当前报告。它可以被 AI Agent 直接读取，
也可以作为后续开发报告编辑器的上下文。

## 使用方式

1. 先阅读 `references/teacher_requirements.md` 和 `references/report.md`。
2. 需要核对事实时，查看 `references/metadata_items.json`、
   `references/publication_catalog.json` 与 `references/papers/`。
3. 需要理解既有分析时，查看 `references/analysis/` 下的 JSON。
4. 修改报告时，输出完整 Markdown，而不是片段。

## 编辑约束

- 官方报告面向本科生，使用第三人称，不评价教师本人。
- 正文不出现论文标题、作者姓名或 DOI；论文通过 `[^n]` 脚注引用。
- 不得编造论文、结果、奖项、单位或指标。
- “教授寄语”必须保持教师提交原文，不得改写。
- “附录：教师提交原文”是原文存档，不得删改。
- 保留“核心研究贡献”“领域前沿与热点问题”“教授寄语”“参考文献”
  和“附录”的顺序。

当前报告约 {len(report)} 字，分析日志 {len(analysis_names)} 个。
"""


def _submission_json(teacher: str, data_root: Path, requirements: str, profile: str) -> dict[str, Any]:
    snapshot = _load_json(data_root / "submission_snapshot.json")
    return {
        "teacher": teacher,
        "institute": snapshot.get("institute") or "",
        "captured_at": snapshot.get("captured_at") or "",
        "source": snapshot.get("source") or "",
        "requirements": requirements,
        "profile": profile,
        "files": snapshot.get("files") or [],
    }


def build_teacher_skill(
    teacher: str, workspace_root: str | Path
) -> tuple[bytes, str, dict[str, Any]]:
    """构建教师 Skill ZIP，返回 ``(bytes, filename, manifest)``。"""
    root = Path(workspace_root)
    data_root = root / "data" / teacher
    if not data_root.is_dir():
        raise FileNotFoundError("未找到该教师的入库数据")
    report_path = root / "output" / f"{teacher}_final_report.md"
    report = _read_text(report_path)
    requirements, profile = _teacher_texts(data_root)
    analysis_files = _analysis_files(root, teacher)

    files: dict[str, bytes] = {}
    files["SKILL.md"] = _skill_markdown(
        teacher, requirements, report, [path.name for path in analysis_files]
    ).encode("utf-8")
    files["README.md"] = (
        f"# {teacher} · Check-Mentor Skill\n\n"
        "本目录由 Check-Mentor 生成，用于报告编辑、事实核对与后续开发。\n"
        "入口文件是 `SKILL.md`；原始材料在 `references/`。\n"
    ).encode("utf-8")
    files["references/teacher_requirements.md"] = requirements.encode("utf-8")
    files["references/teacher_profile.md"] = profile.encode("utf-8")
    files["references/report.md"] = report.encode("utf-8")
    files["references/submission.json"] = json.dumps(
        _submission_json(teacher, data_root, requirements, profile),
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")

    for name in (
        "metadata_items.json",
        "publication_catalog.json",
        "ingestion_manifest.json",
        "dashboard_i18n.json",
        "bohrium_profile.json",
    ):
        path = data_root / name
        if path.is_file():
            files[f"references/{name}"] = path.read_bytes()

    for path in analysis_files:
        files[f"references/analysis/{path.name}"] = path.read_bytes()

    for name in (f"{teacher}_report_run.json", f"{teacher}_regenerate_run.json"):
        path = root / "output" / name
        if path.is_file():
            files[f"references/{name}"] = path.read_bytes()

    # 当前版本历史（只含元数据，不含正文）
    try:
        store = ReportVersionStore(root / "runtime" / "reports" / "versions.db")
        versions = store.list(teacher)
    except Exception:
        versions = []
    files["references/report_versions.json"] = json.dumps(
        versions, ensure_ascii=False, indent=2
    ).encode("utf-8")

    paper_bytes = 0
    paper_count = 0
    main_dir = data_root / "main"
    if main_dir.is_dir():
        for path in sorted(main_dir.glob("*.md")):
            if paper_count >= MAX_PAPER_FILES or paper_bytes >= MAX_PAPER_BYTES:
                break
            try:
                data = path.read_bytes()
            except OSError:
                continue
            paper_bytes += len(data)
            paper_count += 1
            files[f"references/papers/{path.name}"] = data

    manifest_entries = []
    for name, data in sorted(files.items()):
        manifest_entries.append(
            {
                "path": name,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    manifest = {
        "teacher": teacher,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "report_chars": len(report),
        "paper_files": paper_count,
        "analysis_files": len(analysis_files),
        "files": manifest_entries,
    }
    files["manifest.json"] = json.dumps(
        manifest, ensure_ascii=False, indent=2
    ).encode("utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(name, data)
    filename = f"check-mentor-skill-{_slug(teacher)}.zip"
    return buffer.getvalue(), filename, manifest


def build_skill_context(
    teacher: str,
    workspace_root: str | Path,
    *,
    current_report: str = "",
    max_chars: int = MAX_CONTEXT_CHARS,
    include_report: bool = True,
) -> str:
    """构造 AI 协同编辑所需的精简上下文（不是完整 ZIP）。"""
    root = Path(workspace_root)
    data_root = root / "data" / teacher
    requirements, profile = _teacher_texts(data_root)
    report = ""
    if include_report:
        report = current_report or _read_text(
            root / "output" / f"{teacher}_final_report.md"
        )
    catalog = _load_json(data_root / "publication_catalog.json")
    stats = catalog.get("stats") if isinstance(catalog.get("stats"), dict) else {}
    author = catalog.get("author") if isinstance(catalog.get("author"), dict) else {}
    papers = []
    for item in (catalog.get("papers") or [])[:40]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        papers.append(
            {
                "title": title,
                "year": item.get("year"),
                "venue": item.get("venue"),
                "doi": item.get("doi"),
            }
        )
    analysis = {}
    for path in _analysis_files(root, teacher):
        data = _load_json(path)
        key = path.stem.replace(f"{teacher}_", "").replace("_output", "")
        if isinstance(data, dict):
            analysis[key] = {
                k: data.get(k)
                for k in (
                    "contribution_summary",
                    "summary",
                    "research_directions",
                    "hot_topics",
                    "field_summary",
                )
                if data.get(k)
            }
    excerpts = []
    main_dir = data_root / "main"
    if main_dir.is_dir():
        for path in sorted(main_dir.glob("*.md"))[:6]:
            text = _read_text(path, 1200)
            if text.strip():
                excerpts.append({"file": path.name, "excerpt": text})
    context = {
        "teacher": teacher,
        "requirements": requirements[:6000],
        "profile": profile[:3000],
        "publication_stats": stats,
        "author": {
            key: author.get(key)
            for key in ("title", "institutions", "works_count", "citation_count")
            if author.get(key)
        },
        "papers": papers,
        "analysis": analysis,
        "paper_excerpts": excerpts,
    }
    if include_report:
        context["current_report"] = report
    text = json.dumps(context, ensure_ascii=False, indent=2)
    if len(text) > max_chars:
        text = text[: max_chars - 40] + "\n...（上下文过长，已截断）"
    return text
