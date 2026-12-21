"""kernel 拆层单测（A5）：三层各自可独立构造、行为与拆分前一致。

覆盖：
- ChannelSink：锚点账 + 集中回执的四道门（无锚点/未送达/非 kernel 模式不落）；
- ProactivePublisher：主动消息唯一落账面（payload 形状、锚点、折叠、广播）；
- TaskRing：task_decision 幂等键与迟到补发判定；
- DeliveryRing：present/suppress/回待交付三态；
- 结构约束：kernel.py 不再持有主动消息生产者。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from src.common.timeutil import SHANGHAI
from src.events import new_event
from src.kernel.channel_sink import ChannelSink
from src.kernel.delivery import DeliveryRing, without_task_ref
from src.kernel.proactive_ring import ProactivePublisher
from src.kernel.task_ring import TaskRing


class MemoryStorage:
    def __init__(self):
        self.events = []

    async def append(self, event):
        self.events.append(event)


class RecordingRenderer:
    def __init__(self):
        self.chunks = []

    def render(self, chunk):
        self.chunks.append(chunk)


# ---------------------------------------------------------------- ChannelSink


def test_receipt_requires_delivery_anchor_and_kernel_mode():
    async def scenario():
        storage = MemoryStorage()
        sink = ChannelSink(storage, RecordingRenderer())
        # 未注册渠道：无回执
        await sink.emit_kernel_receipt("web", "ses", True)
        # 未送达：无回执（即便有锚点）
        sink.set_anchor("ses", "evt_anchor")
        await sink.emit_kernel_receipt("web", "ses", False)
        return storage, sink

    storage, sink = asyncio.run(scenario())

    assert storage.events == []
    assert sink.anchor("ses") == "evt_anchor"
    assert sink.receipt_mode("web") == "kernel"  # 能力表声明；未注册渠道仍不落回执


def test_receipt_written_with_round_anchor():
    async def scenario():
        storage = MemoryStorage()
        sink = ChannelSink(storage, RecordingRenderer())
        sink.registry["web"] = SimpleNamespace(render=lambda _chunk: None)
        sink.set_anchor("ses", "evt_round")
        await sink.emit_kernel_receipt("web", "ses", True)
        return storage

    storage = asyncio.run(scenario())

    assert [item.type for item in storage.events] == ["delivery"]
    assert storage.events[0].payload == {
        "message_id": "evt_round", "channel": "web", "card_id": "",
    }


def test_missing_default_renderer_and_legacy_terminal_channel_do_not_break_delivery():
    """未启用 web 感官（无缺省 renderer、注册表为空）与历史 terminal 事件都能静默处理。"""
    async def scenario():
        storage = MemoryStorage()
        sink = ChannelSink(storage, None)
        chunk = SimpleNamespace(delta="历史消息")
        await sink.render_via(None, chunk)  # 无消费者、无缺省 renderer：静默丢弃
        await sink.flush_via(None, "ses_legacy")
        # 历史事件里的 channel="terminal"：未注册渠道不崩溃、不落回执
        await sink.emit_kernel_receipt("terminal", "ses_legacy", True)
        publisher = ProactivePublisher(storage, sink)
        await publisher.publish("记得喝水", model="fake-chat")
        return storage

    storage = asyncio.run(scenario())
    assert [item.type for item in storage.events] == ["message"]
    assert storage.events[0].payload["channel"] == "web"


# ---------------------------------------------------------------- Publisher


def test_publisher_is_the_only_proactive_message_writer():
    async def scenario():
        storage = MemoryStorage()
        sink = ChannelSink(storage, RecordingRenderer())
        publisher = ProactivePublisher(storage, sink)
        event = await publisher.publish(
            "记得喝水", model="fake-chat", extra={"intention_ref": "int_1"})
        return storage, sink, publisher, event

    storage, sink, publisher, event = asyncio.run(scenario())

    assert [item.type for item in storage.events] == ["message"]
    assert event.session_id is None
    assert event.payload == {
        "role": "assistant",
        "content": "记得喝水",
        "model": "fake-chat",
        "channel": "web",
        "proactive": True,
        "intention_ref": "int_1",
    }
    assert sink.anchor(None) == event.event_id
    assert [message.role for message in publisher.fold.messages] == ["assistant"]


def test_kernel_source_no_longer_writes_proactive_messages():
    root = Path(__file__).resolve().parents[2]
    source = (root / "src/kernel/kernel.py").read_text(encoding="utf-8")
    assert '"proactive": True' not in source
    assert 'new_event("message", None' not in source
    ring_source = (root / "src/kernel/proactive_ring.py").read_text(encoding="utf-8")
    assert ring_source.count('"proactive": True') == 1


# ---------------------------------------------------------------- TaskRing


def _task_ring():
    return TaskRing(
        storage=None, builder=None, main_tools=None, publisher=None,
        intention_view_getter=lambda: None,
        chat_llm_getter=lambda: None,
        task_llm_getter=lambda: None,
        refresh_view=lambda: None,
    )


def _reminder(fire_at, ref=None):
    payload = {"fire_at": fire_at.isoformat(), "text": "提醒", "context": ""}
    if ref:
        payload["intention_ref"] = ref
    return new_event("reminder", None, **payload)


def test_task_ring_dangling_reminders_respects_expiry_and_decision_keys():
    now = datetime.now(SHANGHAI)
    ring = _task_ring()
    expired = _reminder(now - timedelta(minutes=5), ref="int_late")
    future = _reminder(now + timedelta(minutes=5))
    decided = _reminder(now - timedelta(minutes=5), ref="int_done")
    ring._decision_keys.add(("int_done", decided.payload["fire_at"]))

    late = ring.dangling_reminders(
        [(0, expired), (1, future), (2, decided)], [],
    )

    assert [event.event_id for event in late] == [expired.event_id]
    assert late[0].payload["late"] is True


def test_task_ring_dangling_reminders_skips_already_consumed_ref():
    now = datetime.now(SHANGHAI)
    ring = _task_ring()
    reminder = _reminder(now - timedelta(minutes=5), ref="int_sent")
    late = ring.dangling_reminders([(5, reminder)], [(9, "int_sent")])
    assert late == []


# ---------------------------------------------------------------- DeliveryRing


class FakeTaskService:
    def __init__(self):
        self.transitions = []
        self.resets = []
        self.records = {}

    def get(self, task_id):
        return self.records.get(task_id)

    async def transition(self, task_id, state, **changes):
        self.transitions.append((task_id, state, changes))
        record = SimpleNamespace(
            task_id=task_id, state=state,
            delivery_state=changes.get("delivery_state", "pending"),
            result_ref=changes.get("result_ref"), session_id="ses",
            terminal=True,
        )
        self.records[task_id] = record
        return record

    def reset_delivery(self, task_id):
        self.resets.append(task_id)


def _delivery_ring(service):
    import asyncio as _asyncio
    from src.projections.folded import FoldedSession

    return DeliveryRing(
        storage=None, builder=None, dialogue_tools=None,
        sink=ChannelSink(MemoryStorage(), RecordingRenderer()),
        folded_session=FoldedSession("timeline"), lock=_asyncio.Lock(),
        history_view=lambda session: session,
        guard_scan_chunks=None, guard_scan_tool_result=None,
        llm_getter=lambda: None, service_getter=lambda: service,
    )


def _resolve_events(task_id, decision):
    call = new_event(
        "tool_call", "ses", call_id="call_resolve", tool_name="resolve_delivery",
        args={"task_id": task_id, "decision": decision},
    )
    result = new_event(
        "tool_result", "ses", call_id="call_resolve", ok=True,
        result=json.dumps({"task_id": task_id, "decision": decision}),
    )
    return [call, result]


def test_delivery_settle_present_marks_delivered_with_reply_anchor():
    async def scenario():
        service = FakeTaskService()
        record = SimpleNamespace(task_id="task_1", state="succeeded")
        service.records["task_1"] = record
        reply = new_event(
            "message", "ses", role="assistant", content="结果如下", channel="web",
        )
        ring = _delivery_ring(service)
        await ring.settle_deliveries(
            [record], _resolve_events("task_1", "present"), reply, completed=True,
        )
        return service, reply

    service, reply = asyncio.run(scenario())

    assert len(service.transitions) == 1
    task_id, state, changes = service.transitions[0]
    assert (task_id, state) == ("task_1", "succeeded")
    assert changes["delivery_state"] == "delivered"
    assert changes["result_ref"] == reply.event_id
    assert service.resets == []


def test_delivery_settle_suppress_and_reset_pending():
    async def scenario():
        service = FakeTaskService()
        suppressed = SimpleNamespace(task_id="task_s", state="succeeded")
        pending = SimpleNamespace(task_id="task_p", state="succeeded")
        service.records.update({"task_s": suppressed, "task_p": pending})
        ring = _delivery_ring(service)
        await ring.settle_deliveries(
            [suppressed, pending], _resolve_events("task_s", "suppress"),
            None, completed=True,
        )
        return service

    service = asyncio.run(scenario())

    assert service.transitions[0][0] == "task_s"
    assert service.transitions[0][2]["delivery_state"] == "suppressed"
    assert service.resets == ["task_p"]


def test_without_task_ref_keeps_original_event_untouched():
    event = new_event(
        "tool_call", "ses", call_id="call_1", tool_name="x", args={},
        task_ref="task_1",
    )
    view = without_task_ref(event)
    assert "task_ref" not in view.payload
    assert event.payload["task_ref"] == "task_1"
    assert without_task_ref(view) is view
