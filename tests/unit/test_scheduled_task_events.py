"""定时 LLM 任务事件族（scheduled_task_created/rescheduled/cancelled）的构造校验：
与 intention 事件族完全独立的实体——task_id 前缀 sch_、必填字段、recur 白名单、
due_at 合法性在构造期即拒，错误尽早暴露（同 intention 族先例）。
"""

from __future__ import annotations

import pytest

from src.events import new_event, new_scheduled_task_id, validate_payload


def test_new_scheduled_task_id_uses_sch_prefix():
    task_id = new_scheduled_task_id()

    assert task_id.startswith("sch_")


def test_created_accepts_minimal_required_fields():
    event = new_event(
        "scheduled_task_created", None,
        task_id="sch_1", title="每周复盘", instruction="生成本周复盘",
        due_at="2026-12-28T20:00:00+08:00",
    )

    assert event.payload["task_id"] == "sch_1"
    assert "recur" not in event.payload  # 未提供的可选键不进 payload


def test_created_accepts_recur_and_max_rounds():
    event = new_event(
        "scheduled_task_created", None,
        task_id="sch_1", title="每周复盘", instruction="生成本周复盘",
        due_at="2026-12-28T20:00:00+08:00", recur="weekly:6", max_rounds=6,
    )

    assert event.payload["recur"] == "weekly:6"
    assert event.payload["max_rounds"] == 6


def test_created_rejects_task_id_without_sch_prefix():
    payload = dict(
        task_id="int_1", title="t", instruction="i",
        due_at="2026-12-28T20:00:00+08:00",
    )

    with pytest.raises(ValueError, match="sch_"):
        validate_payload("scheduled_task_created", payload)


def test_created_rejects_empty_instruction():
    payload = dict(
        task_id="sch_1", title="t", instruction="   ",
        due_at="2026-12-28T20:00:00+08:00",
    )

    with pytest.raises(ValueError, match="instruction"):
        validate_payload("scheduled_task_created", payload)


def test_created_rejects_invalid_due_at():
    payload = dict(
        task_id="sch_1", title="t", instruction="i", due_at="不是时间",
    )

    with pytest.raises(ValueError, match="due_at"):
        validate_payload("scheduled_task_created", payload)


def test_created_rejects_invalid_recur():
    payload = dict(
        task_id="sch_1", title="t", instruction="i",
        due_at="2026-12-28T20:00:00+08:00", recur="every-monday",
    )

    with pytest.raises(ValueError, match="recur"):
        validate_payload("scheduled_task_created", payload)


def test_created_rejects_bool_max_rounds():
    payload = dict(
        task_id="sch_1", title="t", instruction="i",
        due_at="2026-12-28T20:00:00+08:00", max_rounds=True,
    )

    with pytest.raises(ValueError, match="max_rounds"):
        validate_payload("scheduled_task_created", payload)


def test_rescheduled_requires_valid_due_at():
    event = new_event(
        "scheduled_task_rescheduled", None,
        task_id="sch_1", due_at="2026-12-29T20:00:00+08:00",
    )

    assert event.payload["due_at"] == "2026-12-29T20:00:00+08:00"

    with pytest.raises(ValueError, match="due_at"):
        validate_payload(
            "scheduled_task_rescheduled",
            dict(task_id="sch_1", due_at="乱写"),
        )


def test_cancelled_requires_non_empty_reason():
    event = new_event(
        "scheduled_task_cancelled", None, task_id="sch_1", reason="用户取消",
    )

    assert event.payload["reason"] == "用户取消"

    with pytest.raises(ValueError, match="reason"):
        validate_payload(
            "scheduled_task_cancelled", dict(task_id="sch_1", reason=""),
        )


def test_task_decision_accepts_either_intention_or_scheduled_task_prefix():
    for ref in ("int_1", "sch_1"):
        event = new_event(
            "task_decision", None,
            intention_ref=ref, verdict="message", rounds_used=1,
        )
        assert event.payload["intention_ref"] == ref


def test_task_decision_rejects_other_prefixes():
    with pytest.raises(ValueError, match="int_|sch_"):
        validate_payload(
            "task_decision",
            dict(intention_ref="tsk_1", verdict="message", rounds_used=1),
        )
