"""A3 统一历史契约：GET /history 的游标、会话作用域与旧接口退场标记。

不依赖 PostgreSQL：只把 ``_global_timeline_messages`` 换成合成事件列表，
验证端点层的游标编解码、过滤与 OpenAPI deprecated 标记。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from urllib.parse import quote

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.events import Event

T1 = "2026-12-18T09:00:00+08:00"
T2 = "2026-12-18T09:01:00+08:00"
T3 = "2026-12-18T09:02:00+08:00"
T4 = "2026-12-18T09:03:00+08:00"


def _msg(event_id: str, ts: str, sid: str, content: str = "hi") -> Event:
    return Event(
        event_id=event_id,
        ts=ts,
        version=1,
        type="message",
        session_id=sid,
        payload={"role": "user", "content": content, "channel": "web"},
        content_hash="",
        prev_hash=None,
    )


def _client(tmp_path, events: list[Event]) -> TestClient:
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path)
    adapter._global_timeline_messages = lambda: list(events)  # type: ignore[method-assign]
    return TestClient(adapter.app)


def _events() -> list[Event]:
    # 已是 (ts, event_id) 降序（端点读面口径）
    return [
        _msg("evt_b2", T4, "ses_b", "b2"),
        _msg("evt_a2", T3, "ses_a", "a2"),
        _msg("evt_a1", T2, "ses_a", "a1"),
        _msg("evt_b1", T1, "ses_b", "b1"),
    ]


def test_session_filter_and_next_before_round_trip(tmp_path):
    client = _client(tmp_path, _events())

    first = client.get("/history?limit=1&session_id=ses_a").json()
    assert [m["event_id"] for m in first["messages"]] == ["evt_a2"]
    assert first["has_more"] is True
    assert first["next_before"] == f"{T3}|evt_a2"
    # 兼容字段仍与游标同源
    assert first["oldest_ts"] == T3
    assert first["oldest_id"] == "evt_a2"

    cursor = quote(first["next_before"], safe="")
    older = client.get(f"/history?limit=1&session_id=ses_a&before={cursor}").json()
    assert [m["event_id"] for m in older["messages"]] == ["evt_a1"]
    assert older["has_more"] is False
    assert older["next_before"] is None

    other = client.get("/history?limit=10&session_id=ses_b").json()
    assert [m["event_id"] for m in other["messages"]] == ["evt_b2", "evt_b1"]

    # 无 session_id = 全局时间线
    everything = client.get("/history?limit=10").json()
    assert [m["event_id"] for m in everything["messages"]] == [
        "evt_b2", "evt_a2", "evt_a1", "evt_b1",
    ]


def test_legacy_before_ts_cursor_still_works_during_the_compat_window(tmp_path):
    client = _client(tmp_path, _events())

    page = client.get(
        f"/history?limit=10&before_ts={quote(T3, safe='')}&before_id=evt_a2"
    ).json()
    assert [m["event_id"] for m in page["messages"]] == ["evt_a1", "evt_b1"]
    assert page["has_more"] is False
    # 旧客户端读的字段仍在
    assert page["oldest_ts"] == T1 and page["oldest_id"] == "evt_b1"


def test_invalid_cursor_limit_and_empty_scope_are_rejected(tmp_path):
    client = _client(tmp_path, _events())

    assert client.get("/history?limit=x").status_code == 400
    assert client.get("/history?before=not-a-cursor").status_code == 400
    assert client.get("/history?session_id=").status_code == 400
    assert client.get("/history?before_ts=not-a-timestamp").status_code == 400


def test_legacy_session_routes_are_marked_deprecated_and_history_is_not(tmp_path):
    client = _client(tmp_path, [])

    paths = client.get("/openapi.json").json()["paths"]
    assert paths["/history"]["get"].get("deprecated") is not True
    assert paths["/history/{session_id}"]["get"]["deprecated"] is True
    assert paths["/sessions"]["get"]["deprecated"] is True
    assert paths["/sessions/{session_id}"]["delete"]["deprecated"] is True
