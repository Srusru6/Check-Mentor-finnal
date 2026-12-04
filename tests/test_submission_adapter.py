"""raw_data 教师提交包（submission.json）适配测试。"""
import json
import zipfile
from pathlib import Path

import pytest

from core.auto_report import run_pdf_report, run_pdf_reports_batch
from core.ingestion import (
    SubmissionAdapter,
    discover_submission_teacher,
    extract_submission_snapshot,
    extract_teacher_requirements,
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
    requirements = []

    def __init__(self, professor_name, test_mode, data_root=None, output_language="Chinese",
                 teacher_requirements=None, include_web_research=None):
        _FakeOrchestrator.calls.append(professor_name)
        _FakeOrchestrator.requirements.append(teacher_requirements)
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


def test_info_json_with_field_aliases(tmp_path):
    root = tmp_path / "submission-ALT-001"
    root.mkdir()
    data = {
        "basicInfo": {"name": "孙老师", "affiliation": "材料科学学院"},
        "papers": [
            {
                "paperTitle": "Moire superconductivity in a semiconductor",
                "link": "https://doi.org/10.5555/moire.2024",
                "journal": "Nature Physics",
                "year": 2024,
                "summary": "A correlated superconducting state in a moire superlattice.",
            },
            {
                "title": "中文论文标题",
                "doi": "10.5555/chinese.2023",
                "importance": "该工作建立了新的材料体系。",
            },
        ],
    }
    (root / "info.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    assert discover_submission_teacher(root) == "孙老师"
    sources = resolve_sources(root)

    assert len(sources) == 2
    assert sources[0].metadata_hint["doi"] == "10.5555/moire.2024"
    assert sources[1].metadata_hint["doi"] == "10.5555/chinese.2023"
    assert "Nature Physics" in sources[0].inline_text
    assert "2024" in sources[0].inline_text
    assert "新的材料体系" in sources[1].inline_text


def test_nested_section_items_are_publications(tmp_path):
    root = tmp_path / "nested"
    root.mkdir()
    data = {
        "teacherName": "周老师",
        "sections": [
            {
                "title": "代表性成果",
                "items": [
                    {
                        "articleTitle": "Topological corner states",
                        "sourceUrl": "https://arxiv.org/abs/2503.00003",
                        "contribution": "First experimental observation.",
                    }
                ],
            }
        ],
    }
    (root / "data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    sources = resolve_sources(root)

    assert len(sources) == 1
    assert sources[0].metadata_hint["arxiv_id"] == "2503.00003"
    assert "First experimental observation" in sources[0].inline_text
    assert "周老师" in sources[0].inline_text


def test_summary_markdown_and_cjk_pdf_matching(tmp_path):
    root = tmp_path / "summary-only"
    (root / "papers").mkdir(parents=True)
    summary = """# 导师资料提交 CM-SUMMARY-001

- 姓名：吴老师
- 单位：物理系

## 本次提交说明

课题组研究低维量子材料。

## 重要论文

### 1. 二维超导研究

- 链接：https://doi.org/10.7777/cjk.2025
- 重要性说明：首次在二维体系中观察到超导现象。
"""
    (root / "summary.md").write_text(summary, encoding="utf-8")
    (root / "papers" / "二维超导研究.pdf").write_bytes(b"%PDF-1.4 fake")

    assert discover_submission_teacher(root) == "吴老师"
    sources = resolve_sources(root)

    assert len(sources) == 1
    assert sources[0].path is not None
    assert sources[0].path.name == "二维超导研究.pdf"
    assert sources[0].metadata_hint["doi"] == "10.7777/cjk.2025"
    assert "首次在二维体系中观察到超导现象" in sources[0].prefix_text


def test_manifest_teacher_field_is_detected(tmp_path):
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4 fake")
    manifest = tmp_path / "input.json"
    manifest.write_text(
        json.dumps(
            {"teacher": "张三", "papers": [{"path": "a.pdf", "role": "main"}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    assert discover_submission_teacher(manifest) == "张三"
    sources = resolve_sources(manifest)
    assert len(sources) == 1
    assert sources[0].path == (tmp_path / "a.pdf").resolve()


def test_top_level_publication_list_json(tmp_path):
    manifest = tmp_path / "papers.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "title": "List Paper",
                    "url": "https://arxiv.org/abs/2502.00002",
                    "importance": "This is a list-style submission.",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    sources = resolve_sources(manifest)

    assert len(sources) == 1
    assert sources[0].metadata_hint["arxiv_id"] == "2502.00002"


def test_summary_only_profile_becomes_inline_source(tmp_path):
    root = tmp_path / "profile-only"
    root.mkdir()
    (root / "summary.md").write_text(
        "# 教师资料\n\n- 姓名：郑老师\n- 单位：化学系\n\n研究方向为催化化学。\n",
        encoding="utf-8",
    )

    assert discover_submission_teacher(root) == "郑老师"
    sources = resolve_sources(root)

    assert len(sources) == 1
    assert sources[0].path is None
    assert "research profile" in sources[0].inline_text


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
    _FakeOrchestrator.requirements.clear()

    summary = run_pdf_report(
        input_path=archive,
        workspace_root=tmp_path,
        use_mineru="never",
    )

    assert summary["status"] == "success"
    assert summary["teacher"] == "钱老师"
    assert _FakeOrchestrator.calls[-1] == "钱老师"
    # 提交包中的教师要求会以最高优先级传给编排器
    assert PROFILE in _FakeOrchestrator.requirements[-1]
    assert (tmp_path / "output" / "钱老师_final_report.md").exists()
    requirements_file = tmp_path / "data" / "钱老师" / "teacher_requirements.md"
    assert requirements_file.exists()
    assert PROFILE in requirements_file.read_text(encoding="utf-8")


def test_batch_processes_every_submission(tmp_path, monkeypatch):
    _write_zip(
        tmp_path,
        "CM-BATCH-001",
        "教师甲",
        [_publication("Batch Paper A", "https://doi.org/10.1234/batch-a", "A")],
    )
    _write_zip(
        tmp_path,
        "CM-BATCH-002",
        "教师乙",
        [_publication("Batch Paper B", "https://doi.org/10.1234/batch-b", "B")],
    )

    from core import config

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(
        "core.workflow_orchestrator.WorkflowOrchestrator", _FakeOrchestrator
    )

    summary = run_pdf_reports_batch(input_path=tmp_path, workspace_root=tmp_path)

    assert summary["status"] == "success"
    assert summary["total"] == 2
    assert summary["succeeded"] == 2
    assert summary["failed"] == 0
    assert {report["teacher"] for report in summary["reports"]} == {"教师甲", "教师乙"}
    assert (tmp_path / "output" / "pdf_report_batch.json").exists()


def test_teacher_requirements_keep_message_after_publication_table(tmp_path):
    document = """# 王教授「学术码头」导师学术画像——提交材料

> **使用说明**：本文档供提交时直接复制使用。
> 提交前建议由王老师本人审阅定稿。

## 一、导师基本信息

| 字段 | 内容 |
| --- | --- |
| 姓名 | 王老师 |
| 单位 | 物理学院 |

### 个人简介（供「简介」栏填写）

王老师研究量子材料与拓扑物态。

### 研究方向简介（供「研究方向」栏填写）

课题组聚焦拓扑量子物态与量子输运。

## 二、代表性论文（1 篇）

| # | 标题 |
| --- | --- |
| 1 | Paper Title That Must Not Appear |

## 三、导师寄语

欢迎对拓扑物态感兴趣的同学加入课题组！

## 四、备选论文

| # | 标题 |
| --- | --- |
| 1 | Backup Paper Must Not Appear |
"""
    root = tmp_path / "submission"
    root.mkdir()
    (root / "submission.json").write_text(
        json.dumps(
            {
                "teacher": {"name": "王老师", "institute": "物理学院"},
                "sections": [{"title": "", "format": "md", "content": document}],
                "publications": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    requirements = extract_teacher_requirements(root)
    snapshot = extract_submission_snapshot(root, teacher="王老师")

    assert "王老师研究量子材料" in requirements
    assert "聚焦拓扑量子物态" in requirements
    assert "欢迎对拓扑物态感兴趣" in requirements
    assert "使用说明" not in requirements
    assert "Paper Title That Must Not Appear" not in requirements
    assert "Backup Paper Must Not Appear" not in requirements

    assert "王老师研究量子材料" in snapshot["profile"]
    assert "聚焦拓扑量子物态" in snapshot["profile"]
    assert "使用说明" not in snapshot["profile"]
    assert "Paper Title That Must Not Appear" not in snapshot["profile"]
    assert "欢迎对拓扑物态感兴趣" in snapshot["requirements"]


def test_teacher_requirements_exclude_publications(tmp_path):
    pubs = [
        _publication(
            "A Paper Title That Must Not Become A Requirement",
            "https://doi.org/10.1234/req",
            "Publication importance note.",
        )
    ]
    archive = _write_zip(tmp_path, "CM-REQ-001", "李老师", pubs)

    requirements = extract_teacher_requirements(archive)

    assert PROFILE in requirements
    assert "A Paper Title That Must Not Become A Requirement" not in requirements


def test_requirements_block_marks_priority_order():
    from core.workflows.base import BaseWorkflow

    workflow = BaseWorkflow(None, requirements="方向一：拓扑量子物态")
    block = workflow.requirements_block()

    assert "PRIORITY 1" in block
    assert "方向一：拓扑量子物态" in block
    assert "PRIORITY 2" in block

    empty_block = BaseWorkflow(None).requirements_block()
    assert "PRIORITY 2" in empty_block
