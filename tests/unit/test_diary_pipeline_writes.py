"""日记与上传两条写入路径都经知识域唯一写入管线（不直写知识表）。

替身只记录方法调用：断言调用顺序、行内容与空闲路径，不需要真实 PostgreSQL。
"""

from __future__ import annotations

import contextlib

import pytest

from src.diary.index import DIARY_CHUNK_PROFILE, DiaryIndexer, diary_doc_id
from src.knowledge.documents import PGKnowledgeStore


class FakeTransactionConn:
    """最小假连接：支持 with conn / conn.transaction()。"""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    @contextlib.contextmanager
    def transaction(self):
        yield None


class FakeWrites:
    """记录管线调用；append_version 返回固定版本号。"""

    def __init__(self, new_version: int = 7, sha: str | None = None,
                 exists: bool = True, sha_by_doc: dict | None = None) -> None:
        self.calls: list[tuple] = []
        self._new_version = new_version
        self._sha = sha
        self._sha_by_doc = dict(sha_by_doc or {})
        self.exists = exists

    def document_exists(self, conn, doc_id):
        self.calls.append(("document_exists", doc_id))
        return self.exists

    def indexed_sha(self, conn, doc_id, space_id, chunk_profile):
        self.calls.append(("indexed_sha", doc_id, space_id, chunk_profile))
        return self._sha

    def indexed_shas(self, conn, doc_ids, space_id, chunk_profile):
        self.calls.append(("indexed_shas", list(doc_ids), space_id, chunk_profile))
        return {doc_id: self._sha_by_doc[doc_id]
                for doc_id in doc_ids if doc_id in self._sha_by_doc}

    def upsert_indexed_document(self, conn, header):
        self.calls.append(("upsert_indexed_document", header))

    def append_version(self, conn, doc_id, text, chunk_count):
        self.calls.append(("append_version", doc_id, text, chunk_count))
        return self._new_version

    def write_chunks(self, conn, doc_id, version, rows, *, upsert=False):
        self.calls.append(("write_chunks", doc_id, version, rows, upsert))

    def delete_vectors(self, conn, doc_id, *, version=None):
        self.calls.append(("delete_vectors", doc_id, version))

    def write_vectors(self, conn, space_id, doc_id, version, rows):
        self.calls.append(("write_vectors", space_id, doc_id, version, rows))

    def delete_documents(self, conn, doc_ids):
        self.calls.append(("delete_documents", list(doc_ids)))

    def insert_upload_document(self, conn, header):
        self.calls.append(("insert_upload_document", header))
        return True

    def insert_version(self, conn, doc_id, version, text, chunk_count):
        self.calls.append(("insert_version", doc_id, version, text, chunk_count))

    def register_failed_document(self, conn, header, message):
        self.calls.append(("register_failed_document", header, message))


class FakeEmbedder:
    def __init__(self, dims: int = 2) -> None:
        self._dims = dims

    def embed(self, texts):
        return [[0.1 * (index + 1)] * self._dims for index, _ in enumerate(texts)]


def _indexer(monkeypatch, writes: FakeWrites, *, events=None,
             spaces=None, embedder=None) -> DiaryIndexer:
    monkeypatch.setattr("src.diary.index.apply_migrations", lambda *a, **k: None)
    indexer = DiaryIndexer(
        "postgresql://u:p@127.0.0.1:1/db", embedder=embedder or FakeEmbedder(),
        space_id=None if spaces is not None else "vsp_diary",
        dimensions=None if spaces is not None else 2,
        writes=writes, events=events, spaces=spaces,
    )
    indexer._connect = lambda: FakeTransactionConn()
    return indexer


def test_index_writes_one_transaction_through_pipeline(monkeypatch):
    writes = FakeWrites(new_version=7)
    indexer = _indexer(monkeypatch, writes)

    result = indexer.index("2026-01-02", "今天写了一点日记。", "sha-body")

    assert result["status"] == "ready"
    assert result["version"] == 7
    names = [call[0] for call in writes.calls]
    assert names == [
        "indexed_sha", "upsert_indexed_document", "append_version",
        "write_chunks", "delete_vectors", "write_vectors",
    ]
    header = writes.calls[1][1]
    assert header.doc_id == diary_doc_id("2026-01-02")
    assert header.library_id == "diary"
    assert header.sha256 == "sha-body"
    assert header.ext == "md"

    chunk_rows = writes.calls[3][3]
    assert [row.seq for row in chunk_rows] == list(range(len(chunk_rows)))
    assert all(row.metadata["library_id"] == "diary" for row in chunk_rows)
    assert all(
        row.metadata["chunk_profile"] == DIARY_CHUNK_PROFILE for row in chunk_rows)

    # 旧向量先整体清空（跨空间），再写新版本向量
    assert writes.calls[4][1] == diary_doc_id("2026-01-02")
    assert writes.calls[4][2] is None
    space_id, doc_id, version, vector_rows = writes.calls[5][1:]
    assert (space_id, doc_id, version) == ("vsp_diary", diary_doc_id("2026-01-02"), 7)
    assert len(vector_rows) == len(chunk_rows)
    assert vector_rows[0].metadata["doc_id"] == doc_id
    assert vector_rows[0].metadata["version"] == 7
    assert vector_rows[0].metadata["space_id"] == "vsp_diary"


