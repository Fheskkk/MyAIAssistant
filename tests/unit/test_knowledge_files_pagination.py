"""`GET /knowledge/files` 游标分页：边界、空库、搜索、游标降级与非法参数。

不用真实 PostgreSQL：存储层用记录 SQL/参数的假连接，路由层用假知识存储。
跨页的真实键集行为（新增/删除后翻页不重复不丢项）在
tests/integration/test_pg_knowledge.py 里用真库覆盖（未配置 Docker 时跳过）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.common.cursor import decode_cursor
from src.knowledge.documents import PGKnowledgeStore

AUTH = {"Authorization": "Bearer secret"}


# ---------------------------------------------------------------- 假连接


class _FakeCursor:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None


class _RecordingConn:
    """按 SQL 前缀分发：聚合查询回 ``total``/``total_bytes``，列表查询回预置页行。"""

    def __init__(self, rows: list[tuple], total: int,
                 total_bytes: int = 0) -> None:
        self.rows = list(rows)
        self.total = total
        self.total_bytes = total_bytes
        self.calls: list[tuple[str, tuple]] = []

    def __enter__(self) -> "_RecordingConn":
        return self

    def __exit__(self, *exc) -> None:
        return None

    def execute(self, sql: str, params=()) -> _FakeCursor:
        text = str(sql)
        self.calls.append((text, tuple(params)))
        if text.lstrip().lower().startswith("select count(*)"):
            return _FakeCursor([(self.total, self.total_bytes)])
        return _FakeCursor(self.rows)


def _row(doc_id: str, created_at: datetime, *, library_id: str = "notes",
         filename: str = "周报.md", status: str = "ready") -> tuple:
    return (
        doc_id, filename, "text/markdown", "md", 128, "sha", None,
        status, None, created_at, library_id, "text",
        1, 3, created_at,
    )


def _store(conn: _RecordingConn) -> PGKnowledgeStore:
    store = object.__new__(PGKnowledgeStore)
    store.dsn = ""
    store.schema = "public"
    store.asset_store = None
    store._connect = lambda: conn  # type: ignore[method-assign]
    return store


def _page_call(conn: _RecordingConn) -> tuple[str, tuple]:
    return next(
        (sql, params) for sql, params in conn.calls
        if not sql.lstrip().lower().startswith("select count(*)")
    )


def _count_call(conn: _RecordingConn) -> tuple[str, tuple]:
    return next(
        (sql, params) for sql, params in conn.calls
        if sql.lstrip().lower().startswith("select count(*)")
    )


# ---------------------------------------------------------------- 存储层分页


def test_page_reads_one_extra_row_to_build_next_cursor():
    edge = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    rows = [_row("kdoc_a", edge), _row("kdoc_b", edge), _row("kdoc_c", edge)]
    conn = _RecordingConn(rows, total=3, total_bytes=384)

    page = _store(conn).page_documents("notes", limit=2)

    assert [item["doc_id"] for item in page["items"]] == ["kdoc_a", "kdoc_b"]
    assert page["total"] == 3 and page["total_bytes"] == 384
    assert page["limit"] == 2
    assert decode_cursor(page["next_cursor"]) == (edge.isoformat(), "kdoc_b")
    sql, params = _page_call(conn)
    assert "LIMIT %s" in sql and params[-1] == 3  # limit + 1
    # 字节合计来自与 count 同一条聚合查询，而不是对当前页求和。
    count_sql, _ = _count_call(conn)
    assert "COALESCE(SUM(d.size), 0)" in count_sql


def test_next_page_continues_after_last_item_and_count_ignores_cursor():
    edge = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    conn = _RecordingConn([_row("kdoc_page2", edge)], total=2)

    _store(conn).page_documents(
        "notes", limit=1, cursor="not-a-real-cursor")

    # 非法游标按「从第一页开始」降级：不带 keyset 条件，也不报 5xx。
    sql, params = _page_call(conn)
    assert "(d.created_at, d.doc_id) <" not in sql
    assert params[-1] == 2

    conn = _RecordingConn([_row("kdoc_page2", edge)], total=2)
    _store(conn).page_documents(
        "notes", limit=1, cursor=_cursor_for(edge, "kdoc_last"))

    sql, params = _page_call(conn)
    assert "(d.created_at, d.doc_id) < (%s, %s)" in sql
    assert params[-3:-1] == (edge.isoformat(), "kdoc_last")
    count_sql, count_params = _count_call(conn)
    assert "(d.created_at, d.doc_id) <" not in count_sql
    assert "kdoc_last" not in count_params  # 总数覆盖全库，不随翻页缩小


def test_decodable_cursor_with_invalid_timestamp_degrades_to_first_page():
    from src.common.cursor import encode_cursor

    bad = encode_cursor("not-a-timestamp", "kdoc_x")
    assert bad and decode_cursor(bad) is None
    edge = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    conn = _RecordingConn([_row("kdoc_page2", edge)], total=2)

    _store(conn).page_documents("notes", limit=1, cursor=bad)

    sql, params = _page_call(conn)
    assert "(d.created_at, d.doc_id) <" not in sql
    assert params[-1] == 2


@pytest.mark.parametrize(("raw", "expected"), [
    ("2026-W01-1", "2025-12-29T00:00:00"),
    ("20261221T000000", "2026-12-21T00:00:00"),
    ("2026-12-21T00:00:00,5", "2026-12-21T00:00:00.500000"),
    ("2026-12-21T00:00:00Z", "2026-12-21T00:00:00+00:00"),
])
def test_python_iso_extensions_are_normalized_before_sql(raw, expected):
    """Python 接受但 PostgreSQL timestamptz 不认的格式归一化后再交给 SQL。"""
    from src.common.cursor import encode_cursor

    cursor = encode_cursor(raw, "kdoc_x")
    assert cursor and decode_cursor(cursor) == (expected, "kdoc_x")
    edge = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    conn = _RecordingConn([_row("kdoc_page2", edge)], total=2)

    _store(conn).page_documents("notes", limit=1, cursor=cursor)

    sql, params = _page_call(conn)
    assert "(d.created_at, d.doc_id) <" in sql
    assert params[-3:-1] == (expected, "kdoc_x")


def _cursor_for(created_at: datetime, doc_id: str) -> str:
    from src.common.cursor import encode_cursor

    return str(encode_cursor(created_at.isoformat(), doc_id))


def test_empty_library_returns_zero_total_and_no_cursor():
    conn = _RecordingConn([], total=0, total_bytes=0)

    page = _store(conn).page_documents("notes")

    assert page["items"] == [] and page["total"] == 0 and page["next_cursor"] is None
    assert page["total_bytes"] == 0
    assert page["limit"] == 50


@pytest.mark.parametrize(("requested", "effective"), [(0, 1), (-5, 1), (999, 200), (50, 50)])
def test_limit_is_clamped_to_1_200(requested: int, effective: int):
    conn = _RecordingConn([], total=0)

    page = _store(conn).page_documents("notes", limit=requested)

    assert page["limit"] == effective
    assert _page_call(conn)[1][-1] == effective + 1


def test_search_filter_applies_to_page_and_total_without_cursor():
    edge = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    conn = _RecordingConn([_row("kdoc_a", edge, filename="周报-12月.md")], total=1)

    page = _store(conn).page_documents("notes", query="周报", limit=10)

    assert page["total"] == 1
    sql, params = _page_call(conn)
    count_sql, count_params = _count_call(conn)
    for statement in (sql, count_sql):
        assert "(d.filename ILIKE %s OR d.error ILIKE %s)" in statement
    assert params.count("%周报%") == 2
    assert count_params.count("%周报%") == 2


def test_byte_total_follows_the_same_filters_as_total():
    """总字节与总数同一条聚合查询：按库/搜索/状态筛选时都只统计筛选后的文档。"""
    conn = _RecordingConn([], total=2, total_bytes=1024)

    page = _store(conn).page_documents("notes", query="周报", status="ready")

    assert page["total"] == 2 and page["total_bytes"] == 1024
    count_sql, count_params = _count_call(conn)
    assert "COALESCE(SUM(d.size), 0)" in count_sql
    assert "d.library_id = %s" in count_sql and "d.status = %s" in count_sql
    assert "notes" in count_params and "ready" in count_params
    assert "%周报%" in count_params


def test_default_list_hides_diary_and_gallery_but_explicit_library_does_not():
    edge = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    conn = _RecordingConn([], total=0)
    _store(conn).page_documents(None)
    sql, params = _count_call(conn)
    assert "d.library_id <> %s" in sql and "diary" in params
    assert "d.library_id <> 'gallery'" in sql
    assert "d.library_id <> 'default'" in sql  # 已退役的 default 残留也不出现在普通资料列表

    conn = _RecordingConn([], total=0)
    _store(conn).page_documents("gallery")
    sql, params = _count_call(conn)
    assert "d.library_id = %s" in sql and "gallery" in params


# ---------------------------------------------------------------- 路由层


class _FakeKnowledgeStore:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def page_documents(self, library_id=None, *, status=None, query=None,
                       limit=50, cursor=None):
        self.calls.append({
            "library_id": library_id, "status": status, "query": query,
            "limit": limit, "cursor": cursor,
        })
        return {
            "items": [{"doc_id": "kdoc_1", "library_id": library_id}],
            "next_cursor": "next-1",
            "total": 7,
            "total_bytes": 4096,
            "limit": 20,
        }


def _client(tmp_path, store) -> TestClient:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        knowledge_store=store,
    )
    adapter.api_token = "secret"
    return TestClient(adapter.app)


def test_route_forwards_pagination_and_returns_total(tmp_path):
    store = _FakeKnowledgeStore()
    client = _client(tmp_path, store)

    body = client.get(
        "/knowledge/files",
        params={"library_id": "notes", "q": "周报", "status": "ready",
                "limit": 20, "cursor": "abc"},
        headers=AUTH,
    ).json()

    assert store.calls == [{
        "library_id": "notes", "status": "ready", "query": "周报",
        "limit": 20, "cursor": "abc",
    }]
    assert body["documents"] == [{"doc_id": "kdoc_1", "library_id": "notes"}]
    assert body["count"] == 1
    assert body["total"] == 7
    assert body["total_bytes"] == 4096
    assert body["limit"] == 20
    assert body["next_cursor"] == "next-1"


def test_route_defaults_to_first_page_of_fifty(tmp_path):
    store = _FakeKnowledgeStore()
    client = _client(tmp_path, store)

    client.get("/knowledge/files", headers=AUTH)

    assert store.calls[0]["limit"] == 50 and store.calls[0]["cursor"] is None


def test_route_rejects_invalid_library_before_querying(tmp_path):
    store = _FakeKnowledgeStore()
    client = _client(tmp_path, store)

    response = client.get("/knowledge/files", params={"library_id": "../x"},
                          headers=AUTH)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_library"
    assert store.calls == []


def test_route_rejects_non_numeric_limit_with_envelope(tmp_path):
    store = _FakeKnowledgeStore()
    client = _client(tmp_path, store)

    response = client.get("/knowledge/files", params={"limit": "abc"}, headers=AUTH)

    assert response.status_code == 422
    assert response.json()["error"] == "validation_error"
    assert store.calls == []
