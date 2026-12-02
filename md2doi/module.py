from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.state import StateStore, StepRecord


# ── extraction patterns ─────────────────────────────────────────────────

# 旧版 arXiv 编号: archive/YYMMNNN (e.g. quant-ph/9604005, hep-th/9901001)
ARXIV_OLD_RE = re.compile(r"\b([a-z-]+(?:\.[a-z-]+)?/\d{4,7})(?:v\d+)?\b", re.IGNORECASE)
# 新版 arXiv 编号: YYMM.NNNNN (e.g. 2307.14895)
ARXIV_NEW_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")
# DOI 字符串: 10.xxxx/yyyy
DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")


def _is_plausible_arxiv_new(ident: str) -> bool:
    """粗校验新版 arXiv 编号 YYMM.NNNNN：YY ∈ 1991-2026，MM ∈ 01-12。"""
    yy = int(ident[:2])
    mm = int(ident[2:4])
    return (91 <= yy <= 99 or 0 <= yy <= 26) and 1 <= mm <= 12


def _clean_doi(doi: str) -> str:
    return doi.rstrip(".,;)]}>\"'")


def _arxiv_to_doi(arxiv_id: str) -> str:
    # 去掉版本后缀 (e.g. 2307.14895v2 -> 2307.14895)
    arxiv_id = re.sub(r"v\d+$", "", arxiv_id)
    return f"10.48550/arXiv.{arxiv_id}"


def extract_dois_from_markdown(text: str) -> list[dict[str, Any]]:
    """从 Markdown 文本提取 DOI 与 arXiv 编号，单文件内去重。

    返回 [{"doi": ..., "arxiv_id": ...?}, ...]，其中 arXiv 来源会附带
    原始 arXiv ID（供 doi2pdf 直接下载预印本）。
    """
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []

    def add(doi: str, arxiv_id: str | None) -> None:
        key = doi.lower()
        if key in seen:
            return
        seen.add(key)
        item: dict[str, Any] = {"doi": doi}
        if arxiv_id:
            item["arxiv_id"] = arxiv_id
        entries.append(item)

    # arXiv 编号（旧版 + 新版）
    for m in ARXIV_OLD_RE.finditer(text):
        add(_arxiv_to_doi(m.group(1)), m.group(1))
    for m in ARXIV_NEW_RE.finditer(text):
        ident = m.group(1)
        if _is_plausible_arxiv_new(ident):
            add(_arxiv_to_doi(ident), ident)

    # 正文 DOI 字符串
    for m in DOI_RE.finditer(text):
        add(_clean_doi(m.group(0)), None)

    return entries


@dataclass
class Md2DoiModule:
    context: Any
    state_store: StateStore = field(init=False)

    def __post_init__(self) -> None:
        self.state_store = StateStore(self.context.state_root)

    def _resolve_md_files(self, input_path: Path | None) -> list[Path]:
        if input_path is None:
            root = self.context.workspace_root / "data"
            return sorted(root.rglob("*.md")) if root.exists() else []
        p = Path(input_path)
        if p.is_dir():
            return sorted(p.rglob("*.md"))
        if p.is_file():
            return [p]
        return []

    def run(
        self,
        input_path: Path | None = None,
        output_path: Path | None = None,
        run_id: str = "latest",
    ) -> dict[str, Any]:
        self.state_store.save_step(
            run_id,
            StepRecord(
                name="start",
                status="running",
                message="从 Markdown 提取 DOI 与 arXiv 编号",
                extra={
                    "input_path": str(input_path) if input_path else "",
                    "output_path": str(output_path) if output_path else "",
                },
            ),
        )

        md_files = self._resolve_md_files(input_path)
        items: list[dict[str, Any]] = []
        seen: set[str] = set()

        for f in md_files:
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for entry in extract_dois_from_markdown(text):
                key = entry["doi"].lower()
                if key in seen:
                    continue
                seen.add(key)
                entry["group"] = f.stem
                entry["source"] = "md2doi"
                items.append(entry)

        manifest = {
            "module": "md2doi",
            "run_id": run_id,
            "input_path": str(input_path) if input_path else "",
            "output_path": str(output_path) if output_path else "",
            "items": items,
            "doi_source": {
                "method": "md2doi",
                "input": str(input_path) if input_path else str(self.context.workspace_root / "data"),
                "dedup_key": "doi",
            },
        }
        manifest_path = self.context.state_root / run_id / "md2doi_doi_manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with open(manifest_path, "w", encoding="utf-8") as fp:
            json.dump(manifest, fp, ensure_ascii=False, indent=2)

        # 生成人类可读的提取报告（按来源分组）
        arxiv_count = sum(1 for it in items if it.get("arxiv_id"))
        doi_count = len(items) - arxiv_count
        by_group: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            by_group.setdefault(it.get("group", ""), []).append(it)

        report_lines = [
            "MD2DOI 提取报告",
            "=" * 60,
            f"运行 ID: {run_id}",
            f"输入: {str(input_path) if input_path else str(self.context.workspace_root / 'data')}",
            f"统计: 总数 {len(items)} | arXiv 编号 {arxiv_count} | 纯 DOI {doi_count} | 来源文件 {len(md_files)}",
            "",
        ]
        for group, group_items in sorted(by_group.items()):
            report_lines.append(f"---- 来源: {group} ({len(group_items)} 条) ----")
            for it in group_items:
                tag = "[arxiv]" if it.get("arxiv_id") else "[doi  ]"
                report_lines.append(f"{tag} {it['doi']}")
            report_lines.append("")

        report_path = manifest_path.parent / "md2doi_report.txt"
        report_path.write_text("\n".join(report_lines), encoding="utf-8")

        self.state_store.save_step(
            run_id,
            StepRecord(
                name="finish",
                status="success" if items else "stub",
                message=f"提取完成: {len(items)} 条 DOI（来自 {len(md_files)} 个 Markdown 文件）",
            ),
        )

        return {
            "module": "md2doi",
            "status": "success" if items else "stub",
            "doi_manifest": str(manifest_path),
            "report": str(report_path),
            "progress_log": str(self.context.log_root / f"{run_id}.log"),
            "items_count": len(items),
            "notes": [
                f"从 {len(md_files)} 个 Markdown 文件提取 {len(items)} 条唯一 DOI",
                "arXiv 编号已映射为 10.48550/arXiv.XXXX",
            ],
        }