def test_unchanged_version_skips_all_writes(monkeypatch):
    writes = FakeWrites(sha="same-sha")
    indexer = _indexer(monkeypatch, writes)

    result = indexer.index("2026-01-03", "正文", "same-sha")

    assert result["status"] == "unchanged"
    assert [call[0] for call in writes.calls] == ["indexed_sha"]


def test_empty_text_removes_document_through_pipeline(monkeypatch):
    writes = FakeWrites()
    indexer = _indexer(monkeypatch, writes)

    result = indexer.index("2026-01-04", "   ", "sha-empty")

    assert result["status"] == "empty"
    assert writes.calls[-1] == ("delete_documents", [diary_doc_id("2026-01-04")])


def test_indexed_sha_uses_diary_profile(monkeypatch):
    writes = FakeWrites(sha="abc")
    indexer = _indexer(monkeypatch, writes)

    assert indexer.indexed_sha("2026-01-05") == "abc"
    assert writes.calls[0] == (
        "indexed_sha", diary_doc_id("2026-01-05"), "vsp_diary", DIARY_CHUNK_PROFILE)


def test_upload_persist_ready_goes_through_pipeline(monkeypatch):
    writes = FakeWrites()
    monkeypatch.setattr("src.knowledge.documents.apply_migrations", lambda *a, **k: None)
    store = PGKnowledgeStore(
        "postgresql://u:p@127.0.0.1:1/db", schema="public", writes=writes)
    store._connect = lambda: FakeTransactionConn()

    inserted = store._persist_ready(
        "kdoc_x", "a.md", "text/markdown", "md", 3, "sha1", "ast_1",
        "正文", ["切片一", "切片二"], "a", "upload", "default",
    )

    assert inserted is True
    names = [call[0] for call in writes.calls]
    assert names == ["insert_upload_document", "insert_version", "write_chunks"]
    header = writes.calls[0][1]
    assert (header.doc_id, header.sha256, header.asset_id) == ("kdoc_x", "sha1", "ast_1")
    assert writes.calls[1][1:4] == ("kdoc_x", 1, "正文")
    rows = writes.calls[2][3]
    assert [row.text for row in rows] == ["切片一", "切片二"]
    assert rows[0].metadata["source"] == "upload"


# ---------------------------------------------------------------- 事件与逐库空间


def test_diary_index_emits_document_added_and_removed(monkeypatch):
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    writes = FakeWrites(new_version=3)
    indexer = _indexer(monkeypatch, writes, events=LifecycleEvents(sink=sink))

    result = indexer.index("2026-01-06", "今天写了日记。", "sha-1")
    assert result["status"] == "ready"
    added = sink.of_type("knowledge_document_added")
    assert len(added) == 1
    payload = added[0].payload
    assert payload["library_id"] == "diary"
    assert payload["doc_id"] == diary_doc_id("2026-01-06")
    assert payload["sha256"] == "sha-1"
    assert payload["modality"] == "text" and payload["source"] == "diary"
    assert payload["filename"] == "2026-01-06.md"
    assert payload["chunk_count"] >= 1

    indexer.index("2026-01-06", "   ", "sha-2")
    removed = sink.of_type("knowledge_document_removed")
    assert len(removed) == 1
    assert removed[0].payload == {
        "library_id": "diary", "doc_id": diary_doc_id("2026-01-06"),
        "reason": "content_empty",
    }


def test_diary_index_resolves_effective_space_on_every_write(monkeypatch):
    class _Embedder:
        def __init__(self, dim: int) -> None:
            self.dim = dim
            self.texts: list = []

        def embed(self, texts):
            self.texts.extend(texts)
            return [[0.5] * self.dim for _ in texts]

    emb_a, emb_b = _Embedder(2), _Embedder(3)
    spaces = {
        "current": {
            "space_id": "vsp_a", "dimensions": 2, "status": "active",
            "embedder": emb_a,
        },
    }

    class _Spaces:
        def effective_space(self, library_id):
            assert library_id == "diary"
            return {"space_id": spaces["current"]["space_id"],
                    "dimensions": spaces["current"]["dimensions"]}

        def embedder_for_space(self, space_id):
            return spaces["current"]["embedder"]

    writes = FakeWrites()
    indexer = _indexer(monkeypatch, writes, spaces=_Spaces())

    indexer.index("2026-01-07", "第一篇日记。", "sha-a")
    space_a, _doc, _ver, _rows = writes.calls[-1][1:]
    assert space_a == "vsp_a" and emb_a.texts

    spaces["current"] = {
        "space_id": "vsp_b", "dimensions": 3, "status": "active", "embedder": emb_b,
    }
    indexer.index("2026-01-07", "第二篇日记，换了模型。", "sha-b")
    space_b, _doc, _ver, vector_rows = writes.calls[-1][1:]
    assert space_b == "vsp_b"
    assert emb_b.texts and vector_rows[0].metadata["space_id"] == "vsp_b"
    assert len(emb_b.embed(["x"])[0]) == 3


