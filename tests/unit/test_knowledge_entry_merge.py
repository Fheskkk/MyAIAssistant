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
from src.knowledge.trash import TrashError
from src.knowledge.writes import KnowledgeWrites
from src.storage import extension as extension_unit
from src.tools import builtin

AUTH = {"Authorization": "Bearer secret"}


# ---------------------------------------------------------------- 假连接


class _Conn:
    """最小只读/事务连接替身：记录 SQL 与参数。"""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.sql = ""
        self.params: tuple = ()
        self.history: list[tuple[str, tuple]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def transaction(self):
        return self

    def execute(self, sql, params=()):
        self.sql = sql
        self.params = tuple(params)
        self.history.append((sql, tuple(params)))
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
    store._writes = KnowledgeWrites("", schema="public")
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
    assert "d.library_id <> %s" not in conn.sql
    assert conn.params == ("notes",)


def test_list_documents_explicit_diary_filter_is_allowed_but_readonly():
    conn = _Conn()
    store = _store_with(conn)

    store.list_documents("diary")

    assert "d.library_id = %s" in conn.sql
    assert conn.params == ("diary",)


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


def test_ingest_into_deleted_library_is_rejected_without_writing():
    store = _store_with(_Conn(rows=[(1,)]))

    result = store.ingest("笔记.txt", b"hello", library_id="lib_gone")

    assert result["status"] == "failed"
    assert result["error_kind"] == "library_not_found"
    assert result["library_id"] == "lib_gone"
    assert not any("INSERT INTO knowledge_documents" in sql
                   for sql, _params in store._connect().history)


def test_delete_diary_document_raises_read_only():
    conn = _Conn(rows=[(None, "diary")])
    store = _store_with(conn)

    with pytest.raises(ReadOnlyLibraryError):
        store.delete("diary_2026-12-18")


def test_delete_unknown_document_returns_false():
    store = _store_with(_Conn(rows=[]))

    assert store.delete("kdoc_missing") is False


def test_delete_writes_tombstone_and_hard_deletes_rows():
    conn = _Conn(rows=[("ast_1", "notes", "sha_1", "permanent")])
    store = _store_with(conn)

    assert store.delete("kdoc_1") is True

    statements = [sql for sql, _params in conn.history]
    assert any("INSERT INTO knowledge_document_tombstones" in sql
               for sql in statements)
    assert any("DELETE FROM knowledge_chunk_vectors" in sql for sql in statements)
    assert any("DELETE FROM knowledge_documents" in sql for sql in statements)


def test_delete_purges_asset_only_when_unreferenced():
    class _Assets:
        def __init__(self):
            self.purged: list[str] = []

        def purge(self, asset_id):
            self.purged.append(asset_id)
            return True

    assets = _Assets()
    store = _store_with(_Conn(rows=[("ast_1", "notes", "sha_1", "permanent")]))
    store.asset_store = assets
    store._asset_referenced = lambda asset_id: False

    store.delete("kdoc_1")

    assert assets.purged == ["ast_1"]

    assets.purged.clear()
    store = _store_with(_Conn(rows=[("ast_2", "notes", "sha_2", "permanent")]))
    store.asset_store = assets
    store._asset_referenced = lambda asset_id: True

    store.delete("kdoc_2")

    assert assets.purged == []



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
        self.info: dict | None = None

    def ingest(self, doc, scope="", session_id=None, filename="", **_kwargs):
        self.calls.append((scope, session_id, filename))
        return self.kb_id, self.mode

    def meta(self, kb_id):
        if self.info is None:
            return None
        return {"kb_id": kb_id, **self.info}


class _TrashRoute:
    """资料删除走统一回收站的替身（DELETE /knowledge/files/{doc_id}）。"""

    def __init__(self, *, error=None, result=None) -> None:
        self.error = error
        self.result = result
        self.calls: list = []

    def trash_document(self, doc_id):
        self.calls.append(doc_id)
        if self.error is not None:
            raise self.error
        return self.result or {
            "deleted": True, "trash": True, "doc_id": doc_id,
            "library_id": "default", "item_type": "document",
            "retention_days": 30, "expires_at": "2027-01-19T12:00:00Z",
            "status": "ok",
        }


def _client(tmp_path, *, knowledge_store, kb=None, kernel_ref=None,
            trash_service=None) -> TestClient:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        kb=kb, knowledge_store=knowledge_store, trash_service=trash_service,
    )
    adapter.api_token = "secret"
    if kernel_ref is not None:
        adapter._kernel_ref = kernel_ref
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
    store = _FakeKnowledgeStore()
    trash = _TrashRoute(error=TrashError(
        "library_readonly", 403, "内置库 diary 在资料面只读：diary_2026-12-18"))
    client = _client(tmp_path, knowledge_store=store, trash_service=trash)

    response = client.delete("/knowledge/files/diary_2026-12-18", headers=AUTH)

    assert response.status_code == 403
    assert response.json()["library_readonly"] is True
    assert store.deleted == []
    assert trash.calls == ["diary_2026-12-18"]


def test_delete_route_keeps_404_for_unknown_document(tmp_path):
    trash = _TrashRoute(error=TrashError(
        "document_not_found", 404, "资料不存在或已删除：kdoc_missing"))
    client = _client(tmp_path, knowledge_store=_FakeKnowledgeStore(),
                     trash_service=trash)

    assert client.delete("/knowledge/files/kdoc_missing", headers=AUTH).status_code == 404


