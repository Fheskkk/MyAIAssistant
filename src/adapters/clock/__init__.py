"""adapters/clock/ ——时钟感官：独立驱动循环的组合根。

拆成五个各自独立的驱动（A6），每个驱动一个循环、一套日志字段、一份降级：

- `reminders.py`：30-60s 周期扫 IntentionView（待办/日程/目标）与
  ScheduledTaskView（定时 LLM 任务，006-scheduled-task-decouple，可选，
  缺席 = 零扫描）两个独立视图源，到期且未触发的条目各自声明 reminder
  （载荷只含 fire_at/text/context/intention_ref），mark_fired 后投信箱；
- `nightly.py`：夜间判定窗（默认 03:33，`configs/maintenance.yaml` 的
  `maintenance.nightly_time`，设置页可改并热载）跑「夜间维护 → 灵魂演化 → 会话快照」；
- `soul.py`：每小时按账本消费一次原文（启动即首轮）；
- `recall.py`：每个周期在工作线程里追平对话原文索引（不重入、不堆积）。

clock 只声明事实，不执行提醒、不渲染、不广播；心跳本身不入流。`Clock` 只做组合与
生命周期（`run()` 为每个驱动起一个命名任务并等待；`tick()` 是手动/测试面，逐个
驱动各跑一次），单个驱动失败或变慢不影响其他驱动。

fired 采用声明侧与 kernel 消费侧并集；进程内 `_declared` 与墙钟高水位共同防止
回拨或置位失败导致重复提醒。测试可注入 now 与生效间隔。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from src.adapters.clock.base import PeriodicDriver
from src.adapters.clock.maintenance import MaintenanceAdminBridge, load_maintenance_config
from src.adapters.clock.nightly import NightlyDriver
from src.adapters.clock.recall import RecallSyncDriver
from src.adapters.clock.reminders import ReminderDriver
from src.adapters.clock.soul import SoulDriver, soul_or_noop, soul_refine_paused
from src.common.timeutil import SHANGHAI

# 心跳间隔带（红线：不得 <30s；契约「每 30-60s（配置）」）
_MIN_INTERVAL_SECONDS = 30.0
_MAX_INTERVAL_SECONDS = 60.0
_DEFAULT_INTERVAL_SECONDS = 45.0


def _default_now():
    """缺省 now 源：固定北京时区（与 events._now_iso 同源，不依赖系统 TZ/容器环境）。"""
    from datetime import datetime

    return datetime.now(SHANGHAI)


class Clock:
    """时钟感官：五个独立驱动的组合根（构造参数与拆分前一致）。

    驱动顺序固定：原文索引同步 → 灵魂演化 → 夜间摄取 → 到期提醒
    （`tick()` 手动面按此顺序各跑一次；生产由各驱动的独立循环驱动）。
    """

    def __init__(self, storage, queue, intention_view, soul_refiner=None, *,
                 interval: float = _DEFAULT_INTERVAL_SECONDS, now=None,
                 ingest_runner=None, recall_sync=None,
                 scheduled_task_view=None) -> None:
        self._now = now or _default_now
        clamped = min(max(float(interval), _MIN_INTERVAL_SECONDS), _MAX_INTERVAL_SECONDS)
        if clamped != float(interval):
            logger.warning("心跳间隔 {}s 越界，钳制到 {}s（红线：不得 <30s）",
                           interval, clamped)
        self._configured_interval = clamped  # 配置契约面（[30,60] 带断言的读取口）
        self._recall = RecallSyncDriver(recall_sync, interval=clamped, now=self._now)
        self._soul = SoulDriver(storage, soul_refiner, interval=clamped, now=self._now)
        self._nightly = NightlyDriver(
            storage, interval=clamped, now=self._now,
            ingest_runner=ingest_runner, soul_refiner=soul_refiner)
        self._reminders = ReminderDriver(
            storage, queue, intention_view, interval=clamped, now=self._now,
            scheduled_task_view=scheduled_task_view)
        self._drivers: tuple[PeriodicDriver, ...] = (
            self._recall, self._soul, self._nightly, self._reminders)

    @property
    def interval(self) -> float:
        """配置的心跳间隔（秒）——红线「不得 <30s」+ 契约「每 30-60s（配置）」的
        只读契约面：恒反映构造期钳制后的配置值。各驱动循环按同一周期运行。"""
        return self._configured_interval

    @property
    def now(self):
        """注入的 now 源（可调用 → aware datetime；测试可整体替换）。"""
        return self._now

    @now.setter
    def now(self, value) -> None:
        self._now = value or _default_now
        for driver in self._drivers:
            driver.now = self._now

    @property
    def drivers(self) -> tuple[PeriodicDriver, ...]:
        """五个驱动（固定顺序；独立启停/日志/降级）。"""
        return self._drivers

    # -------------------------------------------------------------- 注入缝

    @property
    def recall_sync(self):
        """对话原文索引后台同步的注入缝（装配根在构造后赋值；None = 不同步）。
        时钟由 kernel.assembly 构造，装配根无法在构造参数里传入，故留属性缝。"""
        return self._recall.sync

    @recall_sync.setter
    def recall_sync(self, value) -> None:
        self._recall.sync = value

    @property
    def nightly_time(self) -> str:
        """夜间判定窗时刻（HH:MM，北京时间；装配根按 maintenance 配置赋值，设置页热改）。"""
        return self._nightly.nightly_time

    @nightly_time.setter
    def nightly_time(self, value: str) -> None:
        self._nightly.nightly_time = value

    @property
    def ingest_runner(self):
        """夜间摄取的注入缝（装配根在构造后赋值；None = 不做夜间摄取）。"""
        return self._nightly.ingest_runner

    @ingest_runner.setter
    def ingest_runner(self, value) -> None:
        self._nightly.ingest_runner = value

    @property
    def soul_refiner(self):
        """灵魂演化管道（None = 零动作）。"""
        return self._soul.soul_refiner

    # -------------------------------------------------------------- 生命周期

    async def run(self) -> None:
        """组合循环：为每个驱动起一个独立任务并等待（永不正常返回）。

        停机 = 装配根 cancel 本任务：`finally` 取消并收尾所有驱动任务。
        单个驱动轮次异常在自己循环里消化（见 PeriodicDriver.run）；驱动循环本身
        意外退场会让 gather 返回/抛错，由装配根的监督器原地重建整个时钟位。
        """
        logger.info("clock 启动：五个独立驱动，周期 {:.0f}s，03:33 旁路已布防",
                    self.interval)
        tasks = [
            asyncio.create_task(driver.run(), name=driver.name)
            for driver in self._drivers
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def tick(self) -> None:
        """手动面（测试/运维）：按固定顺序让每个驱动各跑一次。

        生产环境由各驱动的独立循环驱动，不依赖本方法——一个驱动变慢不会拖住其他。
        """
        for driver in self._drivers:
            await driver.tick()


__all__ = [
    "Clock",
    "PeriodicDriver",
    "ReminderDriver",
    "NightlyDriver",
    "SoulDriver",
    "RecallSyncDriver",
    "soul_refine_paused",
    "soul_or_noop",
]
