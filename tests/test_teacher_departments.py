"""教师院系名单解析测试。"""
from pathlib import Path

from core.teacher_departments import (
    DEPARTMENTS_ENV,
    load_teacher_departments,
    parse_teacher_departments,
)


def test_parse_teacher_departments_handles_tabs_and_duplicates():
    text = (
        "乔宏\t量子科技学院\n"
        "\n"
        "朱守华\t理论物理研究所\n"
        "张霖\t大气与海洋科学系\n"
        "张霖\t大气与海洋科学系\n"
    )

    mapping = parse_teacher_departments(text)

    assert mapping["乔宏"] == "量子科技学院"
    assert mapping["朱守华"] == "理论物理研究所"
    assert mapping["张霖"] == "大气与海洋科学系"


def test_load_teacher_departments_from_workspace_root(tmp_path: Path):
    (tmp_path / "mnote.txt").write_text(
        "乔宏\t量子科技学院\n朱守华\t理论物理研究所\n", encoding="utf-8"
    )

    mapping = load_teacher_departments(tmp_path)

    assert mapping == {
        "乔宏": "量子科技学院",
        "朱守华": "理论物理研究所",
    }


def test_load_teacher_departments_env_override(tmp_path: Path, monkeypatch):
    custom = tmp_path / "departments.tsv"
    custom.write_text("李老师\t技术物理系\n", encoding="utf-8")
    monkeypatch.setenv(DEPARTMENTS_ENV, str(custom))

    mapping = load_teacher_departments(tmp_path)

    assert mapping == {"李老师": "技术物理系"}


def test_load_teacher_departments_missing_file_returns_empty(tmp_path: Path):
    assert load_teacher_departments(tmp_path) == {}
