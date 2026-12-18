"""knowledge/schedule.py —— 摄取调度与 backfill。

我是：`Ingestor.run_once` 之上的**进程内调度适配器**——夜间批（随 Clock 03:33
旁路先摄取后提炼）、手动触发（非阻塞互斥语义）、首次接入 backfill（旧→新
分批、限额、暂停/恢复、进度可重建）与每轮摄取报告。我不是：新的调度循环
（夜间定时归 Clock）、投影消费器本体（`IngestIndexer`）、摘要级提炼、
实时 watcher（明确不做）。

互斥：进程内 `threading.Lock` + 单主机单 `data_root` 粒度的
`fcntl.flock`（锁文件 `<data_root>/knowledge/ingest.lock`，绝不落摄取根；
崩溃由 OS 释放，无 stale lock）。手动非阻塞（忙 → `in_progress`）、夜间阻塞
排队；锁内先重读磁盘指纹与 T0 生命周期事实（原地 reconcile，不重建 Ingestor，
保留稳定窗基线）再扫描；锁范围覆盖扫描、库对账与索引投影（索引摘除随投影一并
完成；refinement 在锁外）。未配置摄取根 = 零摄取、零索引/删除动作、不建锁文件
（提炼照常）。

状态机：
- **mode**：`backfill` / `incremental`。首次接入（指纹表空 + 目录有受支持
  文件）自动 backfill；attempted（成功 + 失败 + asr_absent）覆盖全部存量
  自动退出转 incremental；退出后新文件不再因指纹缺行重入 backfill。空目录
  轮不钉 incremental（之后出现存量仍会进入 backfill）。
- **backfill 批次（两态）**：每轮按 content_time 旧→新选至多
  `backfill_limit` 个「尚未摄取且已过稳定窗」文件；其余候选保持 pending
  （零事件/零失败/零删除），下轮继续。预热关闭（`prewarm_months<=0`）=
  全局旧→新；预热开启（`prewarm_months>0`）= 近窗段（content_time ≥
  now−N 自然月）先行、其余段（content_time < 起点）随后；阶段每轮由
  「支持文件 − attempted」+ 指纹表 + 轻量 content_time 读取派生，**不落
  第二游标/phase 状态键**。批次事件 payload 带 `trigger="backfill"` + 非空
  `batch_id`（批内一致、批间不同）。
- **暂停**：`pause()` 只置旗标（非阻塞，不中断当前批）；暂停期间手动/夜间
  均不起新批、零摄取事件（投影/提炼仍可执行）。`resume()` 清旗标续跑。
- **状态派生**：`state_path` 是 `data_root` 下的派生 JSON（mode/done/batch
  seq/last_report/paused 的缓存），**不是**第二权威。`status()` 只读：目录 +
  指纹表 → total/consumed；state 删除后由「T0 是否存在非 backfill 摄取事件 /
  backfill 完成条件」重建 mode 并续跑。首次 backfill 完成时在指纹
  派生表落顶层键 `backfill_done: true`，state 删除后仍能区分「中途」与
  「完成后的新文件」（完成后的新文件走常规增量，不重入 backfill）。
  `status()` 本身零摄取副作用。

夜间面：`run_nightly(refine=None)` = 摄取（backfill 期间跑一个批次；否则
trigger="nightly" 增量）→（注入时）库对账 → `indexer.sync()` → `refine()`。
`deleted` / `library_retired` 由 `indexer.sync()` 自己消费并摘除索引，没有
单独的删除同步段。`library_registry` / `reconciler` 均为可选注入，
缺省 None = 对应维护段零动作；维护段逐段异常隔离，失败不连坐提炼。

依赖方向：knowledge → common/storage/events 合法；本模块不 import
memory/tools/adapters/speech。夜间定时由 `src.adapters.clock` 以鸭子可调用
`ingest_runner` 注入，Clock 侧零 knowledge import（装配归 main）。
"""

from __future__ import annotations

import calendar
import inspect
import json
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath

from loguru import logger

try:  # POSIX 文件锁：进程崩溃由内核释放（无 stale lock、不读取摄目录）
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - 非 POSIX 平台降级为进程内互斥
    _fcntl = None

