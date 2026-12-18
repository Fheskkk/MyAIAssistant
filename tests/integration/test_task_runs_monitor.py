"""/monitor/tasks 定时任务运行读面（只读聚合，无 Docker）。

冻结的行为：
- 从 task_decision 事件派生最近运行：触发时间、意图引用、state/verdict、
  rounds/budget、model、result_ref、duration；
- 不输出 prompt/instruction/context/summary 等私有上下文；
- HTTP GET /monitor/tasks 独立新增读面，limit 非法 400，数据缺席空态 200。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.adapters.web import monitor as monitor_unit
from src.events import new_event
from tests._memory_event_store import MemoryEventStore


def _decision(*, verdict="message", intention_ref="int_task_1", rounds=2,
              **extra):
    payload = {
        "intention_ref": intention_ref,
        "verdict": verdict,
        "rounds_used": rounds,
        "fire_at": "2026-11-24T07:00:00+08:00",
        **extra,
    }
    return new_event("task_decision", None, **payload)


def _write(tmp_path, events):
    root = tmp_path / "data"
    root.mkdir(exist_ok=True)

    async def scenario():
        writer = MemoryEventStore(root)
        for event in events:
            await writer.append(event)
        return root

    return asyncio.run(scenario())


def test_monitor_tasks_aggregates_recent_runs(tmp_path):
    message = _decision(
        verdict="message", intention_ref="int_msg", rounds=2,
        model="fake-task", max_rounds=8, result_ref="evt_msg",
        triggered_at="2026-11-24T06:59:59+08:00", duration_ms=321.5,
    )
    skip = _decision(
        verdict="skip", intention_ref="int_skip", rounds=1,
        model="fake-task", max_rounds=4, reason="今天已执行",
    )
    degraded = _decision(
        verdict="degraded", intention_ref="int_bad", rounds=3,
        model="fake-task", max_rounds=2, result_ref="evt_degraded",
    )
    root = _write(tmp_path, [message, skip, degraded])

    body = monitor_unit.tasks(root, limit=10)

    assert body["total"] == 3
    assert body["source_present"] is True
    assert len(body["runs"]) == 3
    # 最近优先
    assert [run["intention_ref"] for run in body["runs"]] == [
        "int_bad", "int_skip", "int_msg",
    ]
    by_ref = {run["intention_ref"]: run for run in body["runs"]}
    assert by_ref["int_msg"]["state"] == "completed"
    assert by_ref["int_msg"]["verdict"] == "message"
    assert by_ref["int_msg"]["rounds_used"] == 2
    assert by_ref["int_msg"]["max_rounds"] == 8
    assert by_ref["int_msg"]["model"] == "fake-task"
    assert by_ref["int_msg"]["result_ref"] == "evt_msg"
    assert by_ref["int_msg"]["triggered_at"] == "2026-11-24T06:59:59+08:00"
    assert by_ref["int_msg"]["duration_ms"] == 321.5
    assert by_ref["int_skip"]["state"] == "skipped"
    assert by_ref["int_skip"]["reason"] == "今天已执行"
    assert by_ref["int_skip"]["result_ref"] is None
    assert by_ref["int_bad"]["state"] == "degraded"


def test_monitor_tasks_does_not_expose_private_context(tmp_path):
    event = _decision(
        summary="SECRET_SUMMARY_BODY",
        instruction="SECRET_INSTRUCTION_BODY",
        context="SECRET_CONTEXT_BODY",
        prompt="SECRET_PROMPT_BODY",
    )
    root = _write(tmp_path, [event])

    body = monitor_unit.tasks(root, limit=10)
    dumped = json.dumps(body, ensure_ascii=False)

    for secret in ("SECRET_SUMMARY_BODY", "SECRET_INSTRUCTION_BODY",
                   "SECRET_CONTEXT_BODY", "SECRET_PROMPT_BODY"):
        assert secret not in dumped
    assert set(body["runs"][0]) == {
        "ts", "triggered_at", "fire_at", "intention_ref", "state", "verdict",
        "rounds_used", "max_rounds", "model", "result_ref", "duration_ms",
        "reason",
    }


def test_monitor_tasks_route_is_additive_and_empty_safe(tmp_path):
    root = _write(tmp_path, [])
    adapter = WebAdapter(SimpleNamespace(root=root), asyncio.Queue())
    client = TestClient(adapter.app)

    empty = client.get("/monitor/tasks")
    assert empty.status_code == 200
    assert empty.json()["runs"] == []
    assert empty.json()["total"] == 0

    bad = client.get("/monitor/tasks?limit=abc")
    assert bad.status_code == 400


def test_monitor_tasks_route_hides_private_context(tmp_path):
    event = _decision(
        triggered_at=(datetime.now().astimezone() - timedelta(minutes=1)).isoformat(),
        summary="DO_NOT_LEAK_SUMMARY",
        model="fake-task",
        max_rounds=8,
        result_ref="evt_ok",
    )
    root = _write(tmp_path, [event])
    adapter = WebAdapter(SimpleNamespace(root=root), asyncio.Queue())
    client = TestClient(adapter.app)

    response = client.get("/monitor/tasks?limit=5")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["runs"][0]["result_ref"] == "evt_ok"
    assert "DO_NOT_LEAK_SUMMARY" not in json.dumps(payload, ensure_ascii=False)
