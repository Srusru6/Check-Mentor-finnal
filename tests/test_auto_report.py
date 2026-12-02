"""端到端接线测试：用假编排器替代 LLM 分析，验证 PDF/文本 -> 报告的文件流转。"""
import json
from pathlib import Path

import core.auto_report as auto_report


class _FakeOrchestrator:
    calls = []

    def __init__(self, professor_name, test_mode, data_root=None, output_language="Chinese",
                 teacher_requirements=None, include_web_research=None):
        _FakeOrchestrator.calls.append(
            {
                "professor_name": professor_name,
                "test_mode": test_mode,
                "data_root": str(data_root),
                "output_language": output_language,
            }
        )
        self.professor_name = professor_name
        self.data_root = Path(data_root)

    def run(self):
        # 校验分析层期望的规范结构已就位
        assert (self.data_root / "main").is_dir()
        assert (self.data_root / "metadata_items.json").exists()
        metadata = json.loads((self.data_root / "metadata_items.json").read_text(encoding="utf-8"))
        assert metadata
        report_dir = auto_report.config.OUTPUT_DIR
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / f"{self.professor_name}_final_report.md").write_text(
            "# fake report\n", encoding="utf-8"
        )


def test_run_pdf_report_end_to_end_with_fake_orchestrator(tmp_path, monkeypatch):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "paper.md").write_text(
        "# A Study of Automated Reports\n\nThis paper studies automated report generation.\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(auto_report.config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(
        "core.workflow_orchestrator.WorkflowOrchestrator", _FakeOrchestrator
    )

    summary = auto_report.run_pdf_report(
        input_path=input_dir,
        teacher="demo",
        workspace_root=tmp_path,
        use_mineru="never",
    )

    assert summary["status"] == "success"
    assert summary["counts"]["main"] == 1
    assert Path(summary["report"]).exists()
    assert Path(summary["run_log"]).exists()
    assert _FakeOrchestrator.calls[-1]["output_language"] == "Chinese"