from src.knowledge import reader
from src.knowledge.config import (
    INGEST_BACKFILL_LIMIT,
    INGEST_PREWARM_MONTHS,
    IngestConfig,
    load_ingest_config,
)
from src.knowledge.ingest import (
    AUDIO_EXTENSIONS,
    DEFAULT_EXTENSIONS,
    EVENT_DELETED,
    EVENT_INGESTED,
    EVENT_UPDATED,
    SKIP_NOT_CONFIGURED,
    IngestReport,
    Ingestor,
    content_time_date,
)
from src.storage.reader import iter_events

MODE_BACKFILL = "backfill"
MODE_INCREMENTAL = "incremental"

#: 暂停期间触发轮的跳过分型（报告只读消费；不落 T0）
SKIP_PAUSED = "paused"

#: 受支持扩展名（与 Ingestor 默认提取器注册表同源：md/txt + mp3/m4a/wav）
SUPPORTED_EXTENSIONS = frozenset(DEFAULT_EXTENSIONS) | frozenset(AUDIO_EXTENSIONS)

#: 派生状态文件相对 data_root 的固定位置（可删后由指纹表 + T0 + 目录重建）
_STATE_RELATIVE = ("knowledge", "ingest_schedule_state.json")
_STATE_VERSION = 1

#: 跨进程互斥锁文件相对 data_root 的固定位置（单主机单 data_root 粒度；
#: 绝不落摄取根——摄取目录只读，锁随 data_root 生命周期）
_LOCK_RELATIVE = ("knowledge", "ingest.lock")

#: 非 backfill 摄取事件三型（deleted 也算「常规面已启用」的活动证据）
_LIFECYCLE_TYPES = (EVENT_INGESTED, EVENT_UPDATED, EVENT_DELETED)


class _DataRootFileLock:
    """data_root 级 OS 排他锁（fcntl.flock；崩溃由内核释放，无 stale lock）。

    手动面 `acquire(blocking=False)` 失败 = 另一进程在跑（in_progress）；
    夜间面 `blocking=True` 排队等待。fd 只在本轮生命周期内持有，释放时
    LOCK_UN + close；进程被 SIGKILL 时由 OS 关闭 fd 并释放锁。
    非 POSIX 平台（无 fcntl）降级为进程内互斥并告警——单主机桌面默认
    平台为 POSIX。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self, *, blocking: bool) -> bool:
        if _fcntl is None:  # pragma: no cover - 非 POSIX 平台
            logger.warning("当前平台无 fcntl，摄取跨进程锁降级为进程内互斥")
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:  # 锁文件不可建 = 降级（不阻断本轮摄取）
            logger.warning("摄取锁文件不可用（降级为进程内互斥）：{!r}", exc)
            return True
        flags = _fcntl.LOCK_EX | (0 if blocking else _fcntl.LOCK_NB)
        try:
            _fcntl.flock(fd, flags)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError as exc:  # pragma: no cover - 文件系统不支持 flock 等
            logger.warning("摄取锁获取失败（降级为进程内互斥）：{!r}", exc)
            os.close(fd)
            return True
        self._fd = fd
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        except OSError:  # pragma: no cover - 关闭即释放，忽略解锁异常
            pass
        finally:
            os.close(fd)


def _positive_limit(value) -> int:
    """backfill_limit 归一：正整数直取；非法/缺席回落出厂默认。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        logger.warning("backfill_limit 非法（应为正整数），回落出厂默认 {}",
                       INGEST_BACKFILL_LIMIT)
        return INGEST_BACKFILL_LIMIT
    return int(value)


def _prewarm_months(value) -> int:
    """近窗预热月数归一。

    `None` = 读既有 `knowledge.ingest.prewarm_months`（单源，不新增配置键；
    出厂 3）；显式传值优先（测试缝）。非法（bool/非整数/负数）回落出厂默认，
    0 = 关闭预热（全局旧→新）。
    """
    if value is None:
        return int(load_ingest_config().prewarm_months)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        logger.warning(
            "prewarm_months 非法（非负整数；0=关闭），回落出厂默认 {}",
            INGEST_PREWARM_MONTHS,
        )
        return int(INGEST_PREWARM_MONTHS)
    return int(value)


