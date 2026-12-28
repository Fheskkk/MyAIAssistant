"""知识库/图库生命周期事件：契约登记、payload 校验与发射器失败策略。

只验证事件本身（不连 PG）：注册表与 events.py 同步、未知类型/缺必填拒绝、
optional 通过、写入失败不抛出（只返回 False 并留日志）、同步调用方在事件循环
内外都能写入异步 writer。
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
import yaml

from src.events import (
    EVENT_TYPES,
    _REQUIRED_FIELDS,
    event_from_json,
    event_to_json,
    new_event,
    validate_payload,
)
from src.knowledge.lifecycle_events import (
    KNOWLEDGE_LIFECYCLE_EVENT_TYPES,
    EventSink,
    LifecycleEvents,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

REQUIRED = {
    "knowledge_library_created": ("library_id", "name", "type"),
    "knowledge_library_updated": ("library_id", "changed_keys"),
    "knowledge_library_deleted": ("library_id", "mode"),
    "knowledge_document_added": ("library_id", "doc_id", "sha256", "modality", "source"),
    "knowledge_document_removed": ("library_id", "doc_id", "reason"),
    "knowledge_index_rebuilt": ("library_id", "space_id", "mode"),
}

VALID = {
    "knowledge_library_created": {
        "library_id": "lib_a", "name": "笔记", "type": "text",
        "builtin": None, "description": "说明", "embedding_space_id": "vsp_1",
    },
    "knowledge_library_updated": {
        "library_id": "lib_a", "changed_keys": ["name", "embedding_space_id"],
        "before": {"name": "旧名", "embedding_space_id": None},
        "after": {"name": "新名", "embedding_space_id": "vsp_2"},
    },
    "knowledge_library_deleted": {
        "library_id": "lib_a", "mode": "hard", "documents_removed": 3,
    },
    "knowledge_document_added": {
        "library_id": "lib_a", "doc_id": "kdoc_1", "sha256": "abc",
        "modality": "text", "source": "upload", "filename": "a.md",
        "chunk_count": 2, "asset_id": "ast_1",
    },
    "knowledge_document_removed": {
        "library_id": "gallery", "doc_id": "kdoc_2", "reason": "gallery_trashed",
        "asset_disposition": "kept",
    },
    "knowledge_index_rebuilt": {
        "library_id": "lib_a", "space_id": "vsp_1", "mode": "full",
        "chunks": 4, "vectors": 4,
    },
}


def _registry() -> dict:
    doc = yaml.safe_load(
        (REPO_ROOT / "configs" / "event_registry.yaml").read_text(encoding="utf-8"))
    return doc["events"]


def test_lifecycle_events_are_registered_in_events_and_registry():
    registry = _registry()
    assert set(KNOWLEDGE_LIFECYCLE_EVENT_TYPES) == set(REQUIRED)
    for name, required in REQUIRED.items():
        assert name in EVENT_TYPES
        assert tuple(_REQUIRED_FIELDS[name]) == required
        row = registry[name]
        assert set(row) == {"payload", "producer", "side_effects", "idempotency_key"}
        assert tuple(row["payload"]["required"]) == required
        assert row["producer"] == "knowledge"
        assert isinstance(row["payload"]["optional"], list)
        assert row["side_effects"] and row["side_effects"] != []
        assert row["idempotency_key"] == "content_hash"


def test_registry_required_columns_match_events_for_every_event():
    """注册表必填列与 events._REQUIRED_FIELDS 逐事件一致（仅追加的护栏）。"""
    registry = _registry()
    assert set(registry) == set(EVENT_TYPES)
    for name, row in registry.items():
        assert tuple(row["payload"]["required"]) == tuple(_REQUIRED_FIELDS[name]), name


@pytest.mark.parametrize("event_type", sorted(REQUIRED))
def test_valid_lifecycle_payloads_pass_validation(event_type):
    validate_payload(event_type, dict(VALID[event_type]))
    event = new_event(event_type, None, **VALID[event_type])
    assert event.type == event_type and event.session_id is None


@pytest.mark.parametrize("event_type", sorted(REQUIRED))
def test_missing_required_fields_are_rejected(event_type):
    for key in REQUIRED[event_type]:
        payload = dict(VALID[event_type])
        payload.pop(key)
        with pytest.raises(ValueError):
            validate_payload(event_type, payload)


@pytest.mark.parametrize("event_type", sorted(REQUIRED))
def test_required_only_payload_passes_without_optional(event_type):
    payload = {key: VALID[event_type][key] for key in REQUIRED[event_type]}
    validate_payload(event_type, payload)


def test_unknown_event_type_is_rejected():
    with pytest.raises(ValueError):
        validate_payload("knowledge_unknown_event", {"library_id": "lib_a"})
    with pytest.raises(ValueError):
        new_event("knowledge_unknown_event", None, library_id="lib_a")


@pytest.mark.parametrize("event_type,key,value", [
    ("knowledge_library_created", "type", "audio"),
    ("knowledge_library_created", "name", "  "),
    ("knowledge_library_updated", "changed_keys", "name"),
    ("knowledge_library_deleted", "mode", "soft"),
    ("knowledge_library_deleted", "documents_removed", -1),
    ("knowledge_document_added", "modality", "video"),
    ("knowledge_document_added", "chunk_count", True),
    ("knowledge_document_removed", "reason", ""),
    ("knowledge_index_rebuilt", "mode", "partial"),
    ("knowledge_index_rebuilt", "vectors", -2),
    ("knowledge_document_removed", "reason", "unknown_reason"),
    ("knowledge_document_removed", "asset_disposition", "unknown"),
    ("knowledge_document_removed", "asset_disposition", None),
    ("knowledge_library_updated", "changed_keys", []),
    ("knowledge_document_added", "restored", "yes"),
    ("knowledge_library_created", "restored", "yes"),
    ("knowledge_library_deleted", "mode", "purged"),
])
def test_bad_lifecycle_payload_shapes_are_rejected(event_type, key, value):
    payload = dict(VALID[event_type])
    payload[key] = value
    with pytest.raises(ValueError):
        validate_payload(event_type, payload)


def test_unified_trash_lifecycle_contract_values_validate():
    """统一最近删除语义：回收/恢复/永久清除的 reason、mode 与 restored 标记。"""
    for reason in ("document_trashed", "gallery_trashed", "library_trashed",
                   "trash_purged"):
        validate_payload("knowledge_document_removed", {
            "library_id": "lib_a", "doc_id": "kdoc_1", "reason": reason})
    validate_payload("knowledge_library_deleted", {
        "library_id": "lib_a", "mode": "trash", "documents_removed": 2})
    validate_payload("knowledge_library_deleted", {
        "library_id": "lib_a", "mode": "hard", "documents_removed": 2})
    validate_payload("knowledge_library_created", {
        "library_id": "lib_a", "name": "笔记", "type": "text",
        "builtin": None, "description": "", "embedding_space_id": None,
        "restored": True})
    validate_payload("knowledge_document_added", {
        "library_id": "lib_a", "doc_id": "kdoc_1", "sha256": "abc",
        "modality": "text", "source": "upload", "restored": True})


# ---------------------------------------------------------------- 发射器


def test_emitter_uses_sink_and_validates_before_delivery():
    sink = EventSink()
    emitter = LifecycleEvents(sink=sink)

    assert emitter.emit(
        "knowledge_library_created", library_id="lib_a", name="笔记", type="text",
        builtin=None, description="", embedding_space_id=None,
    ) is True
    assert [event.type for event in sink.events] == ["knowledge_library_created"]

    # 缺必填：校验失败跳过，不落到 sink，也不抛出
    assert emitter.emit("knowledge_library_created", library_id="lib_a") is False
    assert len(sink.events) == 1


def test_emitter_swallows_sink_failures():
    def boom(_event):
        raise RuntimeError("sink down")

    emitter = LifecycleEvents(sink=boom)
    assert emitter.emit(
        "knowledge_library_deleted", library_id="lib_a", mode="hard") is False


class _AsyncWriter:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list = []
        self.fail = fail

    async def append(self, event) -> None:
        if self.fail:
            raise RuntimeError("writer down")
        validate_payload(event.type, event.payload)
        self.events.append(event)


def test_emitter_writes_to_async_writer_from_sync_context():
    writer = _AsyncWriter()
    emitter = LifecycleEvents(writer=writer)

    assert emitter.emit(
        "knowledge_document_added", library_id="lib_a", doc_id="kdoc_1",
        sha256="abc", modality="text", source="upload",
    ) is True
    assert [event.type for event in writer.events] == ["knowledge_document_added"]


def test_emitter_writes_to_async_writer_from_running_event_loop():
    writer = _AsyncWriter()
    emitter = LifecycleEvents(writer=writer)

    async def main():
        # 当前线程已有运行中的事件循环：发射器换辅助线程执行，不破坏本循环
        assert emitter.emit(
            "knowledge_library_deleted", library_id="lib_a", mode="hard") is True
        await asyncio.sleep(0)
        return "loop-alive"

    assert asyncio.run(main()) == "loop-alive"
    assert [event.type for event in writer.events] == ["knowledge_library_deleted"]


def test_emitter_does_not_raise_when_writer_fails():
    emitter = LifecycleEvents(writer=_AsyncWriter(fail=True))

    assert emitter.emit(
        "knowledge_library_deleted", library_id="lib_a", mode="hard") is False


def test_emitter_times_out_and_returns_false_when_writer_never_returns(monkeypatch):
    import time

    from src.knowledge import lifecycle_events as le_module

    class _HangingWriter:
        async def append(self, event):
            await asyncio.sleep(60)

    monkeypatch.setattr(le_module, "_WRITE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(le_module, "_HARD_WAIT_SLACK_S", 0.1)
    emitter = LifecycleEvents(writer=_HangingWriter())

    started = time.monotonic()
    ok = emitter.emit("knowledge_library_deleted", library_id="lib_a", mode="hard")
    elapsed = time.monotonic() - started

    assert ok is False
    assert elapsed < 2.0


def test_emitter_timeout_also_applies_inside_running_event_loop(monkeypatch):
    import time

    from src.knowledge import lifecycle_events as le_module

    class _HangingWriter:
        async def append(self, event):
            await asyncio.sleep(60)

    class _SyncBlockingWriter:
        async def append(self, event):
            time.sleep(5)  # 同步阻塞（模拟 psycopg 卡在事件表锁上）

    monkeypatch.setattr(le_module, "_WRITE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(le_module, "_HARD_WAIT_SLACK_S", 0.1)

    async def main():
        emitter = LifecycleEvents(writer=_HangingWriter())
        started = time.monotonic()
        assert emitter.emit(
            "knowledge_library_deleted", library_id="lib_a", mode="hard") is False
        assert time.monotonic() - started < 2.0
        return True

    assert asyncio.run(main()) is True

    # 同步阻塞的 writer 也由主线程等待上限兜底（不会挂住调用方）
    emitter = LifecycleEvents(writer=_SyncBlockingWriter())
    started = time.monotonic()
    assert emitter.emit(
        "knowledge_library_deleted", library_id="lib_a", mode="hard") is False
    assert time.monotonic() - started < 2.0


def test_emit_batch_delivers_multiple_events_in_order_and_single_writer_call():
    sink = EventSink()
    emitter = LifecycleEvents(sink=sink)
    ok = emitter.emit_batch([
        ("knowledge_document_removed", {
            "library_id": "lib_a", "doc_id": "d1", "reason": "library_deleted"}),
        ("knowledge_document_removed", {
            "library_id": "lib_a", "doc_id": "d2", "reason": "library_deleted"}),
        ("knowledge_library_deleted", {
            "library_id": "lib_a", "mode": "hard", "documents_removed": 2}),
    ])
    assert ok is True
    assert sink.types() == [
        "knowledge_document_removed", "knowledge_document_removed",
        "knowledge_library_deleted",
    ]

    class _BatchWriter:
        def __init__(self):
            self.batches = []
            self.single = 0

        async def append(self, event):
            self.single += 1

        async def append_many(self, events):
            self.batches.append([event.type for event in events])

    writer = _BatchWriter()
    batch_emitter = LifecycleEvents(writer=writer)
    assert batch_emitter.emit_batch([
        ("knowledge_document_removed", {
            "library_id": "lib_a", "doc_id": "d1", "reason": "content_empty"}),
        ("knowledge_document_removed", {
            "library_id": "lib_a", "doc_id": "d2", "reason": "content_empty"}),
    ]) is True
    assert writer.single == 0
    assert writer.batches == [["knowledge_document_removed", "knowledge_document_removed"]]


# ---------------------------------------------------------------- 资料存储事件


class _MemoryAssets:
    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}
        self.purged: list[str] = []

    def save(self, data, ext, *, source="upload"):
        asset_id = "ast_" + __import__("hashlib").sha256(data).hexdigest()[:16]
        self.items[asset_id] = bytes(data)
        return asset_id

    def purge(self, asset_id):
        self.purged.append(asset_id)
        self.items.pop(asset_id, None)
        return True

    def delete(self, asset_id):
        self.purged.append(asset_id)
        self.items.pop(asset_id, None)
        return True


class _Conn:
    def __init__(self, rows=None) -> None:
        self.rows = rows if isinstance(rows, list) else list(rows or [])

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=()):
        return self

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        return []

    @contextlib.contextmanager
    def transaction(self):
        yield self


class _Writes:
    def __init__(self) -> None:
        self.calls: list = []

    def insert_upload_document(self, conn, header):
        self.calls.append(("insert_upload_document", header))
        return True

    def insert_version(self, conn, doc_id, version, text, chunk_count):
        self.calls.append(("insert_version", doc_id))
        return None

    def insert_document_tombstones(self, conn, rows):
        self.calls.append(("tombstones", rows))
        return 1

    def delete_documents(self, conn, doc_ids):
        self.calls.append(("delete_documents", list(doc_ids)))

    def write_chunks(self, conn, doc_id, version, rows, *, upsert=False):
        self.calls.append(("write_chunks", doc_id, len(rows)))


def test_pg_knowledge_store_ingest_and_delete_emit_document_events(monkeypatch):
    from src.knowledge.documents import PGKnowledgeStore

    monkeypatch.setattr("src.knowledge.documents.apply_migrations", lambda *a, **k: None)
    sink = EventSink()
    writes = _Writes()
    assets = _MemoryAssets()
    store = PGKnowledgeStore(
        "postgresql://u:p@127.0.0.1:1/db", schema="public",
        asset_store=assets, writes=writes, events=LifecycleEvents(sink=sink),
    )
    store._connect = lambda: _Conn()

    result = store.ingest(
        "nested/path/说明.md", "知识正文内容。".encode(), library_id="notes")

    assert result["status"] == "ready" and result["duplicate"] is False
    added = sink.of_type("knowledge_document_added")
    assert len(added) == 1
    payload = added[0].payload
    assert payload["library_id"] == "notes"
    assert payload["doc_id"] == result["doc_id"]
    assert payload["sha256"] == result["sha256"]
    assert payload["modality"] == "text" and payload["source"] == "upload"
    assert payload["filename"] == "说明.md"  # 事件只记录 basename
    assert payload["chunk_count"] >= 1
    assert payload["asset_id"] == result["asset_id"]

    # 删除：文档行查询 → 行存在；随后 _asset_referenced 两次查询都无引用
    rows = [(result["asset_id"], "notes", result["sha256"], "permanent"), None, None]
    store._connect = lambda: _Conn(rows=rows)
    sinks_before = len(sink.events)
    assert store.delete(result["doc_id"]) is True
    removed = sink.of_type("knowledge_document_removed")
    assert len(removed) == 1
    payload = removed[0].payload
    assert payload["library_id"] == "notes"
    assert payload["doc_id"] == result["doc_id"]
    assert payload["reason"] == "document_deleted"
    assert payload["asset_disposition"] == "purged"
    assert assets.purged == [result["asset_id"]]
    assert len(sink.events) == sinks_before + 1


def test_pg_knowledge_store_duplicate_upload_emits_no_added_event(monkeypatch):
    from src.knowledge.documents import PGKnowledgeStore

    monkeypatch.setattr("src.knowledge.documents.apply_migrations", lambda *a, **k: None)
    sink = EventSink()
    store = PGKnowledgeStore(
        "postgresql://u:p@127.0.0.1:1/db", schema="public",
        asset_store=_MemoryAssets(), writes=_Writes(),
        events=LifecycleEvents(sink=sink),
    )
    store._connect = lambda: _Conn()
    store._library_tombstoned = lambda library_id: False
    store._existing_by_sha = lambda d, lib="lib_a": {
        "doc_id": "kdoc_existing", "filename": "a.txt", "status": "ready",
        "error_kind": None, "asset_id": None,
    }
    store.get = lambda doc_id: {"chunk_count": 1}
    result = store.ingest("a.txt", b"abc", library_id="lib_a")

    assert result["duplicate"] is True
    assert sink.events == []

def test_web_adapter_attaches_knowledge_events_to_store(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from src.adapters.web import WebAdapter

    class _Store:
        def __init__(self) -> None:
            self.events = None

        def set_events(self, events) -> None:
            self.events = events

    store = _Store()
    emitter = LifecycleEvents(sink=EventSink())
    WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        knowledge_store=store, knowledge_events=emitter,
    )
    assert store.events is emitter


def test_purge_asset_disposition_follows_asset_store_return_values(monkeypatch):
    from src.knowledge.documents import PGKnowledgeStore

    monkeypatch.setattr("src.knowledge.documents.apply_migrations", lambda *a, **k: None)

    class _Assets:
        def __init__(self, *, purge_result=False, delete_result=False, exists=True):
            self.purge_result = purge_result
            self.delete_result = delete_result
            self.exists = exists

        def purge(self, asset_id):
            return self.purge_result

        def delete(self, asset_id):
            return self.delete_result

        def find(self, asset_id):
            return ("/fake", "bin") if self.exists else None

    def _store(assets):
        store = PGKnowledgeStore(
            "postgresql://u:p@127.0.0.1:1/db", schema="public",
            asset_store=assets, writes=_Writes())
        store._asset_referenced = lambda asset_id: False
        return store

    assert _store(_Assets(purge_result=True))._purge_asset("ast_1") == "purged"
    assert _store(_Assets(purge_result=False, exists=True))._purge_asset("ast_1") == "failed"
    assert _store(_Assets(purge_result=False, exists=False))._purge_asset("ast_1") == "none"

    class _NoPurge(_Assets):
        purge = None

    assert _store(_NoPurge(delete_result=True))._purge_asset("ast_1") == "trashed"
    assert _store(_NoPurge(delete_result=False, exists=True))._purge_asset("ast_1") == "failed"
    assert _store(_NoPurge(delete_result=False, exists=False))._purge_asset("ast_1") == "none"


def test_library_created_builtin_rejects_retired_default_but_reads_history():
    """写侧拒 builtin='default'（已退役）；diary/gallery/None 仍合法；历史事件照常可读。"""
    for builtin in ("diary", "gallery", None):
        validate_payload("knowledge_library_created", {
            "library_id": "lib_a", "name": "笔记", "type": "text",
            "builtin": builtin})
    with pytest.raises(ValueError):
        validate_payload("knowledge_library_created", {
            "library_id": "lib_a", "name": "笔记", "type": "text",
            "builtin": "default"})

    historical = new_event(
        "knowledge_library_created", "timeline", library_id="default",
        name="默认知识库", type="text", builtin="default", description="",
        embedding_space_id=None)
    event = event_from_json(event_to_json(historical))
    assert event.payload["builtin"] == "default"