def test_delete_route_moves_document_to_trash_and_returns_retention(tmp_path):
    trash = _TrashRoute()
    client = _client(tmp_path, knowledge_store=_FakeKnowledgeStore(),
                     trash_service=trash)

    response = client.delete("/knowledge/files/kdoc_1", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] is True and body["trash"] is True
    assert body["doc_id"] == "kdoc_1"
    assert body["retention_days"] == 30 and body["expires_at"].endswith("Z")
    assert body["status"] == "ok"
    assert trash.calls == ["kdoc_1"]


def test_delete_route_is_unavailable_without_trash_service(tmp_path):
    store = _FakeKnowledgeStore()
    client = _client(tmp_path, knowledge_store=store)

    response = client.delete("/knowledge/files/kdoc_1", headers=AUTH)

    assert response.status_code == 503
    assert response.json()["error"] == "unavailable"
    assert store.deleted == []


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


def test_legacy_files_routes_are_gone_not_a_second_implementation(tmp_path):
    kb = _FakeKb()
    client = _client(tmp_path, knowledge_store=_FakeKnowledgeStore(), kb=kb)

    for method, path, kwargs in (
        ("post", "/files", {"files": {"file": ("note.txt", b"hello", "text/plain")}}),
        ("get", "/files/kb_1", {}),
        ("delete", "/files/kb_1", {}),
        ("post", "/files/kb_1/promote", {}),
    ):
        response = getattr(client, method)(path, headers=AUTH, **kwargs)
        assert response.status_code == 410, (method, path)
        assert response.json()["error"] == "endpoint_gone"
    assert kb.calls == []  # 旧入口不读知识面、不写任何数据
    assert "/files" not in client.app.openapi()["paths"]


def test_promote_moved_to_knowledge_files_and_still_uses_confirm_flow(tmp_path):
    kb = _FakeKb()
    kb.info = {"scope": "session:ses_1", "title": "报告", "filename": "a.md"}
    proposals: list = []

    class _Flow:
        async def propose(self, scene, proposal):
            proposals.append((scene, proposal))
            return "prop_1"

    client = _client(
        tmp_path, knowledge_store=_FakeKnowledgeStore(), kb=kb,
        kernel_ref=SimpleNamespace(confirm_flow=_Flow()),
    )

    body = client.post("/knowledge/files/kb_1/promote", headers=AUTH).json()

    assert body["proposal_id"] == "prop_1"
    assert body["doc_id"] == "kb_1" and body["session_id"] == "ses_1"
    assert body["scene"] == "promote_to_permanent"
    assert proposals[0][0] == "promote_to_permanent"
    assert proposals[0][1]["doc_id"] == "kb_1"
    assert proposals[0][1]["session_id"] == "ses_1"


def test_automatic_collection_write_skips_tombstoned_doc():
    from src.knowledge.pg_collections import PgKnowledgeCollections

    class _Writes:
        def __init__(self):
            self.calls: list[str] = []

        def is_tombstoned(self, conn, doc_id):
            return doc_id == "kdoc_deleted"

        def upsert_scoped_document(self, *args, **kwargs):
            self.calls.append("upsert_scoped_document")

    writes = _Writes()
    collections = PgKnowledgeCollections.__new__(PgKnowledgeCollections)
    collections._writes = writes
    collections._reindex_hook = None
    collections._connect = lambda: _Conn()

    collections._persist_document(
        _Conn(), "permanent", None, "kdoc_deleted",
        [("chunk_1", "正文", {"library_id": "notes", "filename": "a.md"}, 0)],
        force_scope=True,
    )

    assert writes.calls == []  # 自动同步不得复活已删除文档


def test_automatic_collection_write_allows_untombstoned_doc():
    from src.knowledge.pg_collections import PgKnowledgeCollections

    class _Writes:
        def __init__(self):
            self.calls: list[str] = []

        def is_tombstoned(self, conn, doc_id):
            return False

        def upsert_scoped_document(self, *args, **kwargs):
            self.calls.append("upsert_scoped_document")

        def upsert_version(self, *args, **kwargs):
            self.calls.append("upsert_version")

        def write_chunks(self, *args, **kwargs):
            self.calls.append("write_chunks")

        def prune_chunks(self, *args, **kwargs):
            self.calls.append("prune_chunks")

    writes = _Writes()
    collections = PgKnowledgeCollections.__new__(PgKnowledgeCollections)
    collections._writes = writes
    collections._reindex_hook = None
    collections._connect = lambda: _Conn()

    collections._persist_document(
        _Conn(), "permanent", None, "kdoc_live",
        [("chunk_1", "正文", {"library_id": "notes", "filename": "a.md"}, 0)],
        force_scope=True,
    )

    assert "upsert_scoped_document" in writes.calls


# ---------------------------------------------------------------- 备份恢复对账


def test_backup_check_fails_when_tombstones_were_resurrected(monkeypatch):
    from src.knowledge import backup_check

    class _Store:
        def __init__(self, *_args, **_kwargs):
            pass

        def list_documents(self, include_diary=False):
            return []

        def iter_chunks(self):
            return []

        def tombstone_stats(self):
            return {"documents": 1, "libraries": 0, "resurrected": 1}

    monkeypatch.setattr(backup_check, "PGKnowledgeStore", _Store)

    report = backup_check.verify_knowledge(
        "dsn", "public",
        {"tombstones": {"documents": 1, "libraries": 0}},
    )

    assert report["status"] == "failed"
    assert report["tombstones"]["resurrected"] == 1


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


def test_file_search_tool_name_is_removed(isolated_search_slots):
    """旧搜索工具下线：注册表里没有第二个大文件检索工具。"""
    assert "file_search" not in builtin.REGISTRY
    assert not hasattr(builtin, "activate_file_search")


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
