"""定时 LLM 任务工具族（scheduled_task_create/cancel/list）：与 intention
工具族并列独立——校验闸、落账领域事件、不走确认流，经真实 ToolExecutor
调用验证全链路（参数校验 → append → tool_result）。
"""

from __future__ import annotations

import asyncio

import pytest

from src.events import Event, new_event
from src.tools import builtin
from src.tools.registry import ToolExecutor


def _wire_iter_events_to_memory(monkeypatch, storage):
    """builtin._intention_t0_entries / _scheduled_task_t0_entries 都直接
    `from src.storage.reader import iter_events` 导入到自己的命名空间，
    真实实现读 PostgreSQL；单测用内存事件表替身，打在 builtin.iter_events
    （模块级引用，不是 storage.reader 那份）。"""
    monkeypatch.setattr(builtin, "iter_events", lambda _root: iter(list(storage.events)))


class MemoryStorage:
    def __init__(self, root):
        self.root = root
        self.events: list[Event] = []

    async def append(self, event: Event) -> int:
        self.events.append(event)
        return len(self.events)


@pytest.fixture(autouse=True)
def _restore_runtime():
    """_RUNTIME 是模块级全局：每个用例结束后清空，避免串到下一个用例。"""
    snapshot = dict(builtin._RUNTIME)
    yield
    builtin._RUNTIME.clear()
    builtin._RUNTIME.update(snapshot)


def _executor(tmp_path):
    data_root = tmp_path / "data"
    data_root.mkdir(exist_ok=True)
    storage = MemoryStorage(data_root)
    return ToolExecutor(storage, base=tmp_path, allowed_roots=(data_root,)), storage


def _call(executor, name: str, args: dict) -> dict:
    """调用工具并返回落盘的 tool_result payload（ok/result 两键）。"""
    event = asyncio.run(
        executor.execute(call_id="call_1", tool_name=name, args=args, session_id=None)
    )
    return event.payload


def _created_events(storage, kind: str) -> list[Event]:
    return [event for event in storage.events if event.type == kind]


def test_create_appends_scheduled_task_created_with_sch_prefix(tmp_path):
    executor, storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_create", {
        "title": "每周复盘", "instruction": "生成本周复盘",
        "due_at": "2026-12-28T20:00:00+08:00", "recur": "weekly:6",
    })

    assert result["ok"] is True
    created = _created_events(storage, "scheduled_task_created")
    assert len(created) == 1
    event = created[0]
    assert event.payload["task_id"].startswith("sch_")
    assert event.payload["title"] == "每周复盘"
    assert event.payload["recur"] == "weekly:6"
    assert "sch_" in result["result"]


def test_create_without_recur_omits_the_key(tmp_path):
    executor, storage = _executor(tmp_path)

    _call(executor, "scheduled_task_create", {
        "title": "一次性任务", "instruction": "做一件事",
        "due_at": "2026-12-21T09:00:00+08:00",
    })

    assert "recur" not in _created_events(storage, "scheduled_task_created")[0].payload


def test_create_rejects_empty_title(tmp_path):
    executor, storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_create", {
        "title": "  ", "instruction": "做事",
        "due_at": "2026-12-21T09:00:00+08:00",
    })

    assert result["ok"] is False
    assert "title" in result["result"]
    assert _created_events(storage, "scheduled_task_created") == []


def test_create_rejects_empty_instruction(tmp_path):
    executor, storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "",
        "due_at": "2026-12-21T09:00:00+08:00",
    })

    assert result["ok"] is False
    assert "instruction" in result["result"]
    assert _created_events(storage, "scheduled_task_created") == []


def test_create_rejects_invalid_due_at(tmp_path):
    executor, _storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "做事", "due_at": "不是时间",
    })

    assert result["ok"] is False
    assert "due_at" in result["result"]


