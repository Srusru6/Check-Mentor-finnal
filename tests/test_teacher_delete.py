"""教师画像文件删除测试（不联网）。"""
import json
from pathlib import Path

from core.teacher_delete import delete_teacher_profile, validate_teacher_name


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_delete_teacher_profile_removes_only_target_files(tmp_path):
    workspace = tmp_path / "workspace"
    cache = tmp_path / "cache"
    teacher = "删除测试老师"
    other = "保留老师"

    _write(workspace / "data" / teacher / "metadata_items.json", "{}")
    _write(workspace / "data" / f"{teacher}+" / "metadata_items.json", "{}")
    _write(workspace / "data" / other / "metadata_items.json", "{}")
    for suffix in ("_final_report.md", "_dashboard.html", "_homepage.html", "_report_run.json", "_regenerate_run.json"):
        _write(workspace / "output" / f"{teacher}{suffix}", "x")
        _write(workspace / "output" / f"{other}{suffix}", "x")
    _write(workspace / "log" / f"{teacher}_contribution_output.json", "{}")
    _write(workspace / "log" / f"{other}_contribution_output.json", "{}")
    _write(cache / f"{teacher}_contribution_analysis_cache.json", "{}")
    _write(cache / f"{other}_contribution_analysis_cache.json", "{}")

    result = delete_teacher_profile(
        workspace,
        teacher,
        cache_dir=cache,
        extra_log_dirs=[workspace / "log"],
    )

    assert result["found"] is True
    assert result["errors"] == []
    assert not (workspace / "data" / teacher).exists()
    assert not (workspace / "data" / f"{teacher}+").exists()
    assert (workspace / "data" / other).is_dir()
    for suffix in ("_final_report.md", "_dashboard.html", "_homepage.html", "_report_run.json", "_regenerate_run.json"):
        assert not (workspace / "output" / f"{teacher}{suffix}").exists()
        assert (workspace / "output" / f"{other}{suffix}").is_file()
    assert not (workspace / "log" / f"{teacher}_contribution_output.json").exists()
    assert (workspace / "log" / f"{other}_contribution_output.json").is_file()
    assert not (cache / f"{teacher}_contribution_analysis_cache.json").exists()
    assert (cache / f"{other}_contribution_analysis_cache.json").is_file()


def test_delete_teacher_profile_is_idempotent(tmp_path):
    result = delete_teacher_profile(
        tmp_path / "workspace", "从未存在的老师", cache_dir=tmp_path / "cache"
    )
    assert result["found"] is False
    assert result["errors"] == []


def test_validate_teacher_name_rejects_path_traversal():
    for value in ("", ".", "..", "../x", "a/b", "a\\b", "a*"):
        try:
            validate_teacher_name(value)
        except ValueError:
            continue
        raise AssertionError(f"应当拒绝: {value!r}")
