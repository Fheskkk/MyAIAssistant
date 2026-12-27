"""时钟拆分后的驱动集合：提醒声明、独立循环与故障隔离、Clock 组合面。

覆盖 A6 验收口径：每个驱动独立启停/独立日志/独立降级；一个驱动失败或变慢不影响
其他；提醒的触发时刻、幂等与补偿语义与拆分前一致（只用合成事件与内存替身）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from loguru import logger

from src.adapters.clock import (
    Clock,
    PeriodicDriver,
    ReminderDriver,
)
from src.common.timeutil import SHANGHAI
from src.events import Event, new_event


class MemoryStorage:
    """最小事件写面（只记录 append 的事件；root 供 T0 扫描路径使用）。"""

    def __init__(self, root):
        self.root = root
        self.events: list[Event] = []

    async def append(self, event: Event) -> int:
        self.events.append(event)
        return len(self.events)


class FakeView:
    """IntentionView 替身：todo_view + mark_fired（fired 置位会写回条目）。"""

    def __init__(self, items):
        self.items = {item["id"]: dict(item) for item in items}

    def todo_view(self):
        return {"open": list(self.items.values())}

    def mark_fired(self, item_id):
        self.items[item_id]["fired"] = True


def _moment(hour=12, minute=0, day=13):
    return datetime(2026, 12, day, hour, minute, tzinfo=SHANGHAI)


def _clock_now(moment):
    return lambda: moment["now"]


# ---------------------------------------------------------------- 提醒声明


def _reminder_driver(tmp_path, view, moment):
    return ReminderDriver(
        MemoryStorage(tmp_path), asyncio.Queue(), view,
        interval=45.0, now=_clock_now(moment))


def test_reminder_driver_declares_due_intention_once(tmp_path):
    moment = {"now": _moment(12, 0)}
    view = FakeView([{"id": "int_1", "title": "喝水",
                      "due_at": _moment(11, 0).isoformat(), "fired": False}])
    driver = _reminder_driver(tmp_path, view, moment)

    async def scenario():
        await driver.tick()
        await driver.tick()  # 同一条目第二轮不再声明
        return driver._queue

    queue = asyncio.run(scenario())

    events = driver._storage.events
    assert [event.type for event in events] == ["reminder"]
    assert set(events[0].payload) == {"fire_at", "text", "context", "intention_ref"}
    assert events[0].payload["intention_ref"] == "int_1"
    assert events[0].payload["text"] == "喝水"
    assert view.items["int_1"]["fired"] is True
    assert queue.qsize() == 1  # 投递 kernel 信箱一次


def test_reminder_driver_skips_future_done_cancelled_and_fired_items(tmp_path):
    moment = {"now": _moment(12, 0)}
    view = FakeView([
        {"id": "future", "title": "晚点", "due_at": _moment(13, 0).isoformat(), "fired": False},
        {"id": "done", "title": "已完成", "due_at": _moment(11, 0).isoformat(),
         "fired": False, "status": "done"},
        {"id": "cancelled", "title": "已取消", "due_at": _moment(11, 0).isoformat(),
         "fired": False, "status": "cancelled"},
        {"id": "fired", "title": "已提醒", "due_at": _moment(11, 0).isoformat(), "fired": True},
        {"id": "no_due", "title": "无期限", "fired": False},
    ])
    driver = _reminder_driver(tmp_path, view, moment)

    asyncio.run(driver.tick())

    assert driver._storage.events == []


def test_reminder_driver_wall_clock_rollback_still_declares_items_due_in_the_gap(tmp_path):
    """回拨兜底：墙钟高水位让回拨期间到期的条目仍被声明；已声明的不会重复。"""
    moment = {"now": _moment(12, 0)}
    view = FakeView([{"id": "first", "title": "第一条",
                      "due_at": _moment(11, 0).isoformat(), "fired": False}])
    driver = _reminder_driver(tmp_path, view, moment)

    async def scenario():
        await driver.tick()
        view.items["second"] = {"id": "second", "title": "第二条",
                                "due_at": _moment(11, 45).isoformat(), "fired": False}
        moment["now"] = _moment(11, 0)  # 时钟回拨：高水位仍是 12:00
        await driver.tick()

    asyncio.run(scenario())

    refs = [event.payload["intention_ref"] for event in driver._storage.events]
    assert refs == ["first", "second"]


def test_reminder_driver_view_failure_only_logs_and_retries(tmp_path):
    moment = {"now": _moment(12, 0)}

    class BrokenView(FakeView):
        broken = True

        def todo_view(self):
            if self.broken:
                raise RuntimeError("view cache gone")
            return super().todo_view()

    view = BrokenView([{"id": "int_1", "title": "喝水",
                        "due_at": _moment(11, 0).isoformat(), "fired": False}])
    driver = _reminder_driver(tmp_path, view, moment)
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")

    async def scenario():
        await driver.tick()      # 视图读取失败：只记日志
        view.broken = False
        await driver.tick()      # 下一轮重扫成功

    try:
        asyncio.run(scenario())
    finally:
        logger.remove(sink)

    assert any("扫描视图读取失败" in str(message) for message in messages)
    assert [event.payload["intention_ref"] for event in driver._storage.events] == ["int_1"]


def test_reminder_driver_declares_again_after_due_time_moves(tmp_path):
    """重复提醒推到下一次、或用户改期后，到点要再次提醒（不靠重启后台）。"""
    moment = {"now": _moment(12, 0)}
    view = FakeView([{"id": "int_1", "title": "喝水",
                      "due_at": _moment(11, 0).isoformat(), "fired": False}])
    driver = _reminder_driver(tmp_path, view, moment)

    async def scenario():
        await driver.tick()
        view.items["int_1"].update(due_at=_moment(11, 0, day=14).isoformat(), fired=False)
        moment["now"] = _moment(12, 0, day=14)
        await driver.tick()

    asyncio.run(scenario())

    assert [event.payload["fire_at"] for event in driver._storage.events] == [
        _moment(11, 0).isoformat(), _moment(11, 0, day=14).isoformat()]


# ----------------------------------------------- 定时任务提醒声明（006-scheduled-task-decouple）


class FakeScheduledTaskView:
    """ScheduledTaskView 替身：entries() + mark_fired（同 IntentionView 鸭子协议，
    但方法名是 entries() 不是 todo_view()，验证 ReminderDriver 两者都兼容）。"""

    def __init__(self, items):
        self.items = {item["id"]: dict(item) for item in items}

    def entries(self):
        return {"open": list(self.items.values())}

    def mark_fired(self, item_id):
        self.items[item_id]["fired"] = True


def _reminder_driver_with_both(tmp_path, intention_view, scheduled_task_view, moment):
    return ReminderDriver(
        MemoryStorage(tmp_path), asyncio.Queue(), intention_view,
        interval=45.0, now=_clock_now(moment),
        scheduled_task_view=scheduled_task_view)


def test_reminder_driver_scans_scheduled_task_view_independently_of_intention_view(tmp_path):
    """两个视图源各自到期即声明，互不影响（同一轮 tick 两半边都扫）。"""
    moment = {"now": _moment(12, 0)}
    intention_view = FakeView([{"id": "int_1", "title": "喝水",
                               "due_at": _moment(11, 0).isoformat(), "fired": False}])
    scheduled_view = FakeScheduledTaskView([{"id": "sch_1", "title": "每周复盘",
                                            "due_at": _moment(11, 30).isoformat(),
                                            "fired": False}])
    driver = _reminder_driver_with_both(tmp_path, intention_view, scheduled_view, moment)

    asyncio.run(driver.tick())

    refs = {event.payload["intention_ref"] for event in driver._storage.events}
    assert refs == {"int_1", "sch_1"}
    assert intention_view.items["int_1"]["fired"] is True
    assert scheduled_view.items["sch_1"]["fired"] is True


def test_reminder_driver_declares_scheduled_task_context_distinctly(tmp_path):
    """定时任务的 reminder.context 与 intention 的不同文案（供日志与可读性区分；
    消费侧不读 context 字段做决策）。"""
    moment = {"now": _moment(12, 0)}
    scheduled_view = FakeScheduledTaskView([{"id": "sch_1", "title": "每周复盘",
                                            "due_at": _moment(11, 0).isoformat(),
                                            "fired": False}])
    driver = _reminder_driver_with_both(tmp_path, None, scheduled_view, moment)

    asyncio.run(driver.tick())

    assert driver._storage.events[0].payload["context"] == "定时任务到期"


def test_reminder_driver_scheduled_task_half_skips_cancelled_but_not_done(tmp_path):
    """定时任务没有 done 语义，只有 cancelled 终态（与 intention 的
    done/cancelled 双终态不同）。"""
    moment = {"now": _moment(12, 0)}
    scheduled_view = FakeScheduledTaskView([
        {"id": "cancelled", "title": "已取消", "due_at": _moment(11, 0).isoformat(),
         "fired": False, "status": "cancelled"},
        {"id": "open", "title": "仍在跑", "due_at": _moment(11, 0).isoformat(),
         "fired": False, "status": "open"},
    ])
    driver = _reminder_driver_with_both(tmp_path, None, scheduled_view, moment)

    asyncio.run(driver.tick())

    refs = [event.payload["intention_ref"] for event in driver._storage.events]
    assert refs == ["open"]


def test_reminder_driver_without_scheduled_task_view_only_scans_intentions(tmp_path):
    """scheduled_task_view 缺席（未装配）= 该半边零扫描，不影响 intention 半边
    （向后兼容：等价于分离前的行为）。"""
    moment = {"now": _moment(12, 0)}
    intention_view = FakeView([{"id": "int_1", "title": "喝水",
                               "due_at": _moment(11, 0).isoformat(), "fired": False}])
    driver = _reminder_driver(tmp_path, intention_view, moment)  # 不传 scheduled_task_view

    asyncio.run(driver.tick())

    refs = [event.payload["intention_ref"] for event in driver._storage.events]
    assert refs == ["int_1"]


def test_reminder_driver_dual_views_frequency_control_is_independent(tmp_path):
    """两个视图的进程内 _declared 护栏各自独立维护，互不串扰（即使两边恰好
    用了同一个 id 字符串，也不会因为一边已声明就跳过另一边——实际 ID 前缀
    sch_/int_ 不会撞，这里只验证护栏数据结构本身的隔离）。"""
    moment = {"now": _moment(12, 0)}
    intention_view = FakeView([{"id": "same_id", "title": "意图",
                               "due_at": _moment(11, 0).isoformat(), "fired": False}])
    scheduled_view = FakeScheduledTaskView([{"id": "same_id", "title": "定时任务",
                                            "due_at": _moment(11, 0).isoformat(),
                                            "fired": False}])
    driver = _reminder_driver_with_both(tmp_path, intention_view, scheduled_view, moment)

    asyncio.run(driver.tick())

    assert len(driver._storage.events) == 2  # 两边各声明一次，互不因同 id 而短路


# ---------------------------------------------------------------- 独立循环与故障隔离


class CountingDriver(PeriodicDriver):
    name = "clock.counting"

    def __init__(self, *, interval):
        super().__init__(interval=interval, now=lambda: _moment(12, 0))
        self.calls = 0

    async def tick(self) -> None:
        self.calls += 1


class FailingDriver(PeriodicDriver):
    name = "clock.failing"

    def __init__(self, *, interval):
        super().__init__(interval=interval, now=lambda: _moment(12, 0))
        self.calls = 0

    async def tick(self) -> None:
        self.calls += 1
        raise RuntimeError("boom")


class BlockingDriver(PeriodicDriver):
    name = "clock.blocking"

    def __init__(self, *, interval):
        super().__init__(interval=interval, now=lambda: _moment(12, 0))
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def tick(self) -> None:
        self.entered.set()
        await self.release.wait()


def _run_loops(drivers, seconds=0.1):
    async def scenario():
        tasks = [asyncio.create_task(driver.run(), name=driver.name) for driver in drivers]
        await asyncio.sleep(seconds)
        alive = [not task.done() for task in tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return alive

    return asyncio.run(scenario())


def test_a_failing_driver_loop_keeps_running_and_logs_its_own_name():
    failing, healthy = FailingDriver(interval=0.01), CountingDriver(interval=0.01)
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")

    try:
        alive = _run_loops([failing, healthy])
    finally:
        logger.remove(sink)

    assert alive == [True, True]           # 两个循环都活着（失败在循环内消化）
    assert failing.calls >= 2 and healthy.calls >= 2  # 失败驱动继续轮转，健康驱动不受影响
    assert any("clock.failing" in str(message) and "boom" in str(message)
               for message in messages)     # 独立日志字段：驱动名可定位


def test_a_slow_driver_does_not_block_the_reminder_declarations(tmp_path):
    """夜间摄取变慢不得拖住提醒声明（拆分前两者共用同一个维护任务）。"""
    moment = {"now": _moment(12, 0)}
    view = FakeView([{"id": "int_1", "title": "喝水",
                      "due_at": _moment(11, 0).isoformat(), "fired": False}])
    storage = MemoryStorage(tmp_path)
    reminders = ReminderDriver(storage, asyncio.Queue(), view,
                               interval=0.01, now=_clock_now(moment))
    blocking = BlockingDriver(interval=0.01)

    async def scenario():
        tasks = [asyncio.create_task(d.run(), name=d.name) for d in (blocking, reminders)]
        await blocking.entered.wait()
        for _ in range(100):
            if storage.events:
                break
            await asyncio.sleep(0.01)
        declared = len(storage.events)
        blocking.release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return declared

    declared = asyncio.run(scenario())

    assert declared == 1  # 另一个驱动卡住时，提醒照常声明


# ---------------------------------------------------------------- Clock 组合面


def test_clock_composes_four_independent_drivers_with_the_contract_interval(tmp_path):
    storage = MemoryStorage(tmp_path)
    clock = Clock(storage, asyncio.Queue(), None, interval=45)

    assert [driver.name for driver in clock.drivers] == [
        "clock.recall", "clock.soul", "clock.nightly", "clock.reminders"]
    assert clock.interval == 45.0
    assert all(driver.interval == 45.0 for driver in clock.drivers)
    assert Clock(storage, asyncio.Queue(), None, interval=5).interval == 30.0   # 红线钳制
    assert Clock(storage, asyncio.Queue(), None, interval=120).interval == 60.0


def test_clock_passes_scheduled_task_view_through_to_the_reminder_driver(tmp_path):
    """Clock 的 scheduled_task_view= 构造参数正确透传给内部 ReminderDriver
    （006-scheduled-task-decouple；缺省 None = 等价于分离前的行为）。"""
    storage = MemoryStorage(tmp_path)
    scheduled_view = FakeScheduledTaskView([])
    clock = Clock(storage, asyncio.Queue(), None, interval=45,
                  scheduled_task_view=scheduled_view)

    assert clock._reminders._scheduled_task_view is scheduled_view

    clock_without = Clock(storage, asyncio.Queue(), None, interval=45)
    assert clock_without._reminders._scheduled_task_view is None


def test_clock_now_injection_reaches_every_driver(tmp_path):
    clock = Clock(MemoryStorage(tmp_path), asyncio.Queue(), None, interval=45)
    moment = {"now": _moment(12, 0)}
    clock.now = _clock_now(moment)

    assert [driver.now() for driver in clock.drivers] == [moment["now"]] * 4


def test_clock_tick_drives_each_driver_once_in_order(tmp_path, monkeypatch):
    clock = Clock(MemoryStorage(tmp_path), asyncio.Queue(), None, interval=45)
    order: list[str] = []

    def spy(driver):
        async def tick():
            order.append(driver.name)

        return tick

    for driver in clock.drivers:
        monkeypatch.setattr(driver, "tick", spy(driver))

    asyncio.run(clock.tick())

    assert order == [driver.name for driver in clock.drivers]


def test_clock_run_starts_and_stops_one_task_per_driver(tmp_path):
    storage = MemoryStorage(tmp_path)

    async def scenario():
        clock = Clock(storage, asyncio.Queue(), None, interval=30)
        for driver in clock.drivers:
            driver._interval = 0.01  # 测试把周期调小，不等待真实心跳
        task = asyncio.create_task(clock.run(), name="clock")
        await asyncio.sleep(0.05)
        names = sorted(t.get_name() for t in asyncio.all_tasks()
                       if t.get_name().startswith("clock.") and not t.done())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        leftover = [t for t in asyncio.all_tasks()
                    if t.get_name().startswith("clock.") and not t.done()]
        return names, leftover

    names, leftover = asyncio.run(scenario())

    assert names == sorted([
        "clock.recall", "clock.soul", "clock.nightly", "clock.reminders"])
    assert leftover == []  # 停机：驱动任务全部收尾，不留孤儿


def test_clock_injection_seams_forward_to_the_owning_driver(tmp_path):
    clock = Clock(MemoryStorage(tmp_path), asyncio.Queue(), None, interval=45)

    async def sync():
        return {}

    async def ingest():
        return None

    clock.recall_sync = sync
    clock.ingest_runner = ingest

    assert clock._recall.sync is sync
    assert clock._nightly.ingest_runner is ingest
    assert isinstance(clock._recall, PeriodicDriver)
