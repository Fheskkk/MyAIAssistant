"""时钟驱动的灵魂演化与夜间旁路：暂停哨兵、每小时原文消费、03:33（摄取 → 灵魂 → 快照）。"""

from __future__ import annotations

import asyncio
import types
from datetime import datetime, timedelta

from loguru import logger

from src.adapters.clock import NightlyDriver, SoulDriver, soul_or_noop, soul_refine_paused
from src.common.timeutil import SHANGHAI


class FakeSoul:
    def __init__(self):
        self.calls = 0

    async def refine(self) -> int:
        self.calls += 1
        return 3


def test_soul_refine_paused_by_sentinel(tmp_path):
    storage = types.SimpleNamespace(root=str(tmp_path))
    soul = FakeSoul()

    assert soul_refine_paused(storage) is False
    assert asyncio.run(soul_or_noop(soul, storage)) == 3
    assert soul.calls == 1

    (tmp_path / 'state').mkdir()
    (tmp_path / 'state' / 'soul_refine.paused').write_text('')
    assert soul_refine_paused(storage) is True
    assert asyncio.run(soul_or_noop(soul, storage)) == 0
    assert soul.calls == 1  # 暂停后不再调用提炼


# ------------------------------------------------ 灵魂演化驱动：每小时一次


def _soul_driver(tmp_path, soul, *, at=(12, 0), interval=45.0):
    moment = {"now": datetime(2026, 12, 13, *at, tzinfo=SHANGHAI)}
    driver = SoulDriver(
        types.SimpleNamespace(root=str(tmp_path)), soul,
        interval=interval, now=lambda: moment["now"])
    return driver, moment


def test_hourly_original_consumption_calls_only_the_soul_refiner(tmp_path):
    calls = []

    class Soul:
        async def refine(self) -> int:
            calls.append("soul")
            return 0

    driver, moment = _soul_driver(tmp_path, Soul())

    async def scenario():
        await driver.tick()
        await driver.task
        await driver.tick()  # 同一小时内再触发：不重复消费
        await driver.task
        moment["now"] += timedelta(hours=1, seconds=1)
        await driver.tick()
        await driver.task

    asyncio.run(scenario())

    assert calls == ["soul", "soul"]


def test_hourly_soul_does_not_reenter_while_the_previous_run_is_unfinished(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Soul:
        async def refine(self) -> int:
            calls.append("soul")
            started.set()
            await release.wait()
            return 0

    driver, moment = _soul_driver(tmp_path, Soul())

    async def scenario():
        await driver.tick()
        await started.wait()
        moment["now"] += timedelta(hours=2)
        await driver.tick()  # 上一轮未完成：窗口到期也不重入
        during = len(calls)
        release.set()
        await driver.task
        moment["now"] += timedelta(hours=2)
        await driver.tick()
        await driver.task
        return during, len(calls)

    during, total = asyncio.run(scenario())

    assert during == 1
    assert total == 2


def test_hourly_soul_failure_is_logged_and_does_not_break_the_driver(tmp_path):
    class Soul:
        async def refine(self) -> int:
            raise RuntimeError("boom")

    driver, _moment = _soul_driver(tmp_path, Soul())
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")

    async def scenario():
        await driver.tick()
        await driver.task

    try:
        asyncio.run(scenario())
    finally:
        logger.remove(sink)

    assert driver.task.exception() is None
    assert any("灵魂演化" in str(message) and "boom" in str(message) for message in messages)


# ------------------------------------------------ 03:33 夜间旁路


def _nightly(tmp_path, soul=None, *, ingest=None, at=(3, 33)):
    moment = {"now": datetime(2026, 12, 13, *at, tzinfo=SHANGHAI)}
    driver = NightlyDriver(
        types.SimpleNamespace(root=str(tmp_path)), interval=45.0,
        now=lambda: moment["now"], ingest_runner=ingest, soul_refiner=soul)
    return driver, moment


def test_nightly_runs_ingest_then_soul_then_snapshot_once_per_night(tmp_path):
    order = []

    class Soul:
        async def refine(self) -> int:
            order.append("soul")
            return 2

    async def ingest():
        order.append("ingest")

    driver, moment = _nightly(tmp_path, Soul(), ingest=ingest)
    driver._write_snapshot = lambda: order.append("snapshot")

    async def scenario():
        await driver.tick()   # 同一时点两次：当日标记只跑一次
        await driver.tick()
        moment["now"] += timedelta(minutes=1)
        await driver.tick()   # 已过判定窗：不再触发

    asyncio.run(scenario())

    assert order == ["ingest", "soul", "snapshot"]


def test_nightly_outside_the_window_does_nothing(tmp_path):
    order = []

    async def ingest():
        order.append("ingest")

    driver, _moment = _nightly(tmp_path, FakeSoul(), ingest=ingest, at=(3, 34))

    asyncio.run(driver.tick())

    assert order == []


def test_nightly_soul_failure_is_contained_and_the_snapshot_is_still_written(tmp_path):
    order = []

    class Soul:
        async def refine(self) -> int:
            raise RuntimeError("boom")

    driver, _moment = _nightly(tmp_path, Soul())
    driver._write_snapshot = lambda: order.append("snapshot")

    asyncio.run(driver.tick())  # 不抛出

    assert order == ["snapshot"]


def test_nightly_ingest_failure_does_not_block_soul_or_snapshot(tmp_path):
    order = []

    class Soul:
        async def refine(self) -> int:
            order.append("soul")
            return 1

    def ingest():  # 同步面：经线程执行
        raise RuntimeError("ingest down")

    driver, _moment = _nightly(tmp_path, Soul(), ingest=ingest)
    driver._write_snapshot = lambda: order.append("snapshot")

    asyncio.run(driver.tick())

    assert order == ["soul", "snapshot"]


def test_nightly_without_soul_refiner_skips_evolution_and_snapshot(tmp_path):
    order = []

    async def ingest():
        order.append("ingest")

    driver, _moment = _nightly(tmp_path, None, ingest=ingest)
    driver._write_snapshot = lambda: order.append("snapshot")

    asyncio.run(driver.tick())

    assert order == ["ingest"]  # 未接演化管道：不快照（与拆分前一致）


def test_ingest_runner_can_be_injected_after_construction(tmp_path):
    """装配根构造后注入（Clock.ingest_runner 属性缝）与构造参数等价。"""
    order = []

    async def ingest():
        order.append("ingest")

    driver, _moment = _nightly(tmp_path, FakeSoul())
    driver._write_snapshot = lambda: order.append("snapshot")
    driver.ingest_runner = ingest

    asyncio.run(driver.tick())

    assert order == ["ingest", "snapshot"]
