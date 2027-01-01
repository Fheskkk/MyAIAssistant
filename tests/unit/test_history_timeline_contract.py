"""统一时间线历史契约：GET /history 的游标、消息视图、废弃参数与边界错误码。

单时间线：一个服务端只有一条全局时间线；历史查询只认 before=(ts,event_id) 游标、
limit、anchor；消息视图不含 session_id；旧参数（session_id/before_ts/before_id）与
旧接口（/history/{sid}、/sessions*）已下线。不依赖 PostgreSQL：内存分页路径
（stub 存储）与 MemoryEventStore 的全局分页实现各覆盖一份。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from urllib.parse import quote

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.events import Event
from tests._memory_event_store import MemoryEventStore

T1 = "2026-12-18T09:00:00+08:00"
T2 = "2026-12-18T09:01:00+08:00"
T3 = "2026-12-18T09:02:00+08:00"
T4 = "2026-12-18T09:03:00+08:00"


def _msg(event_id: str, ts: str, sid: str | None, content: str = "hi") -> Event:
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


def _intention_event(kind: str, event_id: str, ts: str, payload: dict) -> Event:
    return Event(
        event_id=event_id,
        ts=ts,
        version=1,
        type=kind,
        session_id=None,
        payload=payload,
        content_hash="",
        prev_hash=None,
    )


def _client(tmp_path, events: list[Event]) -> TestClient:
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path)
    adapter._global_timeline_entries = lambda: list(events)  # type: ignore[method-assign]
    adapter._global_timeline_messages = lambda: [  # type: ignore[method-assign]
        event for event in events if event.type == "message"
    ]
    return TestClient(adapter.app)


def _events() -> list[Event]:
    # 已是 (ts, event_id) 降序（端点读面口径）；混合来源标记 timeline / 历史 ses_* / NULL
    return [
        _msg("evt_b2", T4, None, "proactive"),
        _msg("evt_a2", T3, "timeline", "a2"),
        _msg("evt_a1", T2, "ses_legacy", "a1"),
        _msg("evt_b1", T1, "ses_legacy", "b1"),
    ]


def test_global_timeline_cursor_round_trip_and_message_view_shape(tmp_path):
    client = _client(tmp_path, _events())

    first = client.get("/history?limit=2").json()
    assert [m["event_id"] for m in first["messages"]] == ["evt_b2", "evt_a2"]
    assert first["has_more"] is True
    assert first["next_before"] == f"{T3}|evt_a2"
    assert first["total"] == 4
    assert first["has_newer"] is False
    # 单时间线：消息视图不含 session_id；也不再返回 oldest_* 兼容字段
    for message in first["messages"]:
        assert "session_id" not in message
    assert "oldest_ts" not in first and "oldest_id" not in first

    cursor = quote(first["next_before"], safe="")
    older = client.get(f"/history?limit=2&before={cursor}").json()
    assert [m["event_id"] for m in older["messages"]] == ["evt_a1", "evt_b1"]
    assert older["has_more"] is False
    assert older["next_before"] is None
    assert older["total"] == 4
    assert older["has_newer"] is True


def test_deprecated_session_and_legacy_cursor_parameters_are_rejected(tmp_path):
    client = _client(tmp_path, _events())

    for query in (
        "session_id=ses_a",
        "session_id=",
        f"before_ts={quote(T3, safe='')}&before_id=evt_a2",
        "before_id=evt_a2",
    ):
        response = client.get(f"/history?{query}")
        assert response.status_code == 400, query
        assert response.json()["error"] == "deprecated_parameter", query


def test_invalid_cursor_limit_and_empty_limits_are_rejected(tmp_path):
    client = _client(tmp_path, _events())

    assert client.get("/history?limit=x").status_code == 400
    assert client.get("/history?limit=-1").status_code == 400
    assert client.get("/history?limit=١").status_code == 400  # 非 ASCII 数字
    assert client.get("/history?before=not-a-cursor").status_code == 400
    assert client.get("/history?before=").status_code == 400


def test_limit_zero_returns_counts_without_page(tmp_path):
    client = _client(tmp_path, _events())

    body = client.get("/history?limit=0").json()
    assert body["messages"] == []
    assert body["next_before"] is None
    assert body["has_more"] is True
    assert body["total"] == 4
    assert body["has_newer"] is False

    older = client.get(
        f"/history?limit=0&before={quote(f'{T3}|evt_a2', safe='')}"
    ).json()
    assert older["messages"] == []
    assert older["has_more"] is True
    assert older["has_newer"] is True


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
    assert client.get("/history?anchor=evt_missing").status_code == 404
    assert client.get("/history?anchor=evt_missing").json()["error"] == "not_found"


def test_anchor_page_keeps_next_before_cursor(tmp_path):
    client = _client(tmp_path, _events())

    page = client.get("/history?limit=1&anchor=evt_a2").json()
    assert [m["event_id"] for m in page["messages"]] == ["evt_a2"]
    assert page["has_more"] is True
    assert page["next_before"] == f"{T3}|evt_a2"

    older = client.get(f"/history?limit=10&before={quote(page['next_before'], safe='')}")
    assert [m["event_id"] for m in older.json()["messages"]] == ["evt_a1", "evt_b1"]


def test_empty_timeline_returns_empty_envelope(tmp_path):
    client = _client(tmp_path, [])

    body = client.get("/history").json()
    assert body == {
        "messages": [],
        "has_more": False,
        "next_before": None,
        "total": 0,
        "has_newer": False,
    }


def test_legacy_session_routes_are_removed(tmp_path):
    client = _client(tmp_path, [])

    paths = client.app.openapi()["paths"]
    assert paths["/history"]["get"].get("deprecated") is not True
    # 已下线旧参数从 OpenAPI 隐藏（请求时手判为 400，不再列成合法可选参数）
    history_params = {
        item["name"] for item in paths["/history"]["get"].get("parameters", [])
    }
    assert history_params == {"limit", "before", "anchor"}
    search_params = {
        item["name"] for item in paths["/history/search"]["get"].get("parameters", [])
    }
    assert search_params == {"q", "limit"}
    assert "session_id" not in {
        item["name"] for item in paths["/tasks"]["get"].get("parameters", [])
    }
    assert "/history/{session_id}" not in paths
    assert "/sessions" not in paths
    assert "/sessions/{session_id}" not in paths
    assert "/session" not in paths
    assert "/knowledge/files/{doc_id}/promote" not in paths
    # UI2 消息查找是主路径的一部分，不是 deprecated 面
    assert paths["/history/search"]["get"].get("deprecated") is not True


# ---------------------------------------------------------------- UI2：消息查找


def _search_events() -> list[Event]:
    # 降序（端点读面口径）；内容覆盖中文、大小写混排与无命中；跨来源标记
    return [
        _msg("evt_5", "2026-12-18T09:05:00+08:00", "timeline", "今天北京天气不错"),
        _msg("evt_4", "2026-12-18T09:04:00+08:00", "ses_old", "那明天呢"),
        _msg("evt_3", "2026-12-18T09:03:00+08:00", None, "Weather API 又挂了"),
        _msg("evt_2", "2026-12-18T09:02:00+08:00", "timeline", "先修 weather 配置"),
        _msg("evt_1", "2026-12-18T09:01:00+08:00", "ses_old", "晚点再说"),
    ]


def test_search_matches_case_insensitively_with_context(tmp_path):
    client = _client(tmp_path, _search_events())

    body = client.get("/history/search", params={"q": "WEATHER"}).json()
    assert body["total"] == 2
    assert [item["event_id"] for item in body["items"]] == ["evt_3", "evt_2"]
    assert body["items"][0]["role"] == "user"
    assert "session_id" not in body["items"][0]
    assert all("session_id" not in m for m in body["items"][0]["before"])

    # 前后文：各至多 2 条，按时间升序（渲染顺序）；before = 更旧，after = 更新
    first = body["items"][0]
    assert [m["event_id"] for m in first["before"]] == ["evt_1", "evt_2"]
    assert [m["event_id"] for m in first["after"]] == ["evt_4", "evt_5"]
    assert first["after"][0]["content"] == "那明天呢"

    second = body["items"][1]
    assert [m["event_id"] for m in second["before"]] == ["evt_1"]
    assert [m["event_id"] for m in second["after"]] == ["evt_3", "evt_4"]


def test_search_supports_chinese_and_rejects_session_scope(tmp_path):
    client = _client(tmp_path, _search_events())

    body = client.get("/history/search", params={"q": "天气"}).json()
    assert body["total"] == 1
    assert body["items"][0]["event_id"] == "evt_5"
    assert "天气" in body["items"][0]["excerpt"]

    rejected = client.get("/history/search", params={"q": "weather", "session_id": "ses_b"})
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "deprecated_parameter"


def test_search_excerpt_windows_around_hit(tmp_path):
    long_text = "前言" * 60 + "关键命中" + "后语" * 90
    events = [_msg("evt_long", T1, "timeline", long_text)]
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
    # 无命中 = 200 空 items（不是 404）
    empty = client.get("/history/search", params={"q": "不存在的词"})
    assert empty.status_code == 200
    assert empty.json() == {"items": [], "total": 0}
    # limit 超上限钳制而非报错
    clamped = client.get("/history/search", params={"q": "a", "limit": "9999"})
    assert clamped.status_code == 200


# ------------------------------------------- 存储层 keyset 分页（含 NULL/旧 session）


def test_memory_timeline_messages_matches_expected_pages_across_source_markers(tmp_path):
    """keyset 分页读全部 message 事件（timeline / 旧 ses_* / session_id NULL 主动消息），
    与旧内存实现逐条一致（排序、边界、total、anchor、has_newer）。"""
    root = tmp_path / "data"
    store = MemoryEventStore(root)
    events = [
        _msg("evt_l1", T1, "ses_old", "旧会话一"),
        _msg("evt_null", T2, None, "主动消息"),
        _msg("evt_tl1", T3, "timeline", "时间线一"),
        _msg("evt_tl2", T4, "timeline", "时间线二"),
    ]
    for event in events:
        asyncio.run(store.append(event))

    adapter = WebAdapter(store, asyncio.Queue(), assets_root=tmp_path)
    client = TestClient(adapter.app)

    # 时间线总数含 NULL 与旧 session 行
    first = client.get("/history?limit=2").json()
    assert [m["event_id"] for m in first["messages"]] == ["evt_tl2", "evt_tl1"]
    assert first["total"] == 4
    assert first["has_more"] is True
    assert first["has_newer"] is False
    assert first["next_before"] == f"{T3}|evt_tl1"

    second = client.get(
        "/history", params={"limit": 2, "before": first["next_before"]}
    ).json()
    assert [m["event_id"] for m in second["messages"]] == ["evt_null", "evt_l1"]
    assert second["has_more"] is False
    assert second["next_before"] is None
    assert second["has_newer"] is True
    assert second["total"] == 4

    anchored = client.get("/history", params={"limit": 2, "anchor": "evt_null"}).json()
    assert [m["event_id"] for m in anchored["messages"]] == ["evt_null", "evt_l1"]
    assert anchored["has_newer"] is True
    assert anchored["total"] == 4


# ------------------------------------------- 安排通知卡片进入时间线（读侧派生）


def test_timeline_includes_intention_cards_in_order_and_paginates_across_them(tmp_path):
    """安排卡片来自已落账的 intention_created / intention_cancelled 事件：
    按原落账时间排在消息流中，游标、anchor、total 与消息同一口径。"""
    t_card1 = "2026-12-18T09:00:30+08:00"
    t_card2 = "2026-12-18T09:03:00+08:00"
    events = [  # 降序（端点读面口径）
        _intention_event("intention_cancelled", "evt_card2", t_card2, {
            "intention_id": "int_1", "reason": "不需要了",
            "title": "定医保方案", "horizon": "month",
        }),
        _msg("evt_a", "2026-12-18T09:02:00+08:00", "timeline", "记上了"),
        _intention_event("intention_created", "evt_card1", t_card1, {
            "intention_id": "int_1", "title": "定医保方案", "horizon": "month",
            "due_at": "2026-12-28T18:00:00+08:00", "recur": "daily",
        }),
        _msg("evt_u", T1, "timeline", "帮我把这个记到安排里"),
    ]
    client = _client(tmp_path, events)

    first = client.get("/history?limit=2").json()
    assert [m["event_id"] for m in first["messages"]] == ["evt_card2", "evt_a"]
    assert first["total"] == 4
    assert first["has_more"] is True
    assert first["next_before"] == "2026-12-18T09:02:00+08:00|evt_a"
    card = first["messages"][0]
    assert card == {
        "event_id": "evt_card2",
        "ts": t_card2,
        "role": "system",
        "content": "",
        "intention_notice": {
            "action": "cancelled",
            "intention_id": "int_1",
            "title": "定医保方案",
            "horizon": "month",
            "reason": "不需要了",
        },
    }
    assert "session_id" not in card

    older = client.get("/history", params={"limit": 2, "before": first["next_before"]}).json()
    assert [m["event_id"] for m in older["messages"]] == ["evt_card1", "evt_u"]
    assert older["has_more"] is False
    assert older["total"] == 4
    assert older["has_newer"] is True
    assert older["messages"][0]["intention_notice"] == {
        "action": "created",
        "intention_id": "int_1",
        "title": "定医保方案",
        "horizon": "month",
        "due_at": "2026-12-28T18:00:00+08:00",
        "recur": "daily",
    }

    anchored = client.get("/history", params={"limit": 10, "anchor": "evt_card1"}).json()
    assert [m["event_id"] for m in anchored["messages"]] == ["evt_card1", "evt_u"]
    assert anchored["has_newer"] is True
    assert anchored["total"] == 4


def test_cancelled_card_recovers_title_and_horizon_from_prior_intention_events(tmp_path):
    """旧取消事件 payload 没有 title/horizon 时，按写入顺序回溯该意图当时的名称与尺度；
    intention_updated / intention_completed 不进时间线。"""
    root = tmp_path / "data"
    store = MemoryEventStore(root)
    events = [
        _msg("evt_u", T1, "timeline", "记一下安排"),
        _intention_event("intention_created", "evt_c", T2, {
            "intention_id": "int_1", "title": "旧标题", "horizon": "today",
        }),
        _intention_event("intention_updated", "evt_up", "2026-12-18T09:02:30+08:00", {
            "intention_id": "int_1", "changes": {"title": "新标题", "horizon": "week"},
        }),
        _intention_event("intention_completed", "evt_done", "2026-12-18T09:02:40+08:00", {
            "intention_id": "int_1",
        }),
        _intention_event("intention_cancelled", "evt_x", T3, {
            "intention_id": "int_1", "reason": "不需要了",
        }),
    ]
    for event in events:
        asyncio.run(store.append(event))

    adapter = WebAdapter(store, asyncio.Queue(), assets_root=tmp_path)
    client = TestClient(adapter.app)

    body = client.get("/history").json()
    # 时间线只含 user message + created 卡片 + cancelled 卡片（updated/completed 不进）
    assert [m["event_id"] for m in body["messages"]] == ["evt_x", "evt_c", "evt_u"]
    assert body["total"] == 3
    assert body["has_more"] is False
    cancel_card = body["messages"][0]
    assert cancel_card["role"] == "system"
    assert cancel_card["content"] == ""
    assert cancel_card["intention_notice"] == {
        "action": "cancelled",
        "intention_id": "int_1",
        "title": "新标题",
        "horizon": "week",
        "reason": "不需要了",
    }
    created_card = body["messages"][1]
    assert created_card["intention_notice"]["title"] == "旧标题"
    assert created_card["intention_notice"]["horizon"] == "today"