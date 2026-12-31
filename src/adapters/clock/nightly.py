"""adapters/clock/nightly.py ——夜间旁路驱动（夜间维护 → 灵魂演化 → 会话快照）。

判定窗 = 北京时间 HH:MM == nightly_time（默认 03:33；来自 configs/maintenance.yaml 的
maintenance.nightly_time，设置页可改并热载；周期 ≤60s 保证当分钟至少一轮命中，不漏窗）。
当日已跑过后改时刻不重跑（当日标记不变），次日按新时刻触发。
窗内且当日未跑：注入的 ingest_runner（槽位名沿用；真实装配 = `main._nightly_diary`，
只做日记索引对账——目录摄取已于 2026-12 下线，不再有摄取/库对账/索引投影步）→
灵魂演化 → 写会话快照。当日标记先置后跑（多轮窗口只跑一次；夜里中途崩溃由
日记对账/演化账本补齐，幂等为已测语义）；错过判定窗（停机）不补发，次日判定窗重臂。

失败隔离：夜间维护失败只记日志、不连坐灵魂演化（演化自行按账本补齐）；演化失败只记
日志、不连坐快照；快照是顺带产物，写失败只记日志。本驱动不进 kernel、不产生 tick
事件、不投信箱——产出事件归真实管道自身（soul_rewritten 等）。
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

from loguru import logger

from src.adapters.clock.base import PeriodicDriver
from src.adapters.clock.maintenance import DEFAULT_NIGHTLY_TIME, valid_nightly_time
from src.adapters.clock.soul import soul_or_noop
from src.common.timeutil import as_aware
from src.kernel import replay as replay_unit
from src.storage.state_store import write_snapshot

class NightlyDriver(PeriodicDriver):
    """夜间维护与演化（Clock 组合的一个独立循环；判定窗时刻可注入、可热改）。"""

    name = "clock.nightly"

    def __init__(self, storage, *, interval: float, now, ingest_runner=None,
                 soul_refiner=None, nightly_time: str = DEFAULT_NIGHTLY_TIME) -> None:
        super().__init__(interval=interval, now=now)
        self._storage = storage
        self._nightly_time = DEFAULT_NIGHTLY_TIME
        self.nightly_time = nightly_time  # 经属性校验（非法值 → ValueError，构造期即暴露）
        self._ingest_runner = ingest_runner
        self._soul_refiner = soul_refiner
        self._nightly_date = None  # 03:33 当日标记（同夜不重跑；次夜重臂）

    @property
    def nightly_time(self) -> str:
        """夜间判定窗时刻（HH:MM，北京时间；出厂 03:33；设置页经装配根热改）。"""
        return self._nightly_time

    @nightly_time.setter
    def nightly_time(self, value: str) -> None:
        if not valid_nightly_time(value):
            raise ValueError("夜间整理时间必须是 HH:MM（24 小时制）")
        self._nightly_time = value

    @property
    def ingest_runner(self):
        """夜间摄取级适配器（鸭子可调用；装配根注入 scheduler.run_nightly）。
        None = 不做夜间摄取。本模块不 import knowledge。"""
        return self._ingest_runner

    @ingest_runner.setter
    def ingest_runner(self, value) -> None:
        self._ingest_runner = value

    async def tick(self) -> None:
        now = as_aware(self.now())
        if now.strftime("%H:%M") != self._nightly_time:
            return
        today = now.date()
        if self._nightly_date == today:
            return
        self._nightly_date = today  # 当日标记先置（同夜不重跑的真实 teeth）
        await self._run_ingest_runner()
        if self._soul_refiner is None:
            logger.info("夜间整理 {} 到点但未接灵魂演化管道，跳过夜间演化", self._nightly_time)
            return
        logger.info("夜间整理 {}：灵魂演化启动（旁路直调，不进 kernel）", self._nightly_time)
        try:
            applied = await soul_or_noop(self._soul_refiner, self._storage)
        except Exception as exc:  # noqa: BLE001 — 失败不打断本驱动（位点/账本下轮补齐）
            logger.warning("夜间灵魂演化异常（位点机制保证下轮补齐）：{!r}", exc)
        else:
            logger.info("夜间灵魂演化完成：执行 {} 条", applied)
        self._write_snapshot()  # 旁路收尾——唯一合法物化点（灵魂演化完成后）

    async def _run_ingest_runner(self) -> None:
        """夜间摄取级适配器（先摄取后灵魂演化的次序锚）。

        同步面经 `asyncio.to_thread` 执行——摄取管道内部使用同步可调用面（其事件写者
        以独立 event loop 收尾），不得在时钟驱动的活循环里直调。异步面直接 await。
        任一异常只落日志：摄取失败不连坐夜间灵魂演化。缺省 None = 零动作。
        """
        runner = self._ingest_runner
        if runner is None:
            return
        try:
            if inspect.iscoroutinefunction(runner):
                result = runner()
            else:
                result = await asyncio.to_thread(runner)
            if inspect.isawaitable(result):
                await result
            logger.info("03:33 夜间摄取轮完成（先于灵魂演化）")
        except Exception as exc:  # noqa: BLE001 — 摄取故障不连坐灵魂演化
            logger.warning("03:33 夜间摄取轮失败（灵魂演化照常执行）：{!r}", exc)

    def _write_snapshot(self) -> None:
        """会话快照顺带物化（唯一合法写点 = 夜间旁路收尾）。

        恢复态经共享 ReplayScanner 从 T0 收集（与 recover 同一判定实现），
        位点 = 当刻 T0 尾部（含旁路刚 append 的管道事件——写序 = append →
        派生存储 → 位点 → 快照，顺序固定）。快照是顺带产物：空 T0 跳过
        （无可锚定位点），收集/写失败捕获 + 日志，不连坐演化管道、不打断循环
        （错误边界）；写失败时主路径由 os.replace 原子性保证不留半份。
        kernel 运行期零落盘不动——本方法只在 03:33 旁路与手动档被调。
        """
        try:
            root = Path(self._storage.root)
            snapshot = replay_unit.build_snapshot(replay_unit.scan_replay(root))
            if snapshot is None:
                logger.info("T0 为空，跳过夜间快照物化（无可锚定位点）")
                return
            write_snapshot(root, snapshot)
            la = snapshot["last_applied"]
            logger.info("夜间快照已落盘（位点 {}/{}，时间线折叠态 {} 条消息）",
                        la["date"], la["line"], len(snapshot["folded"]["messages"]))
        except Exception as exc:  # noqa: BLE001 — 顺带产物失败面不设限（不连坐管道）
            logger.warning("夜间快照写失败（顺带产物，不影响灵魂演化）：{!r}", exc)


__all__ = ["NightlyDriver"]
