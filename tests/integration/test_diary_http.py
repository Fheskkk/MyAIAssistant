"""日记 HTTP 面端到端（真实 WebAdapter 路由 + DiaryService 文件/账本）。

tmp 合成数据根，不读写真实 data/；不连 PostgreSQL（索引钩子缺席 = pending）。
验证 PC 客户端消费契约：读/写/日历/导入/列表与错误边界。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter


def _client(tmp_path):
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    return TestClient(adapter.app)


def test_diary_crud_roundtrip(tmp_path):
    client = _client(tmp_path)

    absent = client.get("/diary/2026-12-03")
    assert absent.status_code == 200
    assert absent.json()["exists"] is False

    saved = client.put("/diary/2026-12-03", json={"markdown": "# 今天\n\n去了公园。"})
    assert saved.status_code == 200
    body = saved.json()
    assert body["exists"] is True and body["version"]
    assert body["ai_status"] == "unread"
    assert body["index"]["status"] == "pending"  # 无索引器装配

    loaded = client.get("/diary/2026-12-03")
    assert loaded.json()["markdown"] == "# 今天\n\n去了公园。"

    cal = client.get("/diary/calendar?start=2026-12-01&end=2026-12-31")
    assert cal.status_code == 200
    dates = [e["date"] for e in cal.json()["entries"]]
    assert dates == ["2026-12-03"]

    listing = client.get("/diary")
    assert [e["date"] for e in listing.json()["entries"]] == ["2026-12-03"]


def test_diary_import_returns_before_vector_indexing(tmp_path):
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    service = adapter.diary_service
    indexed = []
    queued = []
    service.set_indexer(lambda day, text, version: indexed.append(day) or {"status": "ready"})
    service.set_index_queue(lambda day, version: queued.append((day, version)))
    client = TestClient(adapter.app)

    response = client.post(
        "/diary/import",
        files={"file": ("2026-12-02.md", "# 异步索引".encode(), "text/markdown")},
    )
    assert response.status_code == 201
    assert response.json()["index"]["status"] == "queued"
    assert indexed == []
    assert [day for day, _version in queued] == ["2026-12-02"]


def test_diary_import_and_errors(tmp_path):
    client = _client(tmp_path)

    imported = client.post(
        "/diary/import",
        files={"file": ("2026-12-02.md", "# 导入的日记".encode("utf-8"), "text/markdown")},
    )
    assert imported.status_code == 201
    assert imported.json()["date"] == "2026-12-02"
    assert imported.json()["changed"] is True
    assert client.get("/diary/2026-12-02").json()["markdown"] == "# 导入的日记"

    duplicate = client.post(
        "/diary/import",
        files={"file": ("2026-12-02.md", "# 导入的日记".encode("utf-8"), "text/markdown")},
    )
    assert duplicate.status_code == 201
    assert duplicate.json()["changed"] is False

    bad_date = client.put("/diary/2026-13-01", json={"markdown": "x"})
    assert bad_date.status_code == 400

    missing_body = client.put("/diary/2026-12-03", json={})
    assert missing_body.status_code == 400

    undated = client.post(
        "/diary/import",
        files={"file": ("notes.md", "没有日期".encode("utf-8"), "text/markdown")},
    )
    assert undated.status_code == 400

    # 即使调用方绕过页面补传 date，也不能导入非按日文件名。
    monthly = client.post(
        "/diary/import",
        data={"date": "2026-09-02"},
        files={"file": ("2026-09.md", "# 月度合订".encode("utf-8"), "text/markdown")},
    )
    assert monthly.status_code == 400
    assert "YYYY-MM-DD" in monthly.json()["detail"]
    assert not (tmp_path / "diary" / "2026-09.md").exists()