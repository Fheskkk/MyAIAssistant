"""日记后台索引 worker：去重队列、失败退避与启动缺失扫描（合成数据）。"""

from __future__ import annotations

import asyncio

from src.diary.index_worker import DiaryIndexWorker


class FakeService:
    def __init__(self):
        self.queued = []
        self.indexed = []
        self.current = {
            "2026-12-01": "v1",
            "2026-12-02": "v1",
        }

    def enqueue_index(self, day, version):
        self.queued.append((day, version))

    def list_all(self):
        return [{"date": day, "version": version} for day, version in self.current.items()]

    def indexed_sha(self, day):
        return None

    def read(self, day):
        return {"exists": True, "markdown": f"正文-{day}", "version": self.current[day]}

    def index_now(self, day, *, expected_version=None):
        if expected_version is not None and expected_version != self.current.get(day):
            return {"status": "stale", "error": None}
        self.indexed.append(day)
        if day == "2026-12-02":
            return {"status": "failed", "error": "LLMChannelUnavailableError"}
        return {"status": "ready", "error": None}


def test_worker_retries_failure_then_succeeds_without_blocking_other_days():
    async def scenario():
        svc = FakeService()
        sleeps = []

        async def sleep(delay):
            sleeps.append(delay)

        worker = DiaryIndexWorker(
            svc, poll_seconds=60, retry_seconds=7, sleep=sleep)
        worker.enqueue("2026-12-02", "v1")
        worker.enqueue("2026-12-01", "v1")

        await worker.drain_once()
        assert svc.indexed == ["2026-12-01", "2026-12-02"]
        assert worker.failed_count == 1
        assert worker.pending_count == 1  # 失败项保留，成功项已移除

        svc.index_now = lambda day, **_kwargs: svc.indexed.append(day) or {"status": "ready"}
        await worker.drain_once(retry_failed=True)
        assert svc.indexed[-1] == "2026-12-02"
        assert worker.failed_count == 0
        assert sleeps == []  # drain 测试直接重试；退避由 run 循环负责

    asyncio.run(scenario())


def test_startup_scan_enqueues_only_missing_current_versions():
    svc = FakeService()

    class Indexer:
        def indexed_sha(self, day):
            return "v1" if day == "2026-12-01" else None

    worker = DiaryIndexWorker(svc, indexer=Indexer(), poll_seconds=60)
    worker.scan_missing()
    assert worker.pending_count == 1

    # 扫描期间若已有更新版本入队，旧快照不得覆盖它。
    svc.current["2026-12-02"] = "v2"
    worker.enqueue("2026-12-02", "v2")
    worker.enqueue_if_absent("2026-12-02", "v1")
    assert asyncio.run(worker.process_next()) == "failed"
    assert svc.indexed == ["2026-12-02"]
    assert worker._pending["2026-12-02"] == "v2"


def test_completion_of_old_version_does_not_remove_new_queue_entry(monkeypatch):
    async def scenario():
        svc = FakeService()
        worker = DiaryIndexWorker(svc, poll_seconds=60)
        worker.enqueue("2026-12-01", "v1")

        async def immediate_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        def index_old_then_save_new(day, **_kwargs):
            worker.enqueue(day, "v2")
            return {"status": "ready"}

        monkeypatch.setattr(asyncio, "to_thread", immediate_to_thread)
        svc.index_now = index_old_then_save_new
        result = await worker.process_next()
        assert result == "superseded"
        assert worker._pending["2026-12-01"] == "v2"
        assert worker.failed_count == 0

    asyncio.run(scenario())


def test_stale_queued_version_is_skipped_after_new_save():
    svc = FakeService()
    worker = DiaryIndexWorker(svc, poll_seconds=60)
    worker.enqueue("2026-12-01", "old-version")

    result = asyncio.run(worker.process_next())
    assert result == "stale"
    assert svc.indexed == []
    assert worker.pending_count == 0


def test_startup_scan_uses_batch_index_status_when_available():
    svc = FakeService()
    svc.current = {"2026-12-01": "v1", "2026-12-02": "v2", "2026-12-03": "v3"}

    class BatchIndexer:
        def indexed_shas(self, days):
            assert list(days) == ["2026-12-01", "2026-12-02", "2026-12-03"]
            return {"2026-12-01": "v1", "2026-12-02": "v1"}

        def indexed_sha(self, day):
            raise AssertionError("批量可用时不应逐篇查询")

    worker = DiaryIndexWorker(svc, indexer=BatchIndexer(), poll_seconds=60)

    assert worker.find_missing() == [("2026-12-02", "v2"), ("2026-12-03", "v3")]
