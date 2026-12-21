"""事件重放基线 characterization 测试。

冻结的行为：
- 事件 JSON 序列化/反序列化字节稳定，content_hash 只覆盖六字段 envelope；
- ReplayScanner 的完成轮折叠与悬空轮判定。
"""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

from src.events import (
    Event,
    compute_content_hash,
    event_from_json,
    event_to_json,
    is_unknown_event,
)
from src.kernel.replay import build_snapshot, hydrate_snapshot, scan_replay
from tests._memory_event_store import MemoryEventStore

TS1 = "2026-01-02T09:00:00+08:00"
TS2 = "2026-01-02T09:01:00+08:00"
TS3 = "2026-01-02T09:02:00+08:00"
TS4 = "2026-01-02T09:03:00+08:00"
TS5 = "2026-01-02T09:04:00+08:00"


async def _append_all(root, events):
    writer = MemoryEventStore(root)
    for event in events:
        await writer.append(event)
    return events


def test_event_json_roundtrip_and_content_hash_semantics():
    event = Event(
        event_id="evt_roundtrip",
        ts=TS1,
        version=1,
        type="message",
        session_id="ses_roundtrip",
        payload={"role": "user", "content": "你好", "channel": "web"},
    )
    line = event_to_json(event)
    parsed = event_from_json(line)

    assert event_to_json(parsed) == line
    assert compute_content_hash(parsed) == compute_content_hash(event)

    digest = compute_content_hash(event)
    parsed.content_hash = digest
    parsed.prev_hash = "任何值"
    assert compute_content_hash(parsed) == digest  # 哈希字段自身不参与指纹

    parsed.payload["content"] = "你好！"
    assert compute_content_hash(parsed) != digest


def test_event_from_json_tolerates_future_type():
    line = json.dumps(
        {
            "event_id": "evt_future",
            "ts": TS1,
            "version": 1,
            "type": "future_type",
            "session_id": None,
            "payload": {"kept": True},
        },
        ensure_ascii=False,
    )
    event = event_from_json(line)

    assert event.is_unknown is True
    assert is_unknown_event(event) is True
    assert event.type == "future_type"
    assert event.payload == {"kept": True}
    # 未知类型也必须可再序列化，且序列化结果本身字节稳定
    serialized = event_to_json(event)
    assert event_to_json(event_from_json(serialized)) == serialized


def test_replay_scanner_folds_completed_round_and_reports_dangling(data_root, make_event):
    events = [
        make_event("evt_u1", "message", "ses_a", TS1, role="user", content="记一下买牛奶", channel="web"),
        make_event("evt_c1", "tool_call", "ses_a", TS2, call_id="call_1", tool_name="intention_create", args={"title": "买牛奶"}),
        make_event("evt_r1", "tool_result", "ses_a", TS3, call_id="call_1", ok=True, result="已记录"),
        make_event("evt_a1", "message", "ses_a", TS4, role="assistant", content="好的", model="m", channel="web"),
        make_event("evt_u2", "message", "ses_b", TS5, role="user", content="另一个会话", channel="web"),
    ]
    asyncio.run(_append_all(data_root, events))

    scan = scan_replay(data_root)

    # 单时间线：不同来源标记（ses_a/ses_b）的消息与工具往返折入同一段上下文
    folded = scan.folded
    assert [m.kind for m in folded.messages] == ["message", "tool", "message", "message"]
    assert "intention_create" in folded.messages[1].content
    assert "已记录" in folded.messages[1].content
    assert "另一个会话" in folded.messages[3].content
    assert "call_1" in folded.tool_pairs  # 工具配对是流级事实

    assert [event.event_id for _pos, event in scan.dangling] == ["evt_u2"]
    assert scan.tail_position == (date(2026, 1, 2), 5)


def test_snapshot_roundtrip_preserves_current_intention_ref(data_root, make_event):
    """重启水合后仍能按 intention_ref 判断提醒已消费，避免重复打扰用户。"""
    events = [
        make_event(
            "evt_reminder", "reminder", None, TS1,
            fire_at=TS1, text="喝水", context="intention 到期", intention_ref="int_water",
        ),
        make_event(
            "evt_proactive", "message", None, TS2,
            role="assistant", content="记得喝水", model="m", channel="terminal",
            proactive=True, intention_ref="int_water",
        ),
    ]
    asyncio.run(_append_all(data_root, events))

    snapshot = build_snapshot(scan_replay(data_root))

    assert snapshot is not None
    assert snapshot["proactive_refs"] == [
        {"seq": ["2026-01-02", 2], "intention_ref": "int_water"},
    ]
    scanner, since = hydrate_snapshot(snapshot)
    assert [(position, ref) for position, ref in scanner.proactive_refs] == [
        ((date(2026, 1, 2), 2), "int_water"),
    ]
    assert since == (date(2026, 1, 2), 2)


