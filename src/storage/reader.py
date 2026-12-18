"""storage/reader.py ——当前 PostgreSQL 事件流的顺序读取面。

所有查询都使用 PG 全局 seq，事件按 seq 顺序逐条产出。``root`` 只是保持调用
签名一致，不参与读取：事件权威只由存储配置决定。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

from src.events import Event
from src.storage.config import resolve_storage_config


def iter_events(
    root: Path,
    since: tuple[date, int] | None = None,
) -> Iterator[Event]:
    """按 PG 全局顺序产出事件。"""
    for _day, _line, event in iter_event_positions(root, since=since):
        yield event


def iter_event_positions(
    root: Path,
    since: tuple[date, int] | None = None,
) -> Iterator[tuple[date, int, Event]]:
    """产出 ``(事件日, events.seq, Event)``。"""
    del root
    from src.storage.pg_event_store import iter_event_positions as pg_positions

    config = resolve_storage_config()
    yield from pg_positions(config.dsn, schema=config.schema, since=since)


def iter_session_events(
    root: Path,
    session_id: str,
) -> Iterator[Event]:
    """只查询指定会话的当前 PG 事件。"""
    del root
    from src.storage.pg_event_store import iter_session_events as pg_session_events

    config = resolve_storage_config()
    yield from pg_session_events(config.dsn, session_id, schema=config.schema)
