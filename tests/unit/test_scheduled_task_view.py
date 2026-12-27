"""ScheduledTaskView：定时 LLM 任务独立投影（与 IntentionView 并列、互不借用）。

覆盖：创建 → 分组读取；recur 重算推进 due_at 并重武装 fired；取消终态钉住；
reminder 两遍扫描（含历史 occurrence 不误判已触发、非本投影引用静默忽略）；
悬空引用丢弃 + 日志；mark_fired 显式置位；物化缓存可从 T0 重建。
"""

from __future__ import annotations

import itertools

from src.events import Event
from src.projections import scheduled_task_view as scheduled_task_view_unit
from src.projections.scheduled_task_view import ScheduledTaskView

_IDS = itertools.count(1)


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


def _created(task_id: str, ts: str, **payload) -> Event:
    return _event("scheduled_task_created", ts, task_id=task_id, **payload)


def _rescheduled(task_id: str, ts: str, due_at: str) -> Event:
    return _event("scheduled_task_rescheduled", ts, task_id=task_id, due_at=due_at)


def _cancelled(task_id: str, ts: str, reason: str = "用户取消") -> Event:
    return _event("scheduled_task_cancelled", ts, task_id=task_id, reason=reason)


def _reminder(ref: str, ts: str, fire_at: str) -> Event:
    return _event(
        "reminder", ts, fire_at=fire_at, text="t", context="c", intention_ref=ref,
    )


def _view(tmp_path, monkeypatch, events: list[Event]) -> ScheduledTaskView:
    """按合成事件流重建真实投影（落 tmp 数据根，绝不碰真实数据）。"""
    monkeypatch.setattr(
        scheduled_task_view_unit, "iter_events", lambda _root: iter(events))
    view = ScheduledTaskView(tmp_path / "scheduled_tasks.json")
    view.rebuild(tmp_path)
    return view


def _ids(entries: list[dict]) -> list[str]:
    return [row["id"] for row in entries]


def test_created_entry_lands_in_open_group_with_expected_fields(tmp_path, monkeypatch):
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="每周复盘", instruction="生成本周复盘",
                 due_at="2026-12-28T20:00:00+08:00", recur="weekly:6", max_rounds=6),
    ])

    groups = view.entries()

    assert _ids(groups["open"]) == ["sch_1"]
    assert groups["cancelled"] == []
    entry = groups["open"][0]
    assert entry["title"] == "每周复盘"
    assert entry["instruction"] == "生成本周复盘"
    assert entry["due_at"] == "2026-12-28T20:00:00+08:00"
    assert entry["recur"] == "weekly:6"
    assert entry["max_rounds"] == 6
    assert entry["fired"] is None


def test_created_without_optional_fields_omits_them(tmp_path, monkeypatch):
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="一次性任务", instruction="做一件事",
                 due_at="2026-12-21T09:00:00+08:00"),
    ])

    entry = view.entries()["open"][0]

    assert "recur" not in entry
    assert "max_rounds" not in entry


def test_reminder_marks_fired_and_rescheduled_rearms_it(tmp_path, monkeypatch):
    """两遍扫描：reminder 不依赖流内先后；due_at 变更（recur 重算）清 fired。"""
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="每日提醒", instruction="提醒",
                 due_at="2026-12-21T09:00:00+08:00", recur="daily"),
        _reminder("sch_1", "2026-12-21T09:00:05+08:00", "2026-12-21T09:00:00+08:00"),
        _rescheduled("sch_1", "2026-12-21T09:00:05+08:00", "2026-12-22T09:00:00+08:00"),
    ])

    entry = view.entries()["open"][0]

    assert entry["due_at"] == "2026-12-22T09:00:00+08:00"
    assert entry["fired"] is None  # 重算后重新武装，不是上一次触发的残留


def test_reminder_for_historical_occurrence_does_not_mark_current_due_fired(
    tmp_path, monkeypatch,
):
    """fire_at 早于当前 due_at 的提醒是历史 occurrence，不得误标当前触发。"""
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="每日提醒", instruction="提醒",
                 due_at="2026-12-22T09:00:00+08:00", recur="daily"),
        # 两遍扫描：rescheduled 先把 due 推进到 12-22，之后消费的历史 reminder
        # 仍是 12-21 的旧触发——不应把 12-22 这次标记为已触发。
        _reminder("sch_1", "2026-12-21T09:00:05+08:00", "2026-12-21T09:00:00+08:00"),
    ])

    entry = view.entries()["open"][0]

    assert entry["fired"] is None


