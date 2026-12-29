"""recall/chunking.py ——长消息切块。

正文不超过 `max_chars` 时恰好一段；超过时贪心切分：每段不超过 `max_chars`，在
`[max_chars // 2, max_chars]` 的段长窗口里从后往前找断点，优先级为

    空行之后 > 换行之后 > 句末标点之后 > 空白之后 > 硬切

默认 `max_chars` 取 `CHUNK_MAX_CHARS` 与 embedding 模型输入字符预算（按词元上限
留余量换算）中的较小值，避免长片段超过向量模型单条输入上限被拒收。

各段按序拼接必须逐字等于原文：不去空白、不重叠、不改写。本模块只做纯字符串切分，
不读事件、不碰存储；chunk 保存原文片段，不是摘要。
"""

from __future__ import annotations

import re

from src.recall.types import CHUNK_MAX_CHARS
from src.retrieval.config import embedding_input_char_budget

SENTENCE_ENDINGS = "。！？!?；;…"

# 空行：换行、可选的行内空白（含 CRLF 的 \r）、再一个换行。用前瞻捕获，
# 连续的多个换行（"\n\n\n"）每个可能的结尾位置都会命中。
_BLANK_LINE = re.compile(r"(?=(\n[^\S\n]*\n))")


def effective_chunk_max_chars() -> int:
    """对话片段默认字符上界：切片上限与 embedding 模型输入预算取小。"""
    return min(CHUNK_MAX_CHARS, embedding_input_char_budget())


def split_message(text: str, max_chars: int | None = None) -> list[str]:
    """把一条消息正文切成按序拼接等于原文的若干段，每段长度在 1..max_chars。

    空串返回 []；不超过 max_chars 的正文（含恰好 max_chars）返回单段。
    max_chars 缺省 = effective_chunk_max_chars()（按 embedding 模型输入上限留余量）。
    """
    if max_chars is None:
        max_chars = effective_chunk_max_chars()
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError(f"max_chars 必须是正整数：{max_chars!r}")
    total = len(text)
    if total == 0:
        return []
    parts: list[str] = []
    start = 0
    while total - start > max_chars:
        cut = _cut_point(text, start, max_chars)
        parts.append(text[start:cut])
        start = cut
    parts.append(text[start:])
    return parts


def _cut_point(text: str, start: int, max_chars: int) -> int:
    """本段（text[start:cut]）的结束位置，段长落在 [max_chars // 2, max_chars]。"""
    hi = start + max_chars
    lo = start + max(1, max_chars // 2)

    # 1. 空行之后：取窗口内最靠后的一个。
    best = -1
    for match in _BLANK_LINE.finditer(text, start, hi):
        end = match.end(1)
        if end >= lo:
            best = end
    if best != -1:
        return best

    # 2. 换行之后。
    newline = text.rfind("\n", lo - 1, hi)
    if newline != -1:
        return newline + 1

    # 3. 句末标点之后；4. 空白之后。
    for index in range(hi - 1, lo - 2, -1):
        if text[index] in SENTENCE_ENDINGS:
            return index + 1
    for index in range(hi - 1, lo - 2, -1):
        if text[index].isspace():
            return index + 1

    # 5. 窗口里没有任何断点：硬切。
    return hi
