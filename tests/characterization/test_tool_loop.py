"""Agent 工具循环基线（内核级，外部依赖全部替身）。

冻结的行为：主对话即使收到实际工具调用，也只经过对话控制边界拒绝，
不触达实际执行器、不追加第二轮模型调用；通用实际工具循环由 AgentRunner
任务执行测试覆盖。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.events import new_event, validate_payload
from src.kernel.kernel import Kernel


class FakeStorage:
    def __init__(self, root):
        self.root = root
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


class FakeTools:
    def __init__(self, storage):
        self.storage = storage
        self.executed = []

    def prepare_args(self, tool_name, args):
        return dict(args)

    async def execute(self, *, call_id, tool_name, args, session_id, turn_ref,
                      execution_ref=None):
        self.executed.append((tool_name, dict(args)))
        result = new_event(
            "tool_result",
            session_id,
            call_id=call_id,
            ok=True,
            result="已记录",
            turn_ref=turn_ref,
        )
        await self.storage.append(result)
        return result


class FakeLLM:
    model = "fake-chat"

    def __init__(self):
        self.contexts = []
        self._turn = 0

    async def chat(self, ctx):
        self.contexts.append(ctx)
        self._turn += 1
        if self._turn == 1:
            yield SimpleNamespace(
                delta="",
                call=SimpleNamespace(
                    tool_name="fake_tool",
                    call_id="call_fixed",
                    args={"title": "买牛奶"},
                ),
            )
            return
        yield SimpleNamespace(delta="已经记下", call=None)


class FakeBuilder:
    def __init__(self):
        self.builds = []

    def build(self, session, event, with_current=True):
        self.builds.append(
            {"session": session, "with_current": with_current, "messages": list(session.messages)}
        )
        return SimpleNamespace(
            system="system",
            history=list(session.messages),
            injected=[],
            tools=[],
            current=event if with_current else None,
            current_parts=None,
        )


def test_kernel_never_executes_actual_tools_in_dialogue(data_root):
    async def scenario():
        storage = FakeStorage(data_root)
        llm = FakeLLM()
        builder = FakeBuilder()
        tools = FakeTools(storage)
        kernel = Kernel(storage, asyncio.Queue(), llm, builder, None, tools=tools)
        user = new_event("message", "ses_tool", role="user", content="记一下买牛奶", channel="web")
        chunks = [chunk async for chunk in kernel._handle_message_body(user)]
        return storage, llm, builder, tools, user, chunks

    storage, llm, builder, tools, user, chunks = asyncio.run(scenario())

    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]
    call_event, result_event = storage.events
    assert call_event.payload["call_id"] == "call_fixed"
    assert call_event.payload["tool_name"] == "fake_tool"
    assert call_event.payload["turn_ref"] == user.event_id
    assert result_event.payload["ok"] is False
    assert tools.executed == []
    assert "".join(getattr(c, "delta", "") for c in chunks) == ""
    assert len(llm.contexts) == 1
    assert [build["with_current"] for build in builder.builds] == [True]
    assert builder.builds[0]["messages"] == []


def test_normalize_args_accepts_wire_json_strings():
    assert Kernel._normalize_args(SimpleNamespace(args='{"title": "x"}')) == {"title": "x"}
    assert Kernel._normalize_args(SimpleNamespace(arguments="{oops")) == {"_raw": "{oops"}
    assert Kernel._normalize_args(SimpleNamespace(args=["not", "a", "dict"])) == {}
