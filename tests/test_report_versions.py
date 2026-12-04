"""报告版本历史测试。"""
from pathlib import Path

import pytest

from core.report_versions import ReportVersionStore


def test_versions_are_append_only_and_restorable(tmp_path: Path):
    store = ReportVersionStore(tmp_path / "versions.db")

    first = store.ensure_initialized("李老师", "# 报告\n\n初始内容\n", author="system")
    assert first["version"] == 1
    assert first["kind"] == "initial"

    second = store.save(
        "李老师",
        "# 报告\n\n第一次修改\n",
        author="reviewer2",
        message="补充说明",
        parent_version=1,
    )
    assert second["version"] == 2
    assert second["author"] == "reviewer2"

    third = store.save(
        "李老师",
        str(store.get("李老师", 1)["content"]),
        author="reviewer3",
        message="恢复初始",
        kind="restore",
        parent_version=2,
    )
    assert third["version"] == 3

    versions = store.list("李老师")
    assert [item["version"] for item in versions] == [3, 2, 1]
    assert "初始内容" in store.get("李老师", 3)["content"]

    diff = store.diff("李老师", 1, 2)
    assert "第一次修改" in diff["diff"]


def test_save_rejects_empty_content(tmp_path: Path):
    store = ReportVersionStore(tmp_path / "versions.db")
    with pytest.raises(ValueError):
        store.save("李老师", "   ", author="reviewer")


def test_delete_for_teacher_removes_only_that_teacher(tmp_path: Path):
    store = ReportVersionStore(tmp_path / "versions.db")
    store.save("李老师", "# 报告\n\n内容\n", author="editor")
    store.save("王老师", "# 报告\n\n内容\n", author="editor")

    assert store.delete_for_teacher("李老师") == 1
    assert store.list("李老师") == []
    assert len(store.list("王老师")) == 1
