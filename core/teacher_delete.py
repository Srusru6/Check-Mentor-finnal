"""删除教师画像及其全部派生文件。

删除范围：

- ``data/<teacher>/`` 与兼容的 ``data/<teacher>+/``
- ``output/<teacher>_final_report.md``、``_dashboard.html``、``_homepage.html`` 与运行摘要
- ``log/<teacher>_*.json``（工作区与当前目录的 ``log/``）
- ``cache/<teacher>_*`` 分析缓存

审核数据库记录、任务记录与上传目录由 Web 层负责清理。所有路径都被限制
在对应父目录内，文件名也经过校验，避免误删其他教师或越界删除。
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any, Iterable

from . import config

OUTPUT_SUFFIXES = (
    "_final_report.md",
    "_dashboard.html",
    "_homepage.html",
    "_report_run.json",
    "_regenerate_run.json",
)

_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def validate_teacher_name(value: str) -> str:
    """删除操作使用的保守名称校验（与 Web 层规则保持一致）。"""
    name = str(value or "").strip()
    if (
        not name
        or name in (".", "..")
        or ".." in name
        or _BAD_NAME_CHARS.search(name)
    ):
        raise ValueError("教师姓名包含非法字符")
    return name


def _remove_path(
    path: Path,
    expected_parent: Path,
    *,
    removed: list[str],
    errors: list[str],
    missing: list[str],
) -> None:
    """删除文件/目录，并确保目标位于 ``expected_parent`` 下。"""
    try:
        exists = path.exists() or path.is_symlink()
    except OSError:
        exists = False
    if not exists:
        missing.append(str(path))
        return

    try:
        if path.is_symlink():
            if path.parent.resolve() != expected_parent.resolve():
                raise ValueError("路径越界")
            path.unlink()
        elif path.is_dir():
            if path.resolve().parent != expected_parent.resolve():
                raise ValueError("路径越界")
            shutil.rmtree(path)
        else:
            if path.resolve().parent != expected_parent.resolve():
                raise ValueError("路径越界")
            path.unlink()
        removed.append(str(path))
    except Exception as exc:  # 删除失败时继续清理其余文件
        errors.append(f"{path}: {exc}")


def _dedupe_dirs(paths: Iterable[Path]) -> list[Path]:
    seen: set[Path] = set()
    result: list[Path] = []
    for path in paths:
        try:
            resolved = Path(path).expanduser().resolve()
        except OSError:
            resolved = Path(path).expanduser()
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(resolved)
    return result


def delete_teacher_profile(
    workspace_root: str | Path,
    teacher: str,
    *,
    cache_dir: str | Path | None = None,
    extra_log_dirs: Iterable[str | Path] = (),
) -> dict[str, Any]:
    """删除教师画像的本地文件，返回删除结果。

    Args:
        workspace_root: 服务端工作区（包含 ``data/``、``output/``、``log/``）。
        teacher: 教师姓名（调用方应已完成权限与存在性校验）。
        cache_dir: 分析缓存目录；默认 ``config.CACHE_DIR``。
        extra_log_dirs: 额外的日志目录（例如服务进程的 ``cwd/log``）。
    """
    teacher = validate_teacher_name(teacher)
    root = Path(workspace_root).expanduser().resolve()
    data_root = root / "data"
    output_root = root / "output"
    cache_root = (
        Path(cache_dir).expanduser().resolve()
        if cache_dir is not None
        else Path(config.CACHE_DIR).expanduser().resolve()
    )

    removed: list[str] = []
    errors: list[str] = []
    missing: list[str] = []

    # 1) 入库数据（含兼容的 <teacher>+ 副目录）
    _remove_path(
        data_root / teacher,
        data_root,
        removed=removed,
        errors=errors,
        missing=missing,
    )
    _remove_path(
        data_root / f"{teacher}+",
        data_root,
        removed=removed,
        errors=errors,
        missing=missing,
    )

    # 2) 报告 / Dashboard / 运行摘要
    for suffix in OUTPUT_SUFFIXES:
        _remove_path(
            output_root / f"{teacher}{suffix}",
            output_root,
            removed=removed,
            errors=errors,
            missing=missing,
        )

    # 3) 日志：工作区 log/、当前目录 log/ 以及调用方指定的目录
    log_dirs = _dedupe_dirs(
        [root / "log", Path.cwd() / "log", Path(config.BASE_DIR) / "log"]
        + [Path(item) for item in extra_log_dirs]
    )
    prefix = f"{teacher}_"
    for log_dir in log_dirs:
        if not log_dir.is_dir():
            continue
        for path in sorted(log_dir.iterdir()):
            if path.name.startswith(prefix) and (
                path.is_file() or path.is_symlink()
            ):
                _remove_path(
                    path,
                    log_dir,
                    removed=removed,
                    errors=errors,
                    missing=missing,
                )

    # 4) 论文级分析缓存
    if cache_root.is_dir():
        for path in sorted(cache_root.iterdir()):
            if path.name.startswith(prefix) and (
                path.is_file() or path.is_symlink()
            ):
                _remove_path(
                    path,
                    cache_root,
                    removed=removed,
                    errors=errors,
                    missing=missing,
                )

    return {
        "teacher": teacher,
        "found": bool(removed),
        "removed": removed,
        "errors": errors,
        "missing": missing,
    }