def test_diary_empty_text_without_existing_document_emits_no_removed(monkeypatch):
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    writes = FakeWrites(exists=False)
    indexer = _indexer(monkeypatch, writes, events=LifecycleEvents(sink=sink))

    result = indexer.index("2026-01-08", "   ", "sha-empty")

    assert result["status"] == "empty"
    assert sink.of_type("knowledge_document_removed") == []


class _DimModelEmbedder:
    def __init__(self, dim: int, model: str = "") -> None:
        self.dim = dim
        self.model = model

    def embed(self, texts):
        return [[0.1] * self.dim for _ in texts]


def test_diary_embedder_resolver_none_fails_closed(monkeypatch):
    class _Spaces:
        def effective_space(self, library_id):
            return {"space_id": "vsp_diary", "dimensions": 2, "model": "model-a"}

        def embedder_for_space(self, space_id):
            return None

    indexer = _indexer(monkeypatch, FakeWrites(), spaces=_Spaces())
    with pytest.raises(ValueError) as excinfo:
        indexer.index("2026-01-09", "今天写了日记。", "sha-1")
    assert "embedder" in str(excinfo.value) or "不可用" in str(excinfo.value)


def test_diary_fallback_embedder_without_resolver_validates_model_and_dim(monkeypatch):
    class _Spaces:
        def effective_space(self, library_id):
            return {"space_id": "vsp_diary", "dimensions": 2, "model": "model-a"}

    # 维度不一致 → 失败关闭
    indexer = _indexer(
        monkeypatch, FakeWrites(), spaces=_Spaces(),
        embedder=_DimModelEmbedder(3, "model-a"))
    with pytest.raises(ValueError):
        indexer.index("2026-01-10", "日记正文。", "sha-1")

    # 模型不一致 → 失败关闭
    indexer = _indexer(
        monkeypatch, FakeWrites(), spaces=_Spaces(),
        embedder=_DimModelEmbedder(2, "model-b"))
    with pytest.raises(ValueError):
        indexer.index("2026-01-10", "日记正文。", "sha-1")

    # 模型与维度都一致 → 允许（无 resolver 的替身回退路径）
    writes = FakeWrites()
    indexer = _indexer(
        monkeypatch, writes, spaces=_Spaces(),
        embedder=_DimModelEmbedder(2, "model-a"))
    assert indexer.index("2026-01-10", "日记正文。", "sha-1")["status"] == "ready"

def test_disabled_embedder_pauses_diary_index_without_calling_embed(monkeypatch):
    writes = FakeWrites()
    indexer = _indexer(monkeypatch, writes)
    calls = []

    class CountingEmbedder:
        def embed(self, texts):
            calls.append(list(texts))
            return [[0.1, 0.2] for _ in texts]

    indexer.set_embedder(CountingEmbedder())
    indexer.set_embedder(None)

    result = indexer.index("2026-01-06", "今天写下正文内容。", "sha-paused")

    assert result == {"status": "pending", "error": "embedding_unavailable"}
    assert calls == [], "embedding 停用期间日记索引不得向上游发请求"
    assert [call[0] for call in writes.calls] == ["indexed_sha"]


class _SpaceOnly:
    """向量空间替身：embedder 不可用时，只读索引状态的检查仍应可用。"""

    def __init__(self) -> None:
        self.resolved: list[str] = []

    def effective_space(self, library_id):
        self.resolved.append(library_id)
        return {"space_id": "vsp_diary", "dimensions": 2, "model": "model-a"}

    def embedder_for_space(self, space_id):
        return None


def test_indexed_sha_uses_space_without_resolving_embedder(monkeypatch):
    """embedding 模型暂时不可用时，检查已索引状态仍照常返回（启动扫描不炸）。"""
    writes = FakeWrites(sha="sha-ready")
    spaces = _SpaceOnly()
    indexer = _indexer(monkeypatch, writes, spaces=spaces)

    assert indexer.indexed_sha("2026-01-05") == "sha-ready"
    assert spaces.resolved == ["diary"]


def test_indexed_shas_queries_all_days_in_one_batch(monkeypatch):
    writes = FakeWrites(sha_by_doc={
        "diary_2026-01-01": "v1",
        "diary_2026-01-03": "v3",
    })
    spaces = _SpaceOnly()
    indexer = _indexer(monkeypatch, writes, spaces=spaces)

    result = indexer.indexed_shas(["2026-01-01", "2026-01-02", "2026-01-03"])

    assert result == {
        "2026-01-01": "v1",
        "2026-01-02": None,
        "2026-01-03": "v3",
    }
    assert spaces.resolved == ["diary"]
