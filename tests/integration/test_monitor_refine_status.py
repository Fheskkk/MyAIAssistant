"""/monitor/refine*、/monitor/projections、/monitor/eventstream（未配置事件库的空态）集成测试：真实 WebAdapter 路由 + 状态镜像。"""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.common import refine_status
from src.events import new_event
from src.storage import state_store
from tests._memory_event_store import MemoryEventStore


def _client(tmp_path):
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    return TestClient(adapter.app)


def test_refine_status_reports_running_progress(tmp_path):
    refine_status.start(tmp_path, "soul", total=10)
    refine_status.progress(tmp_path, "soul", processed=3, total=10, pending=7)
    client = _client(tmp_path)

    soul = client.get("/monitor/refine/status").json()["pipelines"]["soul"]

    assert soul["state"] == "running"
    assert soul["processed"] == 3
    assert soul["total"] == 10
    assert soul["pending"] == 7


# ------------------------------------------------ /monitor/refine、/monitor/projections、/monitor/eventstream

_PROJECTION_KEYS = {"head", "soul_cursor", "snapshot", "folded_sessions_count",
                    "intention", "throttle"}


def _seed_events(root):
    """事件流里有一条灵魂改写与一条普通消息事件。"""
    writer = MemoryEventStore(root)

    async def append():
        await writer.append(new_event(
            "soul_rewritten", None, file="identity.md", section="s",
            change_summary="x", model="m"))
        await writer.append(new_event(
            "message", "ses_monitor", role="user", content="你好", channel="web"))

    asyncio.run(append())


def test_monitor_refine_reports_soul_compressor_and_task_pipelines(tmp_path):
    _seed_events(tmp_path)
    client = _client(tmp_path)

    response = client.get("/monitor/refine")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"basis", "pipelines"}
    assert set(body["pipelines"]) == {"soul", "compressor", "tasks"}
    assert body["pipelines"]["soul"]["outputs_total"] == 1


def test_monitor_projections_reports_the_soul_cursor_and_how_far_it_lags(tmp_path):
    _seed_events(tmp_path)
    state_store.write_soul_cursor(tmp_path, date(2026, 1, 1), 1)
    client = _client(tmp_path)

    response = client.get("/monitor/projections")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == _PROJECTION_KEYS
    assert body["soul_cursor"] == {
        "events": {"date": "2026-01-01", "line": 1, "lag_events": 2}}


def test_monitor_eventstream_is_an_empty_200_when_no_event_database_is_configured(
        tmp_path, monkeypatch):
    """没有配置事件库时，监测页收到全 0 的空统计，而不是报错或读到假数据。"""
    monkeypatch.delenv("ASSISTANT_EVENT_STORE", raising=False)
    client = _client(tmp_path)

    response = client.get("/monitor/eventstream")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "total": 0, "total_bytes": 0, "day_count": 0, "first_day": None,
        "last_day": None, "last_event_ts": None, "by_type": {}, "days": []}
