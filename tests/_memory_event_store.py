"""测试专用内存事件存储替身（仅用于无 Docker/PostgreSQL 的单元测试）。

生产事件流唯一权威为 PostgreSQL（``src.storage.pg_event_store``）。
本模块只存在于 ``tests/``，模拟 ``PgEventStore`` 的顺序追加、幂等去重、按位点读取，
以及 Web 适配器用到的读面（全局时间线分页 ``timeline_messages``、全局幂等键查询
``find_user_message_by_client_id``），供不启动 PostgreSQL 的单元测试使用；
Docker 集成测试不使用本模块。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

from src.events import TIMELINE_EVENT_TYPES, Event, event_from_json, event_to_json
from src.projections.conversations import message_view
from src.storage.errors import DuplicateEventError

class _Bucket:
    def __init__(self) -> None:
        self.records: list[tuple[date, int, Event]] = []
        self.seen_ids: set[str] = set()
        self.seq: int = 0


_BUCKETS: dict[Path, _Bucket] = {}


def _day_of(ts: str) -> date:
    return datetime.fromisoformat(ts).date()


def lookup_store(root: Path | str | None) -> "MemoryEventStore | None":
    if root is None:
        return None
    try:
        key = Path(root).resolve()
    except OSError:
        return None
    if key not in _BUCKETS:
        return None
    return MemoryEventStore(key)


def unregister_all() -> None:
    _BUCKETS.clear()


class MemoryEventStore:
    """与 PgEventStore 写读接口一致的内存事件存储（测试替身）。

    同一 ``root`` 多次实例化共享同一份底层记录（模拟进程重启后的持久化事件流）。
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        key = self.root.resolve()
        bucket = _BUCKETS.get(key)
        if bucket is None:
            bucket = _Bucket()
            _BUCKETS[key] = bucket
        self._bucket = bucket

    def append_sync(self, event: Event) -> int:
        if event.event_id in self._bucket.seen_ids:
            raise DuplicateEventError(f"重复事件：{event.event_id}")
        # 往返 JSON 以校验事件结构与当前契约一致
        normalized = event_from_json(event_to_json(event))
        self._bucket.seq += 1
        self._bucket.seen_ids.add(normalized.event_id)
        self._bucket.records.append((_day_of(normalized.ts), self._bucket.seq, normalized))
        return self._bucket.seq

    async def append(self, event: Event) -> int:
        return self.append_sync(event)

    def iter_event_positions(
        self,
        since: tuple[date, int] | None = None,
    ) -> Iterator[tuple[date, int, Event]]:
        for day, seq, event in list(self._bucket.records):
            if since is not None and (day, seq) <= since:
                continue
            yield day, seq, event

    def iter_events(self, since: tuple[date, int] | None = None) -> Iterator[Event]:
        for _day, _seq, event in self.iter_event_positions(since=since):
            yield event

    def iter_session_events(self, session_id: str) -> Iterator[Event]:
        for _day, _seq, event in list(self._bucket.records):
            if event.session_id == session_id:
                yield event

    def timeline_messages(self, *, limit: int,
                          before: tuple[str, str] | None = None,
                          anchor: str | None = None) -> dict[str, Any]:
        """全局时间线 keyset 分页（与 PgEventStore.timeline_messages 同语义）：
        包含 message 与安排通知卡片来源事件（intention_created / intention_cancelled）。"""
        messages = [
            event for _day, _seq, event in list(self._bucket.records)
            if event.type in TIMELINE_EVENT_TYPES
        ]
        messages.sort(key=lambda event: (event.ts, event.event_id), reverse=True)
        total = len(messages)
        size = max(0, int(limit))
        if anchor:
            row = next((e for e in messages if e.event_id == anchor), None)
            if row is None:
                return {"events": [], "total": total, "has_more": False,
                        "has_newer": False, "anchor_found": False}
            index = messages.index(row)
            page = messages[index:index + size] if size > 0 else []
            return {
                "events": page,
                "total": total,
                "has_more": total > index + size,
                "has_newer": index > 0,
                "anchor_found": True,
            }
        if before is not None:
            cursor_ts, cursor_id = before
            remaining = [
                e for e in messages
                if e.ts < cursor_ts or (e.ts == cursor_ts and e.event_id < cursor_id)
            ]
        else:
            remaining = messages
        page = remaining[:size] if size > 0 else []
        return {
            "events": page,
            "total": total,
            "has_more": len(remaining) > size,
            "has_newer": before is not None,
            "anchor_found": True,
        }

    def intention_events(self) -> list[Event]:
        """按写入顺序返回 intention 事件族（与 PgEventStore.intention_events 同语义）。"""
        return [
            event for _day, _seq, event in list(self._bucket.records)
            if event.type in (
                "intention_created", "intention_updated", "intention_cancelled",
            )
        ]

    def find_user_message_by_client_id(
        self, client_message_id: str
    ) -> Event | None:
        """全局第一条携带该 client_message_id 的 message 事件，没有则 None（对应 PG 的定向查询）。"""
        for _day, _seq, event in list(self._bucket.records):
            if (
                event.type == "message"
                and event.payload.get("client_message_id") == client_message_id
            ):
                return event
        return None

    def close(self) -> None:
        return None
