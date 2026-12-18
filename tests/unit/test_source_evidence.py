"""source_evidence.read_source：灵魂提炼按引用取回原文，受限、缺失和越界引用失败关闭。"""

from __future__ import annotations

import asyncio

import pytest

from src.events import new_event
from src.storage import governance as durable
from tests._memory_event_store import MemoryEventStore
from src.storage.source_evidence import read_source


def _append(root, *events) -> None:
    writer = MemoryEventStore(root)

    async def run():
        for event in events:
            await writer.append(event)

    asyncio.run(run())


def _message(content: str):
    return new_event("message", "ses_a", role="user", content=content, channel="web")


def test_event_reference_returns_the_exact_slice_or_the_whole_content(tmp_path):
    event = _message("今天去了公园散步")
    _append(tmp_path, event)

    assert read_source(tmp_path, {"kind": "event", "event_id": event.event_id,
                                  "start": 2, "end": 5}) == "去了公"
    assert read_source(tmp_path, {"kind": "event", "event_id": event.event_id}) == "今天去了公园散步"


def test_only_successful_tool_results_and_messages_can_be_cited(tmp_path):
    ok = new_event("tool_result", "ses_a", call_id="call_ok", ok=True, result="查询结果")
    failed = new_event("tool_result", "ses_a", call_id="call_bad", ok=False, result="报错信息")
    _append(tmp_path, ok, failed)

    assert read_source(tmp_path, {"kind": "event", "event_id": ok.event_id}) == "查询结果"
    with pytest.raises(ValueError, match="invalid_source"):
        read_source(tmp_path, {"kind": "event", "event_id": failed.event_id})


def test_restricted_and_missing_events_are_unreadable(tmp_path):
    event = _message("受限内容")
    _append(tmp_path, event)
    durable.write_state(tmp_path, "source_restrictions", {"event_ids": [event.event_id]})

    with pytest.raises(durable.StateUnreadable, match="restricted_source"):
        read_source(tmp_path, {"kind": "event", "event_id": event.event_id})
    with pytest.raises(durable.StateUnreadable, match="missing_snapshot"):
        read_source(tmp_path, {"kind": "event", "event_id": "evt_" + "0" * 32})


@pytest.mark.parametrize("make_ref", [
    lambda event_id: "not-a-dict",
    lambda event_id: {"kind": "memory", "mem_id": "mem_gone"},
    lambda event_id: {"kind": "event", "event_id": event_id, "start": 1},
    lambda event_id: {"kind": "event", "event_id": event_id, "start": 2, "end": 99},
    lambda event_id: {"kind": "event", "event_id": event_id, "start": 3, "end": 3},
    lambda event_id: {"kind": "event", "event_id": event_id, "start": True, "end": 2},
    lambda event_id: {"kind": "diary", "source_path": "2026-01.md", "source_version": "v1",
                      "coordinate_system": "other"},
], ids=["not-a-dict", "retired-memory-kind", "half-open-range", "past-the-end",
        "empty-range", "bool-offset", "diary-coordinate-system"])
def test_invalid_references_are_rejected(tmp_path, make_ref):
    event = _message("今天去了公园")
    _append(tmp_path, event)

    with pytest.raises(ValueError, match="invalid_source"):
        read_source(tmp_path, make_ref(event.event_id))
