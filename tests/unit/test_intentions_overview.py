"""待办/日程只读总览：只读性、分区、时区边界、排序、limit 与截断、状态不可读。

只读是产品前提：``/intentions`` 下只注册一个 ``GET``，任何写方法都是 405；服务端
不提供创建/完成/取消入口（那些只在 AI 的 ``intention_*`` 工具里）。

构造面：真实 ``IntentionView``（事件源用 monkeypatch 的 ``iter_events`` 合成，
不连 PG）+ 真实 ``WebAdapter``；``monitor_clock`` 钉住「现在」，日界可复现。
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.adapters.web.openapi_contract import tag_for_path
from src.common.timeutil import SHANGHAI
from src.events import Event
from src.projections import intention_view as intention_view_unit

REMOTE_CLIENT = ("203.0.113.9", 443)
TOKEN = "s3cret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

# 固定「现在」：2026-12-21 10:24 北京时间（与设计稿示例同刻）
FIXED_NOW = datetime(2026, 12, 21, 10, 24, tzinfo=SHANGHAI)

_IDS = itertools.count(1)


class _Knowledge:
    """最小知识存储鸭子面（只用于让条件注册族出现；不参与本文件断言）。"""

    def list_documents(self, library_id=None):
        return []


def _event(kind: str, ts: str, **payload) -> Event:
    """合成事件（event_id 唯一，避免 rebuild 的幂等去重把行吞掉）。"""
    return Event(
        event_id=f"evt_{next(_IDS):04d}",
        ts=ts,
        version=1,
        type=kind,
        session_id=None,
        payload=payload,
    )


def _created(intention_id: str, ts: str, **payload) -> Event:
    return _event("intention_created", ts, intention_id=intention_id, **payload)


def _completed(intention_id: str, ts: str) -> Event:
    return _event("intention_completed", ts, intention_id=intention_id)


def _cancelled(intention_id: str, ts: str, reason: str = "改主意") -> Event:
    return _event("intention_cancelled", ts, intention_id=intention_id,
                  reason=reason)


def _view(tmp_path, monkeypatch, events: list[Event]):
    """按合成事件流重建真实投影（落 tmp 数据根，绝不碰真实数据）。"""
    monkeypatch.setattr(
        intention_view_unit, "iter_events", lambda _root: iter(events))
    view = intention_view_unit.IntentionView(tmp_path / "intention.json")
    view.rebuild(tmp_path)
    return view


def _make(tmp_path, view=None):
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, knowledge_store=_Knowledge(),
        intention_view=view,
    )
    adapter.api_token = TOKEN
    adapter.monitor_clock = lambda: FIXED_NOW
    return TestClient(adapter.app, client=REMOTE_CLIENT), adapter


def _assert_error(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"] == code, body
    assert isinstance(body.get("detail"), str) and body["detail"].strip()
    assert response.headers.get("x-request-id") == body.get("request_id")
    return body


def _ids(section: list[dict]) -> list[str]:
    return [row["id"] for row in section]


def _get_overview(tmp_path, monkeypatch, events, query: str = ""):
    view = _view(tmp_path, monkeypatch, events)
    client, adapter = _make(tmp_path, view)
    response = client.get(f"/intentions/overview{query}", headers=AUTH)
    return response, adapter, view


# ------------------------------------------------------------ 只读 / 认证


def test_only_a_single_get_route_is_registered(tmp_path):
    _, adapter = _make(tmp_path)
    routes = [route for route in adapter.app.routes
              if str(getattr(route, "path", "")).startswith("/intentions")]
    assert [route.path for route in routes] == ["/intentions/overview"]
    assert routes[0].methods == {"GET"}


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_write_methods_are_405(tmp_path, method):
    client, _ = _make(tmp_path)
    response = getattr(client, method)("/intentions/overview", headers=AUTH)
    _assert_error(response, 405, "method_not_allowed")


def test_missing_or_wrong_token_is_401(tmp_path):
    client, _ = _make(tmp_path)
    _assert_error(client.get("/intentions/overview"), 401, "unauthorized")
    _assert_error(
        client.get("/intentions/overview",
                   headers={"Authorization": "Bearer nope"}),
        401, "unauthorized")


def test_empty_state_is_200_with_three_empty_sections(tmp_path, monkeypatch):
    client, _ = _make(tmp_path, _view(tmp_path, monkeypatch, []))
    response = client.get("/intentions/overview", headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["today"] == "2026-12-21"
    assert body["timezone"] == "Asia/Shanghai"
    assert body["limit"] == 50
    assert body["generated_at"] == "2026-12-21T10:24:00+08:00"
    assert body["sections"] == {"today": [], "upcoming": [], "done": []}
    assert body["totals"] == {"today": 0, "upcoming": 0, "done": 0}
    assert body["truncated"] == {"today": False, "upcoming": False, "done": False}


# ------------------------------------------------------------ 分区


def test_sections_partition_by_state_and_day(tmp_path, monkeypatch):
    events = [
        _created("int_today_due", "2026-12-20T08:00:00+08:00",
                 title="买牛奶", horizon="week",
                 due_at="2026-12-21T18:00:00+08:00", due_text="今天下班"),
        _created("int_today_undated", "2026-12-20T09:00:00+08:00",
                 title="写周报", horizon="today"),
        _created("int_upcoming_due", "2026-12-20T10:00:00+08:00",
                 title="交水电费", horizon="week",
                 due_at="2026-12-23T09:00:00+08:00"),
        _created("int_goal_year", "2026-12-20T11:00:00+08:00",
                 title="读完 12 本书", horizon="year"),
        _created("int_done", "2026-12-19T08:00:00+08:00",
                 title="修台灯", horizon="week",
                 due_at="2026-12-19T09:00:00+08:00"),
        _completed("int_done", "2026-12-19T21:00:00+08:00"),
        _created("int_cancelled", "2026-12-18T08:00:00+08:00",
                 title="退订会员", horizon="today"),
        _cancelled("int_cancelled", "2026-12-18T20:00:00+08:00"),
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events)
    assert response.status_code == 200, response.text
    body = response.json()
    assert _ids(body["sections"]["today"]) == ["int_today_due", "int_today_undated"]
    assert _ids(body["sections"]["upcoming"]) == ["int_upcoming_due", "int_goal_year"]
    assert _ids(body["sections"]["done"]) == ["int_done", "int_cancelled"]
    assert body["totals"] == {"today": 2, "upcoming": 2, "done": 2}
    assert [row["status"] for row in body["sections"]["done"]] == ["done", "cancelled"]
    # 终态不出现在前两区
    open_ids = _ids(body["sections"]["today"]) + _ids(body["sections"]["upcoming"])
    assert not {"int_done", "int_cancelled"} & set(open_ids)


def test_entry_payload_exposes_only_whitelisted_fields(tmp_path, monkeypatch):
    events = [
        _created("int_a", "2026-12-20T08:00:00+08:00", title="买牛奶",
                 horizon="today", due_at="2026-12-21T18:00:00+08:00",
                 due_text="今天下班", recur="daily", parent_id=None),
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events)
    row = response.json()["sections"]["today"][0]
    # exec_mode 已随定时任务分离出去（006-scheduled-task-decouple）：
    # intention_create 不再写它，本投影也不再返回这个键。
    assert set(row) == {
        "id", "title", "status", "horizon", "due_at", "due_text", "recur",
        "fired", "parent_id", "created_ts",
    }
    assert row["recur"] == "daily"
    assert row["fired"] is False
    assert row["parent_id"] is None
    assert row["created_ts"] == "2026-12-20T08:00:00+08:00"


def test_scheduled_task_events_do_not_leak_into_the_overview(tmp_path, monkeypatch):
    """定时任务（scheduled_task_created）不是 intention_* 事件，不会被本
    投影重放进任何分区（006-scheduled-task-decouple：两个实体完全独立的
    存储，不是靠字段过滤实现隔离，而是压根不读这类事件）。"""
    events = [
        _created("int_a", "2026-12-21T08:00:00+08:00", title="买牛奶",
                 horizon="today", due_at="2026-12-21T18:00:00+08:00"),
        _event("scheduled_task_created", "2026-12-20T08:00:00+08:00",
               task_id="sch_1", title="每周复盘", instruction="复盘",
               due_at="2026-12-28T20:00:00+08:00"),
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events)
    body = response.json()
    all_ids = (
        _ids(body["sections"]["today"]) + _ids(body["sections"]["upcoming"])
        + _ids(body["sections"]["done"])
    )
    assert "sch_1" not in all_ids
    assert all_ids == ["int_a"]


def test_fired_open_entry_stays_in_today(tmp_path, monkeypatch):
    events = [
        _created("int_a", "2026-12-21T08:00:00+08:00", title="买牛奶",
                 horizon="today", due_at="2026-12-21T18:00:00+08:00"),
        _event("reminder", "2026-12-21T18:00:00+08:00",
               fire_at="2026-12-21T18:00:00+08:00", text="买牛奶",
               context=None, intention_ref="int_a"),
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events)
    row = response.json()["sections"]["today"][0]
    assert row["id"] == "int_a"
    assert row["fired"] is True
    assert row["status"] == "open"


# ------------------------------------------------------------ 时区边界


def test_utc_and_shanghai_offsets_land_on_the_same_day(tmp_path, monkeypatch):
    events = [
        # UTC 16:30 = 北京次日 00:30 → 今天
        _created("int_utc", "2026-12-20T08:00:00+08:00", title="UTC",
                 horizon="week", due_at="2026-12-20T16:30:00Z"),
        # 显式 +08:00 的同一时刻 → 今天
        _created("int_sh", "2026-12-20T08:30:00+08:00", title="上海",
                 horizon="week", due_at="2026-12-21T00:30:00+08:00"),
        # naive 串按北京时区解释 → 今天
        _created("int_naive", "2026-12-20T09:00:00+08:00", title="裸时间",
                 horizon="week", due_at="2026-12-21T09:00:00"),
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events)
    body = response.json()
    assert _ids(body["sections"]["today"]) == ["int_utc", "int_sh", "int_naive"]
    due_at = [row["due_at"] for row in body["sections"]["today"]]
    assert due_at == [
        "2026-12-21T00:30:00+08:00",
        "2026-12-21T00:30:00+08:00",
        "2026-12-21T09:00:00+08:00",
    ]
    assert all(value.endswith("+08:00") for value in due_at)


def test_unparseable_due_only_falls_back_when_horizon_is_today(tmp_path, monkeypatch):
    events = [
        _created("int_today", "2026-12-20T08:00:00+08:00", title="今天",
                 horizon="today", due_at="下周三下午"),
        _created("int_week", "2026-12-20T09:00:00+08:00", title="本周",
                 horizon="week", due_at="下周"),
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events)
    body = response.json()
    assert _ids(body["sections"]["today"]) == ["int_today"]
    assert _ids(body["sections"]["upcoming"]) == ["int_week"]
    assert body["sections"]["today"][0]["due_at"] is None


# ------------------------------------------------------------ 排序


def test_section_ordering_is_stable_and_documented(tmp_path, monkeypatch):
    events = [
        _created("int_t_late", "2026-12-21T07:00:00+08:00", title="晚",
                 horizon="today", due_at="2026-12-21T20:30:00+08:00"),
        _created("int_t_early", "2026-12-21T07:10:00+08:00", title="早",
                 horizon="today", due_at="2026-12-21T09:00:00+08:00"),
        _created("int_t_undated", "2026-12-21T07:20:00+08:00", title="没时间",
                 horizon="today"),
        _created("int_u_far", "2026-12-18T08:00:00+08:00", title="25 号",
                 horizon="week", due_at="2026-12-25T09:00:00+08:00"),
        _created("int_u_near", "2026-12-19T08:00:00+08:00", title="22 号",
                 horizon="month", due_at="2026-12-22T09:00:00+08:00"),
        _created("int_u_week", "2026-12-18T09:00:00+08:00", title="本周目标",
                 horizon="week"),
        _created("int_u_year", "2026-12-17T08:00:00+08:00", title="今年目标",
                 horizon="year"),
        _created("int_u_month", "2026-12-16T08:00:00+08:00", title="本月目标",
                 horizon="month"),
        _created("int_d_old", "2026-12-15T08:00:00+08:00", title="旧完成",
                 horizon="week"),
        _completed("int_d_old", "2026-12-15T21:00:00+08:00"),
        _created("int_c_mid", "2026-12-17T08:00:00+08:00", title="取消",
                 horizon="today"),
        _cancelled("int_c_mid", "2026-12-17T21:00:00+08:00"),
        _created("int_d_new", "2026-12-17T10:00:00+08:00", title="新完成",
                 horizon="week"),
        _completed("int_d_new", "2026-12-17T22:00:00+08:00"),
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events)
    body = response.json()
    # 今天：有时间的按 HH:MM 升序，无时间的在后
    assert _ids(body["sections"]["today"]) == [
        "int_t_early", "int_t_late", "int_t_undated"]
    # 接下来：先 due 升序（跨 horizon），再 week → month → year（同层按 created_ts）
    assert _ids(body["sections"]["upcoming"]) == [
        "int_u_near", "int_u_far", "int_u_week", "int_u_month", "int_u_year"]
    # 已完成：created_ts 降序（同刻按 id 升序）
    assert _ids(body["sections"]["done"]) == [
        "int_d_new", "int_c_mid", "int_d_old"]


# ------------------------------------------------------------ limit / 截断


@pytest.mark.parametrize("bad", ["abc", "0", "-3", "1.5", ""])
def test_invalid_limit_is_400(tmp_path, monkeypatch, bad):
    view = _view(tmp_path, monkeypatch, [])
    client, _ = _make(tmp_path, view)
    _assert_error(
        client.get("/intentions/overview", headers=AUTH, params={"limit": bad}),
        400, "invalid_limit")


def test_limit_above_cap_is_clamped_to_200(tmp_path, monkeypatch):
    events = [
        _created(f"int_{index:03d}", "2026-12-20T08:00:00+08:00",
                 title=f"条 {index}", horizon="today",
                 due_at="2026-12-21T18:00:00+08:00")
        for index in range(3)
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events, "?limit=999")
    body = response.json()
    assert body["limit"] == 200
    assert len(body["sections"]["today"]) == 3
    assert body["truncated"]["today"] is False


def test_truncation_reports_totals_and_flag(tmp_path, monkeypatch):
    events = [
        _created(f"int_{index:03d}", f"2026-12-21T07:{index:02d}:00+08:00",
                 title=f"条 {index}", horizon="today",
                 due_at="2026-12-21T18:00:00+08:00")
        for index in range(60)
    ]
    response, _, _ = _get_overview(tmp_path, monkeypatch, events, "?limit=50")
    body = response.json()
    assert len(body["sections"]["today"]) == 50
    assert body["totals"] == {"today": 60, "upcoming": 0, "done": 0}
    assert body["truncated"] == {"today": True, "upcoming": False, "done": False}
    # 截断后留下的是排序后的前 50 条（created_ts 升序）
    assert _ids(body["sections"]["today"]) == [f"int_{index:03d}" for index in range(50)]


# ------------------------------------------------------------ 状态不可读


def test_missing_projection_is_503(tmp_path):
    client, _ = _make(tmp_path, None)
    _assert_error(
        client.get("/intentions/overview", headers=AUTH), 503, "state_unreadable")


def test_broken_projection_is_503(tmp_path):
    class _Broken:
        def overview_view(self, now, limit=50):
            raise RuntimeError("投影损坏")

    client, _ = _make(tmp_path, _Broken())
    _assert_error(
        client.get("/intentions/overview", headers=AUTH), 503, "state_unreadable")


# ------------------------------------------------------------ 投影纯读性


def test_overview_view_is_pure_and_never_flushes(tmp_path, monkeypatch):
    events = [
        _created("int_a", "2026-12-20T08:00:00+08:00", title="买牛奶",
                 horizon="today", due_at="2026-12-21T18:00:00+08:00"),
        _created("int_b", "2026-12-20T09:00:00+08:00", title="年度体检",
                 horizon="year"),
    ]
    view = _view(tmp_path, monkeypatch, events)
    cache = tmp_path / "intention.json"
    before = cache.read_bytes()
    first = view.overview_view(FIXED_NOW, 50)
    second = view.overview_view(FIXED_NOW, 50)
    assert first == second
    assert cache.read_bytes() == before
    assert first["totals"] == {"today": 1, "upcoming": 1, "done": 0}


def test_overview_view_without_rebuild_is_empty_and_writes_nothing(tmp_path):
    bare = intention_view_unit.IntentionView()
    body = bare.overview_view(FIXED_NOW)
    assert body["sections"] == {"today": [], "upcoming": [], "done": []}
    assert not (tmp_path / "intention.json").exists()


def test_overview_view_accepts_utc_now(tmp_path, monkeypatch):
    events = [
        _created("int_a", "2026-12-20T08:00:00+08:00", title="买牛奶",
                 horizon="today", due_at="2026-12-21T00:30:00+08:00"),
    ]
    view = _view(tmp_path, monkeypatch, events)
    # 2026-12-20T16:30Z = 北京 2026-12-21 00:30 → 同一天
    body = view.overview_view(datetime(2026, 12, 20, 16, 30, tzinfo=timezone.utc))
    assert body["today"] == "2026-12-21"
    assert body["totals"]["today"] == 1


# ------------------------------------------------------------ OpenAPI 契约


def test_openapi_exposes_intentions_tag_with_only_get(tmp_path):
    _, adapter = _make(tmp_path)
    spec = adapter.app.openapi()
    assert tag_for_path("/intentions/overview") == "安排"
    assert any(tag["name"] == "安排" for tag in spec["tags"])
    item = spec["paths"]["/intentions/overview"]
    assert list(item) == ["get"]
    assert item["get"]["tags"] == ["安排"]
