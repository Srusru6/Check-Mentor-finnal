"""端到端自动化：给定 PDF 输入，直接生成学术画像报告。

流程::

    输入 PDF / 目录 / ZIP / 清单
        -> IngestionPipeline（结构化解析 + 元数据补全 + 规范化）
        -> WorkflowOrchestrator（三大分析工作流 + 综合 + 翻译）
        -> output/<teacher>_final_report.md

该模块是 ``python main.py pdf --input ...`` 与 GUI/流水线共用的入口。
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config
from .ingestion import IngestionPipeline, discover_submission_teacher


def _safe_stdio() -> None:
    """Windows GBK 控制台下安全输出中文/特殊字符。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _derive_teacher(input_path: Path) -> str:
    """从输入推断报告对象名称。

    目录：使用目录名（通常就是教师名）。
    单个 PDF：优先读取文件内嵌作者，其次退回文件名。
    """
    path = input_path
    if path.is_dir():
        return path.resolve().name or "default"
    if path.suffix.lower() == ".pdf":
        try:
            import fitz

            doc = fitz.open(str(path))
            try:
                author = (doc.metadata or {}).get("author") or ""
            finally:
                doc.close()
            first = re.split(r"[;,]\s*|\s+and\s+", author.strip())[0].strip()
            if first:
                return first
        except Exception:
            pass
    return path.stem or "default"


def run_pdf_report(
    input_path: str | Path,
    teacher: str | None = None,
    workspace_root: str | Path | None = None,
    *,
    test_mode: bool = False,
    use_mineru: str = "auto",
    force: bool = False,
    output_language: str = "Chinese",
) -> dict[str, Any]:
    """一站式：PDF -> 规范化数据 -> 分析 -> 报告。

    Args:
        input_path: PDF 文件、包含 PDF 的目录、ZIP 包或清单 JSON。
        teacher: 报告对象名称；缺省从输入路径推导。
        workspace_root: 项目根目录；缺省为仓库根目录。
        test_mode: 仅处理少量论文，便于快速验证。
        use_mineru: ``auto`` / ``always`` / ``never``，控制 MinerU 回退策略。
        force: 忽略转换缓存。
        output_language: 报告正文目标语言（默认中文）。
    """
    _safe_stdio()
    root = Path(workspace_root) if workspace_root else Path(__file__).resolve().parent.parent
    input_path = Path(input_path).expanduser().resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"输入路径不存在: {input_path}")

    auto_teacher = teacher is None
    teacher = (
        teacher
        or discover_submission_teacher(input_path)
        or _derive_teacher(input_path)
    )
    if auto_teacher and re.match(r"^10[._]", teacher):
        print("[WARN] 无法从输入推断教师姓名（看起来像 DOI），建议显式传入 --teacher")
    print(f"\n{'=' * 70}\n📄 自动化报告: {teacher}\n{'=' * 70}")
    print(f"输入: {input_path}")

    # 1) 规范化输入
    pipeline = IngestionPipeline(
        teacher=teacher,
        workspace_root=root,
        use_mineru=use_mineru,
        force=force,
    )
    manifest = pipeline.run(input_path)
    data_root = Path(manifest["data_root"])

    if manifest["counts"]["main"] == 0:
        raise ValueError(
            "没有得到任何 main 论文，无法生成画像报告。"
            f"请检查输入内容: {input_path}"
        )

    # 2) 运行分析工作流
    from .workflow_orchestrator import WorkflowOrchestrator

    orchestrator = WorkflowOrchestrator(
        professor_name=teacher,
        test_mode=test_mode,
        data_root=data_root,
        output_language=output_language,
    )
    orchestrator.run()

    # 3) 确认 / 迁移报告位置
    produced = config.OUTPUT_DIR / f"{teacher}_final_report.md"
    target = root / "output" / f"{teacher}_final_report.md"
    if produced.exists() and produced.resolve() != target.resolve():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(produced, target)

    summary = {
        "module": "pdf_report",
        "status": "success" if target.exists() else "failed",
        "teacher": teacher,
        "input_path": str(input_path),
        "data_root": str(data_root),
        "report": str(target),
        "counts": manifest["counts"],
        "papers": manifest["papers"],
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    run_log = root / "output" / f"{teacher}_report_run.json"
    run_log.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    summary["run_log"] = str(run_log)
    print(f"\n[OK] 报告已生成: {target}")
    return summary
