"""common/cursor.py ——列表分页的不透明游标（服务端唯一实现）。

游标对客户端是**不透明字符串**：本模块只保证「编码 → 原样解码」，
不承诺内部格式稳定（客户端不得解析）。格式 = urlsafe base64(``<ts>|<id>``)，
解码失败或时间戳不是合法 ISO-8601 时返回 ``None``，由调用方按「忽略游标、
从第一页开始」降级——不因手改游标值抛 5xx。
"""

from __future__ import annotations

import base64
import binascii
from datetime import datetime

_SEP = "|"


def _parse_timestamp(value: str) -> str | None:
    """游标左侧 → 归一化的 ISO-8601 时间串；非法返回 ``None``。

    Python ``fromisoformat`` 接受的扩展格式（如 ``2026-W01-1``、``20261221T000000``、
    逗号小数秒）PostgreSQL ``timestamptz`` 不认，这里统一转成 ``datetime.isoformat()``
    的规范形态再交给 SQL，避免手改游标触发 503。
    """
    text = str(value or "").strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.isoformat()


def encode_cursor(ts, identity) -> str | None:
    """把排序键（时间戳 + 唯一 ID）编码成游标；缺任一键返回 ``None``。"""
    left = str(ts or "").strip()
    right = str(identity or "").strip()
    if not left or not right:
        return None
    raw = f"{left}{_SEP}{right}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor) -> tuple[str, str] | None:
    """游标 → ``(ts, id)``；空值、编码失败或时间非法均返回 ``None``。"""
    text = str(cursor or "").strip()
    if not text:
        return None
    padded = text + "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    left, sep, right = raw.partition(_SEP)
    if not sep or not left.strip() or not right.strip():
        return None
    ts = _parse_timestamp(left)
    if ts is None:
        return None
    return ts, right.strip()


__all__ = ["decode_cursor", "encode_cursor"]