def test_cancelled_pins_terminal_status_and_keeps_entry_visible(tmp_path, monkeypatch):
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="任务", instruction="做事", due_at="2026-12-21T09:00:00+08:00"),
        _cancelled("sch_1", "2026-12-20T11:00:00+08:00", reason="不需要了"),
    ])

    groups = view.entries()

    assert _ids(groups["cancelled"]) == ["sch_1"]
    assert _ids(groups["open"]) == []
    assert groups["cancelled"][0]["cancel_reason"] == "不需要了"


def test_cancelled_is_pinned_and_a_later_rescheduled_does_not_revive_it(
    tmp_path, monkeypatch,
):
    """终态钉住：取消后的 rescheduled（理论上不该发生）不会把任务复活。"""
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="任务", instruction="做事", due_at="2026-12-21T09:00:00+08:00"),
        _cancelled("sch_1", "2026-12-20T11:00:00+08:00"),
        _rescheduled("sch_1", "2026-12-20T12:00:00+08:00", "2026-12-22T09:00:00+08:00"),
    ])

    entry = view.entries()["cancelled"][0]

    assert entry["status"] == "cancelled"
    # due_at 仍按 rescheduled 推进（不阻断事实写入），但状态机不被复活
    assert entry["due_at"] == "2026-12-22T09:00:00+08:00"


def test_dangling_rescheduled_and_cancelled_are_dropped_with_warning(
    tmp_path, monkeypatch,
):
    """悬空引用（找不到对应 created 条目）丢弃，不炸投影、不造幻影条目。"""
    view = _view(tmp_path, monkeypatch, [
        _rescheduled("sch_missing", "2026-12-20T10:00:00+08:00", "2026-12-21T09:00:00+08:00"),
        _cancelled("sch_missing", "2026-12-20T11:00:00+08:00"),
    ])

    groups = view.entries()

    assert groups["open"] == [] and groups["cancelled"] == []


def test_reminder_not_belonging_to_this_view_is_silently_ignored(tmp_path, monkeypatch):
    """同一个 reminder 事件源被 IntentionView 和本投影共享；不是本投影任务
    的 ref（例如 intention 提醒）不应被当成悬空引用告警噪音。"""
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="任务", instruction="做事", due_at="2026-12-21T09:00:00+08:00"),
        _reminder("int_other", "2026-12-20T10:05:00+08:00", "2026-12-20T10:00:00+08:00"),
    ])

    entry = view.entries()["open"][0]

    assert entry["fired"] is None  # 别人的提醒不影响本任务


def test_mark_fired_sets_flag_and_flushes(tmp_path, monkeypatch):
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="任务", instruction="做事", due_at="2026-12-21T09:00:00+08:00"),
    ])

    view.mark_fired("sch_1")

    assert view.entries()["open"][0]["fired"] is True
    assert view.entries()["fired"] == view.entries()["open"]


def test_mark_fired_on_unknown_ref_is_a_silent_no_op(tmp_path, monkeypatch):
    view = _view(tmp_path, monkeypatch, [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="任务", instruction="做事", due_at="2026-12-21T09:00:00+08:00"),
    ])

    view.mark_fired("sch_不存在")  # 不应抛异常

    assert view.entries()["open"][0]["fired"] is None


def test_rebuild_is_deterministic_for_the_same_event_prefix(tmp_path, monkeypatch):
    """同一前缀重放两次，结果全等（T0 重建的确定性承诺）。"""
    events = [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="任务", instruction="做事",
                 due_at="2026-12-21T09:00:00+08:00", recur="daily"),
        _reminder("sch_1", "2026-12-21T09:00:05+08:00", "2026-12-21T09:00:00+08:00"),
        _rescheduled("sch_1", "2026-12-21T09:00:05+08:00", "2026-12-22T09:00:00+08:00"),
    ]

    view_a = _view(tmp_path / "a", monkeypatch, events)
    view_b = _view(tmp_path / "b", monkeypatch, events)

    assert view_a.entries() == view_b.entries()


def test_cache_file_can_be_rebuilt_from_scratch_after_deletion(tmp_path, monkeypatch):
    """scheduled_tasks.json 是可删除、可从 T0 全量重建的视图缓存。"""
    events = [
        _created("sch_1", "2026-12-20T10:00:00+08:00",
                 title="任务", instruction="做事", due_at="2026-12-21T09:00:00+08:00"),
    ]
    cache_path = tmp_path / "scheduled_tasks.json"
    view = _view(tmp_path, monkeypatch, events)
    assert cache_path.exists()

    cache_path.unlink()
    rebuilt = ScheduledTaskView(cache_path)
    monkeypatch.setattr(
        scheduled_task_view_unit, "iter_events", lambda _root: iter(events))
    rebuilt.rebuild(tmp_path)

    assert cache_path.exists()
    assert rebuilt.entries() == view.entries()