def test_replay_folds_proactive_null_messages_and_does_not_close_open_round(
    data_root, make_event
):
    """单时间线：主动消息（session_id=None）也折入唯一折叠态；它不是用户轮的回复，
    不得关闭未决的用户轮。"""
    events = [
        make_event("evt_u1", "message", "ses_old", TS1, role="user", content="问题", channel="web"),
        make_event(
            "evt_p1", "message", None, TS2,
            role="assistant", content="主动提醒", model="m", channel="terminal",
            proactive=True,
        ),
    ]
    asyncio.run(_append_all(data_root, events))

    scan = scan_replay(data_root)

    assert [m.content for m in scan.folded.messages] == ["问题", "主动提醒"]
    assert [event.event_id for _pos, event in scan.dangling] == ["evt_u1"]


def test_snapshot_v4_roundtrip_and_old_snapshot_rebuilds_safely(data_root, make_event, tmp_path):
    """快照 v4 用单折叠态 + 列表形态未决轮；旧版（v3）快照作废回退全量重建。"""
    from src.storage import state_store

    events = [
        make_event("evt_u1", "message", "ses_old", TS1, role="user", content="旧问题", channel="web"),
        make_event("evt_a1", "message", "ses_old", TS2, role="assistant", content="旧回答", model="m", channel="web"),
        make_event("evt_u2", "message", "timeline", TS3, role="user", content="悬空问题", channel="web"),
    ]
    asyncio.run(_append_all(data_root, events))
    scan = scan_replay(data_root)
    snapshot = build_snapshot(scan)

    assert snapshot["snapshot_version"] == state_store.SNAPSHOT_VERSION == 4
    assert isinstance(snapshot["folded"], dict)
    assert isinstance(snapshot["open_rounds"], list)
    scanner, since = hydrate_snapshot(snapshot)
    assert [m.content for m in scanner.folded.messages] == ["旧问题", "旧回答", "悬空问题"]
    assert [event.event_id for _pos, event in scanner.open_rounds] == ["evt_u2"]
    assert since == (date(2026, 1, 2), 3)

    # 旧版 v3 快照（folded_states 字典）被 validate_snapshot 拒绝 → read_snapshot 回退 None
    old_snapshot = {
        "snapshot_version": 3,
        "last_applied": {"date": "2026-01-02", "line": 3, "position_type": "postgres_seq"},
        "folded_states": {},
        "open_rounds": {},
        "reminders": [],
        "proactive_refs": [],
        "tail_ts": TS3,
    }
    with pytest.raises(ValueError):
        state_store.validate_snapshot(old_snapshot)
    # 写盘旧快照后 read_snapshot 返回 None（recover 随之全量重放，安全重建）
    old_path = state_store.snapshot_path(data_root)
    old_path.parent.mkdir(parents=True, exist_ok=True)
    old_path.write_text(json.dumps(old_snapshot), encoding="utf-8")
    assert state_store.read_snapshot(data_root) is None

def test_replay_pairs_assistant_by_turn_ref_and_keeps_dangling_u2(data_root, make_event):
    """单锁并发 U1,U2,A1(A1 是 U1 的回复)：按 turn_ref 精确关闭 U1，U2 仍悬空。"""
    events = [
        make_event("evt_u1", "message", "timeline", TS1, role="user", content="问题一", channel="web"),
        make_event("evt_u2", "message", "timeline", TS2, role="user", content="问题二", channel="web"),
        make_event(
            "evt_a1", "message", "timeline", TS3, role="assistant", content="回答一",
            model="m", channel="web", turn_ref="evt_u1",
        ),
    ]
    asyncio.run(_append_all(data_root, events))

    scan = scan_replay(data_root)

    assert [event.event_id for _pos, event in scan.open_rounds] == ["evt_u2"]
    assert [event.event_id for _pos, event in scan.dangling] == ["evt_u2"]


def test_replay_fifo_fallback_for_legacy_assistant_without_turn_ref(data_root, make_event):
    """缺失 turn_ref 的旧 assistant 回退 FIFO 关闭最旧未决轮，不是 LIFO。"""
    events = [
        make_event("evt_old_u1", "message", "ses_old", TS1, role="user", content="旧一", channel="web"),
        make_event("evt_old_u2", "message", "ses_old", TS2, role="user", content="旧二", channel="web"),
        make_event("evt_old_a1", "message", "ses_old", TS3, role="assistant", content="旧答一", model="m", channel="web"),
    ]
    asyncio.run(_append_all(data_root, events))

    scan = scan_replay(data_root)

    assert [event.event_id for _pos, event in scan.open_rounds] == ["evt_old_u2"]
    assert [event.event_id for _pos, event in scan.dangling] == ["evt_old_u2"]


def test_replay_ignores_task_and_proactive_user_markers_as_open_rounds(data_root, make_event):
    """带 task_ref/proactive 的合成 user 不开启未决轮，也不被普通 assistant 关闭。"""
    events = [
        make_event("evt_task_u", "message", None, TS1, role="user", content="", channel="web", task_ref="tsk_1"),
        make_event("evt_user", "message", "timeline", TS2, role="user", content="真正提问", channel="web"),
        make_event(
            "evt_task_a", "message", None, TS3, role="assistant", content="任务回复",
            model="m", channel="web", task_ref="tsk_1", turn_ref="evt_task_u",
        ),
    ]
    asyncio.run(_append_all(data_root, events))

    scan = scan_replay(data_root)

    assert [event.event_id for _pos, event in scan.open_rounds] == ["evt_user"]
    assert [event.event_id for _pos, event in scan.dangling] == ["evt_user"]
