"""raw_data 教师提交包（submission.json）适配测试。"""
import json
import zipfile
from pathlib import Path

import pytest

from core.auto_report import run_pdf_report
from core.ingestion import (
    SubmissionAdapter,
    discover_submission_teacher,
    resolve_sources,
)

PROFILE = (
    "The group studies experimental condensed matter physics, focusing on "
    "low-dimensional quantum systems, correlated states, and topological phases."
)


def _submission_data(receipt, teacher, publications, profile=PROFILE):
    return {
        "schemaVersion": 1,
        "receiptId": receipt,
        "teacher": {"name": teacher, "institute": "Quantum Institute", "email": "t@example.org"},
        "publications": publications,
        "sections": [{"id": "s1", "title": "", "format": "md", "content": profile}],
    }


def _publication(title, url, importance, pdf=None):
    return {
        "id": f"pub-{title[:8]}",
        "title": title,
        "url": url,
        "importance": importance,
        "notes": "",
        "pdf": pdf,
    }


def _write_zip(tmp_path, receipt, teacher, publications, extra=None):
    archive = tmp_path / f"submission-{receipt}.zip"
    root = receipt
    data = _submission_data(receipt, teacher, publications)
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(f"{root}/submission.json", json.dumps(data, ensure_ascii=False))
        for name, content in (extra or {}).items():
            zf.writestr(f"{root}/{name}", content)
    return archive


def test_submission_zip_is_parsed(tmp_path):
    pubs = [
        _publication(
            "Superconductivity in twisted bilayer WSe2",
            "https://www.nature.com/articles/s41586-024-08116-2",
            "First observation of correlated superconductivity in a moire semiconductor.",
        ),
        _publication(
            "Extended strange metal in moire Hubbard bands",
            "https://arxiv.org/abs/2610.22307",
            "A new strange-metal regime across a wide range of densities and twist angles.",
        ),
    ]
    archive = _write_zip(tmp_path, "CM-TEST-001", "韩中东", pubs)

    assert discover_submission_teacher(archive) == "韩中东"
    sources = resolve_sources(archive)

    assert len(sources) == 2
    assert all(source.role == "main" for source in sources)
    assert sources[0].metadata_hint["doi"] == "10.1038/s41586-024-08116-2"
    assert sources[1].metadata_hint["arxiv_id"] == "2610.22307"
    assert "Importance" in sources[0].inline_text
    assert "correlated superconductivity" in sources[0].inline_text
    assert "Research group context" in sources[0].inline_text


def test_raw_data_directory_containing_zip(tmp_path):
    pubs = [_publication("A Paper", "https://doi.org/10.1234/test", "Important work.")]
    _write_zip(tmp_path, "CM-TEST-002", "测试老师", pubs)

    sources = resolve_sources(tmp_path)

    assert len(sources) == 1
    assert sources[0].metadata_hint["doi"] == "10.1234/test"


def test_direct_submission_json(tmp_path):
    root = tmp_path / "CM-TEST-003"
    root.mkdir()
    data = _submission_data(
        "CM-TEST-003",
        "李老师",
        [_publication("Direct JSON Paper", "https://arxiv.org/abs/2501.00001", "Short note.")],
    )
    submission = root / "submission.json"
    submission.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    sources = resolve_sources(submission)

    assert len(sources) == 1
    assert sources[0].metadata_hint["arxiv_id"] == "2501.00001"


def test_multiple_submissions_require_explicit_choice(tmp_path):
    _write_zip(
        tmp_path,
        "CM-TEST-004",
        "老师甲",
        [_publication("Paper A", "https://doi.org/10.1234/a", "A")],
    )
    _write_zip(
        tmp_path,
        "CM-TEST-005",
        "老师乙",
        [_publication("Paper B", "https://doi.org/10.1234/b", "B")],
    )

    with pytest.raises(ValueError, match="多个教师提交"):
        resolve_sources(tmp_path)


def test_referenced_pdf_uses_prefix_context(tmp_path):
    pubs = [
        _publication(
            "Referenced PDF Paper",
            "https://doi.org/10.1234/pdf",
            "This work is central to the group's research program.",
            pdf="papers/paper.pdf",
        )
    ]
    archive = _write_zip(
        tmp_path,
        "CM-TEST-006",
        "王老师",
        pubs,
        extra={"papers/paper.pdf": b"%PDF-1.4 fake"},
    )

    sources = resolve_sources(archive)

    assert len(sources) == 1
    assert sources[0].path is not None
    assert sources[0].path.name == "paper.pdf"
    assert "central to the group's research" in sources[0].prefix_text


def test_adapter_registered_for_submission(tmp_path):
    archive = _write_zip(
        tmp_path,
        "CM-TEST-007",
        "赵老师",
        [_publication("Registered", "https://doi.org/10.1234/r", "Registered test.")],
    )
    assert SubmissionAdapter().can_handle(archive)


class _FakeOrchestrator:
    calls = []

    def __init__(self, professor_name, test_mode, data_root=None, output_language="Chinese"):
        _FakeOrchestrator.calls.append(professor_name)
        self.professor_name = professor_name
        self.data_root = Path(data_root)

    def run(self):
        assert (self.data_root / "main").is_dir()
        # auto_report copies from config.OUTPUT_DIR; write there instead
        from core import config

        config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        (config.OUTPUT_DIR / f"{self.professor_name}_final_report.md").write_text(
            "# fake submission report\n", encoding="utf-8"
        )


def test_auto_report_derives_teacher_from_submission(tmp_path, monkeypatch):
    pubs = [
        _publication(
            "Teacher Derived Paper",
            "https://doi.org/10.1234/derive",
            "This paper demonstrates automatic teacher derivation from the submission bundle.",
        )
    ]
    archive = _write_zip(tmp_path, "CM-TEST-008", "钱老师", pubs)

    from core import auto_report, config

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(
        "core.workflow_orchestrator.WorkflowOrchestrator", _FakeOrchestrator
    )
    _FakeOrchestrator.calls.clear()

    summary = run_pdf_report(
        input_path=archive,
        workspace_root=tmp_path,
        use_mineru="never",
    )

    assert summary["status"] == "success"
    assert summary["teacher"] == "钱老师"
    assert _FakeOrchestrator.calls[-1] == "钱老师"
    assert (tmp_path / "output" / "钱老师_final_report.md").exists()
