"""adapters/clock/reminders.py ——到期提醒声明驱动（只声明事实，不执行提醒）。

每个周期扫描两个独立视图源（IntentionView 的待办/日程/目标，与
ScheduledTaskView 的定时 LLM 任务，006-scheduled-task-decouple）：到期且
未触发的条目各自 append reminder（载荷只含 fire_at/text/context/
intention_ref——字段名延续沿用，定时任务场景下存的是 task_id）→
mark_fired → 投 kernel 信箱。两个视图共用同一个 reminder 事件类型与
ProactiveConsumer 消费入口，不开第二条触发管道；消费侧按 ref 前缀
（int_/sch_）或条目归属分流，本驱动只管"到期即声明"。

幂等：各自视图 fired 并集 + 进程内 _declared（按视图分别维护，频控互不
串扰，虽然 int_/sch_ 前缀不会撞 key，职责隔离更清楚）；墙钟高水位防回拨
导致重复声明（回拨不漏判已过 due，重复声明由 fired 已标挡住）。扫描失败
= 下一轮重扫，append 失败不置标记（下一轮重试）。scheduled_task_view
缺席（未装配）= 该视图零扫描，不影响 intention 半边。
"""

from __future__ import annotations

from datetime import datetime

from loguru import logger

from src.adapters.clock.base import PeriodicDriver
from src.common.timeutil import as_aware, parse_due
from src.events import new_event

_INTENTION_DUE_CONTEXT = "intention 到期"
_SCHEDULED_TASK_DUE_CONTEXT = "定时任务到期"


class ReminderDriver(PeriodicDriver):
    """到期提醒声明（Clock 组合的一个独立循环）。"""

    name = "clock.reminders"

    def __init__(self, storage, queue, intention_view, *, interval: float, now,
                 scheduled_task_view=None) -> None:
        super().__init__(interval=interval, now=now)
        self._storage = storage
        self._queue = queue
        self._intention_view = intention_view
        self._scheduled_task_view = scheduled_task_view
        # 进程内护栏按 (条目, due_at) 记：due_at 推到下一次或改期后要能再次声明
        self._declared: set[tuple[str, str]] = set()        # intention 半边
        self._declared_tasks: set[tuple[str, str]] = set()  # 定时任务半边（各自独立）
        self._wall_high: datetime | None = None    # 墙钟高水位（回拨兜底，两半边共用同一时钟）

    async def tick(self) -> None:
        now = as_aware(self.now())
        if self._wall_high is None or now > self._wall_high:
            self._wall_high = now
        await self._scan_intentions(self._wall_high)
        await self._scan_scheduled_tasks(self._wall_high)

    @staticmethod
    def _view_entries(view) -> dict:
        """展开 view.todo_view()/entries() 的当前分组列表（两个视图同一
        鸭子协议：{分组: [条目…]}，条目自带 id 键）。"""
        try:
            grouped = view.todo_view() if hasattr(view, "todo_view") else view.entries()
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
            if (item_id, str(entry.get("due_at"))) in self._declared:
                continue
            if entry.get("status") in ("done", "cancelled"):
                continue
            due = parse_due(entry.get("due_at"), now)
            if due is None or due > now:
                continue
            await self._declare(
                view, self._declared, str(item_id), entry, due, _INTENTION_DUE_CONTEXT,
            )

    async def _scan_scheduled_tasks(self, now: datetime) -> None:
        """逐轮扫描定时 LLM 任务；仅 due_at 到期且未取消的条目声明提醒。"""
        view = self._scheduled_task_view
        if view is None:
            return
        entries = self._view_entries(view)
        for item_id, entry in list(entries.items()):
            if not isinstance(entry, dict) or entry.get("fired"):
                continue
            if (item_id, str(entry.get("due_at"))) in self._declared_tasks:
                continue
            if entry.get("status") == "cancelled":
                continue
            due = parse_due(entry.get("due_at"), now)
            if due is None or due > now:
                continue
            await self._declare(
                view, self._declared_tasks, str(item_id), entry, due,
                _SCHEDULED_TASK_DUE_CONTEXT,
            )

    async def _declare(self, view, declared: set[tuple[str, str]], item_id: str, entry: dict,
                       due: datetime, context: str) -> None:
        """先落 reminder，再置 fired，最后投递 kernel 信箱（两个视图共用
        同一声明流程，只是频控护栏集合与 context 文案按来源区分）。"""
        text = str(entry.get("title") or "")
        reminder = new_event(
            "reminder",
            None,
            fire_at=due.isoformat(),
            text=text,
            context=context,
            intention_ref=item_id,
        )
        await self._storage.append(reminder)
        declared.add((item_id, str(entry.get("due_at"))))
        try:
            view.mark_fired(item_id)
        except Exception as exc:  # noqa: BLE001 — 进程内护栏兜底频控
            logger.warning("视图 fired 置位失败（进程内护栏兜底频控）：{}", exc)
        await self._queue.put(reminder)
        logger.bind(event_id=reminder.event_id, intention_ref=item_id).info(
            "clock 声明到期提醒（fire_at={}，context={}）：{}",
            reminder.payload["fire_at"], context, text,
        )


__all__ = ["ReminderDriver"]
