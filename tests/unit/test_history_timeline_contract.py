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

    # 文档面出厂不注册：直接读 app 的 schema（/openapi.json 需开发开关）
    paths = client.app.openapi()["paths"]
    assert paths["/history"]["get"].get("deprecated") is not True
    assert paths["/history/{session_id}"]["get"]["deprecated"] is True
    assert paths["/sessions"]["get"]["deprecated"] is True
    assert paths["/sessions/{session_id}"]["delete"]["deprecated"] is True
    # UI2 消息查找是主路径的一部分，不是 deprecated 面
    assert paths["/history/search"]["get"].get("deprecated") is not True


# ---------------------------------------------------------------- UI2：总数与锚点


def test_total_counts_scope_before_cursor(tmp_path):
    client = _client(tmp_path, _events())

    page = client.get("/history?limit=1&session_id=ses_a").json()
    assert page["total"] == 2
    assert page["has_newer"] is False

    older = client.get(
        f"/history?limit=1&session_id=ses_a&before={quote(page['next_before'], safe='')}"
    ).json()
    # 总数与分页无关：仍是作用域内的全部 message
    assert older["total"] == 2
    assert older["has_newer"] is True

    everything = client.get("/history?limit=10").json()
    assert everything["total"] == 4

    scoped = client.get("/history?limit=10&session_id=ses_b").json()
    assert scoped["total"] == 2


def test_anchor_returns_anchor_and_older_page(tmp_path):
    client = _client(tmp_path, _events())

    page = client.get("/history?limit=10&anchor=evt_a1").json()
    # 锚点为页最新端，向下取更旧条目
    assert [m["event_id"] for m in page["messages"]] == ["evt_a1", "evt_b1"]
    assert page["has_more"] is False
    assert page["has_newer"] is True
    assert page["total"] == 4

    newest = client.get("/history?limit=10&anchor=evt_b2").json()
    assert [m["event_id"] for m in newest["messages"]] == [
        "evt_b2", "evt_a2", "evt_a1", "evt_b1",
    ]
    assert newest["has_newer"] is False

    # 锚点 + 会话作用域：跨会话锚点 = 404（不猜、不静默退回首页）
    assert client.get("/history?anchor=evt_a1&session_id=ses_b").status_code == 404
    assert client.get("/history?anchor=evt_missing").status_code == 404


def test_anchor_page_keeps_next_before_cursor(tmp_path):
    client = _client(tmp_path, _events())

    page = client.get("/history?limit=1&anchor=evt_a2").json()
    assert [m["event_id"] for m in page["messages"]] == ["evt_a2"]
    assert page["has_more"] is True
    assert page["next_before"] == f"{T3}|evt_a2"

    older = client.get(f"/history?limit=10&before={quote(page['next_before'], safe='')}")
    assert [m["event_id"] for m in older.json()["messages"]] == [
        "evt_a1", "evt_b1",
    ]


# ---------------------------------------------------------------- UI2：消息查找


def _search_events() -> list[Event]:
    # 降序（端点读面口径）；内容覆盖中文、大小写混排与无命中
    return [
        _msg("evt_5", "2026-12-18T09:05:00+08:00", "ses_a", "今天北京天气不错"),
        _msg("evt_4", "2026-12-18T09:04:00+08:00", "ses_a", "那明天呢"),
        _msg("evt_3", "2026-12-18T09:03:00+08:00", "ses_b", "Weather API 又挂了"),
        _msg("evt_2", "2026-12-18T09:02:00+08:00", "ses_b", "先修 weather 配置"),
        _msg("evt_1", "2026-12-18T09:01:00+08:00", "ses_a", "晚点再说"),
    ]


def test_search_matches_case_insensitively_with_context(tmp_path):
    client = _client(tmp_path, _search_events())

    body = client.get("/history/search", params={"q": "WEATHER"}).json()
    assert body["total"] == 2
    assert [item["event_id"] for item in body["items"]] == ["evt_3", "evt_2"]
    assert body["items"][0]["role"] == "user"
    assert body["items"][0]["session_id"] == "ses_b"

    # 前后文：各至多 2 条，按时间升序（渲染顺序）；before = 更旧，after = 更新
    first = body["items"][0]
    assert [m["event_id"] for m in first["before"]] == ["evt_1", "evt_2"]
    assert [m["event_id"] for m in first["after"]] == ["evt_4", "evt_5"]
    assert first["after"][0]["content"] == "那明天呢"

    second = body["items"][1]
    assert [m["event_id"] for m in second["before"]] == ["evt_1"]
    assert [m["event_id"] for m in second["after"]] == ["evt_3", "evt_4"]


def test_search_supports_chinese_and_session_scope(tmp_path):
    client = _client(tmp_path, _search_events())

    body = client.get("/history/search", params={"q": "天气"}).json()
    assert body["total"] == 1
    assert body["items"][0]["event_id"] == "evt_5"
    assert "天气" in body["items"][0]["excerpt"]

    scoped = client.get(
        "/history/search", params={"q": "weather", "session_id": "ses_b"}
    ).json()
    assert scoped["total"] == 2
    other = client.get(
        "/history/search", params={"q": "weather", "session_id": "ses_a"}
    ).json()
    assert other == {"items": [], "total": 0}


def test_search_excerpt_windows_around_hit(tmp_path):
    long_text = "前言" * 60 + "关键命中" + "后语" * 90
    events = [_msg("evt_long", T1, "ses_a", long_text)]
    client = _client(tmp_path, events)

    item = client.get("/history/search", params={"q": "关键命中"}).json()["items"][0]
    assert "关键命中" in item["excerpt"]
    assert item["excerpt"].startswith("…") and item["excerpt"].endswith("…")
    # 窗口有界：远小于原文
    assert len(item["excerpt"]) < len(long_text)


def test_search_rejects_bad_query_and_limits(tmp_path):
    client = _client(tmp_path, _search_events())

    assert client.get("/history/search").status_code == 400
    assert client.get("/history/search", params={"q": "   "}).status_code == 400
    assert client.get("/history/search", params={"q": "x" * 201}).status_code == 400
    assert client.get(
        "/history/search", params={"q": "a", "limit": "x"}
    ).status_code == 400
    assert client.get(
        "/history/search", params={"q": "a", "session_id": ""}
    ).status_code == 400
    # 无命中 = 200 空 items（不是 404）
    empty = client.get("/history/search", params={"q": "不存在的词"})
    assert empty.status_code == 200
    assert empty.json() == {"items": [], "total": 0}
    # limit 超上限钳制而非报错
    clamped = client.get("/history/search", params={"q": "a", "limit": "9999"})
    assert clamped.status_code == 200
