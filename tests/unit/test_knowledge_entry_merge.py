"""A2 知识入口合并：身份、列表过滤、日记只读、检索工具作用域。

只用内存 / 假连接替身：不连接 PostgreSQL（PG 语义在
tests/integration/test_pg_knowledge*.py 覆盖，未配置 DSN 时跳过）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.knowledge.documents import PGKnowledgeStore, ReadOnlyLibraryError
from src.storage import extension as extension_unit
from src.tools import builtin

AUTH = {"Authorization": "Bearer secret"}


# ---------------------------------------------------------------- 假连接


class _Conn:
    """最小只读连接替身：记录最近一次 SQL 与参数。"""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.sql = ""
        self.params: tuple = ()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=()):
        self.sql = sql
        self.params = tuple(params)
        return self

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


def _store_with(conn) -> PGKnowledgeStore:
    store = PGKnowledgeStore.__new__(PGKnowledgeStore)
    store.dsn = ""
    store.schema = "public"
    store.asset_store = None
    store._connect = lambda: conn  # 实例属性遮蔽真实连接
    return store


# ---------------------------------------------------------------- 列表查询


def test_list_documents_excludes_diary_by_default():
    conn = _Conn()
    store = _store_with(conn)

    assert store.list_documents() == []
    assert "d.library_id <> %s" in conn.sql
    assert conn.params == ("diary",)


def test_list_documents_filters_by_library():
    conn = _Conn()
    store = _store_with(conn)

    store.list_documents("notes")

    assert "d.library_id = %s" in conn.sql
    assert "d.library_id <> %s" in conn.sql
    assert conn.params == ("diary", "notes")


def test_list_documents_include_diary_keeps_restore_counting():
    conn = _Conn()
    store = _store_with(conn)

    store.list_documents(include_diary=True)

    assert "d.library_id <> %s" not in conn.sql
    assert conn.params == ()


# ---------------------------------------------------------------- 日记只读


def test_ingest_into_diary_is_rejected_without_writing():
    store = PGKnowledgeStore.__new__(PGKnowledgeStore)  # 走到拒绝分支前不需要连接

    result = store.ingest("笔记.txt", b"hello", library_id="diary")

    assert result["status"] == "failed"
    assert result["error_kind"] == "library_readonly"
    assert result["library_id"] == "diary"
    assert result["doc_id"] == ""


def test_delete_diary_document_raises_read_only():
    conn = _Conn(rows=[(None, "diary")])
    store = _store_with(conn)

    with pytest.raises(ReadOnlyLibraryError):
        store.delete("diary_2026-12-18")


def test_delete_unknown_document_returns_false():
    store = _store_with(_Conn(rows=[]))

    assert store.delete("kdoc_missing") is False


# ---------------------------------------------------------------- 路由面


class _FakeKnowledgeStore:
    def __init__(self, documents=None, *, delete_error=None, ingest_result=None):
        self.documents = list(documents or [])
        self.delete_error = delete_error
        self.ingest_result = ingest_result or {"status": "ready"}
        self.list_calls: list = []
        self.page_calls: list = []
        self.deleted: list = []
        self.ingested: list = []

    def list_documents(self, library_id=None):
        self.list_calls.append(library_id)
        return list(self.documents)

    def page_documents(self, library_id=None, *, status=None, query=None,
                       limit=50, cursor=None, include_diary=False):
        self.page_calls.append({
            "library_id": library_id, "status": status, "query": query,
            "limit": limit, "cursor": cursor,
        })
        rows = [
            doc for doc in self.documents
            if library_id is None or doc.get("library_id") == library_id
        ]
        if status:
            rows = [doc for doc in rows if doc.get("status") == status]
        text = str(query or "").strip().lower()
        if text:
            rows = [
                doc for doc in rows
                if text in str(doc.get("filename") or "").lower()
            ]
        size = max(1, min(int(limit or 50), 200))
        items = rows[:size]
        return {
            "items": items,
            "next_cursor": "cursor_2" if len(rows) > size else None,
            "total": len(rows),
            "total_bytes": sum(int(doc.get("size") or 0) for doc in rows),
            "limit": size,
        }

    def delete(self, doc_id):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(doc_id)
        return True

    def ingest(self, filename, data, content_type=None, *, library_id=None):
        self.ingested.append((filename, library_id))
        return dict(self.ingest_result)


class _FakeKb:
    def __init__(self, kb_id="kb_1", mode="indexed"):
        self.kb_id = kb_id
        self.mode = mode
        self.calls: list = []

    def ingest(self, doc, scope="", session_id=None, filename="", **_kwargs):
        self.calls.append((scope, session_id, filename))
        return self.kb_id, self.mode


def _client(tmp_path, *, knowledge_store, kb=None) -> TestClient:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        kb=kb, knowledge_store=knowledge_store,
    )
    adapter.api_token = "secret"
    return TestClient(adapter.app)


def test_list_route_passes_library_filter_and_keeps_shape(tmp_path):
    store = _FakeKnowledgeStore([
        {"doc_id": "kdoc_1", "library_id": "notes", "filename": "周报.md", "status": "ready"},
    ])
    client = _client(tmp_path, knowledge_store=store)

    body = client.get("/knowledge/files?library_id=notes", headers=AUTH).json()

    assert store.page_calls[0]["library_id"] == "notes"
    assert body["count"] == 1 and body["documents"][0]["doc_id"] == "kdoc_1"
    assert body["total"] == 1 and body["limit"] == 50 and body["next_cursor"] is None
    assert body["total_bytes"] == 0

    client.get("/knowledge/files", headers=AUTH)
    assert [call["library_id"] for call in store.page_calls] == ["notes", None]


def test_list_route_rejects_invalid_library_id(tmp_path):
    store = _FakeKnowledgeStore()
    client = _client(tmp_path, knowledge_store=store)

    response = client.get("/knowledge/files?library_id=../bad", headers=AUTH)

    assert response.status_code == 400
    assert store.page_calls == []


def test_delete_route_maps_diary_to_403(tmp_path):
    store = _FakeKnowledgeStore(
        delete_error=ReadOnlyLibraryError("内置库 diary 在资料面只读：diary_2026-12-18"))
    client = _client(tmp_path, knowledge_store=store)

    response = client.delete("/knowledge/files/diary_2026-12-18", headers=AUTH)

    assert response.status_code == 403
    assert response.json()["library_readonly"] is True
    assert store.deleted == []


def test_delete_route_keeps_404_for_unknown_document(tmp_path):
    class _MissingStore(_FakeKnowledgeStore):
        def delete(self, doc_id):
            return False

    client = _client(tmp_path, knowledge_store=_MissingStore())

    assert client.delete("/knowledge/files/kdoc_missing", headers=AUTH).status_code == 404


def test_upload_route_maps_diary_to_403(tmp_path):
    store = _FakeKnowledgeStore(ingest_result={
        "status": "failed",
        "error_kind": "library_readonly",
        "error": "内置库 diary 在资料面只读（日记条目由日记页管理）",
        "doc_id": "",
        "library_id": "diary",
    })
    client = _client(tmp_path, knowledge_store=store)

    response = client.post(
        "/knowledge/files",
        headers=AUTH,
        files={"file": ("note.txt", b"hello", "text/plain")},
        data={"library_id": "diary"},
    )

    assert response.status_code == 403
    assert store.ingested == [("note.txt", "diary")]


def test_legacy_upload_response_carries_canonical_identity(tmp_path):
    kb = _FakeKb()
    client = _client(tmp_path, knowledge_store=_FakeKnowledgeStore(), kb=kb)

    body = client.post(
        "/files",
        headers=AUTH,
        files={"file": ("note.txt", b"hello", "text/plain")},
    ).json()

    assert body["kb_id"] == "kb_1" and body["mode"] == "indexed"
    assert body["doc_id"] == "kb_1" and body["library_id"] == "default"
    assert kb.calls and kb.calls[0][2] == "note.txt"


# ---------------------------------------------------------------- 检索工具作用域


@pytest.fixture
def isolated_search_slots(monkeypatch):
    monkeypatch.setattr(extension_unit, "_ks_backend", None)
    monkeypatch.setattr(extension_unit, "_fs_backend", None)
    yield


def test_knowledge_search_files_scope_uses_file_backend(isolated_search_slots):
    calls: list = []
    extension_unit.set_file_search_backend(lambda q, kb_id: calls.append((q, kb_id)) or "命中")
    extension_unit.set_knowledge_search_backend(
        lambda query, k, library_id: pytest.fail("files 作用域不应调用库检索后端"))

    result = builtin.knowledge_search("极光", k=3, scope="files", doc_id="kb_9")

    assert result == "命中"
    assert calls == [("极光", "kb_9")]


def test_file_search_tool_is_the_same_backend_call(isolated_search_slots):
    calls: list = []
    extension_unit.set_file_search_backend(lambda q, kb_id: calls.append((q, kb_id)) or "大文件命中")

    had = "file_search" in builtin.REGISTRY
    builtin.activate_file_search()
    try:
        entry = builtin.REGISTRY["file_search"]
        assert entry.fn("极光", "kb_9") == "大文件命中"
    finally:
        if not had:
            builtin.REGISTRY.pop("file_search", None)
    assert calls == [("极光", "kb_9")]


def test_knowledge_search_default_scope_keeps_library_behavior(isolated_search_slots):
    calls: list = []
    extension_unit.set_knowledge_search_backend(
        lambda query, k, library_id: calls.append((query, k, library_id)) or "库命中")
    extension_unit.set_file_search_backend(
        lambda q, kb_id: pytest.fail("默认作用域不应调用大文件后端"))

    assert builtin.knowledge_search("报销", k=50, library_id="lib_a") == "库命中"
    assert calls == [("报销", 10, "lib_a")]

    assert builtin.knowledge_search("报销", scope="unknown") == "库命中"
    assert calls[-1] == ("报销", 5, None)


def test_knowledge_search_files_scope_degrades_without_backend(isolated_search_slots):
    result = builtin.knowledge_search("极光", scope="files")

    assert "未装配" in result
