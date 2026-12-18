"""adapters/clock/base.py ——时钟驱动的公共循环骨架。

一个驱动 = 一个独立循环 + 独立日志 + 独立降级：轮次异常在驱动自己的循环里消化，
不连坐其他驱动；周期睡眠可被 cancel 及时打断（停机由装配根取消 Clock 任务，
Clock 再取消各驱动任务）。子类只实现 tick()，自带幂等标记与补偿。
"""

from __future__ import annotations

import asyncio

from loguru import logger


class PeriodicDriver:
    """周期驱动基类（tick 由子类实现；run 永不正常返回）。"""

    #: 日志与任务名后缀（可观测字段：独立命名，便于按驱动过滤日志）
    name = "clock.driver"

    def __init__(self, *, interval: float, now) -> None:
        self._interval = float(interval)
        self.now = now

    @property
    def interval(self) -> float:
        """生效周期（秒；Clock 构造期钳制后传入）。"""
        return self._interval

    async def tick(self) -> None:
        raise NotImplementedError

    async def run(self) -> None:
        """独立循环：tick → 周期睡眠；单轮异常只记日志（循环存活）。"""
        logger.info("{} 循环启动：周期 {:.0f}s（独立驱动）", self.name, self._interval)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 单驱动失败面不设限（不连坐其他驱动）
                logger.warning("{} 轮次异常（下一轮重试，循环存活）：{!r}", self.name, exc)
            await asyncio.sleep(self._interval)


__all__ = ["PeriodicDriver"]
