"""教师院系名单解析测试。"""
from pathlib import Path

from core.teacher_departments import (
    DEPARTMENTS_ENV,
    load_teacher_departments,
    normalize_department,
    parse_teacher_departments,
    resolve_teacher_department,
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


def test_parse_teacher_departments_normalizes_aliases_and_skips_generic():
    text = "甲老师\t北京大学\n乙老师\t理论所\n丙老师\t光学所\n"

    mapping = parse_teacher_departments(text)

    assert "甲老师" not in mapping
    assert mapping["乙老师"] == "理论物理研究所"
    assert mapping["丙老师"] == "现代光学研究所"


def test_normalize_department_handles_aliases_and_english_institutions():
    assert normalize_department("光学所") == "现代光学研究所"
    assert normalize_department("北京大学理论物理研究所") == "理论物理研究所"
    assert normalize_department("北京大学物理学院") == ""
    assert normalize_department("Peking University") == ""
    assert normalize_department("芝加哥大学") == ""
    assert normalize_department(
        "State Key Laboratory of Artificial Microstructure and Mesoscopic Physics"
    ) == "人工微结构和介观物理国家重点实验室"


def test_resolve_teacher_department_priority():
    departments = {"李老师": "理论物理研究所"}

    # 教师本人填写的单位优先于管理员对照表。
    assert resolve_teacher_department(
        "李老师", institute="光学所", departments=departments
    ) == "现代光学研究所"
    # 提交单位只是“北京大学”这类泛称时，回退到对照表。
    assert resolve_teacher_department(
        "李老师", institute="北京大学", departments=departments
    ) == "理论物理研究所"
    # 没有对照表时，尝试从公开档案的机构列表识别。
    assert resolve_teacher_department(
        "李老师",
        institute="",
        departments={},
        affiliation="北京大学",
        catalog_institutions=[
            "Peking University",
            "State Key Laboratory of Artificial Microstructure and Mesoscopic Physics",
        ],
    ) == "人工微结构和介观物理国家重点实验室"
    # 字符串形式的机构列表不能被逐字符拆开。
    assert resolve_teacher_department(
        "李老师", catalog_institutions="光学所"
    ) == "现代光学研究所"
    # 完全无法识别时不制造假分组。
    assert resolve_teacher_department(
        "李老师", institute="", departments={}, affiliation="北京大学"
    ) == ""
