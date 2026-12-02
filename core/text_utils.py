"""文本处理工具。

论文正文往往远长于送入 LLM 的预算。朴素地 ``text[:limit]`` 会丢掉结论与
讨论章节，而这恰恰是判断贡献与可参与度的关键。``smart_truncate`` 采用
"头部 + 章节大纲 + 结论/讨论尾部" 的拼装策略，在同等字符预算下保留更多
有效信息。
"""
from __future__ import annotations

import re

# 结论类章节标题（英文 / 中文）
_TAIL_SECTION_HINTS = (
    "conclusion",
    "conclusions",
    "discussion",
    "summary",
    "outlook",
    "future work",
    "结论",
    "讨论",
    "总结",
    "展望",
)

_HEADING_RE = re.compile(r"^#{1,4}\s+.+$", re.MULTILINE)


def _find_tail_section(text: str, start: int) -> int | None:
    """在 ``start`` 之后寻找第一个结论类章节标题的位置。"""
    best: int | None = None
    for hint in _TAIL_SECTION_HINTS:
        pattern = re.compile(
            rf"^#{{1,4}}\s*[^\n]*{re.escape(hint)}[^\n]*$",
            re.IGNORECASE | re.MULTILINE,
        )
        match = pattern.search(text, pos=start)
        if match and (best is None or match.start() < best):
            best = match.start()
    return best


def smart_truncate(text: str, limit: int, head_ratio: float = 0.5) -> str:
    """在 ``limit`` 字符预算内尽量保留论文的关键信息。

    - 文本未超限时原样返回；
    - 超限时保留开头（标题/摘要/引言）、中间章节大纲、结尾的结论/讨论。
    """
    if not text or limit <= 0 or len(text) <= limit:
        return text

    head_budget = max(int(limit * head_ratio), 1)
    tail_budget = max(limit - head_budget, 1)

    head = text[:head_budget]
    tail_start = _find_tail_section(text, head_budget)
    if tail_start is not None:
        tail = text[tail_start : tail_start + tail_budget]
    else:
        # 找不到结论标题时，保留真正的尾部
        tail = text[-tail_budget:]

    # 中间部分只保留章节标题，作为全文大纲
    middle_start = head_budget
    middle_end = max(len(text) - len(tail), middle_start)
    middle = text[middle_start:middle_end]
    headings = _HEADING_RE.findall(middle)[:40]

    outline = ""
    if headings:
        outline = "\n\n[...省略中间正文，章节大纲如下...]\n" + "\n".join(headings) + "\n[...]\n\n"
        # 大纲本身也受预算约束，超出时截断大纲
        max_outline = max(limit // 5, 200)
        if len(outline) > max_outline:
            outline = outline[:max_outline] + "\n[...]\n\n"

    return head.rstrip() + outline + tail.lstrip()
