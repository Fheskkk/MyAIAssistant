"""storage/positions.py ——当前 PG 事件游标类型。"""

from __future__ import annotations

POSITION_POSTGRES = "postgres_seq"


def current_position_type() -> str:
    return POSITION_POSTGRES


def is_known_position_type(value) -> bool:
    return value == POSITION_POSTGRES
