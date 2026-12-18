"""时钟的灵魂演化调度：暂停哨兵、每小时原文消费、03:33 夜间旁路（摄取 → 灵魂 → 快照）。"""

from __future__ import annotations

import asyncio
import types
from datetime import datetime, timedelta

from loguru import logger

from src.adapters.clock import Clock, _soul_or_noop, soul_refine_paused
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
    assert asyncio.run(_soul_or_noop(soul, storage)) == 3
    assert soul.calls == 1

    (tmp_path / 'state').mkdir()
    (tmp_path / 'state' / 'soul_refine.paused').write_text('')
    assert soul_refine_paused(storage) is True
    assert asyncio.run(_soul_or_noop(soul, storage)) == 0
    assert soul.calls == 1  # 暂停后不再调用提炼


# ------------------------------------------------ 时钟只调度灵魂演化


def _clock(tmp_path, soul=None, *, ingest=None, at=(3, 33)):
    moment = {"now": datetime(2026, 12, 13, *at, tzinfo=SHANGHAI)}
    clock = Clock(types.SimpleNamespace(root=str(tmp_path)), asyncio.Queue(),
                  types.SimpleNamespace(), soul, now=lambda: moment["now"],
                  ingest_runner=ingest)

    async def no_beat():  # 心跳里的 03:33 判定与视图扫描不是本组用例的对象
        return None

    clock._beat = no_beat
    return clock, moment


def test_nightly_runs_ingest_then_soul_then_snapshot_once_per_night(tmp_path):
    order = []

    class Soul:
        async def refine(self) -> int:
            order.append("soul")
            return 2

    async def ingest():
        order.append("ingest")

    clock, moment = _clock(tmp_path, Soul(), ingest=ingest)
    clock._write_snapshot = lambda: order.append("snapshot")

    async def scenario():
        await clock._maybe_nightly(moment["now"])
        await clock._maybe_nightly(moment["now"])  # 同夜第二个滴答不重跑

    asyncio.run(scenario())

    assert order == ["ingest", "soul", "snapshot"]


def test_nightly_soul_failure_is_contained_and_the_snapshot_is_still_written(tmp_path):
    order = []

    class Soul:
        async def refine(self) -> int:
            raise RuntimeError("boom")

    clock, moment = _clock(tmp_path, Soul())
    clock._write_snapshot = lambda: order.append("snapshot")

    asyncio.run(clock._maybe_nightly(moment["now"]))  # 不抛出

    assert order == ["snapshot"]


def test_hourly_original_consumption_calls_only_the_soul_refiner(tmp_path):
    calls = []

    class Soul:
        async def refine(self) -> int:
            calls.append("soul")
            return 0

    clock, moment = _clock(tmp_path, Soul(), at=(12, 0))

    async def scenario():
        await clock.tick()
        await clock._soul_task
        await clock.tick()  # 同一小时内再滴答：不重复消费
        await clock._soul_task
        moment["now"] += timedelta(hours=1, seconds=1)
        await clock.tick()
        await clock._soul_task

    asyncio.run(scenario())

    assert calls == ["soul", "soul"]


def test_hourly_soul_failure_is_logged_and_does_not_break_the_heartbeat(tmp_path):
    class Soul:
        async def refine(self) -> int:
            raise RuntimeError("boom")

    clock, _moment = _clock(tmp_path, Soul(), at=(12, 0))
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")

    async def scenario():
        await clock.tick()
        await clock._soul_task

    try:
        asyncio.run(scenario())
    finally:
        logger.remove(sink)

    assert clock._soul_task.exception() is None
    assert any("灵魂演化" in str(message) and "boom" in str(message) for message in messages)