def test_create_rejects_invalid_recur(tmp_path):
    executor, _storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "做事",
        "due_at": "2026-12-21T09:00:00+08:00", "recur": "every-monday",
    })

    assert result["ok"] is False
    assert "recur" in result["result"]


def test_create_rejects_oversized_instruction(tmp_path):
    executor, _storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "字" * 2001,
        "due_at": "2026-12-21T09:00:00+08:00",
    })

    assert result["ok"] is False
    assert "instruction" in result["result"]


def test_create_does_not_go_through_confirm_flow(tmp_path):
    """与 intention_create(year/month) 不同：定时任务创建直接生效，不生成
    待确认提案（技术性自动化开关，不是放弃长期承诺）。"""
    executor, storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "做事",
        "due_at": "2026-12-21T09:00:00+08:00",
    })

    assert result["ok"] is True
    assert "pending_confirmation" not in result["result"]
    assert len(_created_events(storage, "scheduled_task_created")) == 1  # 已落账，不是提案


def test_cancel_appends_cancelled_event_without_confirm_flow(tmp_path, monkeypatch):
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "做事",
        "due_at": "2026-12-21T09:00:00+08:00",
    })
    task_id = _created_events(storage, "scheduled_task_created")[0].payload["task_id"]

    result = _call(executor, "scheduled_task_cancel", {
        "task_id": task_id, "reason": "不需要了",
    })

    assert result["ok"] is True
    cancelled = _created_events(storage, "scheduled_task_cancelled")
    assert len(cancelled) == 1
    assert cancelled[0].payload["task_id"] == task_id
    assert cancelled[0].payload["reason"] == "不需要了"


def test_cancel_unknown_task_id_does_not_append_and_says_so(tmp_path, monkeypatch):
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)  # 空事件表：task_id 真的不存在

    result = _call(executor, "scheduled_task_cancel", {
        "task_id": "sch_不存在", "reason": "无所谓",
    })

    assert result["ok"] is True  # 工具层面"执行成功"，但语义上未做修改
    assert "未找到" in result["result"]
    assert _created_events(storage, "scheduled_task_cancelled") == []


def test_cancel_rejects_non_sch_prefixed_id(tmp_path):
    executor, storage = _executor(tmp_path)

    result = _call(executor, "scheduled_task_cancel", {
        "task_id": "int_1", "reason": "无所谓",
    })

    assert "sch_" in result["result"]
    assert _created_events(storage, "scheduled_task_cancelled") == []


def test_cancel_rejects_empty_reason(tmp_path, monkeypatch):
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "做事",
        "due_at": "2026-12-21T09:00:00+08:00",
    })
    task_id = _created_events(storage, "scheduled_task_created")[0].payload["task_id"]

    result = _call(executor, "scheduled_task_cancel", {
        "task_id": task_id, "reason": "  ",
    })

    assert result["ok"] is False
    assert _created_events(storage, "scheduled_task_cancelled") == []  # 取消未落账


def test_cancel_is_idempotent_on_the_second_call(tmp_path, monkeypatch):
    """已取消的任务再次取消：不是悬空引用（条目仍在），但第二次不应重复生效。"""
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "scheduled_task_create", {
        "title": "任务", "instruction": "做事",
        "due_at": "2026-12-21T09:00:00+08:00",
    })
    task_id = _created_events(storage, "scheduled_task_created")[0].payload["task_id"]
    _call(executor, "scheduled_task_cancel", {
        "task_id": task_id, "reason": "第一次取消",
    })

    _call(executor, "scheduled_task_cancel", {
        "task_id": task_id, "reason": "第二次取消",
    })

    # 工具层允许再次 append（append-only 不拒事实，_scheduled_task_t0_entries
    # 存在性校验只看"条目是否存在"，不看是否已终态）；真正的终态钉住归
    # ScheduledTaskView（见 test_scheduled_task_view.py 的钉住用例）。
    assert len(_created_events(storage, "scheduled_task_cancelled")) == 2