def _utc_now() -> datetime:
    """默认窗口判定时钟（UTC aware；注入 now_fn 可固定测试时点）。"""
    return datetime.now(UTC)


def _now_callable(now_fn):
    """now_fn 归一：None = UTC now；非可调用显式报错（装配期尽早暴露）。"""
    if now_fn is None:
        return _utc_now
    if not callable(now_fn):
        raise TypeError("now_fn 必须可调用并返回 datetime/date")
    return now_fn


def _months_before(moment: datetime, months: int) -> datetime:
    """时点回退 N 个自然月（日超出目标月天数时收敛到月末，保留时区）。"""
    months = int(months)
    total = moment.year * 12 + (moment.month - 1) - months
    year, month_index = divmod(total, 12)
    month = month_index + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def _report_dict(report) -> dict | None:
    """IngestReport/dict → JSON 可序列化 dict（state.last_report 派生缓存）。"""
    if report is None:
        return None
    if isinstance(report, Mapping):
        return {str(key): value for key, value in report.items()}
    try:
        return asdict(report)
    except TypeError:
        return None


def _paused_report() -> IngestReport:
    """暂停轮空报告（只读返回；不落 T0、不覆盖 last_report）。"""
    report = IngestReport()
    report.skipped_reasons[SKIP_PAUSED] = 1
    return report.finalize()


