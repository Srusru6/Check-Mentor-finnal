"""教师 Skill 打包测试。"""
import io
import json
import zipfile
from pathlib import Path

from core.teacher_skill import build_skill_context, build_teacher_skill


def _seed(root: Path, teacher: str = "李老师") -> None:
    data = root / "data" / teacher
    (data / "main").mkdir(parents=True)
    (data / "main" / "p1.md").write_text("# Paper\n\nContent.\n", encoding="utf-8")
    (data / "metadata_items.json").write_text(
        json.dumps({"p1.md": {"title": "Paper"}}), encoding="utf-8"
    )
    (data / "publication_catalog.json").write_text(
        json.dumps(
            {
                "teacher": teacher,
                "stats": {"total": 1},
                "author": {"title": "Li"},
                "papers": [{"title": "Paper", "year": 2025}],
            }
        ),
        encoding="utf-8",
    )
    (data / "submission_snapshot.json").write_text(
        json.dumps(
            {
                "teacher": teacher,
                "institute": "理论物理研究所",
                "requirements": "## 导师寄语\n\n欢迎本科生加入。\n\n## 导师备注\n\n内部邮箱：x@example.com",
                "profile": "研究拓扑物态。",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "output").mkdir(parents=True, exist_ok=True)
    (root / "output" / f"{teacher}_final_report.md").write_text(
        "# 报告\n\n## 一、核心研究贡献\n\n正文。\n", encoding="utf-8"
    )
    log = root / "log"
    log.mkdir()
    (log / f"{teacher}_contribution_output.json").write_text(
        json.dumps({"contribution_summary": "拓扑研究"}), encoding="utf-8"
    )


def test_build_skill_contains_sources_and_excludes_internal_notes(tmp_path: Path):
    _seed(tmp_path)

    data, filename, manifest = build_teacher_skill("李老师", tmp_path)
    assert filename.endswith(".zip")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        assert "SKILL.md" in names
        assert "references/report.md" in names
        assert "references/teacher_requirements.md" in names
        assert "references/papers/p1.md" in names
        assert "references/analysis/李老师_contribution_output.json" in names
        requirements = archive.read("references/teacher_requirements.md").decode("utf-8")
        assert "欢迎本科生加入。" in requirements
        assert "x@example.com" not in requirements
        skill = archive.read("SKILL.md").decode("utf-8")
        assert "李老师" in skill
    assert manifest["paper_files"] == 1
    assert manifest["analysis_files"] == 1


def test_build_skill_context_includes_requirements_and_report(tmp_path: Path):
    _seed(tmp_path)

    context = build_skill_context("李老师", tmp_path, max_chars=20_000)
    assert "欢迎本科生加入。" in context
    assert "核心研究贡献" in context
    assert "拓扑研究" in context
