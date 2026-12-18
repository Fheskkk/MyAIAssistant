"""adapters/clock/recall.py ——对话原文索引后台同步驱动。

每个周期最多起一个后台任务：同步面（indexer.sync）是阻塞的 PG/embedding 调用，
放工作线程执行，不占事件循环；上一次未完成（持锁等待、embedding 慢）则本轮跳过，
不重入、不堆积。失败只落日志，下一轮自然重试。缺省未注入 = 零动作（原文库装配
降级 = 不挂）。本模块不 import recall。
"""

from __future__ import annotations

import asyncio
import inspect

from loguru import logger

from src.adapters.clock.base import PeriodicDriver


class RecallSyncDriver(PeriodicDriver):
    """对话原文索引追平（Clock 组合的一个独立循环）。"""

    name = "clock.recall"

    def __init__(self, recall_sync, *, interval: float, now) -> None:
        super().__init__(interval=interval, now=now)
        self._recall_sync = recall_sync
        self._task: asyncio.Task | None = None

    @property
    def sync(self):
        """注入的同步面（鸭子可调用；时钟由 kernel.assembly 构造，装配根构造后赋值）。"""
        return self._recall_sync

    @sync.setter
    def sync(self, value) -> None:
        self._recall_sync = value

    @property
    def task(self) -> asyncio.Task | None:
        """最近一次同步任务（测试与观测面；无 = 从未启动）。"""
        return self._task

    async def tick(self) -> None:
        sync = self._recall_sync
        if sync is None:
            return
        task = self._task
        if task is not None and not task.done():
            return
        self._task = asyncio.create_task(self._run_sync(sync), name="clock-recall-sync")

    @staticmethod
    async def _run_sync(sync) -> None:
        try:
            if inspect.iscoroutinefunction(sync):
                result = await sync()
            else:
                result = await asyncio.to_thread(sync)
                if inspect.isawaitable(result):
                    result = await result
            logger.debug("对话原文索引同步完成：{}", result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 同步失败不连坐其他驱动，下一轮重试
            logger.warning("对话原文索引同步失败（下一轮重试）：{!r}", exc)


__all__ = ["RecallSyncDriver"]
