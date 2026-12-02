from __future__ import annotations

import re
from pathlib import Path
from typing import Any


def _looks_like_doi(line: str) -> bool:
    text = line.strip().lower()
    return text.startswith("10.") and "/" in text and len(text) > 6


def parse_manual_doi_text(text: str) -> list[dict[str, Any]]:
    """解析手动粘贴的原始 DOI 列表（按空白/换行/逗号/分号切分）。

    大小写不敏感去重，保留首次出现顺序，忽略无法识别为 DOI 的 token。
    """
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    for token in re.split(r"[\s,;]+", text):
        doi = token.strip()
        if not doi or not _looks_like_doi(doi):
            continue
        key = doi.lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            {
                "doi": doi,
                "group": "",
                "source": "manual",
            }
        )

    return entries


def parse_atmosphere_results(results_path: str | Path) -> list[dict[str, Any]]:
    path = Path(results_path)
    if not path.exists():
        raise FileNotFoundError(f"results 文件不存在: {path}")

    entries: list[dict[str, Any]] = []
    current_group = ""

    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("="):
            continue
        if not _looks_like_doi(line):
            current_group = line
            continue

        entries.append(
            {
                "doi": line,
                "group": current_group,
                "source": "atmosphere/results.txt",
            }
        )

    return entries