"""adapters/clock/soul.py ——灵魂演化驱动（每小时按账本消费一次原文）。

启动即首轮，之后每小时一次（按注入的 now 判定 3600s 窗口）；暂停哨兵
`state/soul_refine.paused` 在场即跳过本轮（手动 `--refine-now` 不受影响）。
上一轮未完成则本轮跳过（不重入、不堆积）；失败只记日志，下一个整点窗口重试，
不连坐其他循环与其他驱动。

03:33 的夜间演化由 NightlyDriver 直调（同一 `refine()` 入口，顺序与幂等不变）；
本驱动与夜间驱动互不替代：前者负责日常按账本消费，后者负责夜间摄取后的消化。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from loguru import logger

from src.adapters.clock.base import PeriodicDriver
from src.common.timeutil import as_aware

# 小时窗口（秒）：同一窗口内多轮滴答不重复消费
_HOURLY_SECONDS = 3600.0


class SoulDriver(PeriodicDriver):
    """每小时原文消费（Clock 组合的一个独立循环）。"""

    name = "clock.soul"

    def __init__(self, storage, soul_refiner, *, interval: float, now) -> None:
        super().__init__(interval=interval, now=now)
        self._storage = storage
        self._soul_refiner = soul_refiner
        self._checked = None
        self._task: asyncio.Task | None = None

    @property
    def soul_refiner(self):
        """灵魂演化管道（装配根注入；None = 零动作）。"""
        return self._soul_refiner

    @property
    def task(self) -> asyncio.Task | None:
        """最近一次演化任务（测试与观测面；无 = 从未启动）。"""
        return self._task

    async def tick(self) -> None:
        """窗口判定 + 起一次后台演化任务（上一轮未完成则跳过）。"""
        now = as_aware(self.now())
        if self._checked is not None and (now - self._checked).total_seconds() < _HOURLY_SECONDS:
            return
        if self._task is not None and not self._task.done():
            return
        self._checked = now
        self._task = asyncio.create_task(self._consume(), name="clock-soul-refine")
        self._task.add_done_callback(self._observe_task)

    async def _consume(self) -> None:
        """每小时一次的灵魂演化（按账本消费日记等原文；暂停哨兵在场则跳过）。
        失败只落日志，下一个整点窗口重试，不连坐心跳。"""
        try:
            await soul_or_noop(self._soul_refiner, self._storage)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 账本/位点保证下一轮补齐
            logger.warning("灵魂演化（每小时原文消费）失败，下一窗口重试：{!r}", exc)

    @staticmethod
    def _observe_task(task):
        if not task.cancelled():
            task.exception()


def soul_refine_paused(storage) -> bool:
    """临时暂停开关：存在 state/soul_refine.paused 时跳过灵魂自动调度。

    只影响 clock 的自动触发；手动调用灵魂提炼仍可执行。删除该文件即恢复。
    """
    return (Path(storage.root) / 'state' / 'soul_refine.paused').exists()


async def soul_or_noop(refiner, storage) -> int:
    """灵魂演化占位：暂停或未装配时返回 0（不抛错，不拖累调度与其他驱动）。"""
    if refiner is None:
        return 0
    if soul_refine_paused(storage):
        logger.info("灵魂提炼已暂停（state/soul_refine.paused），跳过本轮自动调度")
        return 0
    return int(await refiner.refine())


__all__ = ["SoulDriver", "soul_refine_paused", "soul_or_noop"]
