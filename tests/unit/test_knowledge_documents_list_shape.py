"""资料列表读面形状：`updated_at` 是只增键（最近入库版本时间，回退入库时间）。

不需要真实 PostgreSQL：读面只经 `_connect()`，这里用假连接验证 SQL 结果到响应
键的映射与分页口径（真库链路由 integration/test_pg_knowledge.py 覆盖）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.knowledge.documents import PGKnowledgeStore


class _FakeCursor:
    def __init__(self, rows: list[tuple], sql: str) -> None:
        self._rows = rows
        self.sql = sql

    def fetchall(self) -> list[tuple]:
        return self._rows

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None


class _FakeConn:
    """最小连接替身：记录 SQL，按预置行返回（context manager 形状与 psycopg 一致）。

    分页会先查一页再查 `count(*)`：这里按 SQL 前缀区分，计数查询固定回
    ``count_rows``（缺省 = 预置行数），不把列表行当成计数结果。
    """

    def __init__(self, rows: list[tuple], *, count_rows: int | None = None,
                 count_bytes: int = 0) -> None:
        self._rows = rows
        self._count_rows = len(rows) if count_rows is None else count_rows
        self._count_bytes = count_bytes
        self.sql = ""

    def __enter__(self) -> "_FakeConn":
        return self

    def __exit__(self, *exc) -> None:
        return None

    def execute(self, sql: str, params=None) -> _FakeCursor:
        self.sql = str(sql)
        if self.sql.lstrip().lower().startswith("select count(*)"):
            return _FakeCursor([(self._count_rows, self._count_bytes)], self.sql)
        return _FakeCursor(self._rows, self.sql)


def _store(rows: list[tuple], *, count_bytes: int = 0) -> tuple[PGKnowledgeStore, _FakeConn]:
    store = object.__new__(PGKnowledgeStore)
    conn = _FakeConn(rows, count_bytes=count_bytes)
    store._connect = lambda: conn  # type: ignore[method-assign]
    return store, conn


def _row(*, created_at: datetime, version_created_at: datetime | None,
         version: int = 1, chunk_count: int = 3) -> tuple:
    return (
        "kdoc_one", "notes.md", "text/markdown", "md", 128, "sha", None,
        "ready", None, created_at, "default", "text",
        version, chunk_count, version_created_at,
    )


def test_list_documents_exposes_updated_at_from_latest_version() -> None:
    created = datetime(2026, 11, 24, 8, 0, tzinfo=timezone.utc)
    updated = datetime(2026, 12, 2, 9, 30, tzinfo=timezone.utc)
    store, conn = _store([_row(created_at=created, version_created_at=updated)])

    documents = store.list_documents()

    assert "COALESCE(v.created_at, d.created_at)" in conn.sql
    item = documents[0]
    assert item["created_at"] == created.isoformat()
    assert item["updated_at"] == updated.isoformat()
    assert item["version"] == 1
    assert item["chunk_count"] == 3


def test_updated_at_falls_back_to_document_time_without_versions() -> None:
    created = datetime(2026, 11, 24, 8, 0, tzinfo=timezone.utc)
    store, _ = _store([_row(created_at=created, version_created_at=created)])

    item = store.list_documents()[0]

    assert item["updated_at"] == created.isoformat()


def test_page_documents_keeps_updated_at_and_cursor_shape() -> None:
    created = datetime(2026, 11, 24, 8, 0, tzinfo=timezone.utc)
    updated = datetime(2026, 12, 2, 9, 30, tzinfo=timezone.utc)
    # limit=1 时读 2 行才判断是否还有下一页
    rows = [
        _row(created_at=updated, version_created_at=updated, version=2, chunk_count=4),
        _row(created_at=created, version_created_at=created),
    ]
    store, _ = _store(rows, count_bytes=256)

    page = store.page_documents("default", limit=1)

    assert len(page["items"]) == 1
    assert page["items"][0]["updated_at"] == updated.isoformat()
    assert page["next_cursor"]
    assert page["limit"] == 1
    assert page["total"] == 2
    assert page["total_bytes"] == 256


def test_missing_version_time_is_none_not_fabricated() -> None:
    created = datetime(2026, 11, 24, 8, 0, tzinfo=timezone.utc)
    store, _ = _store([_row(created_at=created, version_created_at=None)])

    item = store.list_documents()[0]

    assert item["updated_at"] is None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
