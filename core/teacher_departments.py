"""教师院系对照表。

管理员上传的 ``mnote.txt`` 是“教师姓名 → 院系 / 研究所”的权威名单，
用于首页导师画廊分组和教师主页的单位显示。文件格式为制表符分隔：

    乔宏    量子科技学院

若设置了 ``CHECK_MENTOR_TEACHER_DEPARTMENTS``，优先读取该路径；否则依次
尝试仓库根目录的 ``mnote.txt`` 与 ``config/teacher_departments.tsv``。
文件缺失时返回空表，不阻塞任何页面。
"""
from __future__ import annotations

import os
from pathlib import Path

DEPARTMENTS_ENV = "CHECK_MENTOR_TEACHER_DEPARTMENTS"
DEFAULT_DEPARTMENTS_FILENAME = "mnote.txt"
FALLBACK_DEPARTMENTS_FILENAME = "teacher_departments.tsv"


def parse_teacher_departments(text: str) -> dict[str, str]:
    """解析“姓名<TAB>院系”文本；忽略空行和注释。"""
    mapping: dict[str, str] = {}
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        department = parts[1].strip()
        if name and department:
            mapping.setdefault(name, department)
    return mapping


def load_teacher_departments(
    root: str | Path | None = None,
) -> dict[str, str]:
    """读取教师院系对照表；找不到文件时返回空字典。"""
    base = (
        Path(root)
        if root
        else Path(__file__).resolve().parent.parent
    ).expanduser().resolve()
    candidates: list[Path] = []
    override = os.getenv(DEPARTMENTS_ENV, "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(base / DEFAULT_DEPARTMENTS_FILENAME)
    candidates.append(base / "config" / FALLBACK_DEPARTMENTS_FILENAME)
    for path in candidates:
        try:
            if path.is_file():
                return parse_teacher_departments(
                    path.read_text(encoding="utf-8-sig", errors="replace")
                )
        except OSError:
            continue
    return {}
