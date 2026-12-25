"""日记索引后台 worker：原文保存与 Embedding/PG 写入解耦。

队列只存在于进程内，按日期去重并保留最新 SHA；崩溃或重启后的缺口由
``scan_missing`` 对照 PG 当前版本补入，夜间 reconcile 继续作为最终补偿。
worker 串行处理，避免批量导入时把 Embedding 渠道并发打爆。
"""

from __future__ import annotations

import asyncio
import time

from loguru import logger


class DiaryIndexWorker:
    def __init__(self, service, *, indexer=None, poll_seconds: float = 2.0,
                 retry_seconds: float = 30.0, idle_seconds: float = 30.0,
                 sleep=asyncio.sleep) -> None:
        self._service = service
        self._indexer = indexer
        self._poll_seconds = max(0.05, float(poll_seconds))
        self._retry_seconds = max(1.0, float(retry_seconds))
        self._idle_seconds = max(1.0, float(idle_seconds))
        self._sleep = sleep
        self._pending: dict[str, str] = {}
        self._not_before: dict[str, float] = {}
        self._failed: set[str] = set()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._scan_task: asyncio.Task | None = None
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def failed_count(self) -> int:
        return len(self._failed)

    def enqueue(self, day: str, version: str) -> None:
        self._pending[day] = version
        self._failed.discard(day)
        self._not_before.pop(day, None)
        self._wake.set()

    def enqueue_if_absent(self, day: str, version: str) -> None:
        """启动扫描使用：不得用扫描时的旧快照覆盖保存请求刚入队的新版本。"""
        if day in self._pending:
            return
        self.enqueue(day, version)

    def submit(self, day: str, version: str) -> None:
        """供 HTTP 的 to_thread 保存路径调用：把入队动作投递回事件循环线程。"""
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self.enqueue, day, version)
        else:
            self.enqueue(day, version)

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._loop = asyncio.get_running_loop()
            self._stopping = False
            self._task = asyncio.create_task(self.run(), name="diary-index-worker")
        return self._task

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        task = self._task
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — 停机不抛
                pass
        self._task = None
        scan = self._scan_task
        if scan is not None and not scan.done():
            scan.cancel()
            try:
                await scan
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._scan_task = None

    def find_missing(self) -> list[tuple[str, str]]:
        """在线程中只读盘点，不修改事件循环持有的队列。"""
        if self._indexer is None:
            return []
        items = [
            (str(item["date"]), item["version"])
            for item in self._service.list_all()
        ]
        if not items:
            return []
        batch = getattr(self._indexer, "indexed_shas", None)
        if callable(batch):
            try:
                indexed = batch([day for day, _version in items]) or {}
            except Exception as exc:  # noqa: BLE001 — 扫描失败由夜间对账兜底
                logger.warning("日记索引启动扫描失败（夜间对账补）：{}",
                               exc.__class__.__name__)
                return []
            return [
                (day, version)
                for day, version in items
                if indexed.get(day) != version
            ]
        missing: list[tuple[str, str]] = []
        for day, version in items:
            try:
                if self._indexer.indexed_sha(day) != version:
                    missing.append((day, version))
            except Exception as exc:  # noqa: BLE001 — 扫描失败由夜间对账兜底
                logger.warning("日记索引启动扫描失败（{}，夜间对账补）：{}",
                               day, exc.__class__.__name__)
                break
        return missing

    def scan_missing(self) -> None:
        """同步扫描入口（测试/维护）：盘点后立即入队。"""
        for day, version in self.find_missing():
            self.enqueue_if_absent(day, version)

    def start_scan(self) -> asyncio.Task:
        async def run_scan():
            try:
                missing = await asyncio.to_thread(self.find_missing)
                for day, version in missing:
                    self.enqueue_if_absent(day, version)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 不影响常驻 worker
                logger.warning("日记索引启动扫描异常（夜间对账补）：{}", exc.__class__.__name__)

        self._scan_task = asyncio.create_task(run_scan(), name="diary-index-startup-scan")
        return self._scan_task

    async def process_next(self, *, exclude: set[str] | None = None) -> str | None:
        now = time.monotonic()
        excluded = exclude or set()
        candidates = [day for day in sorted(self._pending)
                      if day not in excluded and self._not_before.get(day, 0.0) <= now]
        if not candidates:
            return None
        day = candidates[0]
        version = self._pending[day]
        result = await asyncio.to_thread(
            self._service.index_now, day, expected_version=version)
        # 索引在线程中运行时，同一天可能已保存并入队更新版本；旧任务结束
        # 不得移除或误标记新版本，它会在稍后再次处理。
        if self._pending.get(day) != version:
            return "superseded"
        status = str((result or {}).get("status") or "ready")
        if status in {"failed", "pending"}:
            self._failed.add(day)
            self._not_before[day] = time.monotonic() + self._retry_seconds
            logger.warning("日记后台索引失败（{}，{}s 后重试）", day, self._retry_seconds)
            return "failed"
        self._pending.pop(day, None)
        self._not_before.pop(day, None)
        self._failed.discard(day)
        return status

    async def drain_once(self, *, retry_failed: bool = False) -> None:
        """处理当前立即可做的项；失败项本轮跳过，不阻塞其他日期。

        ``retry_failed=True`` 供测试或显式维护操作立即重试一次失败项。
        """
        if retry_failed:
            for day in self._failed:
                self._not_before.pop(day, None)
        attempted: set[str] = set()
        for _ in range(len(self._pending) + 1):
            before = set(self._pending)
            result = await self.process_next(exclude=attempted)
            if result is None:
                return
            if result == "failed":
                attempted.update(before & self._failed)
            if not self._pending:
                return

    async def run(self) -> None:
        while not self._stopping:
            try:
                result = await self.process_next()
                if result is not None:
                    # 失败项已退避；继续处理其他到期项，没有可做项时在下方等待。
                    continue
                timeout = self._poll_seconds if self._pending else self._idle_seconds
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — worker 不死于单篇意外错误
                logger.warning("日记索引 worker 轮次异常（稍后重试）：{}", exc.__class__.__name__)
                await self._sleep(self._retry_seconds)
