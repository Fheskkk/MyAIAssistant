"""adapters/diary/ ——日记感官：Syncthing 目录 mtime 监视（登记不解析不产事件）。


职责边界（红线，缺一即违规）：
- 只监视、只登记：轮询 diary 目录的 mtime 快照（目录本体 + 目录内文件逐个 stat），
  检出"有新内容"后回调 on_change——不读文件内容、不解析、不 append 任何事件
  （登记 ≠ 领域事实，演化产物才是事实；产事件 = 违规，验收以全程零事件落账锁定）；
- 不越界监听：快照仅覆盖 diary_dir 一层的普通文件（子目录与外部路径不入快照）。

监视口径：Syncthing 两种到达形态（temp+rename：目录与文件 mtime 同变；in-place 写：
仅文件 mtime 变）下至少其一变化，本实现快照两者（目录 mtime + 逐文件 mtime_ns），
任一差异即"变化进行中"；节流按"变化归属文件"记账（"同一文件 10min"），
纯目录级差异归属 __dir__ 虚键。

轮询而非 inotify（Syncthing 网络到达延迟下轮询更稳）。

半同步稳定窗（错误边界）：mtime 变化后须稳定 STABILITY_WINDOW_SECONDS
（30s）才算"变化完成"——首见新快照记 pending 点（真实单调钟），此后逐轮复核：
快照仍等于 pending 快照且距起点 ≥ 稳定窗才触发。半同步期间快照持续变化 → pending
不断重置，不会提前触发（负相：变化后 30s 内零回调）。

节流：同一归属文件 throttle 窗口（10min）内至多触发一次，按 self.now()
记账；窗口内重复到达被抑制——不丢数据（日记检索索引按版本幂等登记，灵魂演化
按 diary_versions 账本幂等消费，抑制只影响触发时机，夜间对账与每小时消费兜底补齐）。

注入缝（测试约定"时钟可注入，不真实等待"的承接面）：
- self.now：可调用 → aware datetime（缺省固定 Asia/Shanghai，与 clock/events 同
  源）——节流窗口的唯一计时源，测试 setattr FakeNow 即注入（推进 fake 即可观察
  10min 过期重臂，零真实等待）；
- self.stability_seconds / self.throttle_seconds / self.poll_interval：窗口与轮询
  间隔的数值属性（测试可缩窗/调缝）；
- 稳定窗用真实单调钟（time.monotonic）而非 now()：稳定窗的正相观察由"缩窗"达成
  （30s → 0.05s 后真实流逝即可达），不要求时钟可推进；节流正相观察由"注入推进"
  达成（10min 不可真实等待）——两条正相观察路径各用独立的缝。

睡眠实现：轮询等待经线程池执行 time.sleep 分片（默认 1s 一片，可被 cancel 及时
打断、停机 join ≤1s）。不走 asyncio.sleep 定时器：事件循环时钟（loop.time）在
时钟注入型测试形态下可能被整体冻结，asyncio 定时器依赖 loop.time 推进、冻结即
永不唤醒；线程睡眠 + call_soon_threadsafe 唤醒不依赖 loop 时钟，两种形态下均存活。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from loguru import logger

_SHANGHAI = ZoneInfo("Asia/Shanghai")

# 半同步稳定窗（错误边界：mtime 稳定 30s 后才算"变化完成"——轮询两次比对）
STABILITY_WINDOW_SECONDS = 30.0
# 节流窗（同一文件 10min 内只触发一次——窗口不是一次性闸，过期重臂）
THROTTLE_WINDOW_SECONDS = 600.0
# 轮询间隔缺省（接口契约 poll_interval: int = 300）
DEFAULT_POLL_INTERVAL = 300.0
# 线程睡眠分片（cancel 响应性与停机 join 时长的上界）
_SLEEP_CHUNK_SECONDS = 1.0

# 纯目录级差异（无文件增删改，如空目录出现/消失）的节流记账虚键
_DIR_KEY = "__dir__"


def _default_now() -> datetime:
    """缺省 now 源：固定北京时区（与 clock/events 同源，不依赖系统 TZ）。"""
    return datetime.now(_SHANGHAI)


class DiaryAdapter:
    """日记感官（DiaryAdapter(diary_dir, poll_interval=300) / run(on_change)）。

    只登记不解析：run 循环逐轮做 mtime 快照比对，"变化完成"后回调
    on_change(changed_path)（回调可同步可异步——返回 awaitable 则等待；串行等待
    是有意的反压：感官循环与回调消费互斥，避免并发登记同一日记版本）。
    回调同步抛异常不打断循环（登记成功即提交快照，漏登记由夜间索引对账补齐）。
    """

    def __init__(self, diary_dir: Path, poll_interval: int = 300) -> None:
        self.diary_dir = Path(diary_dir)
        self.poll_interval = float(poll_interval)
        # 注入缝（见模块 docstring）：窗口数值属性 + now 可调用，测试 setattr 即注入
        self.stability_seconds = STABILITY_WINDOW_SECONDS
        self.throttle_seconds = THROTTLE_WINDOW_SECONDS
        self.now = _default_now
        self._registered = False                 # 基线是否已登记（首轮观察 = 登记）
        self._last_committed: dict[str, float] | None = None  # 已登记快照（None=目录缺失）
        self._pending: tuple[dict[str, float], float] | None = None  # (快照, 首见单调钟)
        self._last_fire: dict[str, datetime] = {}  # 节流记账：归属文件 → 上次触发时刻

    # ------------------------------------------------------------- 主循环

    async def run(self, on_change: Callable) -> None:
        """轮询循环（契约 async run(on_change)）：快照比对 → 稳定窗 →
        节流 → 回调。永不正常返回（停机 = 装配根 cancel）。"""
        logger.info(
            "diary 感官启动：监视 {}（轮询 {:.2f}s，稳定窗 {:.0f}s，节流 {:.0f}min）",
            self.diary_dir, self.poll_interval, self.stability_seconds,
            self.throttle_seconds / 60,
        )
        while True:
            try:
                await self._poll_once(on_change)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 轮询失败面不设限（循环存活）
                logger.warning("diary 感官轮询异常（下一轮重试，循环存活）：{}", exc)
            await self._sleep(self.poll_interval)

    async def _poll_once(self, on_change: Callable) -> None:
        """单轮观察：快照 → 基线登记 / 稳定窗复核 / 触发。"""
        snapshot = self._observe()
        if not self._registered:
            # 首轮观察 = 基线登记（不看变化；目录缺失登记为 None 形态，此后出现即变化）
            self._last_committed = snapshot
            self._registered = True
            return
        if snapshot == self._last_committed:
            self._pending = None  # 回到基线：撤销未完成的观察（净零变化 = 无事发生）
            return
        if self._pending is None or self._pending[0] != snapshot:
            # 新变化（或半同步中快照仍在变）：记 pending 点，等稳定窗
            self._pending = (snapshot, time.monotonic())
            return
        if time.monotonic() - self._pending[1] < self.stability_seconds:
            return  # 半同步观察期：快照已稳定但稳定窗未满
        # 变化完成（快照连续一个稳定窗未变）
        key = self._changed_key(self._pending[0], self._last_committed)
        if self._throttled(key):
            return  # 窗口内重复到达：不提交（pending 保持，窗口过后本变化仍会触发）
        await self._fire(on_change, key)
        self._last_committed = self._pending[0]
        self._pending = None

    # ------------------------------------------------------------- 快照与判定

    def _observe(self) -> dict[str, float] | None:
        """diary 目录 mtime 快照（登记面：名字 + mtime_ns，零内容读取）。

        目录缺失/不可访问 → None（Syncthing 未同步场景；出现即视为变化）。
        """
        try:
            dir_stat = os.stat(self.diary_dir)
        except OSError:
            return None
        snapshot = {_DIR_KEY: float(dir_stat.st_mtime_ns)}
        try:
            with os.scandir(self.diary_dir) as entries:
                for entry in entries:
                    try:
                        if entry.is_file():
                            snapshot[entry.name] = float(entry.stat().st_mtime_ns)
                    except OSError:
                        continue  # 单文件 stat 失败不废整轮快照
        except OSError:
            return None
        return snapshot

    @staticmethod
    def _changed_key(new: dict[str, float] | None, old: dict[str, float] | None) -> str:
        """变化归属文件（节流记账键）：新快照中 mtime 变化/新增的文件、或旧快照中
        被删除的文件里取 mtime 最新者；纯目录级差异归 __dir__ 虚键。"""
        if new is None:
            return _DIR_KEY
        old = old or {}
        changed: list[tuple[float, str]] = []
        for name, mtime in new.items():
            if name != _DIR_KEY and old.get(name) != mtime:
                changed.append((mtime, name))
        for name, mtime in old.items():
            if name != _DIR_KEY and name not in new:
                changed.append((mtime, name))
        if not changed:
            return _DIR_KEY
        return max(changed)[1]

    def _throttled(self, key: str) -> bool:
        """节流判定：同一归属文件 throttle 窗口内已触发过 → 抑制。"""
        last = self._last_fire.get(key)
        if last is None:
            return False
        try:
            return self.now() - last < timedelta(seconds=self.throttle_seconds)
        except TypeError:  # now 源返回形态异常（naive/aware 混用）——宁可放行不吞触发
            return False

    async def _fire(self, on_change: Callable, key: str) -> None:
        """登记"有新内容"（回调）：先记账（节流锚点）再回调；同步异常不打断循环。"""
        self._last_fire[key] = self.now()
        target = self.diary_dir if key == _DIR_KEY else self.diary_dir / key
        try:
            result = on_change(target)
        except Exception as exc:  # noqa: BLE001 — 回调失败面不设限（循环存活）
            logger.warning("diary 感官回调同步异常（登记已提交，漏登记由夜间索引对账补齐）：{}", exc)
            return
        if inspect.isawaitable(result):
            try:
                await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("diary 感官回调异常（登记已提交，漏登记由夜间索引对账补齐）：{}", exc)

    # ------------------------------------------------------------- 睡眠

    async def _sleep(self, seconds: float) -> None:
        """轮询等待：线程池 time.sleep 分片（见模块 docstring——不依赖 loop 时钟，
        事件循环时钟被冻结/被注入的测试形态下循环仍存活；cancel 及时可打断）。"""
        loop = asyncio.get_running_loop()
        remaining = max(float(seconds), 0.0)
        while remaining > 0:
            chunk = min(remaining, _SLEEP_CHUNK_SECONDS)
            await loop.run_in_executor(None, time.sleep, chunk)
            remaining -= chunk
