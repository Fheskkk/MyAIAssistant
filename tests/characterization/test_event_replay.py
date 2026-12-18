"""事件重放基线 characterization 测试。

冻结的行为：
- 事件 JSON 序列化/反序列化字节稳定，content_hash 只覆盖六字段 envelope；
- ReplayScanner 的完成轮折叠与悬空轮判定。
"""

from __future__ import annotations

import asyncio
import json
from datetime import date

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

    session_a = scan.folded_states["ses_a"]
    assert [m.kind for m in session_a.messages] == ["message", "tool", "message"]
    assert "intention_create" in session_a.messages[1].content
    assert "已记录" in session_a.messages[1].content

    session_b = scan.folded_states["ses_b"]
    assert [m.kind for m in session_b.messages] == ["message"]
    assert "call_1" in session_b.tool_pairs  # 工具配对是流级事实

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