class IngestScheduler:
    """摄取调度器（进程内互斥 + data_root 跨进程 OS 锁；夜间/手动共用状态）。

    构造：`IngestScheduler(data_root, ingest_root, *, asr_client=None,
    backfill_limit=50, whitelist=(), blacklist=(), indexer=None,
    library_registry=None, reconciler=None,
    prewarm_months=None, now_fn=None)`。
    `ingest_root` 空串/None = 声明式未配置；相对路径由装配根归一为绝对路径
    （本类不猜测 base）。`indexer` 为鸭子面（`sync()`），只在夜间面且目录
    已配置时调用。`prewarm_months`：None = 读既有
    `knowledge.ingest.prewarm_months`（出厂 3；0 = 关闭）；显式传值优先
    （测试缝）。`now_fn` 只服务近窗起点计算（默认 `datetime.now(UTC)`）。
    """

    def __init__(self, data_root, ingest_root="", *, asr_client=None,
                 backfill_limit: int = INGEST_BACKFILL_LIMIT,
                 whitelist=(), blacklist=(), indexer=None,
                 library_registry=None, reconciler=None,
                 prewarm_months: int | None = None, now_fn=None,
                 writer=None) -> None:
        self.data_root = Path(data_root)
        root_text = "" if ingest_root is None else str(ingest_root).strip()
        self.ingest_root = Path(root_text) if root_text else None
        self.backfill_limit = _positive_limit(backfill_limit)
        self.prewarm_months = _prewarm_months(prewarm_months)
        self.now_fn = _now_callable(now_fn)
        self.whitelist = tuple(str(item) for item in (whitelist or ()))
        self.blacklist = tuple(str(item) for item in (blacklist or ()))
        self.indexer = indexer
        # 生产链：库对账（目录事实 → T0 库事件）；删除事实（T0 的
        # deleted / library_retired）由 indexer.sync() 摘除索引。
        # 缺省 None = 不做库对账。
        self.library_registry = library_registry
        self.reconciler = reconciler
        # 事件写入口由装配根注入（PG writer）；None = 显式装配错误，写时失败关闭。
        self._writer = writer
        self._asr_client = asr_client
        self._ingestor = self._make_ingestor()
        # 摄取轮互斥（手动非阻塞 / 夜间阻塞排队），max_active 天然 1。
        self._lock = threading.Lock()
        # state 写面串行化（pause/resume 与轮次收尾可并发，互不覆盖）。
        self._state_lock = threading.Lock()
        self._state_path = self.data_root.joinpath(*_STATE_RELATIVE)
        # 跨进程锁文件（data_root 下；未配置摄取根 = 零跨进程动作）。
        self._lock_path = self.data_root.joinpath(*_LOCK_RELATIVE)
        # 指纹表观测签名：锁内发现已被其他进程改写 → 重读磁盘行。
        self._fingerprint_signature = self._fingerprint_file_signature()
        state = self._read_state()
        self._state: dict = dict(state)
        self._batch_seq = int(state.get("batch_seq") or 0)
        self._paused = threading.Event()
        if state.get("paused"):
            self._paused.set()

    def _make_ingestor(self) -> Ingestor:
        """按当前构造参数新建 Ingestor（刷新面复用；指纹/稳定窗为实例内状态）。"""
        return Ingestor(
            self.data_root,
            self.ingest_root if self.ingest_root is not None else "",
            whitelist=self.whitelist,
            blacklist=self.blacklist,
            asr_client=self._asr_client,
            writer=self._writer,
        )

    # ------------------------------------------------------------- 只读面

    @property
    def state_path(self) -> Path:
        """派生状态文件（data_root 下 JSON；删除后可由目录/指纹/T0 重建）。"""
        return self._state_path

    @property
    def lock_path(self) -> Path:
        """跨进程互斥锁文件（data_root 下；OS 锁语义，进程崩溃自动释放）。"""
        return self._lock_path

    @property
    def last_report(self):
        """最近一轮摄取报告（dict；只读，零摄取副作用）。"""
        state = self._read_state()
        value = state.get("last_report")
        if value is None:
            value = self._state.get("last_report")
        return value

    def status(self) -> dict:
        """只读状态视图：mode + backfill 进度 + last_report。

        `total` = 目录内受支持文件数；`consumed` = 其中已在指纹表中的文件数
        （成功摄取计数，不是事件数/扫描数）；`attempted` = 成功 + 失败 +
        asr_absent（声明缺席）覆盖的存量路径数（退出判定口径）。
        state 仅作缓存提示：文件删除后由目录/指纹/T0 重建。本方法不写任何
        文件、不触发摄取。
        """
        state = self._read_state()
        total, consumed, attempted = self._progress()
        mode = self._derive_mode(state, total, attempted)
        paused = bool(self._paused.is_set() or state.get("paused"))
        batch_id = state.get("last_batch_id")
        if not isinstance(batch_id, str) or not batch_id.strip():
            batch_id = None
        last_report = state.get("last_report")
        return {
            "mode": mode,
            "backfill": {
                "total": int(total),
                "consumed": int(consumed),
                "attempted": int(attempted),
                "batch_id": batch_id,
                "paused": paused,
            },
            "last_report": last_report,
        }

    # ------------------------------------------------------------- 控制面

    def pause(self) -> None:
        """置暂停旗标（非阻塞；当前批完整收尾，之后不起新批）。"""
        self._paused.set()
        self._persist({})

    def resume(self) -> None:
        """清暂停旗标（从游标续跑；不重不漏由指纹表/稳定窗保证）。"""
        self._paused.clear()
        self._persist({})

    def trigger_manual(self) -> dict:
        """手动触发一轮：运行中/另一进程持锁立即返回 `in_progress`（不阻塞不重入）。

        返回 `{"status": "done"|"in_progress", "report": IngestReport|None}`。
        互斥 = 进程内 `threading.Lock` + data_root 下 `fcntl.flock`（手动非阻塞、
        夜间阻塞）；锁内先重读磁盘指纹/T0 生命周期并原地 reconcile（保留稳定
        窗基线）再扫描，锁范围覆盖扫描、库对账、索引投影与删除同步。
        backfill 模式跑一个批次（事件 trigger=backfill + batch_id）；常规
        增量跑 trigger="manual" 的普通轮次。暂停期间零摄取（done + 空报告）。
        """
        if not self._lock.acquire(blocking=False):
            return {"status": "in_progress", "report": None}
        file_lock = None
        acquired = False
        completed = False
        try:
            file_lock, _waited, acquired = self._acquire_round_lock(blocking=False)
            if not acquired:
                return {"status": "in_progress", "report": None}
            self._reload_state()
            if self._is_paused():
                return {"status": "done", "report": _paused_report()}
            self._refresh_ingestor(waited=False)
            mode = self.status()["mode"]
            if mode == MODE_BACKFILL:
                report = self._run_backfill_batch()
            else:
                report = self._ingestor.run_once(trigger="manual")
                extra = {"last_report": _report_dict(report)}
                self._pin_incremental_if_earned(extra, report)
                self._persist(extra)
            # 库对账 → 投影同步 → 删除同步（逐段异常隔离，不连坐提炼）。
            self._drive_maintenance(report)
            completed = True
            return {"status": "done", "report": report}
        finally:
            if acquired and completed:
                # 只在完整收尾的轮次记录观测签名：自己的写入不需要下轮再
                # 对账；其他进程的写入由持锁纪律保证发生在释放之后。暂停轮/
                # 异常中断轮不更新，避免吞掉待对账的跨进程事实。
                self._fingerprint_signature = self._fingerprint_file_signature()
            if file_lock is not None:
                file_lock.release()
            self._lock.release()

    # ------------------------------------------------------------- 夜间面

    def run_nightly(self, refine=None):
        """夜间管道：摄取 →（配置目录 + indexer）sync → refine。

        backfill 期间夜间轮同样跑一个批次（trigger=backfill，保持旧→新与
        批次账本）。未配置目录：零摄取、零索引、
        仍调 refine。跨进程锁阻塞等待：等到后重读磁盘指纹/T0 并原地
        reconcile（保留稳定窗基线）再扫描，避免重复摄取已落盘文件。
        锁只覆盖摄取与维护段，refinement 在锁外执行（手动触发不被长提炼
        阻塞）。返回值 = 本轮 IngestReport；refine 返回 awaitable 时返回
        可 await 的包装（同步调用方零破坏）。
        """
        self._lock.acquire(blocking=True)
        file_lock = None
        acquired = False
        completed = False
        refreshed = False
        try:
            file_lock, waited, acquired = self._acquire_round_lock(blocking=True)
            self._reload_state()
            try:
                if self._is_paused():
                    report = _paused_report()
                else:
                    self._refresh_ingestor(waited=waited)
                    refreshed = True
                    if self.ingest_root is None:
                        report = IngestReport()
                        report.skipped_reasons[SKIP_NOT_CONFIGURED] += 1
                        report.finalize()
                        # 未配置不钉 mode（声明式缺席不是「已进入增量」的事实）。
                        self._persist({"last_report": _report_dict(report)})
                    else:
                        mode = self.status()["mode"]
                        if mode == MODE_BACKFILL:
                            report = self._run_backfill_batch()
                        else:
                            report = self._ingestor.run_once(trigger="nightly")
                            extra = {"last_report": _report_dict(report)}
                            self._pin_incremental_if_earned(extra, report)
                            self._persist(extra)
                # 库对账 → 投影同步（逐段异常隔离；删除摘除随投影完成）。
                self._drive_maintenance(report)
                completed = True
            finally:
                if acquired and completed and refreshed:
                    # 只在完整收尾且确实做过锁内刷新的轮次记录签名：暂停轮/
                    # 异常中断轮不更新，避免吞掉待对账的跨进程事实。
                    self._fingerprint_signature = self._fingerprint_file_signature()
                if file_lock is not None:
                    file_lock.release()
            result = refine() if refine is not None else None
            if inspect.isawaitable(result):
                async def _await_refine():
                    await result
                    return report

                return _await_refine()
            return report
        finally:
            self._lock.release()

    # ------------------------------------------------------------- 互斥与刷新

    def _acquire_round_lock(self, *, blocking: bool):
        """取本轮跨进程锁：返回 `(file_lock|None, waited, acquired)`。

        未配置摄取根 = 零跨进程动作（不建锁文件、不扫描）；手动非阻塞
        失败 = 另一进程持锁（调用方返回 in_progress）；夜间先试非阻塞，
        忙则阻塞等待并标记 waited（等待后强制刷新内存事实）。
        """
        if self.ingest_root is None:
            return None, False, True
        file_lock = _DataRootFileLock(self._lock_path)
        if not blocking:
            if not file_lock.acquire(blocking=False):
                return None, False, False
            return file_lock, False, True
        waited = not file_lock.acquire(blocking=False)
        if waited and not file_lock.acquire(blocking=True):
            return None, waited, False
        return file_lock, waited, True

    def _fingerprint_file_signature(self):
        """指纹表观测签名（mtime_ns + size）；缺失 = None。"""
        try:
            stat = self._ingestor.fingerprints_path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _reload_state(self) -> None:
        """锁内重读派生状态（另一进程可能已推进 mode/backfill_done/批次号）。"""
        state = self._read_state()
        with self._state_lock:
            self._state = dict(state)
            seq = state.get("batch_seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                self._batch_seq = max(self._batch_seq, seq)

    def _refresh_ingestor(self, *, waited: bool) -> None:
        """锁内原地吸收跨进程事实：磁盘指纹 + T0 生命周期。

        每轮成功取到跨进程锁后、扫描前执行（手动/夜间、waited 与否）：
        - `waited` 或指纹表观测签名变化 → `reload_fingerprints()` 吸收另一
          进程已落盘的行/完成键（同名磁盘行优先）；
        - 每轮都 `reconcile_from_t0()` 按 T0 最新事实补 INGESTED/UPDATED 行、
          移除 DELETED/moved_from 行——闭合「事件已落 T0、指纹未落/未移除」
          的崩溃窗口。调用方只有手动触发与夜间轮（低频），一轮内本来就有
          多次 T0 全量读取（索引投影、库登记表重放、库对账），所以不再用签名
          短路；
        - **不重建 Ingestor**：稳定窗 `_pending`（与失败位）保留，避免跨进程
          写入后重计基线。
        """
        signature = self._fingerprint_file_signature()
        if waited or signature != self._fingerprint_signature:
            self._ingestor.reload_fingerprints()
        self._ingestor.reconcile_from_t0()
        self._fingerprint_signature = self._fingerprint_file_signature()

    def _mark_backfill_done(self) -> None:
        """落「首次 backfill 已完成」派生事实（指纹表顶层键；失败只告警）。"""
        try:
            self._ingestor.mark_backfill_done()
        except OSError as exc:
            logger.warning("backfill 完成事实落盘失败（派生表，运行不受阻）：{!r}", exc)

    def _drive_maintenance(self, report: IngestReport) -> None:
        """一轮摄取后的维护链：对账 → 投影（含删除摘除）。

        每段独立 try/except 并写入 `report.errors`（投影/治理失败不连坐提炼，
        夜间口径）；缺省 None 的注入面一律零动作。
        未配置摄取根 = 零索引动作——不调对账/投影（T0 既有删除事实的
        消费在配置根后恢复；声明式缺席不驱动任何维护）。
        """
        if self.ingest_root is None:
            return
        if self.reconciler is not None:
            try:
                self.reconciler.sync()
            except Exception as exc:  # noqa: BLE001 — 库对账失败不连坐投影/提炼
                logger.warning("摄取后库对账失败（投影/提炼照常执行）：{!r}", exc)
                report.errors.append(
                    f"library_reconcile: {type(exc).__name__}: {exc}"
                )
        if self.ingest_root is not None and self.indexer is not None:
            try:
                self.indexer.sync()
            except Exception as exc:  # noqa: BLE001 — 投影失败不连坐提炼
                logger.warning("夜间摄取投影 sync 失败（提炼照常执行）：{!r}", exc)
                report.errors.append(
                    f"indexer_sync: {type(exc).__name__}: {exc}"
                )

    # ------------------------------------------------------------- backfill

    def _run_backfill_batch(self) -> IngestReport:
        """跑一个 backfill 批次并落派生状态（调用方须持 `_lock`）。

        预热窗口两态：
        - `prewarm_months<=0`：全局 content_time 旧→新；
        - `prewarm_months>0`：每轮先算窗口起点（now−N 自然月）。若「支持文件
          − attempted」中仍有近窗候选（content_time ≥ 起点）→ 本轮只从近窗
          候选取 limit（阶段一）；否则只从其余候选（content_time < 起点）
          取 limit（阶段二）。阶段不落第二游标：每轮由指纹表/attempted +
          轻量 content_time 读取重新派生；事件照旧 trigger=backfill +
          batch_id，总退出条件不变（attempted 覆盖 total）。
        """
        batch_id = self._next_batch_id()
        window_start = self._prewarm_window_start()
        batch_kwargs = {
            "trigger": MODE_BACKFILL,
            "limit": self.backfill_limit,
            "order_by_content_time": True,
            "batch_id": batch_id,
        }
        if window_start is not None:
            if self._near_window_remaining(window_start):
                batch_kwargs["content_time_from"] = window_start
            else:
                batch_kwargs["content_time_before"] = window_start
        report = self._ingestor.run_once(**batch_kwargs)
        total, _consumed, attempted = self._progress()
        # 退出条件 = attempted 覆盖全部存量（成功 + 失败 +
        # asr_absent）；consumed 仍只计成功。零存量不置 done。
        done = total > 0 and attempted >= total
        emitted = (
            int(report.ingested) + int(report.updated)
            + int(report.deleted) + int(report.failed)
        )
        extra = {
            "batch_seq": int(self._batch_seq),
            "last_report": _report_dict(report),
        }
        if total > 0:
            extra["mode"] = MODE_INCREMENTAL if done else MODE_BACKFILL
            extra["backfill_done"] = bool(done)
        if done:
            # 完成事实随指纹表落盘（state 删除后仍可派生 incremental）。
            self._mark_backfill_done()
        if emitted > 0:
            extra["last_batch_id"] = batch_id
        self._persist(extra)
        return report

    def _prewarm_window_start(self) -> str | None:
        """近窗起点 = now − N 自然月（日期 ISO）；预热关闭 = None。

        `now_fn` 每轮调用（窗口判定确定性由注入面负责）；日期粒度为
        content_time 的消费粒度（只比较前 10 字符）。
        """
        if self.prewarm_months <= 0:
            return None
        moment = self.now_fn()
        if isinstance(moment, date) and not isinstance(moment, datetime):
            moment = datetime(moment.year, moment.month, moment.day)
        if not isinstance(moment, datetime):
            raise TypeError("now_fn 必须返回 datetime/date")
        return _months_before(moment, self.prewarm_months).date().isoformat()

    def _near_window_remaining(self, window_start: str) -> set[str]:
        """「支持文件 − attempted」中 content_time ≥ 窗口起点的路径（只读）。

        阶段派生输入：attempted（成功 ∪ 失败 ∪ asr_absent）
        覆盖的近窗文件不再参与判定；其余近窗候选用 Ingestor 的轻量
        `content_times`（reader 只读，md/txt 仅读头部）逐轮重算。目录不可达/
        读取失败按「无近窗候选」退化——其余段随后消化，不丢文件。
        """
        supported = self._supported_paths()
        remaining = supported - self._ingestor.attempted_paths(supported)
        if not remaining:
            return set()
        floor = content_time_date(window_start)
        if floor is None:
            return set()
        near: set[str] = set()
        for relative, value in self._ingestor.content_times(remaining).items():
            when = content_time_date(value)
            if when is not None and when >= floor:
                near.add(relative)
        return near

    def _pin_incremental_if_earned(self, extra: dict, report: IngestReport) -> None:
        """常规轮只在「确实有进展」时钉 incremental/backfill_done。

        - 空目录（total==0）轮不落 mode/backfill_done：之后目录出现存量仍按
          「total>0 且未处理完」重新进入 backfill；
        - `backfill_done` 仅在「有存量且已处理完（attempted 覆盖 total）」或
          「本轮出现非 backfill 摄取事件（ingested/updated/deleted）」时置真。
        """
        total, _consumed, attempted = self._progress()
        if total <= 0:
            return
        progressed = (
            int(report.ingested) + int(report.updated) + int(report.deleted)
        ) > 0
        if progressed or attempted >= total:
            extra["mode"] = MODE_INCREMENTAL
            extra["backfill_done"] = True
            # 补落完成事实（幂等）：上一次落盘失败，或指纹表/state 被重建后，
            # 首个确实有进展的增量轮把它再写进指纹派生表。
            self._mark_backfill_done()

    def _next_batch_id(self) -> str:
        """批次标识：非空、批内一致、批间不同（序号 + 纳秒时间）。"""
        self._batch_seq += 1
        return f"bf-{self._batch_seq:04d}-{time.time_ns()}"

    # ------------------------------------------------------------- 状态派生

    def _progress(self) -> tuple[int, int, int]:
        """目录 ∩ 指纹/已尝试：返回 (total, consumed, attempted)（只读）。"""
        supported = self._supported_paths()
        total = len(supported)
        consumed = len(supported & set(self._ingestor.fingerprints))
        attempted = len(self._ingestor.attempted_paths(supported))
        return int(total), int(consumed), int(attempted)

    def _supported_paths(self) -> set[str]:
        """目录内受支持文件（相对 POSIX 集合）；未配置/不可达 = 空集。"""
        root = self.ingest_root
        if root is None or not root.is_dir():
            return set()
        try:
            entries = reader.scan(
                root, whitelist=self.whitelist, blacklist=self.blacklist)
        except Exception as exc:  # noqa: BLE001 — 只读视图：不可达不炸
            logger.warning("摄取调度状态扫描失败（按空目录视图）：{!r}", exc)
            return set()
        out: set[str] = set()
        for entry in entries:
            extension = PurePosixPath(entry.relative_path).suffix.lower().lstrip(".")
            if extension in SUPPORTED_EXTENSIONS:
                out.add(entry.relative_path)
        return out

    def _derive_mode(self, state: Mapping, total: int, attempted: int) -> str:
        """mode 派生：进度事实优先，state 只作完成证据缓存。

        - `backfill_done=true` → incremental（退出后新文件不再重入）；
        - 空目录（total==0）→ incremental；
        - attempted 覆盖全部存量 → incremental（退出条件）；
        - T0 存在非 backfill 摄取事件 → incremental（常规面已启用）；
        - 其余（total>0 且未处理完）→ backfill。

        **不因 stored mode=incremental 短路**：空目录轮不钉 mode，
        「有存量且未处理完」时一律判为 backfill，覆盖「空目录先跑一轮、
        随后文件同步进来」。
        """
        if state.get("backfill_done") is True:
            return MODE_INCREMENTAL
        if self._ingestor.backfill_done:
            # 指纹派生表的完成事实（state 删除/损坏后仍可派生）。
            return MODE_INCREMENTAL
        if total <= 0:
            return MODE_INCREMENTAL
        if attempted >= total:
            return MODE_INCREMENTAL
        facts = self._event_facts()
        if facts["non_backfill"]:
            return MODE_INCREMENTAL
        return MODE_BACKFILL

    def _event_facts(self) -> dict:
        """T0 摄取事件事实：是否存在 backfill / 非 backfill 触发（只读）。"""
        facts = {"backfill": False, "non_backfill": False}

        try:
            for event in iter_events(self.data_root):
                if event.type not in _LIFECYCLE_TYPES:
                    continue
                payload = event.payload if isinstance(event.payload, Mapping) else {}
                trigger = str(payload.get("trigger") or "").strip().lower()
                if trigger == MODE_BACKFILL:
                    facts["backfill"] = True
                else:
                    facts["non_backfill"] = True
                if facts["backfill"] and facts["non_backfill"]:
                    break
        except Exception as exc:  # noqa: BLE001 — 状态派生只读：T0 结构损坏不炸触发面
            logger.warning("摄取调度状态重建读取 T0 失败（保守取空事实）：{!r}", exc)
        return facts

    # ------------------------------------------------------------- state 文件

    def _is_paused(self) -> bool:
        if self._paused.is_set():
            return True
        return bool(self._read_state().get("paused"))

    def _read_state(self) -> dict:
        path = self._state_path
        if not path.is_file():
            return {}
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return document if isinstance(document, dict) else {}

    def _persist(self, extra: Mapping) -> None:
        """原子落盘派生状态（临时文件 + os.replace；失败只落日志）。"""
        with self._state_lock:
            state = dict(self._state)
            state.update({str(key): value for key, value in dict(extra).items()})
            state["version"] = _STATE_VERSION
            state["paused"] = bool(self._paused.is_set())
            state["batch_seq"] = int(self._batch_seq)
            self._state = state
            path = self._state_path
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_name(path.name + ".tmp")
                temporary.write_text(
                    json.dumps(state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(temporary, path)
            except OSError as exc:
                logger.warning("摄取调度状态落盘失败（派生缓存，运行不受阻）：{!r}", exc)


__all__ = [
    "IngestScheduler",
    "MODE_BACKFILL",
    "MODE_INCREMENTAL",
    "SUPPORTED_EXTENSIONS",
    "load_ingest_config",
    "IngestConfig",
]