def test_list_shows_created_and_cancelled_tasks(tmp_path, monkeypatch):
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "scheduled_task_create", {
        "title": "每周复盘", "instruction": "复盘",
        "due_at": "2026-12-28T20:00:00+08:00",
    })
    task_id = _created_events(storage, "scheduled_task_created")[0].payload["task_id"]
    _call(executor, "scheduled_task_cancel", {
        "task_id": task_id, "reason": "改主意",
    })
    _call(executor, "scheduled_task_create", {
        "title": "每日提醒", "instruction": "提醒",
        "due_at": "2026-12-21T09:00:00+08:00",
    })

    result = _call(executor, "scheduled_task_list", {})

    assert result["ok"] is True
    assert "每周复盘" in result["result"] and "[已取消]" in result["result"]
    assert "每日提醒" in result["result"]


def test_list_tells_when_each_task_runs_next(tmp_path, monkeypatch):
    """用户问“下次什么时候跑”时，列表里要有下次时间和重复规则（推到下一次后跟着变）。"""
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "scheduled_task_create", {
        "title": "每周复盘", "instruction": "复盘",
        "due_at": "2026-12-28T20:00:00+08:00", "recur": "weekly:0",
    })
    task_id = _created_events(storage, "scheduled_task_created")[0].payload["task_id"]
    storage.events.append(new_event(
        "scheduled_task_rescheduled", None,
        task_id=task_id, due_at="2027-01-04T20:00:00+08:00"))

    result = _call(executor, "scheduled_task_list", {})

    assert "2027-01-04T20:00:00+08:00" in result["result"]
    assert "weekly:0" in result["result"]


def test_list_marks_a_finished_one_time_task_as_done(tmp_path, monkeypatch):
    """只跑一次的任务跑过后，不能还显示成“下次运行”，免得用户以为会再跑。"""
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "scheduled_task_create", {
        "title": "一次性总结", "instruction": "总结",
        "due_at": "2026-12-21T09:00:00+08:00",
    })
    task_id = _created_events(storage, "scheduled_task_created")[0].payload["task_id"]
    storage.events.append(new_event(
        "task_decision", None, intention_ref=task_id, verdict="message", rounds_used=1))

    result = _call(executor, "scheduled_task_list", {})

    assert "[已运行]" in result["result"]
    assert "下次运行" not in result["result"]


def test_list_filters_by_query(tmp_path, monkeypatch):
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "scheduled_task_create", {
        "title": "每周复盘", "instruction": "复盘",
        "due_at": "2026-12-28T20:00:00+08:00",
    })
    _call(executor, "scheduled_task_create", {
        "title": "每日提醒", "instruction": "提醒",
        "due_at": "2026-12-21T09:00:00+08:00",
    })

    result = _call(executor, "scheduled_task_list", {"query": "复盘"})

    assert "每周复盘" in result["result"]
    assert "每日提醒" not in result["result"]


def test_list_without_writer_bound_says_so(tmp_path):
    """_RUNTIME 未接入存储根：说明文案而不是抛异常（builtin.bind 未调用场景）。"""
    executor, _storage = _executor(tmp_path)
    builtin._RUNTIME.pop("root", None)

    result = _call(executor, "scheduled_task_list", {})

    assert result["ok"] is True
    assert "未接入" in result["result"]


# ---------------------------------------------------------------- intention_create 瘦身


def test_intention_create_no_longer_accepts_exec_mode_instruction_or_max_rounds(tmp_path):
    """瘦身验证：exec_mode/instruction/max_rounds 不再进入 intention_created
    payload（本工具的字段现在只有 title/horizon/due_at/parent_id/recur）。"""
    executor, storage = _executor(tmp_path)

    result = _call(executor, "intention_create", {
        "title": "今日待办", "horizon": "today",
    })

    assert result["ok"] is True
    payload = _created_events(storage, "intention_created")[0].payload
    assert "exec_mode" not in payload
    assert "instruction" not in payload
    assert "max_rounds" not in payload
