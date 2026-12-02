from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any


def _latest_pdf_manifest(workspace_root: Path) -> Path | None:
    """定位最新一次 doi2pdf 运行的 pdf_manifest。"""
    state_dir = workspace_root / "state" / "doi2pdf"
    if not state_dir.is_dir():
        return None
    runs = sorted([p for p in state_dir.iterdir() if p.is_dir()])
    if not runs:
        return None
    manifest = runs[-1] / "doi2pdf_pdf_manifest.json"
    return manifest if manifest.exists() else None


def prepare_analysis_data(teacher: str, workspace_root: Path) -> dict[str, Any]:
    """把平铺的 md 整理进 main/，并把 *_meta.json 聚合成 metadata_items.json。

    分析层（WorkflowOrchestrator）的硬性最小输入是 data/<teacher>/main/*.md，
    可选 data/<teacher>/metadata_items.json（旧格式：文件名 -> 元数据映射）。
    """
    teacher_dir = workspace_root / "data" / teacher
    if not teacher_dir.is_dir():
        raise FileNotFoundError(f"数据目录不存在: {teacher_dir}")

    main_dir = teacher_dir / "main"
    main_dir.mkdir(parents=True, exist_ok=True)

    # 1) md -> main/（教授代表作）
    md_files = sorted(teacher_dir.glob("*.md"))
    for md in md_files:
        shutil.copy2(md, main_dir / md.name)

    # 2) 从最新 pdf_manifest 反查 doi（pdf stem -> doi）
    doi_map: dict[str, str] = {}
    manifest = _latest_pdf_manifest(workspace_root)
    if manifest is not None:
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            for item in data.get("items", []):
                doi = item.get("doi", "")
                pdf_path = item.get("pdf_path", "")
                stem = Path(pdf_path).stem if pdf_path else ""
                if doi and stem:
                    doi_map[stem] = doi
        except Exception:
            pass

    # 3) *_meta.json -> metadata_items.json（旧格式，文件名映射）
    #    关键：MetadataManager.get_metadata() 用文件名 basename 匹配，
    #    而 md 文件名 = doi_basename（如 10_48550_arxiv_2605_22070.md），
    #    故元数据 key 必须用 md 文件名，不能用真实标题。
    metadata_map: dict[str, dict[str, Any]] = {}
    # 保留已有元数据（例如 ingestion 自动补全的 DOI/作者/年份），避免被清空
    existing_meta_path = teacher_dir / "metadata_items.json"
    if existing_meta_path.exists():
        try:
            loaded = json.loads(existing_meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                metadata_map.update(loaded)
        except Exception:
            pass
    for mf in sorted(teacher_dir.glob("*_meta.json")):
        stem = mf.name[: -len("_meta.json")]
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        entry: dict[str, Any] = {
            "authors": meta.get("authors", []),
            "is_core_journal": True,
        }
        issued = meta.get("issued")
        if issued:
            entry["publish_date"] = str(issued)
        if stem in doi_map:
            entry["doi"] = doi_map[stem]
        metadata_map[f"{stem}.md"] = entry

    meta_path = teacher_dir / "metadata_items.json"
    meta_path.write_text(json.dumps(metadata_map, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "main_count": len(md_files),
        "metadata_count": len(metadata_map),
    }


def generate_portrait(teacher: str, workspace_root: Path, test_mode: bool = False) -> dict[str, Any]:
    """整理数据并调用 WorkflowOrchestrator 生成学术画像报告。"""
    # 分析层会打印 emoji 等字符，Windows GBK 控制台会崩溃，这里做安全重编码
    import sys

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    stats = prepare_analysis_data(teacher, workspace_root)

    from core.workflow_orchestrator import WorkflowOrchestrator

    data_root = workspace_root / "data" / teacher
    orchestrator = WorkflowOrchestrator(
        professor_name=teacher,
        test_mode=test_mode,
        data_root=data_root,
    )
    orchestrator.run()

    report_path = workspace_root / "output" / f"{teacher}_final_report.md"
    return {
        "report": str(report_path),
        "main_count": stats["main_count"],
        "metadata_count": stats["metadata_count"],
    }
