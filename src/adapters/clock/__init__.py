"""adapters/clock/ ——时钟感官。

30-60s 心跳扫描 IntentionView：到期且未触发的意图声明 reminder，载荷只含
fire_at/text/context/intention_ref，随后 mark_fired 并投递信箱。clock 只声明事实，
不执行提醒；心跳本身不入流。周日 20:00 声明 review_due 周期事件。

03:33 旁路先跑夜间摄取，再直调灵魂演化；每小时按账本消费一次原文。夜间演化后
经共享 ReplayScanner 收集恢复态并写快照，失败只记日志，不连坐演化管道。

fired 采用声明侧与 kernel 消费侧并集；进程内 _declared 与墙钟高水位共同防止
回拨或置位失败导致重复提醒。测试可注入 now 与生效间隔。
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import date, datetime
from pathlib import Path

from loguru import logger

from src.common.timeutil import SHANGHAI, as_aware, parse_due
from src.events import new_event
from src.kernel import replay as replay_unit
from src.storage.reader import iter_events
from src.storage.state_store import write_snapshot

# 03:33 判定窗（本地时区 HH:MM == "03:33"；间隔 ≤60s 保证
# 任意 60s 分钟窗内至少一滴答命中，不漏窗）
_NIGHTLY_HHMM = "03:33"

# review_due 判定窗（每周日 20:00 判定窗内 → append
# review_due(period="week")，只声明不执行；判定窗机制复用 03:33 先例 = HH:MM
# 精确匹配——间隔 ≤60s 保证 20:00 当分钟至少一滴答命中；窗宽 = 当分钟，窗外
# 滴答（19:xx/21:xx）零声明）。周标记幂等：同周只声明一次——03:33 当日标记
# 同款机制（进程内标记为主 + T0 事件扫描为跨重启持久兜底）。
_REVIEW_HHMM = "20:00"
_REVIEW_WEEKDAY = 6  #周日（datetime.weekday()：周一=0 … 周日=6）

# 心跳间隔带（红线：不得 <30s；契约「每 30-60s（配置）」）
_MIN_INTERVAL_SECONDS = 30.0
_MAX_INTERVAL_SECONDS = 60.0
_DEFAULT_INTERVAL_SECONDS = 45.0

_INTENTION_DUE_CONTEXT = "intention 到期"


def _default_now() -> datetime:
    """缺省 now 源：固定北京时区（与 events._now_iso 同源，不依赖系统 TZ/容器环境）。"""
    return datetime.now(SHANGHAI)


class Clock:
    """时钟感官（Clock(storage, queue, intention_view, soul_refiner) / run()）。"""

    def __init__(self, storage, queue, intention_view, soul_refiner=None, *,
                 interval: float = _DEFAULT_INTERVAL_SECONDS, now=None,
                 ingest_runner=None, recall_sync=None) -> None:
        self._storage = storage
        self._queue = queue
        self._intention_view = intention_view
        self._soul_refiner = soul_refiner
        # 夜间摄取适配器（鸭子可调用；装配根注入 scheduler.run_nightly）。
        # Clock 不 import knowledge；缺省 None = 不做夜间摄取。
        self._ingest_runner = ingest_runner
        # 对话原文索引的后台同步（鸭子可调用；装配根注入 indexer.sync）。
        # 每个滴答在工作线程里跑一次，上一次未完成则跳过；缺省 None = 零动作。
        # Clock 不 import recall。
        self._recall_sync = recall_sync
        self._recall_task: asyncio.Task | None = None
        # 注入缝：now 可调用（→ aware datetime），测试 setattr 即注入
        # fake；interval 配置面与生效面分离（见 interval property docstring）。
        self.now = now or _default_now
        clamped = min(max(float(interval), _MIN_INTERVAL_SECONDS), _MAX_INTERVAL_SECONDS)
        if clamped != float(interval):
            logger.warning("心跳间隔 {}s 越界，钳制到 {}s（红线：不得 <30s）",
                           interval, clamped)
        self._configured_interval = clamped  # 配置契约面（[30,60] 带断言的读取口）
        self._interval = clamped             # 生效值（run 循环每滴答读取；测试调小）
        self._declared: set[str] = set()     # 同 intention_ref 频控的进程内护栏
        self._nightly_date = None            # 03:33 当日标记（同夜不重跑；次夜重臂）
        self._review_sunday = None # review_due 周标记（同周日不重声明；下周重臂）
        self._wall_high: datetime | None = None  # 墙钟高水位（回拨兜底）
        self._maintenance_task = None
        self._soul_task = None
        self._soul_checked = None

    @property
    def interval(self) -> float:
        """配置的心跳间隔（秒）——红线：「不得 <30s」+ 契约「每 30-60s（配置）」
        的只读契约面：恒反映构造期钳制后的配置值。生效间隔 = self._interval
        （run 循环逐滴答读取；测试经属性覆写调小实现多滴答窗口，配置面不被
        污染——默认带断言与多滴答注入互不干扰的分离面）。"""
        return self._configured_interval

    @property
    def recall_sync(self):
        """对话原文索引后台同步的注入缝（装配根在构造后赋值；None = 不同步）。
        时钟由 kernel.assembly 构造，装配根无法在构造参数里传入，故留属性缝。"""
        return self._recall_sync

    @recall_sync.setter
    def recall_sync(self, value) -> None:
        self._recall_sync = value

    # ------------------------------------------------------------- 心跳循环

    async def run(self) -> None:
        """心跳循环：滴答（扫视图 + 03:33 判定）→ 间隔睡眠。永不正常返回
        （停机 = 装配根 cancel； 随 main 停机哨兵收尾）。"""
        logger.info("clock 心跳启动：间隔 {:.0f}s，03:33 旁路已布防", self.interval)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 滴答失败面不设限（循环存活）
                logger.warning("clock 滴答异常（下一滴答重试，循环存活）：{}", exc)
            await asyncio.sleep(self._interval)

    async def tick(self) -> None:
        """Schedule long work without holding up the real heartbeat or foreground."""
        self._schedule_recall_sync()  # 先于其他滴答动作：追平原文索引不依赖灵魂演化
        now = as_aware(self.now())
        if self._maintenance_task is None or self._maintenance_task.done():
            self._maintenance_task = asyncio.create_task(self._beat())
            self._maintenance_task.add_done_callback(self._observe_task)
        # Independent low-frequency original-source consumption, including diary-only
        # changes. Soul rewrites are never triggered per message batch.
        if self._soul_checked is None or (now - self._soul_checked).total_seconds() >= 3600:
            if self._soul_task is None or self._soul_task.done():
                self._soul_checked = now
                self._soul_task = asyncio.create_task(self._consume_originals())
                self._soul_task.add_done_callback(self._observe_task)

    async def _consume_originals(self) -> None:
        """每小时一次的灵魂演化（按账本消费日记等原文；暂停哨兵在场则跳过）。
        失败只落日志，下一个整点窗口重试，不连坐心跳。"""
        try:
            await _soul_or_noop(self._soul_refiner, self._storage)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 账本/位点保证下一轮补齐
            logger.warning("灵魂演化（每小时原文消费）失败，下一窗口重试：{!r}", exc)

    @staticmethod
    def _observe_task(task):
        if not task.cancelled():
            task.exception()

    # ------------------------------------------------------------- 原文索引同步

    def _schedule_recall_sync(self) -> None:
        """对话原文索引后台同步：每个滴答最多起一个后台任务。

        同步面（indexer.sync）是阻塞的 PG/embedding 调用，放工作线程执行，不占事件
        循环、不阻塞心跳；上一次未完成（持锁等待、embedding 慢）则本滴答跳过，
        不重入、不堆积。失败只落日志，下一滴答自然重试。"""
        sync = self._recall_sync
        if sync is None:
            return
        task = self._recall_task
        if task is not None and not task.done():
            return
        self._recall_task = asyncio.create_task(self._run_recall_sync(sync))

    @staticmethod
    async def _run_recall_sync(sync) -> None:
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
        except Exception as exc:  # noqa: BLE001 — 同步失败不连坐心跳，下一滴答重试
            logger.warning("对话原文索引同步失败（下一滴答重试）：{!r}", exc)

    async def _beat(self) -> None:
        """单次滴答：夜间与每周复盘判定，然后扫描意图视图。"""
        now = as_aware(self.now())
        # 回拨兜底：effective_now 取墙钟高水位——回拨不漏判已过 due；
        # 重复声明由 fired 已标 + _declared 护栏挡住（回拨不重发）。
        if self._wall_high is None or now > self._wall_high:
            self._wall_high = now
        await self._maybe_nightly(now)
        await self._maybe_weekly_review(now)
        await self._scan_intentions(self._wall_high)

    # ------------------------------------------------------------- 扫视图声明

    @staticmethod
    def _view_entries(view) -> dict:
        """展开 IntentionView.todo_view() 的当前分组列表。"""
        try:
            grouped = view.todo_view()
        except Exception as exc:  # noqa: BLE001 — 视图可丢缓存，下一滴答重扫
            logger.warning("扫描视图读取失败（下一滴答重扫）：{}", exc)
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
        """逐滴答扫描当前意图；仅 due_at 到期且开放的条目声明提醒。"""
        view = self._intention_view
        if view is None:
            return
        entries = self._view_entries(view)
        for item_id, entry in list(entries.items()):
            if not isinstance(entry, dict) or entry.get("fired"):
                continue
            if item_id in self._declared:
                continue
            if entry.get("status") in ("done", "cancelled"):
                continue
            due = parse_due(entry.get("due_at"), now)
            if due is None or due > now:
                continue
            await self._declare(view, str(item_id), entry, due)

    async def _declare(self, view, item_id: str, entry: dict, due: datetime) -> None:
        """先落 reminder，再置 fired，最后投递 kernel 信箱。"""
        text = str(entry.get("title") or "")
        reminder = new_event(
            "reminder",
            None,
            fire_at=due.isoformat(),
            text=text,
            context=_INTENTION_DUE_CONTEXT,
            intention_ref=item_id,
        )
        await self._storage.append(reminder)
        self._declared.add(item_id)
        try:
            view.mark_fired(item_id)
        except Exception as exc:  # noqa: BLE001 — 进程内护栏兜底频控
            logger.warning("视图 fired 置位失败（进程内护栏兜底频控）：{}", exc)
        await self._queue.put(reminder)
        logger.bind(event_id=reminder.event_id, intention_ref=item_id).info(
            "clock 声明到期提醒（fire_at={}）：{}", reminder.payload["fire_at"], text
        )

    # ------------------------------------------------------------- 03:33 旁路

    async def _run_ingest_runner(self) -> None:
        """夜间摄取级适配器：先摄取后灵魂演化的次序锚。

        `ingest_runner` 是装配根注入的鸭子可调用（真实装配 =
        `knowledge.schedule.IngestScheduler.run_nightly`）。同步面经
        `asyncio.to_thread` 执行——摄取管道内部使用同步可调用面（其事件写者
        以独立 event loop 收尾），不得在 Clock 的活循环里直调。异步面直接
        await。任一异常只落日志：摄取失败不连坐夜间灵魂演化（演化自行按账本
        补齐）。缺省 None = 不做夜间摄取。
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

    async def _maybe_nightly(self, now: datetime) -> None:
        """03:33 判定（HH:MM == "03:33" 且当日未跑）→ 摄取 → 灵魂演化 → 快照。

        旁路定策（红线）：不进 kernel、不产生 tick 事件、不投信箱——产出事件
        归真实管道自身（soul_rewritten）。当日标记先置后跑（多滴答窗口只跑一次；
        夜里中途崩溃由位点/账本机制补齐，幂等为已测语义）。先执行注入的
        `ingest_runner`（未注入 = 零动作），再跑灵魂演化——保证当日摄取事件
        先于演化可见。
        """
        if now.strftime("%H:%M") != _NIGHTLY_HHMM:
            return
        today = now.date()
        if self._nightly_date == today:
            return
        self._nightly_date = today  # 当日标记先置（同夜不重跑的真实 teeth）
        await self._run_ingest_runner()
        if self._soul_refiner is None:
            logger.info("03:33 到点但未接灵魂演化管道，跳过夜间演化")
            return
        logger.info("03:33 夜间灵魂演化启动（旁路直调，不进 kernel）")
        try:
            applied = await _soul_or_noop(self._soul_refiner, self._storage)
        except Exception as exc:  # noqa: BLE001 — 失败不打断心跳（位点/账本保证下轮补齐）
            logger.warning("夜间灵魂演化异常（位点机制保证下轮补齐）：{!r}", exc)
        else:
            logger.info("夜间灵魂演化完成：执行 {} 条", applied)
        self._write_snapshot() # 旁路收尾——唯一合法物化点（灵魂演化完成后）

    def _write_snapshot(self) -> None:
        """会话快照顺带物化（唯一合法写点 = 夜间旁路收尾）。

        恢复态经共享 ReplayScanner 从 T0 收集（与 recover 同一判定实现），
        位点 = 当刻 T0 尾部（含旁路刚 append 的管道事件——写序 = append →
        派生存储 → 位点 → 快照，顺序固定）。快照是顺带产物：空 T0 跳过
        （无可锚定位点），收集/写失败捕获 + 日志，不连坐演化管道、不打断心跳
        （错误边界）；写失败时主路径由 os.replace 原子性保证不留
        半份。kernel 运行期零落盘不动——本方法只在 03:33 旁路与手动档被调。
        """
        try:
            root = Path(self._storage.root)
            snapshot = replay_unit.build_snapshot(replay_unit.scan_replay(root))
            if snapshot is None:
                logger.info("T0 为空，跳过夜间快照物化（无可锚定位点）")
                return
            write_snapshot(root, snapshot)
            la = snapshot["last_applied"]
            logger.info("夜间快照已落盘（位点 {}/{}，{} 个会话折叠态）",
                        la["date"], la["line"], len(snapshot["folded_states"]))
        except Exception as exc:  # noqa: BLE001 — 顺带产物失败面不设限（不连坐管道）
            logger.warning("夜间快照写失败（顺带产物，不影响灵魂演化）：{!r}", exc)

    # ------------------------------------------------- review_due 周期声明

    async def _maybe_weekly_review(self, now: datetime) -> None:
        """周日 20:00 判定窗（接口契约；复用 03:33 先例机制）→ append
        review_due(period="week")——只声明不执行（clock 纪律：声明是事实不是
        动作，周报生成归 kernel 消费面，clock 不得直接产出周报成品）。

        幂等（同周只声明一次）：进程内周标记（03:33 当日标记同款）为主 +
        T0 事件扫描为跨重启持久兜底（标记丢失——停机重启——后同周窗内再滴答，
        扫 T0 发现本周已有 review_due 即不重声明）。声明失败不置标记（下一
        滴答重试）；错过窗（停机）不补发——下周判定窗重臂（周报迟发无意义，
         错误边界登记口径）。"""
        if now.strftime("%H:%M") != _REVIEW_HHMM or now.weekday() != _REVIEW_WEEKDAY:
            return
        sunday = now.date()
        if self._review_sunday == sunday:
            return
        if self._week_review_declared(Path(self._storage.root), sunday):
            self._review_sunday = sunday  # T0 已有本周声明（跨重启兜底面）——补标记
            return
        event = new_event("review_due", None, period="week")  # 系统级
        await self._storage.append(event) # 先落盘（append 源序先于 put）
        self._review_sunday = sunday  # 周标记（append 成功后置位——失败下滴答重试）
        await self._queue.put(event)  # 信箱派发（kernel 消费面生成周报）
        logger.bind(event_id=event.event_id).info(
            "clock 声明周期复盘（review_due period=week，只声明不执行）"
        )

    @staticmethod
    def _week_review_declared(root: Path, sunday: date) -> bool:
        """T0 扫描兜底：本周是否已有 review_due 声明（跨重启幂等的持久面）。
        周界 = ISO 周（周一首日——周日 20:00 的声明落本周日界内）。
        零命中 = 未声明（False）。"""
        iso_week = sunday.isocalendar()[:2]

        for event in iter_events(root):
            if event.type != "review_due":
                continue
            try:
                ts = as_aware(datetime.fromisoformat(str(event.ts)))
            except ValueError:
                continue
            if ts.astimezone(SHANGHAI).isocalendar()[:2] == iso_week:
                return True
        return False


def soul_refine_paused(storage) -> bool:
    """临时暂停开关：存在 state/soul_refine.paused 时跳过灵魂自动调度。

    只影响 clock 的自动触发；手动调用灵魂提炼仍可执行。删除该文件即恢复。
    """
    return (Path(storage.root) / 'state' / 'soul_refine.paused').exists()


async def _soul_or_noop(refiner, storage) -> int:
    """灵魂演化占位：暂停或未装配时返回 0（不抛错，不拖累心跳与夜间摄取）。"""
    if refiner is None:
        return 0
    if soul_refine_paused(storage):
        logger.info("灵魂提炼已暂停（state/soul_refine.paused），跳过本轮自动调度")
        return 0
    return int(await refiner.refine())
