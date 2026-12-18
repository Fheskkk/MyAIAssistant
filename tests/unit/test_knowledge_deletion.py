"""知识库删除只经 IngestIndexer：记忆侧的 DeletionSync 退场后，索引摘除照常完成。"""

from __future__ import annotations

import asyncio
import inspect

from src.events import new_event
from src.knowledge import IngestIndexer, IngestScheduler
from src.knowledge.config import KnowledgeConfig
from src.knowledge.names import PERMANENT_COLLECTION
from src.knowledge.pg_collections import _matches
from tests._memory_event_store import MemoryEventStore
from src.storage.reader import iter_events


class FakeCollections:
    """知识集合面的内存替身：只实现 IngestIndexer 用到的方法，where 求值与 PG 实现同源。"""

    def __init__(self):
        self.rows: dict[str, dict] = {}

    def add_documents(self, name, ids, documents, metadatas):
        assert name == PERMANENT_COLLECTION
        for chunk_id, text, metadata in zip(ids, documents, metadatas):
            self.rows[str(chunk_id)] = {
                "id": str(chunk_id), "document": text, "metadata": dict(metadata)}

    def delete_documents(self, name, where):
        assert name == PERMANENT_COLLECTION
        for chunk_id in [key for key, row in self.rows.items()
                         if _matches(row["metadata"], where)]:
            del self.rows[chunk_id]

    def collection_all(self, name):
        assert name == PERMANENT_COLLECTION
        return [dict(row) for _chunk_id, row in sorted(self.rows.items())]

    def update_metadatas(self, name, ids, metadatas):
        assert name == PERMANENT_COLLECTION
        for chunk_id, metadata in zip(ids, metadatas):
            self.rows[str(chunk_id)]["metadata"].update(metadata)

    def paths(self) -> list[str]:
        return sorted({row["metadata"]["path"] for row in self.rows.values()})


def _append(root, *events) -> None:
    writer = MemoryEventStore(root)

    async def run():
        for event in events:
            await writer.append(event)

    asyncio.run(run())


def _ingested(path: str):
    return new_event(
        "ingested", None, path=path, content_hash=f"hash-{path}", text=f"{path} 的正文。",
        content_time="2026-12-01T08:00:00+08:00", trigger="manual")


def _indexer(root, registry=None):
    fake = FakeCollections()
    return fake, IngestIndexer(root, fake, config=KnowledgeConfig(), library_registry=registry)


def test_deleted_event_removes_only_that_files_chunks(tmp_path):
    fake, indexer = _indexer(tmp_path)
    _append(tmp_path, _ingested("notes/a.md"), _ingested("notes/b.md"))
    indexer.sync()
    assert fake.paths() == ["notes/a.md", "notes/b.md"]

    _append(tmp_path, new_event("deleted", None, path="notes/a.md"))
    report = indexer.sync()

    assert fake.paths() == ["notes/b.md"]
    assert report.deleted == 1


def test_library_retired_event_removes_the_library_and_refreshes_the_registry(tmp_path):
    class Registry:
        refreshed = 0

        def library_for(self, relative):
            return next((name for name in ("alpha", "beta") if relative.startswith(name + "/")), None)

        def libraries(self):
            return {"alpha": {"path": "alpha"}, "beta": {"path": "beta"}}

        def refresh(self):
            self.refreshed += 1

    registry = Registry()
    fake, indexer = _indexer(tmp_path, registry)
    _append(tmp_path, _ingested("alpha/a.md"), _ingested("beta/b.md"))
    indexer.sync()
    assert fake.paths() == ["alpha/a.md", "beta/b.md"]

    _append(tmp_path, new_event("library_retired", None, library_id="alpha"))
    indexer.sync()

    assert fake.paths() == ["beta/b.md"]
    assert registry.refreshed == 1  # 库事件消费后登记表即时刷新


def test_scheduler_round_drops_a_removed_file_from_the_index_without_a_deletion_sync(tmp_path):
    assert "deletion_sync" not in inspect.signature(IngestScheduler).parameters

    data_root = tmp_path / "data"
    ingest_root = tmp_path / "ingest"
    data_root.mkdir()
    ingest_root.mkdir()
    (ingest_root / "a.md").write_text("# A\n\n甲文档的内容。\n", encoding="utf-8")
    (ingest_root / "b.md").write_text("# B\n\n乙文档的内容。\n", encoding="utf-8")
    fake, indexer = _indexer(data_root)
    scheduler = IngestScheduler(
        data_root, ingest_root, indexer=indexer, writer=MemoryEventStore(data_root))

    def run_round():
        for _ in range(2):  # 稳定窗基线 + 确认，与 `--ingest-now` 同形
            assert scheduler.trigger_manual()["status"] == "done"

    run_round()
    assert fake.paths() == ["a.md", "b.md"]

    (ingest_root / "a.md").unlink()
    run_round()

    assert fake.paths() == ["b.md"]
    deleted = [event.payload["path"] for event in iter_events(data_root) if event.type == "deleted"]
    assert deleted == ["a.md"]
