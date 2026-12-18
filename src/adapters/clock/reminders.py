"""adapters/clock/reminders.py ——到期提醒声明驱动（只声明事实，不执行提醒）。

每个周期扫描 IntentionView：到期且未触发的意图 append reminder（载荷只含
fire_at/text/context/intention_ref）→ mark_fired → 投 kernel 信箱。
幂等：视图 fired 并集 + 进程内 _declared；墙钟高水位防回拨导致重复声明
（回拨不漏判已过 due，重复声明由 fired 已标挡住）。扫描失败 = 下一轮重扫，
append 失败不置标记（下一轮重试）。
"""

from __future__ import annotations

from datetime import datetime

from loguru import logger

from src.adapters.clock.base import PeriodicDriver
from src.common.timeutil import as_aware, parse_due
from src.events import new_event

_INTENTION_DUE_CONTEXT = "intention 到期"


class ReminderDriver(PeriodicDriver):
    """到期提醒声明（Clock 组合的一个独立循环）。"""

    name = "clock.reminders"

    def __init__(self, storage, queue, intention_view, *, interval: float, now) -> None:
        super().__init__(interval=interval, now=now)
        self._storage = storage
        self._queue = queue
        self._intention_view = intention_view
        self._declared: set[str] = set()      # 同 intention_ref 频控的进程内护栏
        self._wall_high: datetime | None = None  # 墙钟高水位（回拨兜底）

    async def tick(self) -> None:
        now = as_aware(self.now())
        if self._wall_high is None or now > self._wall_high:
            self._wall_high = now
        await self._scan_intentions(self._wall_high)

    @staticmethod
    def _view_entries(view) -> dict:
        """展开 IntentionView.todo_view() 的当前分组列表。"""
        try:
            grouped = view.todo_view()
        except Exception as exc:  # noqa: BLE001 — 视图可丢缓存，下一轮重扫
            logger.warning("扫描视图读取失败（下一轮重扫）：{}", exc)
            return {}
        if not isinstance(grouped, dict):
            return {}
        entries: dict = {}
        for group in grouped.values():
            if not isinstance(group, (list, tuple)):
                continue
            for item in group:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    entries[item["id"]] = item
        return entries

    async def _scan_intentions(self, now: datetime) -> None:
        """逐轮扫描当前意图；仅 due_at 到期且开放的条目声明提醒。"""
        view = self._intention_view
        if view is None:
            return
        entries = self._view_entries(view)
        for item_id, entry in list(entries.items()):
            if not isinstance(entry, dict) or entry.get("fired"):
                continue
            if item_id in self._declared:
                continue
            if entry.get("status") in ("done", "cancelled"):
                continue
            due = parse_due(entry.get("due_at"), now)
            if due is None or due > now:
                continue
            await self._declare(view, str(item_id), entry, due)

    async def _declare(self, view, item_id: str, entry: dict, due: datetime) -> None:
        """先落 reminder，再置 fired，最后投递 kernel 信箱。"""
        text = str(entry.get("title") or "")
        reminder = new_event(
            "reminder",
            None,
            fire_at=due.isoformat(),
            text=text,
            context=_INTENTION_DUE_CONTEXT,
            intention_ref=item_id,
        )
        await self._storage.append(reminder)
        self._declared.add(item_id)
        try:
            view.mark_fired(item_id)
        except Exception as exc:  # noqa: BLE001 — 进程内护栏兜底频控
            logger.warning("视图 fired 置位失败（进程内护栏兜底频控）：{}", exc)
        await self._queue.put(reminder)
        logger.bind(event_id=reminder.event_id, intention_ref=item_id).info(
            "clock 声明到期提醒（fire_at={}）：{}", reminder.payload["fire_at"], text
        )


__all__ = ["ReminderDriver"]
