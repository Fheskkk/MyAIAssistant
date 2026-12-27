"""kernel 拆层事件序列基线（A5）。

冻结的行为（拆分前后必须逐字一致）：
- 对话轮：tool_call → tool_result → assistant message；
- 受限任务执行环（定时 LLM 任务，scheduled_task_created 触发，
  006-scheduled-task-decouple）：tool_call → tool_result → message(proactive) →
  task_decision，幂等键 = (intention_ref, fire_at)，字段名延续沿用
  （定时任务场景下存 task_id）；
- 直通提醒：message(proactive=True)，session_id=None（系统级会话）；
- 崩溃恢复：过期未消费提醒原样重入队 + late=True 标注。

全部使用合成数据与 tmp_path，不读真实 data、不联网。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

from src.common.timeutil import SHANGHAI
from src.events import new_event, validate_payload
from src.kernel.kernel import Kernel
from src.projections.intention_view import IntentionView
from src.projections.scheduled_task_view import ScheduledTaskView
from src.storage.reader import iter_events
from tests._memory_event_store import MemoryEventStore


# ---------------------------------------------------------------- 测试替身


class FakeTools:
    """工具边界替身：每次调用落一条 tool_result（与真实执行器同序）。"""

    def __init__(self, storage):
        self.storage = storage
        self.executed = []

    def prepare_args(self, _name, args):
        return dict(args)

    async def execute(self, *, call_id, tool_name, args, session_id, turn_ref=None,
                      execution_ref=None):
        self.executed.append(tool_name)
        result = new_event(
            "tool_result", session_id, call_id=call_id, ok=True, result="ok",
            turn_ref=turn_ref,
        )
        await self.storage.append(result)
        return result


class FakeBuilder:
    """上下文组装替身：只提供 runner 需要的最小面。"""

    def build(self, session, event, with_current=True):
        return SimpleNamespace(
            system="system",
            history=list(session.messages),
            injected=[],
            tools=[],
            current=event if with_current else None,
            current_parts=None,
        )


class RecordingRenderer:
    def __init__(self):
        self.chunks = []

    def render(self, chunk):
        self.chunks.append(chunk)


def _delta(text):
    return SimpleNamespace(delta=text, call=None)


def _call(name, call_id):
    return SimpleNamespace(
        delta="", call=SimpleNamespace(tool_name=name, call_id=call_id, args={}),
    )


class ScriptLLM:
    """按脚本逐轮产出，并记录审查调用。"""

    model = "fake-chat"

    def __init__(self, script, *, reply="好的", should_act=True):
        self.script = list(script)
        self.calls = 0
        self.reviews = 0
        self.reply = reply
        self.should_act = should_act

    async def chat(self, ctx):
        index = min(self.calls, len(self.script) - 1)
        step = self.script[index]
        self.calls += 1
        for chunk in step:
            yield chunk

    async def review(self, _ctx):
        self.reviews += 1
        return SimpleNamespace(should_act=self.should_act, reply=self.reply)


def _kernel(data_root, writer, chat_llm, *, task_llm=None, view=None,
            scheduled_task_view=None):
    storage_tools = FakeTools(writer)
    return Kernel(
        writer, asyncio.Queue(), chat_llm, FakeBuilder(), RecordingRenderer(),
        tools=storage_tools, dialogue_tools=storage_tools,
        intention_view=view, scheduled_task_view=scheduled_task_view,
        task_llm=task_llm,
    )


def _types(root):
    return [event.type for event in iter_events(root)]


# ---------------------------------------------------------------- 对话轮


def test_dialogue_turn_keeps_tool_pair_then_reply(data_root):
    async def scenario():
        writer = MemoryEventStore(data_root)
        llm = ScriptLLM([[_call("knowledge_search", "call_seq")], [_delta("答案")]])
        kernel = _kernel(data_root, writer, llm)
        event = new_event(
            "message", "ses_seq", role="user", content="查一下", channel="web",
        )
        chunks = [chunk async for chunk in kernel.handle_message(event)]
        return kernel, event, chunks

    kernel, event, chunks = asyncio.run(scenario())

    events = list(iter_events(data_root))
    assert [item.type for item in events] == [
        "turn_execution", "tool_call", "tool_result", "message", "turn_execution",
    ]
    started, call_event, result_event, reply, finished = events
    assert started.payload["state"] == "started"
    assert finished.payload["state"] == "completed"
    assert call_event.payload["call_id"] == "call_seq"
    assert call_event.payload["tool_name"] == "knowledge_search"
    assert call_event.payload["turn_ref"] == event.event_id
    assert result_event.payload["call_id"] == "call_seq"
    assert reply.payload["role"] == "assistant"
    assert reply.payload["content"] == "答案"
    assert "incomplete" not in reply.payload
    assert "".join(getattr(chunk, "delta", "") for chunk in chunks) == "答案"
    # 折叠态与事件流同序：user → tool → assistant
    folded_session = kernel._folded
    assert [message.kind for message in folded_session.messages] == [
        "message", "tool", "message",
    ]
    assert folded_session.messages[0].role == "user"
    assert folded_session.messages[2].role == "assistant"


# ---------------------------------------------------------------- 任务执行环


def _seed_scheduled_task(data_root, *, ref="sch_seq", title="喝水提醒"):
    """定时 LLM 任务用独立事件族（scheduled_task_created），不再借道
    intention_created + exec_mode=llm（006-scheduled-task-decouple）。"""
    writer = MemoryEventStore(data_root)
    intention_view = IntentionView(data_root / "intention.json")
    view = ScheduledTaskView(data_root / "scheduled_tasks.json")
    now = datetime.now(SHANGHAI).replace(microsecond=0)
    fire_at = now - timedelta(minutes=5)
    seed = new_event(
        "scheduled_task_created", None,
        task_id=ref, title=title,
        due_at=fire_at.isoformat(), instruction="提醒我喝水",
    )
    return writer, intention_view, view, seed, fire_at


def test_task_ring_event_sequence_and_idempotency_key(data_root):
    async def scenario():
        writer, intention_view, view, seed, fire_at = _seed_scheduled_task(data_root)
        await writer.append(seed)
        intention_view.rebuild(data_root)
        view.rebuild(data_root)
        chat = ScriptLLM([[_delta("不该用这个")]])
        task = ScriptLLM([
            [_call("intention_list", "call_task_seq")],
            [_delta("该喝水了")],
        ])
        kernel = _kernel(data_root, writer, chat, task_llm=task,
                         view=intention_view, scheduled_task_view=view)
        reminder = new_event(
            "reminder", None,
            fire_at=fire_at.isoformat(), text="喝水提醒", context="",
            intention_ref="sch_seq",
        )
        await kernel.handle_proactive(reminder)
        return kernel

    asyncio.run(scenario())

    events = list(iter_events(data_root))
    assert [item.type for item in events] == [
        "scheduled_task_created", "tool_call", "tool_result", "message", "task_decision",
    ]
    message = events[3]
    decision = events[4]
    assert message.payload["proactive"] is True
    assert message.payload["content"] == "该喝水了"
    assert message.payload["intention_ref"] == "sch_seq"
    assert message.session_id is None
    assert decision.payload["verdict"] == "message"
    assert decision.payload["rounds_used"] == 2
    assert decision.payload["result_ref"] == message.event_id
    assert (decision.payload["intention_ref"], decision.payload["fire_at"]) == (
        "sch_seq", events[0].payload["due_at"],
    )


def test_task_ring_duplicate_trigger_does_not_double_send(data_root):
    async def scenario():
        writer, intention_view, view, seed, fire_at = _seed_scheduled_task(data_root)
        await writer.append(seed)
        intention_view.rebuild(data_root)
        view.rebuild(data_root)
        task = ScriptLLM([[_delta("该喝水了")]])
        kernel = _kernel(data_root, writer, ScriptLLM([[_delta("x")]]),
                         task_llm=task, view=intention_view, scheduled_task_view=view)
        reminder = new_event(
            "reminder", None, fire_at=fire_at.isoformat(), text="喝水提醒",
            context="", intention_ref="sch_seq",
        )
        await kernel.handle_proactive(reminder)
        await kernel.handle_proactive(reminder)
        return task

    task = asyncio.run(scenario())

    events = list(iter_events(data_root))
    assert task.calls == 1  # 第二次幂等短路，零新模型调用
    assert [item.type for item in events].count("task_decision") == 1
    assert [item.type for item in events].count("message") == 1


# ---------------------------------------------------------------- 直通提醒


def test_direct_reminder_emits_single_proactive_message(data_root):
    async def scenario():
        writer = MemoryEventStore(data_root)
        chat = ScriptLLM([[_delta("x")]], reply="记得喝水", should_act=True)
        kernel = _kernel(data_root, writer, chat)
        reminder = new_event(
            "reminder", None,
            fire_at=(datetime.now(SHANGHAI) - timedelta(minutes=1)).isoformat(),
            text="喝水提醒", context="",
        )
        await kernel.handle_proactive(reminder)
        return chat

    chat = asyncio.run(scenario())

    events = list(iter_events(data_root))
    assert [item.type for item in events] == ["message"]
    message = events[0]
    assert message.session_id is None
    assert message.payload["proactive"] is True
    assert message.payload["content"] == "记得喝水"
    assert chat.reviews == 1


def test_direct_reminder_refusal_stays_silent(data_root):
    async def scenario():
        writer = MemoryEventStore(data_root)
        chat = ScriptLLM([[_delta("x")]], should_act=False)
        kernel = _kernel(data_root, writer, chat)
        reminder = new_event(
            "reminder", None,
            fire_at=(datetime.now(SHANGHAI) - timedelta(minutes=1)).isoformat(),
            text="喝水提醒", context="",
        )
        await kernel.handle_proactive(reminder)

    asyncio.run(scenario())

    assert list(iter_events(data_root)) == []


# ---------------------------------------------------------------- 崩溃恢复


def test_recover_requeues_late_reminder_with_late_mark(data_root):
    async def scenario():
        writer = MemoryEventStore(data_root)
        reminder = new_event(
            "reminder", None,
            fire_at=(datetime.now(SHANGHAI) - timedelta(hours=2)).isoformat(),
            text="迟到提醒", context="",
        )
        await writer.append(reminder)
        queue = asyncio.Queue()
        kernel = Kernel(
            writer, queue, ScriptLLM([[_delta("x")]]), FakeBuilder(), RecordingRenderer(),
            tools=FakeTools(writer), dialogue_tools=FakeTools(writer),
        )
        await kernel.recover()
        requeued = queue.get_nowait()
        return reminder, requeued

    reminder, requeued = asyncio.run(scenario())

    assert requeued.event_id == reminder.event_id
    assert requeued.payload["late"] is True
    assert requeued.payload["text"] == "迟到提醒"


def test_validate_payload_accepts_proactive_message_shape():
    validate_payload("message", {
        "role": "assistant", "content": "记得喝水", "model": "fake-chat",
        "channel": "web", "proactive": True,
    })
