"""教师院系对照、规范化与解析。

管理员上传的 ``mnote.txt`` 是“教师姓名 → 院系 / 研究所”的对照名单，
用于首页导师画廊分组和教师主页的单位显示。文件格式为制表符分隔：

    乔宏    量子科技学院

若设置了 ``CHECK_MENTOR_TEACHER_DEPARTMENTS``，优先读取该路径；否则依次
尝试仓库根目录的 ``mnote.txt`` 与 ``config/teacher_departments.tsv``。
文件缺失时返回空表，不阻塞任何页面。

解析单个教师单位时按以下优先级取第一个可识别的院系：

1. 教师提交包 ``submission_snapshot.json`` 的 ``institute``（本人填写）；
2. ``mnote.txt`` 对照表（管理员维护，补齐未填单位的教师）；
3. 主页缓存里的单位描述；
4. 公开学术档案中的机构列表（只识别能映射到北大院系的名称）。

这样既不会让过时的对照表覆盖教师本人填写的单位，也能让缺项教师
自动归入正确院系，而不是散落在“未分类”或“北京大学”之下。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, Mapping

DEPARTMENTS_ENV = "CHECK_MENTOR_TEACHER_DEPARTMENTS"
DEFAULT_DEPARTMENTS_FILENAME = "mnote.txt"
FALLBACK_DEPARTMENTS_FILENAME = "teacher_departments.tsv"

# 只写“北大/物理学院”而没有具体院系的描述，不应成为一个分组。
_GENERIC_AFFILIATIONS = {
    "",
    "北京大学",
    "北京大学物理学院",
    "北京大学物理系",
    "北大",
    "北大物理学院",
    "物理学院",
    "pku",
    "pekinguniversity",
    "schoolofphysics",
    "schoolofphysicspekinguniversity",
    "departmentofphysics",
    "departmentofphysicspekinguniversity",
}

# 常见简称 → 规范名称。键会经过 ``_compact``（去空格、标点、转小写）。
_DEPARTMENT_ALIASES = {
    "光学所": "现代光学研究所",
    "光学研究所": "现代光学研究所",
    "现代光学所": "现代光学研究所",
    "现代光学研究所": "现代光学研究所",
    "理论所": "理论物理研究所",
    "理论物理所": "理论物理研究所",
    "理论物理研究所": "理论物理研究所",
    "技术物理所": "技术物理系",
    "技术物理系": "技术物理系",
    "凝聚态所": "凝聚态物理与材料物理研究所",
    "凝聚态物理所": "凝聚态物理与材料物理研究所",
    "凝聚态物理与材料物理研究所": "凝聚态物理与材料物理研究所",
    "量子材料中心": "量子材料科学中心",
    "量子材料科学中心": "量子材料科学中心",
    "量子电子所": "量子电子学研究所",
    "量子电子学研究所": "量子电子学研究所",
    "天体物理所": "天体物理研究所",
    "天体物理研究所": "天体物理研究所",
    "高能物理所": "高能物理研究中心",
    "高能物理研究中心": "高能物理研究中心",
    "等离子体所": "等离子体物理与聚变研究所",
    "等离子体物理与聚变研究所": "等离子体物理与聚变研究所",
    "大气系": "大气与海洋科学系",
    "大气与海洋科学系": "大气与海洋科学系",
    "科维理天文所": "科维理天文与天体物理研究所",
    "科维理天文与天体物理研究所": "科维理天文与天体物理研究所",
    "人工微结构和介观物理全国重点实验室": "人工微结构和介观物理国家重点实验室",
    "人工微结构和介观物理国家重点实验室": "人工微结构和介观物理国家重点实验室",
    "核物理与核技术国家重点实验室": "核物理与核技术国家重点实验室",
    "基础物理实验教学中心": "基础物理实验教学中心",
    "医学物理教研室": "医学物理教研室",
    "量子科技学院": "量子科技学院",
}

# 公开学术档案里的英文机构名 → 规范中文院系。
_ENGLISH_DEPARTMENT_ALIASES = {
    "instituteofmodernoptics": "现代光学研究所",
    "instituteofcondensedmatterandmaterialphysics": "凝聚态物理与材料物理研究所",
    "instituteofcondensedmatterandmaterialsphysics": "凝聚态物理与材料物理研究所",
    "statekeylaboratoryofartificialmicrostructureandmesoscopicphysics": (
        "人工微结构和介观物理国家重点实验室"
    ),
    "statekeylaboratoryforartificialmicrostructuresandmesoscopicphysics": (
        "人工微结构和介观物理国家重点实验室"
    ),
    "internationalcenterforquantummaterials": "量子材料科学中心",
    "instituteoftheoreticalphysics": "理论物理研究所",
    "departmentoftechnicalphysics": "技术物理系",
    "instituteofquantumelectronics": "量子电子学研究所",
    "departmentofatmosphericandoceanicsciences": "大气与海洋科学系",
    "kavliinstituteforastronomyandastrophysics": "科维理天文与天体物理研究所",
    "centerforhighenergyphysics": "高能物理研究中心",
    "instituteofplasmaphysicsandfusion": "等离子体物理与聚变研究所",
    "schoolofphysics": "",
    "departmentofphysics": "",
    "pekinguniversity": "",
}

_CN_PREFIXES = ("北京大学物理学院", "北京大学", "北大物理学院", "北大")
_EN_PREFIXES = (
    "school of physics, peking university",
    "department of physics, peking university",
    "peking university",
    "school of physics",
)
_SPLIT_RE = re.compile(r"[;；、\n]+")
_COMPACT_RE = re.compile(r"[\s·•,，、;；/\\|_.\-—–()（）\[\]【】]+")
_CJK_RE = re.compile(r"[㐀-鿿]")


def _compact(value: str) -> str:
    return _COMPACT_RE.sub("", str(value or "")).lower()


def normalize_department(value: str) -> str:
    """把各种写法的院系名称收敛为统一分组名。

    - 去掉“北京大学 / 北大 / 物理学院”等前缀；
    - 把“光学所”“理论所”等简称还原为全称；
    - 把公开档案中的英文机构名映射为中文院系；
    - 只有“北京大学”这类泛称时返回空字符串，避免产生假分组。
    """
    text = re.sub(r"\s+", " ", str(value or "")).strip(" \t\r\n·•-—,")
    if not text:
        return ""

    compact = _compact(text)
    if compact in _GENERIC_AFFILIATIONS:
        return ""
    if compact in _DEPARTMENT_ALIASES:
        return _DEPARTMENT_ALIASES[compact]
    if compact in _ENGLISH_DEPARTMENT_ALIASES:
        return _ENGLISH_DEPARTMENT_ALIASES[compact]

    for prefix in _CN_PREFIXES:
        if text.startswith(prefix):
            remainder = text[len(prefix):].strip(" ·•-—,，、/")
            return normalize_department(remainder) if remainder else ""

    lowered = text.lower().strip()
    for prefix in _EN_PREFIXES:
        if lowered.startswith(prefix):
            remainder = text[len(prefix):].strip(" ,;·-—")
            return normalize_department(remainder) if remainder else ""

    parts = [part for part in _SPLIT_RE.split(text) if part.strip()]
    if len(parts) > 1:
        for part in parts:
            normalized = normalize_department(part)
            if normalized:
                return normalized
        return ""

    # 非北大的高校名称（如“芝加哥大学”“康奈尔大学”）不是院系分组。
    if text.endswith("大学") and not text.startswith("北京大学"):
        return ""
    # 纯英文且未命中别名时忽略，避免把 University of Chicago 之类当成院系。
    if not _CJK_RE.search(text) and re.search(r"[A-Za-z]", text):
        return ""
    return text


def parse_teacher_departments(text: str) -> dict[str, str]:
    """解析“姓名<TAB>院系”文本；忽略空行、注释和泛称单位。"""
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
        department = normalize_department(parts[1].strip())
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


def _split_candidates(value: object) -> Iterable[str]:
    """把列表或“院系A；院系B”式字符串拆成单个候选单位。"""
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if str(item or "").strip()]
    text = str(value or "").strip()
    if not text:
        return ()
    return [part.strip() for part in _SPLIT_RE.split(text) if part.strip()]


def resolve_teacher_department(
    name: str,
    *,
    institute: str = "",
    affiliation: str = "",
    catalog_institutions: Iterable[str] | None = None,
    departments: Mapping[str, str] | None = None,
) -> str:
    """按优先级解析教师所在院系；无法识别时返回空字符串。"""
    candidates: list[object] = [institute]
    if departments:
        candidates.append(departments.get(str(name or "").strip(), ""))
    candidates.append(affiliation)
    if isinstance(catalog_institutions, str):
        candidates.append(catalog_institutions)
    elif catalog_institutions:
        candidates.extend(catalog_institutions)
    for candidate in candidates:
        for part in _split_candidates(candidate):
            normalized = normalize_department(part)
            if normalized:
                return normalized
    return ""
