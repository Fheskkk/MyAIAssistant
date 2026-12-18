"""common/source_paths.py ——来源路径归一（知识库与来源治理共用的纯函数）。

把请求里的来源路径统一成相对 POSIX 形态，来源治理按同一口径比对路径。
纯函数：无 I/O、无状态。
"""

from __future__ import annotations

from pathlib import PurePosixPath


def normalize_path(value) -> str:
    """来源路径归一：反斜杠 → POSIX、去 ./ 前缀与首尾分隔符；空值 → ""。"""
    if value is None:
        return ""
    text = str(value).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text or text == ".":
        return ""
    return PurePosixPath(text).as_posix()
