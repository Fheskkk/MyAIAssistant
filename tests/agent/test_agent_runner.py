"""AgentRunner 抽取与运行读模型（无 Docker；合成输入，不读信箱/事件存储）。

冻结的行为：
- 合成 user 事件直接驱动 runner：context → model → tool → observation →
  terminal；只经 storage.append 写 tool_call/tool_result/assistant；
- 工具轮按流序落账、预算上限、强制收尾兜底与既有内核循环一致；
- 停止请求：流式中止不留 assistant；工具执行中停止等工具结果落账后收口，
  不重复工具效果；
- Kernel 运行读模型：completed/cancelled 轮幂等（不重复回复）；重启时
  tool_result 之后无 assistant 的轮可续跑而不重复工具执行；无工具结果的
  started 轮机械标记 failed；回复已落账而终态事件没来得及写的轮（崩溃窗口）
  按回复补写终态，未完成回复收口为 failed/stream_interrupted，不重入队。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.events import new_event, validate_payload
from src.kernel.agent_runner import (
    AgentRunner,
    RunHandle,
    RunHooks,
    TOOL_CAP_FALLBACK_NOTICE,
    TOOL_CAP_FALLBACK_TEXT,
    TOOL_CAP_HINT,
    MAX_TOOL_CALLS_PER_TURN,
    TaskWatchdogError,
    tool_cap_fallback_text,
    tool_cap_hint,
)
from src.kernel.kernel import Kernel
from tests._memory_event_store import MemoryEventStore
from src.storage.reader import iter_events
from src.storage.runs import InMemoryRunStore, derive_run_views


# ---------------------------------------------------------------- 测试替身


class MemoryStorage:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path("/nonexistent/agent-runner")
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


class ScriptLLM:
    """按脚本逐轮产出 chunk 列表；model 名参与 assistant 落账断言。"""

    model = "fake-chat"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def chat(self, _ctx):
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        for chunk in self.script[index]:
            yield chunk


class RecordingLLM(ScriptLLM):
    """在 ScriptLLM 之上记录每轮收到的 system 段（断言工具上限提示的注入落点与次数）。"""

    def __init__(self, script):
        super().__init__(script)
        self.systems = []

    async def chat(self, ctx):
        self.systems.append(ctx.system)
        async for chunk in super().chat(ctx):
            yield chunk


class FlakyLLM:
    """脚本项（或项内元素）是异常实例 = 该处抛出：整项是异常即零产出失败，
    出现在 delta 之后即流式中断。"""

    model = "fake-chat"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def chat(self, _ctx):
        item = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        for chunk in item:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


class BlockingLLM:
    """首个 delta 之后阻塞，用于流式停止测试。"""

    model = "fake-chat"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, _ctx):
        yield SimpleNamespace(delta="部分", call=None)
        self.started.set()
        await self.release.wait()
        yield SimpleNamespace(delta="后文", call=None)


class FakeTools:
    def __init__(self, storage, *, result_text="已记录", block=None):
        self.storage = storage
        self.result_text = result_text
        self.executed = []
        self.block = block
        self.entered = asyncio.Event()

    def prepare_args(self, _name, args):
        return dict(args)

    async def execute(self, *, call_id, tool_name, args, session_id, turn_ref,
                      execution_ref=None):
        self.executed.append((tool_name, dict(args)))
        self.entered.set()
        if self.block is not None:
            await self.block.wait()
        result = new_event(
            "tool_result", session_id, call_id=call_id, ok=True,
            result=self.result_text, turn_ref=turn_ref,
            execution_ref=execution_ref,
        )
        await self.storage.append(result)
        return result


class CountingBuilder:
    def __init__(self):
        self.builds = []

    def build(self, session, event, with_current=True):
        self.builds.append({"with_current": with_current,
                            "messages": list(session.messages)})
        return SimpleNamespace(
            system="system", history=list(session.messages), injected=[],
            tools=[], current=event if with_current else None,
            current_parts=None,
        )


def _call(name="fake_tool", call_id="call_fixed", args=None):
    return SimpleNamespace(
        delta="",
        call=SimpleNamespace(
            tool_name=name, call_id=call_id,
            args=args if args is not None else {"title": "买牛奶"},
        ),
    )


def _delta(text):
    return SimpleNamespace(delta=text, call=None)


def _ctx_factory(seen=None):
    def factory(tool_events):
        if seen is not None:
            seen.append(list(tool_events))
        return SimpleNamespace(
            system="system", history=[], injected=[], tools=[],
            current=None, current_parts=None,
        )
    return factory


def _runner(storage, llm, tools, *, budget=MAX_TOOL_CALLS_PER_TURN,
            context_factory=None, prior_tool_events=None, handle=None,
            prepare_context=None, transform_chunk=None, on_tool_round=None,
            accumulate_rounds=False):
    return AgentRunner(
        storage, llm, CountingBuilder(), tools,
        budget=budget,
        handle=handle,
        context_factory=context_factory or _ctx_factory(),
        prior_tool_events=prior_tool_events,
        prepare_context=prepare_context,
        transform_chunk=transform_chunk,
        on_tool_round=on_tool_round,
        accumulate_rounds=accumulate_rounds,
    )


async def _drain(runner, user):
    return [chunk async for chunk in runner.run(user)]


# ---------------------------------------------------------------- runner 纯面


def test_dialogue_control_call_finishes_in_same_model_turn():
    async def scenario():
        storage = MemoryStorage()
        llm = ScriptLLM([[
            _delta("结果回来后我再告诉你"),
            _call(name="dispatch_task", args={"instruction": "查资料"}),
        ]])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(),
            stop_after_tools=True, allow_silent=True,
        )
        user = new_event("message", "ses_relay", role="user", content="查一下", channel="web")
        chunks = await _drain(runner, user)
        return storage, llm, runner, chunks

    storage, llm, runner, chunks = asyncio.run(scenario())

    assert llm.calls == 1
    assert "".join(chunk.delta for chunk in chunks if chunk.delta) == "结果回来后我再告诉你"
    assert [event.type for event in storage.events] == ["tool_call", "tool_result", "message"]
    assert storage.events[-1].payload["content"] == "结果回来后我再告诉你"


def test_mixed_accounting_and_non_continue_tool_still_stops_after_the_tool_round():
    async def scenario():
        storage = MemoryStorage()
        llm = ScriptLLM([
            [_call(name="accounting_get_stats", args={"start": "2026-12-01", "end": "2026-12-31"}),
             _call(name="web_search", call_id="call_web", args={"query": "天气"})],
            [_delta("不应执行")],
        ])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(), stop_after_tools=True,
            continue_tool_names={"accounting_get_stats"}, allow_silent=True,
        )
        user = new_event("message", "ses_mixed", role="user", content="查账和天气", channel="web")
        await _drain(runner, user)
        return storage, llm

    storage, llm = asyncio.run(scenario())
    assert llm.calls == 1
    assert [event.type for event in storage.events] == [
        "tool_call", "tool_result", "tool_call", "tool_result"]


def test_dialogue_control_call_without_text_is_explicit_silence():
    async def scenario():
        storage = MemoryStorage()
        llm = ScriptLLM([[_call(name="dispatch_task", args={"instruction": "查资料"})]])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(),
            stop_after_tools=True, allow_silent=True,
        )
        user = new_event("message", "ses_relay", role="user", content="查一下", channel="web")
        await _drain(runner, user)
        return storage, runner

    storage, runner = asyncio.run(scenario())

    assert runner.result.state == "completed"
    assert runner.result.reason == "model_silent"
    assert runner.handle.silent is True
    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]
    assert not any(event.type == "message" and event.payload.get("role") == "assistant"
                   for event in storage.events)


def test_synthetic_run_needs_no_mailbox_or_event_store(data_root):
    """合成输入直跑：不读 mailbox、不扫描事件存储（storage.root 不存在）。"""
    async def scenario():
        storage = MemoryStorage(root=Path("/definitely/not/a/data/root"))
        runner = _runner(storage, ScriptLLM([[_delta("你好")]]), FakeTools(storage))
        user = new_event("message", "ses_agent", role="user", content="你好", channel="web")
        chunks = await _drain(runner, user)
        return storage, runner, chunks

    storage, runner, chunks = asyncio.run(scenario())

    assert "".join(chunk.delta for chunk in chunks) == "你好"
    assert runner.result.state == "completed"
    assert [event.type for event in storage.events] == ["message"]
    assert storage.events[0].payload["role"] == "assistant"
    assert storage.events[0].payload["turn_ref"] == runner.handle.turn_ref


def test_repeated_action_fingerprint_is_stopped_by_program():
    async def scenario():
        storage = MemoryStorage()
        llm = ScriptLLM([[_call()], [_call()]])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(), repeat_limit=2,
        )
        user = new_event("message", "ses_watchdog", role="user", content="循环", channel="web")
        await _drain(runner, user)

    with pytest.raises(TaskWatchdogError, match="重复"):
        asyncio.run(scenario())


def test_single_step_timeout_is_stopped_by_program():
    async def scenario():
        storage = MemoryStorage()
        llm = BlockingLLM()
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(), step_timeout_s=0.01,
        )
        user = new_event("message", "ses_watchdog", role="user", content="等待", channel="web")
        await _drain(runner, user)

    with pytest.raises(TaskWatchdogError, match="单步"):
        asyncio.run(scenario())


def test_tool_timeout_keeps_failed_step_and_pairs_result():
    async def scenario():
        storage = MemoryStorage()
        runner = AgentRunner(
            storage, ScriptLLM([[_call()]]), CountingBuilder(),
            FakeTools(storage, block=asyncio.Event()),
            context_factory=_ctx_factory(), step_timeout_s=0.01,
        )
        user = new_event("message", "ses_watchdog", role="user", content="执行", channel="web")
        try:
            await _drain(runner, user)
        except TaskWatchdogError:
            pass
        return storage, runner

    storage, runner = asyncio.run(scenario())

    assert [event.type for event in runner.tool_events] == ["tool_call", "tool_result"]
    assert runner.tool_events[0].payload["tool_name"] == "fake_tool"
    assert runner.tool_events[1].payload["ok"] is False
    assert "单步" in runner.tool_events[1].payload["result"]
    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]


def test_tool_cancellation_also_pairs_result_for_failure_material():
    async def scenario():
        storage = MemoryStorage()
        tools = FakeTools(storage, block=asyncio.Event())
        runner = AgentRunner(
            storage, ScriptLLM([[_call()]]), CountingBuilder(), tools,
            context_factory=_ctx_factory(), step_timeout_s=30,
        )
        user = new_event("message", "ses_watchdog", role="user", content="执行", channel="web")
        running = asyncio.ensure_future(_drain(runner, user))
        await tools.entered.wait()
        running.cancel()
        try:
            await running
        except asyncio.CancelledError:
            pass
        return storage, runner

    storage, runner = asyncio.run(scenario())

    assert [event.type for event in runner.tool_events] == ["tool_call", "tool_result"]
    assert runner.tool_events[0].payload["tool_name"] == "fake_tool"
    assert runner.tool_events[1].payload["ok"] is False
    assert runner.tool_events[1].payload["result"] == "执行被取消"
    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]


def test_runner_tool_loop_order_and_streaming():
    async def scenario():
        storage = MemoryStorage()
        tools = FakeTools(storage)
        llm = ScriptLLM([[_call()], [_delta("已经"), _delta("记下")]])
        runner = _runner(storage, llm, tools)
        user = new_event("message", "ses_tool", role="user", content="记一下", channel="web")
        chunks = await _drain(runner, user)
        return storage, tools, runner, chunks, user

    storage, tools, runner, chunks, user = asyncio.run(scenario())

    assert [event.type for event in storage.events] == [
        "tool_call", "tool_result", "message",
    ]
    call_event, result_event, reply = storage.events
    assert call_event.payload["call_id"] == "call_fixed"
    assert call_event.payload["turn_ref"] == user.event_id
    assert result_event.payload["call_id"] == "call_fixed"
    assert reply.payload["content"] == "已经记下"
    assert reply.payload["model"] == "fake-chat"
    assert reply.payload["channel"] == "web"
    assert tools.executed == [("fake_tool", {"title": "买牛奶"})]
    # 工具 call chunk 的 delta 为空（与既有内核流一致，不产文本）
    assert [chunk.delta for chunk in chunks if chunk.delta] == ["已经", "记下"]
    assert runner.result.state == "completed"


def test_runner_budget_cap_forces_wrapup():
    async def scenario():
        storage = MemoryStorage()
        tools = FakeTools(storage)
        # 永远要工具：预算耗尽后仍返回 call → 强制收尾兜底
        llm = ScriptLLM([[_call(call_id=f"call_{i}")] for i in range(10)])
        runner = _runner(storage, llm, tools, budget=2)
        user = new_event("message", "ses_budget", role="user", content="循环", channel="web")
        await _drain(runner, user)
        return storage, tools, runner

    storage, tools, runner = asyncio.run(scenario())

    calls = [event for event in storage.events if event.type == "tool_call"]
    assert len(calls) == 2
    assert len(tools.executed) == 2
    reply = storage.events[-1]
    assert reply.type == "message"
    # 兜底文案的次数取实际 budget（不把次数写死）；
    # 系统兜底不是 AI 回答，带 system_notice 标记供对话原文库排除
    assert reply.payload["content"] == tool_cap_fallback_text(2)
    assert "2 次" in reply.payload["content"]
    assert reply.payload["system_notice"] == TOOL_CAP_FALLBACK_NOTICE == "tool_cap_fallback"
    assert runner.result.state == "completed"


def test_budget_extension_grants_at_most_once_per_turn():
    """A8：延期工具只在预算耗尽那一轮被放行一次，之后预算 +4；重复申请不再增加。"""

    class ExtTools(FakeTools):
        async def execute(self, **kwargs):
            if kwargs.get("tool_name") == "request_tool_extension":
                self.result_text = "已批准：本轮工具预算增加 4 次（每轮只能申请一次）。"
            return await super().execute(**kwargs)

    async def scenario():
        storage = MemoryStorage()
        tools = ExtTools(storage)
        llm = ScriptLLM([
            [_call(name="request_tool_extension", call_id="call_ext1",
                   args={"reason": "还差一条资料"})],
            [_call(name="fake_tool", call_id="call_a")],
            [_call(name="request_tool_extension", call_id="call_ext2",
                   args={"reason": "再要一次"})],
            [_delta("好")],
        ])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), tools,
            budget=1, extension_tool_name="request_tool_extension",
            extension_calls=4, stop_after_tools=True, allow_silent=True,
            accumulate_rounds=True, context_factory=_ctx_factory(),
            continue_tool_names={"request_tool_extension", "fake_tool"},
        )
        user = new_event("message", "ses_ext", role="user", content="查", channel="web")
        chunks = await _drain(runner, user)
        return storage, runner, chunks

    storage, runner, chunks = asyncio.run(scenario())

    # 首次申请获批 +4；第二次申请仍执行但不加预算
    assert runner._budget == 5
    names = [event.payload["tool_name"] for event in storage.events
             if event.type == "tool_call"]
    assert names == ["request_tool_extension", "fake_tool", "request_tool_extension"]
    assert "".join(chunk.delta for chunk in chunks if chunk.delta) == "好"


def test_budget_extension_is_absent_by_default():
    """任务环等不传 extension_tool_name：预算耗尽照旧强制收尾，行为不变。"""
    assert tool_cap_hint(2) == tool_cap_hint(2, None)
    assert "request_tool_extension" not in tool_cap_hint(2)

    async def scenario():
        storage = MemoryStorage()
        llm = ScriptLLM([[_call(name="request_tool_extension")], [_delta("收尾")]])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            budget=1, context_factory=_ctx_factory(), allow_silent=True,
            accumulate_rounds=True, continue_tool_names={"request_tool_extension"},
        )
        user = new_event("message", "ses_ext_off", role="user", content="查", channel="web")
        await _drain(runner, user)
        return storage, runner

    storage, runner = asyncio.run(scenario())

    assert runner._budget == 1
    calls = [event for event in storage.events if event.type == "tool_call"]
    assert len(calls) == 1  # 工具照常执行，但没有延期面（预算不变）


def test_default_tool_cap_is_eight_and_cap_texts_follow_the_budget():
    assert MAX_TOOL_CALLS_PER_TURN == 8
    assert TOOL_CAP_HINT == tool_cap_hint(8) and "8 次" in TOOL_CAP_HINT
    assert TOOL_CAP_FALLBACK_TEXT == tool_cap_fallback_text(8) and "8 次" in TOOL_CAP_FALLBACK_TEXT

    async def scenario():
        storage = MemoryStorage()
        tools = FakeTools(storage)
        llm = RecordingLLM([[_call(call_id=f"call_{i}")] for i in range(20)])
        # 不传 budget：走缺省上限
        runner = AgentRunner(
            storage, llm, CountingBuilder(), tools, context_factory=_ctx_factory())
        user = new_event("message", "ses_cap8", role="user", content="一直查", channel="web")
        await _drain(runner, user)
        return storage, tools, llm

    storage, tools, llm = asyncio.run(scenario())

    assert len(tools.executed) == 8
    assert len([event for event in storage.events if event.type == "tool_call"]) == 8
    assert llm.calls == 9  # 8 个工具轮 + 1 个强制收尾轮
    assert TOOL_CAP_HINT in llm.systems[-1]
    assert all("工具调用已达上限" not in system for system in llm.systems[:-1])
    reply = storage.events[-1]
    assert reply.payload["content"] == TOOL_CAP_FALLBACK_TEXT
    assert reply.payload["system_notice"] == "tool_cap_fallback"


def test_explicit_cap_texts_are_kept_verbatim_for_task_style_runners():
    """任务环等显式传入的上限文案原样生效：次数不被改写，cap_fallback_text=None 不落兜底。"""
    async def scenario():
        storage = MemoryStorage()
        llm = RecordingLLM([[_call(call_id=f"call_{i}")] for i in range(10)])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(), budget=2, budget_unit="tool_rounds",
            cap_hint="任务收尾提示", cap_fallback_text=None, persist_reply=False,
        )
        user = new_event("message", "ses_task_style", role="user", content="任务", channel="web")
        await _drain(runner, user)
        return storage, llm, runner

    storage, llm, runner = asyncio.run(scenario())

    assert llm.systems[-1].endswith("任务收尾提示")
    assert "工具调用已达上限" not in llm.systems[-1]
    assert runner.result.content == ""
    assert [event.type for event in storage.events] == [
        "tool_call", "tool_result", "tool_call", "tool_result"]


def test_cap_fallback_notice_coexists_with_reply_extra():
    async def scenario():
        storage = MemoryStorage()
        llm = ScriptLLM([[_call(call_id=f"call_{i}")] for i in range(10)])
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(), budget=1,
            reply_extra={"task_ref": "tsk_1", "task_state": "completed"},
        )
        user = new_event("message", "ses_extra", role="user", content="交付", channel="web")
        await _drain(runner, user)
        return storage

    reply = asyncio.run(scenario()).events[-1]

    assert reply.payload["task_ref"] == "tsk_1"
    assert reply.payload["task_state"] == "completed"
    assert reply.payload["system_notice"] == "tool_cap_fallback"


def test_normal_reply_carries_no_system_notice():
    async def scenario():
        storage = MemoryStorage()
        runner = _runner(storage, ScriptLLM([[_delta("你好")]]), FakeTools(storage))
        user = new_event("message", "ses_plain", role="user", content="你好", channel="web")
        await _drain(runner, user)
        return storage

    reply = asyncio.run(scenario()).events[-1]

    assert reply.payload["content"] == "你好"
    assert "system_notice" not in reply.payload


# ------------------------------------------------ accumulate_rounds


async def _run_recall_like(script, *, accumulate, llm_cls=ScriptLLM, budget=MAX_TOOL_CALLS_PER_TURN):
    """主对话形态：stop_after_tools + continue 集合（回忆工具）+ 允许静默。"""
    storage = MemoryStorage()
    llm = llm_cls(script)
    runner = AgentRunner(
        storage, llm, CountingBuilder(), FakeTools(storage),
        context_factory=_ctx_factory(), budget=budget,
        stop_after_tools=True, continue_tool_names={"conversation_search"},
        allow_silent=True, accumulate_rounds=accumulate,
    )
    user = new_event("message", "ses_accumulate", role="user",
                     content="上周三我们聊了什么", channel="web")
    chunks = await _drain(runner, user)
    return storage, runner, chunks


_THREE_ROUNDS = [
    [_delta("我先翻一下记录。"), _call(name="conversation_search", call_id="call_1")],
    [_delta("找到一条，再读上下文。"), _call(name="conversation_search", call_id="call_2")],
    [_delta("上周三你说想去杭州。")],
]


def test_accumulate_rounds_concatenates_every_round_text_in_stream_order():
    storage, runner, chunks = asyncio.run(_run_recall_like(_THREE_ROUNDS, accumulate=True))

    streamed = "".join(chunk.delta for chunk in chunks if chunk.delta)
    reply = storage.events[-1]
    # 用户看到的 = 事件流里的 assistant 正文：各轮无分隔拼接
    assert streamed == "我先翻一下记录。找到一条，再读上下文。上周三你说想去杭州。"
    assert reply.payload["content"] == streamed
    assert runner.result.content == streamed
    assert [event.type for event in storage.events] == [
        "tool_call", "tool_result", "tool_call", "tool_result", "message"]
    assert runner.result.state == "completed"
    assert runner.result.rounds_used == 3


def test_without_accumulate_rounds_only_the_last_round_is_persisted():
    storage, runner, chunks = asyncio.run(_run_recall_like(_THREE_ROUNDS, accumulate=False))

    streamed = "".join(chunk.delta for chunk in chunks if chunk.delta)
    reply = storage.events[-1]
    assert streamed == "我先翻一下记录。找到一条，再读上下文。上周三你说想去杭州。"
    assert reply.payload["content"] == "上周三你说想去杭州。"  # 任务环等既有口径不变
    assert runner.result.content == "上周三你说想去杭州。"


def test_accumulate_rounds_keeps_earlier_text_when_the_last_round_is_empty():
    script = [
        [_delta("我去翻记录。"), _call(name="conversation_search", call_id="call_1")],
        [],  # 收尾轮零文本零工具
    ]

    storage, runner, _chunks = asyncio.run(_run_recall_like(script, accumulate=True))
    assert storage.events[-1].type == "message"
    assert storage.events[-1].payload["content"] == "我去翻记录。"
    assert runner.handle.silent is False

    # 对照：不累计时前一轮文本不算正文，整轮按「静默」收口（既有行为）
    storage, runner, _chunks = asyncio.run(_run_recall_like(script, accumulate=False))
    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]
    assert runner.handle.silent is True


def test_accumulate_rounds_ignores_failed_zero_output_attempts():
    script = [
        [_delta("我去翻记录。"), _call(name="conversation_search", call_id="call_1")],
        RuntimeError("boom"),  # 第二轮首次尝试零产出失败 → runner 重试
        [_delta("查到了。")],
    ]

    storage, runner, chunks = asyncio.run(
        _run_recall_like(script, accumulate=True, llm_cls=FlakyLLM))

    assert storage.events[-1].payload["content"] == "我去翻记录。查到了。"
    assert "".join(chunk.delta for chunk in chunks if chunk.delta) == "我去翻记录。查到了。"
    assert runner.result.state == "completed"


_LATER_ROUND_FAILURE = [
    [_delta("我去翻记录。"), _call(name="conversation_search", call_id="call_1")],
    [RuntimeError("断流")],  # 第二轮零产出失败：重试耗尽后落 execution_failed 错误回复
]


def test_later_round_failure_after_shown_text_persists_the_incomplete_reply_then_the_notice():
    """前一轮已向用户展示文本（「我去翻记录。」），后一轮零产出失败且重试耗尽：
    已展示文本先按未完成回复落账（incomplete=True，不带 system_notice /
    execution_failed），紧接着落 execution_failed 错误提示。状态仍是 failed/provider_failed，
    reply 仍是错误提示（回执锚点、终态证据都指向它），未完成回复放在 partial_reply。
    （`interrupted` 只在该轮确有产出、即 `produced` 非空时才出现，见 run() 的
    `if produced:` 分支，不受影响。）"""
    storage, runner, chunks = asyncio.run(
        _run_recall_like(_LATER_ROUND_FAILURE, accumulate=True, llm_cls=FlakyLLM))

    # 前提：这段文本确实已经流给了用户
    assert "".join(chunk.delta for chunk in chunks if chunk.delta) == "我去翻记录。"
    assert runner.result.state == "failed"
    assert runner.result.reason == "provider_failed"
    assert [event.type for event in storage.events] == [
        "tool_call", "tool_result", "message", "message"]
    partial, notice = storage.events[2], storage.events[3]
    assert partial.payload["content"] == "我去翻记录。"
    assert partial.payload["incomplete"] is True
    assert "system_notice" not in partial.payload
    assert "execution_failed" not in partial.payload
    assert notice.payload["execution_failed"] is True
    assert "incomplete" not in notice.payload
    assert "我去翻记录。" not in notice.payload["content"]
    # 同一轮：两条回复指向同一个 turn_ref
    assert partial.payload["turn_ref"] == notice.payload["turn_ref"] == runner.handle.turn_ref
    # 错误提示仍是本轮锚点；未完成回复挂在 partial_reply 上
    assert runner.result.reply is notice
    assert runner.result.content == notice.payload["content"]
    assert runner.result.partial_reply is partial
    assert runner.handle.reply_event_id == notice.event_id
    assert runner.handle.state == "failed"


@pytest.mark.parametrize("accumulate", [True, False], ids=["accumulate", "single-round"])
def test_first_round_zero_produced_failure_persists_only_the_notice(accumulate):
    """没有任何已展示文本时（首轮就零产出失败），只落错误提示，没有未完成回复，
    partial_reply 为空——未完成回复落账不改变这条既有口径。"""
    storage, runner, chunks = asyncio.run(_run_recall_like(
        [[RuntimeError("断流")]], accumulate=accumulate, llm_cls=FlakyLLM))

    assert chunks == []
    assert runner.result.state == "failed" and runner.result.reason == "provider_failed"
    assert [event.type for event in storage.events] == ["message"]
    assert storage.events[0].payload["execution_failed"] is True
    assert "incomplete" not in storage.events[0].payload
    assert runner.result.reply is storage.events[0]
    assert runner.result.partial_reply is None


def test_later_round_failure_without_accumulate_rounds_persists_only_the_notice():
    """非累计 runner（任务环等）本来就不落已展示文本：口径不变，只有错误提示。"""
    storage, runner, _chunks = asyncio.run(
        _run_recall_like(_LATER_ROUND_FAILURE, accumulate=False, llm_cls=FlakyLLM))

    assert [event.type for event in storage.events] == ["tool_call", "tool_result", "message"]
    assert storage.events[-1].payload["execution_failed"] is True
    assert "incomplete" not in storage.events[-1].payload
    assert runner.result.state == "failed" and runner.result.partial_reply is None


def test_later_round_failure_after_blank_shown_text_persists_only_the_notice():
    """前一轮只流出空白：不算已展示文本（.strip() 门槛，与停止/流中断的口径一致）。"""
    script = [
        [_delta(" \n "), _call(name="conversation_search", call_id="call_1")],
        [RuntimeError("断流")],
    ]

    storage, runner, _chunks = asyncio.run(
        _run_recall_like(script, accumulate=True, llm_cls=FlakyLLM))

    assert [event.type for event in storage.events] == ["tool_call", "tool_result", "message"]
    assert storage.events[-1].payload["execution_failed"] is True
    assert runner.result.partial_reply is None


def test_later_round_failure_of_a_runner_that_does_not_persist_replies_persists_nothing():
    """persist_reply=False（任务环形态）：没有 assistant 落账，也就没有未完成回复；
    状态与失败原因照旧，失败异常留在结果上。"""
    async def scenario():
        storage = MemoryStorage()
        runner = AgentRunner(
            storage, FlakyLLM(_LATER_ROUND_FAILURE), CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(), stop_after_tools=True,
            continue_tool_names={"conversation_search"}, accumulate_rounds=True,
            persist_reply=False,
        )
        user = new_event("message", "ses_no_persist", role="user", content="问", channel="web")
        await _drain(runner, user)
        return storage, runner

    storage, runner = asyncio.run(scenario())

    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]
    assert runner.result.state == "failed" and runner.result.reason == "provider_failed"
    assert runner.result.reply is None and runner.result.partial_reply is None
    assert isinstance(runner.result.failure, RuntimeError)


def test_later_round_failure_incomplete_reply_carries_reply_extra_but_the_notice_does_not():
    """交付轮形态（reply_extra 带任务引用）：未完成回复与交付回复同形，带 task_ref；
    错误提示不是交付，不带任务引用（对账只认带 task_ref 且有 present 决策的回复）。"""
    async def scenario():
        storage = MemoryStorage()
        runner = AgentRunner(
            storage, FlakyLLM(_LATER_ROUND_FAILURE), CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(), stop_after_tools=True,
            continue_tool_names={"conversation_search"}, allow_silent=True,
            accumulate_rounds=True,
            reply_extra={"task_ref": "tsk_1", "task_state": "succeeded"},
        )
        user = new_event("message", "ses_extra_fail", role="user", content="交付", channel="web")
        await _drain(runner, user)
        return storage

    partial, notice = [
        event for event in asyncio.run(scenario()).events if event.type == "message"]

    assert partial.payload["task_ref"] == "tsk_1"
    assert partial.payload["task_state"] == "succeeded"
    assert partial.payload["incomplete"] is True
    assert "system_notice" not in partial.payload
    assert notice.payload["execution_failed"] is True
    assert "task_ref" not in notice.payload


class _CancelOnLastAttemptLLM:
    """首轮说一句再调工具；第二轮的首次尝试零产出失败，最后一次尝试在失败前收到停止请求。"""

    model = "fake-chat"

    def __init__(self, handle):
        self.handle = handle
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        if self.calls == 1:
            yield _delta("我去翻记录。")
            yield _call(name="conversation_search", call_id="call_1")
            return
        if self.calls == 3:
            self.handle.cancel_requested = True
            self.handle.reason = "user_stop"
        raise RuntimeError("断流")
        yield  # pragma: no cover


def test_stop_request_on_the_last_failing_attempt_wins_over_the_incomplete_reply_and_notice():
    """取消检查仍排在未完成回复与错误提示落账之前：重试耗尽的当口收到停止请求，按停止收口——只落未完成回复，
    不落错误提示，不出现「已取消」与错误提示并存的矛盾终态。"""
    async def scenario():
        storage = MemoryStorage()
        handle = RunHandle(turn_ref="", session_id="ses_cancel_race")
        llm = _CancelOnLastAttemptLLM(handle)
        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage), handle=handle,
            context_factory=_ctx_factory(), stop_after_tools=True,
            continue_tool_names={"conversation_search"}, allow_silent=True,
            accumulate_rounds=True,
        )
        user = new_event("message", "ses_cancel_race", role="user", content="问", channel="web")
        await _drain(runner, user)
        return storage, runner, llm

    storage, runner, llm = asyncio.run(scenario())

    assert llm.calls == 3  # 第二轮用满两次尝试，停止请求落在最后一次
    assert runner.result.state == "cancelled"
    assert [event.type for event in storage.events] == ["tool_call", "tool_result", "message"]
    reply = storage.events[-1]
    assert reply.payload["content"] == "我去翻记录。"
    assert reply.payload["incomplete"] is True
    assert "execution_failed" not in reply.payload
    assert runner.result.partial_reply is None


def test_accumulate_rounds_persists_incomplete_reply_when_interrupted_after_producing_text():
    """中断前本轮已有产出（且之前轮次也有文本）：按未完成回复落账，
    content = shown + produced（无分隔），incomplete=True。"""
    script = [
        [_delta("我去翻记录。"), _call(name="conversation_search", call_id="call_1")],
        [_delta("找到了"), RuntimeError("断流")],
    ]

    storage, runner, _chunks = asyncio.run(
        _run_recall_like(script, accumulate=True, llm_cls=FlakyLLM))

    assert runner.result.state == "interrupted"
    assert runner.result.reason == "stream_interrupted"
    assert [event.type for event in storage.events] == [
        "tool_call", "tool_result", "message"]
    reply = storage.events[-1]
    assert reply.payload["content"] == "我去翻记录。找到了"
    assert reply.payload["incomplete"] is True
    assert "system_notice" not in reply.payload
    assert "execution_failed" not in reply.payload
    assert runner.result.reply is not None
    assert runner.result.reply.event_id == reply.event_id


def test_cancel_during_tool_round_after_earlier_round_text_persists_incomplete_reply():
    """取消落在工具执行阶段（本轮 chat 已成功、文本已折入 shown），且更早一轮
    也有文本：两轮文本原样拼接（无分隔）按未完成回复落账，不重复计入（即使
    这次取消发生在工具执行期间，而不是流式阶段——两类检查点必须给出同一
    份不重复的已展示文本）。"""
    script = [
        [_delta("我先说一句。"), _call(name="conversation_search", call_id="call_1")],
        [_delta("再说一句。"), _call(name="conversation_search", call_id="call_2")],
    ]

    class BlockSecondCallTools(FakeTools):
        """首个工具调用（call_1）正常完成；第二个（call_2）阻塞在执行中，
        模拟「第二轮 chat 已成功、工具正在执行」时请求停止。"""

        def __init__(self, storage) -> None:
            super().__init__(storage)  # 基类 self.block 保持 None：call_1 不受影响
            self.second_block = asyncio.Event()
            self.second_entered = asyncio.Event()

        async def execute(self, *, call_id, **kwargs):
            if call_id == "call_2":
                self.second_entered.set()
                await self.second_block.wait()
            return await super().execute(call_id=call_id, **kwargs)

    async def scenario():
        storage = MemoryStorage()
        llm = ScriptLLM(script)
        tools = BlockSecondCallTools(storage)
        runner = AgentRunner(
            storage, llm, CountingBuilder(), tools,
            context_factory=_ctx_factory(), stop_after_tools=True,
            continue_tool_names={"conversation_search"}, allow_silent=True,
            accumulate_rounds=True,
        )
        user = new_event("message", "ses_cancel_tool", role="user",
                         content="问", channel="web")
        chunks = []

        async def consume():
            async for chunk in runner.run(user):
                chunks.append(chunk)

        task = asyncio.create_task(consume())
        # 第二轮工具（call_2）执行时阻塞：此时第二轮 chat 早已成功，
        # "再说一句。" 已折入 shown。
        await asyncio.wait_for(tools.second_entered.wait(), timeout=2)
        accepted = await runner.cancel("user_stop")
        tools.second_block.set()
        await asyncio.wait_for(task, timeout=2)
        return storage, runner, accepted

    storage, runner, accepted = asyncio.run(scenario())

    assert accepted is True
    assert runner.result.state == "cancelled"
    types = [event.type for event in storage.events]
    assert types.count("message") == 1
    reply = next(e for e in storage.events if e.type == "message")
    assert reply.payload["content"] == "我先说一句。再说一句。"
    assert reply.payload["incomplete"] is True
    assert runner.result.reply is not None
    assert runner.result.reply.event_id == reply.event_id


def test_whitespace_only_stream_on_cancel_persists_nothing():
    """停止前只流出空白：等同今天的空产出口径，不落账（.strip() 非空门槛）。"""
    class WhitespaceLLM:
        model = "fake-chat"

        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def chat(self, _ctx):
            yield SimpleNamespace(delta=" \n ", call=None)
            self.started.set()
            await self.release.wait()
            yield SimpleNamespace(delta="后文", call=None)

    async def scenario():
        storage = MemoryStorage()
        llm = WhitespaceLLM()
        tools = FakeTools(storage)
        runner = _runner(storage, llm, tools, accumulate_rounds=True)
        user = new_event("message", "ses_ws", role="user", content="长文", channel="web")
        chunks = []

        async def consume():
            async for chunk in runner.run(user):
                chunks.append(chunk)

        task = asyncio.create_task(consume())
        await asyncio.wait_for(llm.started.wait(), timeout=2)
        await runner.cancel("user_stop")
        await asyncio.wait_for(task, timeout=2)
        return storage, runner

    storage, runner = asyncio.run(scenario())

    assert runner.result.state == "cancelled"
    assert runner.result.reply is None
    assert storage.events == []


def test_tool_cap_fallback_is_only_used_when_no_text_was_shown():
    """累计口径：前几轮已展示的文本就是正文，不再叠系统兜底文案；单轮取值时兜底照旧。"""
    script = [
        [_delta("先说一句。"), _call(name="conversation_search", call_id="call_1")],
        [_call(name="conversation_search", call_id="call_2")],  # 收尾轮仍要工具
    ]

    storage, _, _ = asyncio.run(
        _run_recall_like(script, accumulate=True, budget=1))
    accumulated = storage.events[-1]
    assert accumulated.payload["content"] == "先说一句。"
    assert "system_notice" not in accumulated.payload

    storage, _, _ = asyncio.run(
        _run_recall_like(script, accumulate=False, budget=1))
    single = storage.events[-1]
    assert single.payload["content"] == tool_cap_fallback_text(1)
    assert single.payload["system_notice"] == "tool_cap_fallback"


def test_runner_prior_tool_events_skip_execution():
    """重启恢复：已有工具观察直接续跑，不再执行工具。"""
    user = new_event("message", "ses_resume", role="user", content="继续", channel="web")
    call_event = new_event(
        "tool_call", "ses_resume", call_id="call_old", tool_name="fake_tool",
        args={"title": "旧"}, turn_ref=user.event_id,
    )
    result_event = new_event(
        "tool_result", "ses_resume", call_id="call_old", ok=True,
        result="已记录", turn_ref=user.event_id,
    )

    async def scenario():
        storage = MemoryStorage()
        tools = FakeTools(storage)
        seen = []
        runner = _runner(
            storage, ScriptLLM([[_delta("已完成")]]), tools,
            context_factory=_ctx_factory(seen),
            prior_tool_events=[call_event, result_event],
        )
        chunks = await _drain(runner, user)
        return storage, tools, seen, chunks, runner

    storage, tools, seen, chunks, runner = asyncio.run(scenario())

    assert tools.executed == []
    assert seen and len(seen[0]) == 2
    assert [event.type for event in storage.events] == ["message"]
    assert "".join(chunk.delta for chunk in chunks) == "已完成"
    assert runner.result.state == "completed"


async def _cancel_mid_stream(*, accumulate_rounds):
    storage = MemoryStorage()
    llm = BlockingLLM()
    tools = FakeTools(storage)
    runner = _runner(storage, llm, tools, accumulate_rounds=accumulate_rounds)
    user = new_event("message", "ses_stop", role="user", content="长文", channel="web")
    chunks = []

    async def consume():
        async for chunk in runner.run(user):
            chunks.append(chunk)

    task = asyncio.create_task(consume())
    await asyncio.wait_for(llm.started.wait(), timeout=2)
    accepted = await runner.cancel("user_stop")
    await asyncio.wait_for(task, timeout=2)
    return storage, chunks, runner, accepted


def test_cancel_mid_stream_without_accumulate_rounds_leaves_no_assistant_reply():
    """非累计 runner（任务环等既有口径）：停止不落 assistant，零变化回归锚。"""
    storage, chunks, runner, accepted = asyncio.run(
        _cancel_mid_stream(accumulate_rounds=False))

    assert accepted is True
    assert [chunk.delta for chunk in chunks] == ["部分"]
    assert runner.result.state == "cancelled"
    assert runner.result.reply is None
    assert storage.events == []  # 无 assistant 回复、无重复


def test_cancel_mid_stream_with_nonblank_text_persists_incomplete_reply():
    """累计 runner（主对话/交付轮）：停止前已流出的非空文本按未完成回复落账：
    content 恰为已展示文本，incomplete=True，
    不带 system_notice / execution_failed；RunResult.state 仍是 cancelled。"""
    storage, chunks, runner, accepted = asyncio.run(
        _cancel_mid_stream(accumulate_rounds=True))

    assert accepted is True
    assert [chunk.delta for chunk in chunks] == ["部分"]
    assert runner.result.state == "cancelled"
    assert len(storage.events) == 1
    reply = storage.events[0]
    assert reply.type == "message"
    assert reply.payload["role"] == "assistant"
    assert reply.payload["content"] == "部分"
    assert reply.payload["incomplete"] is True
    assert "system_notice" not in reply.payload
    assert "execution_failed" not in reply.payload
    assert runner.result.reply is not None
    assert runner.result.reply.event_id == reply.event_id
    assert runner.handle.reply_event_id == reply.event_id


def test_cancel_during_tool_keeps_single_result_and_no_reply():
    async def scenario():
        storage = MemoryStorage()
        block = asyncio.Event()
        tools = FakeTools(storage, block=block)
        llm = ScriptLLM([[_call()], [_delta("不应出现")]])
        runner = _runner(storage, llm, tools)
        user = new_event("message", "ses_tool_stop", role="user", content="记一下", channel="web")
        chunks = []

        async def consume():
            async for chunk in runner.run(user):
                chunks.append(chunk)

        task = asyncio.create_task(consume())
        await asyncio.wait_for(tools.entered.wait(), timeout=2)
        accepted = await runner.cancel("user_stop")
        block.set()
        await asyncio.wait_for(task, timeout=2)
        return storage, tools, runner, accepted, chunks

    storage, tools, runner, accepted, chunks = asyncio.run(scenario())

    assert accepted is True
    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]
    assert len(tools.executed) == 1
    assert runner.result.state == "cancelled"
    assert [chunk.delta for chunk in chunks if chunk.delta] == []


def test_cancel_before_tool_execution_skips_tool():
    async def scenario():
        storage = MemoryStorage()
        tools = FakeTools(storage)
        llm = ScriptLLM([[_call()], [_delta("不应出现")]])
        handle = RunHandle(turn_ref="evt_x", session_id="ses_x")
        runner = _runner(storage, llm, tools, handle=handle)
        user = new_event("message", "ses_x", role="user", content="记一下", channel="web")
        # 预先请求停止：runner 在首个 LLM 轮前就应短路线
        await runner.cancel("user_stop")
        chunks = await _drain(runner, user)
        return storage, tools, runner, chunks

    storage, tools, runner, chunks = asyncio.run(scenario())

    assert tools.executed == []
    assert storage.events == []
    assert runner.result.state == "cancelled"
    assert chunks == []


# ---------------------------------------------------------------- Kernel 运行读模型


async def _write(root, events):
    writer = MemoryEventStore(root)
    for event in events:
        await writer.append(event)
    return writer


class NullRenderer:
    def render(self, _chunk):
        return None


def _kernel(writer, llm, builder=None, tools=None, queue=None, **kwargs):
    return Kernel(
        writer, queue or asyncio.Queue(), llm, builder or CountingBuilder(),
        NullRenderer(), tools=tools or FakeTools(writer), **kwargs,
    )


class _BlankThenReleaseLLM:
    """停止前零文本（没有 delta）：用于钉住"停止不落 assistant"的回归行为。"""

    model = "fake-chat"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, _ctx):
        self.started.set()
        await self.release.wait()
        yield SimpleNamespace(delta="后文", call=None)


def test_kernel_cancel_with_blank_output_persists_cancelled_with_no_reply(data_root):
    """对话轮（Kernel.handle_message）口径：停止前零文本——不落 assistant，
    回归锚（对话轮同样走 accumulate_rounds=True，零文本仍不落账）。"""
    async def scenario():
        llm = _BlankThenReleaseLLM()
        writer = MemoryEventStore(data_root)
        kernel = _kernel(writer, llm)
        seen = []

        def hook(session_id, turn_ref, state, execution_ref=None):
            states = [event.payload["state"] for event in iter_events(data_root)
                      if event.type == "turn_execution"]
            seen.append((session_id, turn_ref, state, states[-1]))

        kernel.register_run_state_hook(hook)
        user = new_event("message", "ses_stop_blank", role="user", content="长文", channel="web")
        await writer.append(user)
        chunks = []

        async def consume():
            async for chunk in kernel.handle_message(user):
                chunks.append(chunk)

        task = asyncio.create_task(consume())
        await asyncio.wait_for(llm.started.wait(), timeout=2)
        result = kernel.cancel(user.event_id)
        assert result is not None and result["status"] == "accepted"
        await asyncio.wait_for(task, timeout=2)
        return chunks, result, seen

    chunks, result, seen = asyncio.run(scenario())

    assert chunks == []
    assert result["turn_ref"]
    assert seen and seen[-1][2] == "cancelled" and seen[-1][3] == "cancelled"
    states = [
        event.payload["state"]
        for event in iter_events(data_root) if event.type == "turn_execution"
    ]
    assert states[-1] == "cancelled"
    replies = [
        event for event in iter_events(data_root)
        if event.type == "message" and event.payload.get("role") == "assistant"
    ]
    assert replies == []


def test_kernel_cancel_with_nonblank_text_persists_incomplete_reply_and_folds_session(data_root):
    """对话轮口径：停止前已流出非空文本时，
    落一条 incomplete=True 的 assistant 消息；它和完成轮一样折入折叠态、置
    回执锚点，turn_execution 的 evidence_event_ids 指向它；run_state 对客户端
    仍报 cancelled（不是 completed）。"""
    async def scenario():
        llm = BlockingLLM()
        writer = MemoryEventStore(data_root)
        kernel = _kernel(writer, llm)
        seen = []

        def hook(session_id, turn_ref, state, execution_ref=None):
            states = [event.payload["state"] for event in iter_events(data_root)
                      if event.type == "turn_execution"]
            seen.append((session_id, turn_ref, state, states[-1]))

        kernel.register_run_state_hook(hook)
        user = new_event("message", "ses_stop_k", role="user", content="长文", channel="web")
        await writer.append(user)
        chunks = []

        async def consume():
            async for chunk in kernel.handle_message(user):
                chunks.append(chunk)

        task = asyncio.create_task(consume())
        await asyncio.wait_for(llm.started.wait(), timeout=2)
        result = kernel.cancel(user.event_id)
        assert result is not None and result["status"] == "accepted"
        await asyncio.wait_for(task, timeout=2)
        return kernel, user, chunks, result, seen

    kernel, user, chunks, result, seen = asyncio.run(scenario())

    assert chunks and chunks[0].delta == "部分"
    assert result["turn_ref"]
    # run_state 对客户端仍是 cancelled（未完成回复是停止的副产物，不是完成）
    assert seen and seen[-1][2] == "cancelled" and seen[-1][3] == "cancelled"
    turn_executions = [
        event for event in iter_events(data_root) if event.type == "turn_execution"
    ]
    assert turn_executions[-1].payload["state"] == "cancelled"
    replies = [
        event for event in iter_events(data_root)
        if event.type == "message" and event.payload.get("role") == "assistant"
    ]
    assert len(replies) == 1
    reply = replies[0]
    assert reply.payload["content"] == "部分"
    assert reply.payload["incomplete"] is True
    assert "system_notice" not in reply.payload
    assert "execution_failed" not in reply.payload
    assert turn_executions[-1].payload["evidence_event_ids"] == [reply.event_id]
    # 折叠态：本轮 assistant 已折入会话历史，回执锚点指向它
    session = kernel._folded
    assert session is not None
    assert any(m.event_id == reply.event_id for m in session.messages)
    assert kernel._round_anchors.get("ses_stop_k") == reply.event_id


def test_kernel_interrupted_turn_with_partial_text_persists_incomplete_reply_but_reports_failed(
    data_root,
):
    """对话轮口径：provider 流中断、本轮已有非空产出时，
    未完成回复按既有「流中断」语义落账并折入折叠态、置回执锚点；但客户端
    可见的 run_state 仍必须是 failed/stream_interrupted（不是 completed）——
    这是最容易踩的坑：anchor 已指向新回复，若落进按 anchor 判定
    completed/failed 的通用分支就会被误报为 completed。"""
    async def scenario():
        writer = MemoryEventStore(data_root)
        llm = FlakyLLM([
            [_delta("我去翻记录。"), _call(name="conversation_search", call_id="call_1")],
            [_delta("找到了"), RuntimeError("断流")],
        ])
        tools = FakeTools(writer)
        kernel = _kernel(writer, llm, tools=tools)
        seen = []

        def hook(session_id, turn_ref, state, execution_ref=None):
            seen.append(state)

        kernel.register_run_state_hook(hook)
        user = new_event("message", "ses_interrupt_k", role="user", content="问", channel="web")
        await writer.append(user)
        chunks = [chunk async for chunk in kernel.handle_message(user)]
        return kernel, user, chunks, seen

    kernel, user, chunks, seen = asyncio.run(scenario())

    assert "".join(c.delta for c in chunks if c.delta) == "我去翻记录。找到了"
    assert seen == ["failed"]  # 客户端可见终态：既有「流中断」口径不变
    turn_executions = [
        e for e in iter_events(data_root) if e.type == "turn_execution"
    ]
    assert turn_executions[-1].payload["state"] == "failed"
    assert turn_executions[-1].payload["reason"] == "stream_interrupted"
    replies = [
        e for e in iter_events(data_root)
        if e.type == "message" and e.payload.get("role") == "assistant"
    ]
    assert len(replies) == 1
    reply = replies[0]
    assert reply.payload["content"] == "我去翻记录。找到了"
    assert reply.payload["incomplete"] is True
    assert turn_executions[-1].payload["evidence_event_ids"] == [reply.event_id]
    session = kernel._folded
    assert session is not None and any(m.event_id == reply.event_id for m in session.messages)
    assert kernel._round_anchors.get("ses_interrupt_k") == reply.event_id


def test_kernel_interrupted_turn_with_blank_output_keeps_generation_incomplete_reason(
    data_root,
):
    """流中断但已产出的只有空白（不落未完成回复）时，终态仍走通用分支：
    failed/generation_incomplete（既有口径，不改变它），
    不留 assistant 回复，也不置回执锚点。"""
    async def scenario():
        writer = MemoryEventStore(data_root)
        llm = FlakyLLM([[_delta("  "), RuntimeError("断流")]])
        kernel = _kernel(writer, llm, tools=FakeTools(writer))
        seen = []

        def hook(session_id, turn_ref, state, execution_ref=None):
            seen.append(state)

        kernel.register_run_state_hook(hook)
        user = new_event("message", "ses_interrupt_blank", role="user", content="问", channel="web")
        await writer.append(user)
        _ = [chunk async for chunk in kernel.handle_message(user)]
        return kernel, seen

    kernel, seen = asyncio.run(scenario())

    assert seen == ["failed"]
    turn_executions = [
        e for e in iter_events(data_root) if e.type == "turn_execution"
    ]
    assert turn_executions[-1].payload["state"] == "failed"
    assert turn_executions[-1].payload["reason"] == "generation_incomplete"
    assert turn_executions[-1].payload["evidence_event_ids"] == []
    assert not [
        e for e in iter_events(data_root)
        if e.type == "message" and e.payload.get("role") == "assistant"
    ]
    assert kernel._round_anchors.get("ses_interrupt_blank") is None


def test_kernel_completed_turn_is_idempotent(data_root):
    async def scenario():
        writer = MemoryEventStore(data_root)
        storage = MemoryStorage(data_root)  # 不参与：runner 使用 writer
        tools = FakeTools(writer)
        llm = ScriptLLM([[_delta("答")]])
        kernel = _kernel(writer, llm, tools=tools)
        user = new_event("message", "ses_idem", role="user", content="问", channel="web")
        await writer.append(user)
        first = [chunk async for chunk in kernel.handle_message(user)]
        second = [chunk async for chunk in kernel.handle_message(user)]
        return first, second, llm

    first, second, llm = asyncio.run(scenario())

    assert "".join(chunk.delta for chunk in first) == "答"
    assert second == []
    assert llm.calls == 1
    replies = [
        event for event in iter_events(data_root)
        if event.type == "message" and event.payload.get("role") == "assistant"
    ]
    assert len(replies) == 1


def test_restart_resumes_after_tool_result_without_repeating_tool(data_root):
    user = new_event("message", "ses_restart", role="user", content="记一下", channel="web")
    call_event = new_event(
        "tool_call", "ses_restart", call_id="call_old", tool_name="fake_tool",
        args={"title": "买牛奶"}, turn_ref=user.event_id, execution_ref="evt_exec_old",
    )
    result_event = new_event(
        "tool_result", "ses_restart", call_id="call_old", ok=True,
        result="已记录", turn_ref=user.event_id, execution_ref="evt_exec_old",
    )
    started = new_event(
        "turn_execution", "ses_restart", turn_ref=user.event_id,
        execution_ref="evt_exec_old", state="started", owner_ref="evt_exec_old",
        reason=None, evidence_event_ids=[], recovery_of=None,
    )

    async def scenario():
        await _write(data_root, [user, started, call_event, result_event])
        queue = asyncio.Queue()
        tools = FakeTools(data_root)  # 若被调用即留下 executed 记录
        llm = ScriptLLM([[_delta("已经记下")]])
        kernel = _kernel(MemoryEventStore(data_root), llm, tools=tools, queue=queue)
        await kernel.recover()
        assert queue.qsize() == 1
        event = queue.get_nowait()
        await kernel._dispatch(event)
        return tools, llm

    tools, llm = asyncio.run(scenario())

    assert tools.executed == []
    assert llm.calls == 1
    events = list(iter_events(data_root))
    assert len([e for e in events if e.type == "tool_result"]) == 1
    assert len([e for e in events if e.type == "tool_call"]) == 1
    replies = [e for e in events if e.type == "message" and e.payload.get("role") == "assistant"]
    assert [e.payload["content"] for e in replies] == ["已经记下"]


def test_restart_marks_stale_started_without_tool_result_failed(data_root):
    user = new_event("message", "ses_stale", role="user", content="问", channel="web")
    started = new_event(
        "turn_execution", "ses_stale", turn_ref=user.event_id,
        execution_ref="evt_exec_stale", state="started", owner_ref="evt_exec_stale",
        reason=None, evidence_event_ids=[], recovery_of=None,
    )

    async def scenario():
        await _write(data_root, [user, started])
        queue = asyncio.Queue()
        kernel = _kernel(MemoryEventStore(data_root), ScriptLLM([[_delta("不应答")]]), queue=queue)
        await kernel.recover()
        return queue

    queue = asyncio.run(scenario())

    assert queue.qsize() == 0  # 机械失败 → 不重入队
    states = [
        event.payload
        for event in iter_events(data_root) if event.type == "turn_execution"
    ]
    assert states[-1]["state"] == "failed"
    assert states[-1]["reason"] == "stale_started"
    replies = [
        event for event in iter_events(data_root)
        if event.type == "message" and event.payload.get("role") == "assistant"
    ]
    assert replies == []


def test_recover_does_not_requeue_a_cancelled_turn_whose_incomplete_reply_was_persisted(data_root):
    """被停止但已落未完成
    回复（incomplete=True）的轮次，真实启动路径 Kernel.recover() 不得重新入队——
    不只是 executions.recover() 的隔离判定，还要走 analyze_runs()/kernel.py 的
    第二道 requeue 闸门（见 src/storage/runs.py analyze_runs）。"""
    user = new_event("message", "ses_cancel_persisted", role="user", content="长文", channel="web")
    reply = new_event(
        "message", "ses_cancel_persisted", role="assistant", content="部分",
        model="m", channel="web", turn_ref=user.event_id,
        execution_ref="evt_exec_cancelled", incomplete=True,
    )
    cancelled = new_event(
        "turn_execution", "ses_cancel_persisted", turn_ref=user.event_id,
        execution_ref="evt_exec_cancelled", state="cancelled", owner_ref="evt_exec_cancelled",
        reason="user_stop", evidence_event_ids=[reply.event_id], recovery_of=None,
    )

    async def scenario():
        await _write(data_root, [user, reply, cancelled])
        queue = asyncio.Queue()
        kernel = _kernel(MemoryEventStore(data_root), ScriptLLM([[_delta("不应答")]]), queue=queue)
        await kernel.recover()
        return queue, kernel

    queue, kernel = asyncio.run(scenario())

    assert queue.qsize() == 0  # 不重入队：已有未完成回复满足"user 后有 assistant"
    # 真的是"回复已被识别为本轮证据"，不是巧合于 cancelled 本身恒不重入队：
    # analyze_runs 按 execution_ref/turn_ref 匹配到 reply 后把该轮计入 terminal_turns。
    assert user.event_id in kernel._terminal_turns


def _crash_window_events(reply_extra):
    """崩溃窗口：回复已落账，turn_execution 还停在 started（终态事件没来得及写）。"""
    sid = "ses_crash_window"
    user = new_event("message", sid, role="user", content="长文", channel="web")
    started = new_event(
        "turn_execution", sid, turn_ref=user.event_id, execution_ref="evt_exec_crash",
        state="started", owner_ref="evt_exec_crash", reason=None,
        evidence_event_ids=[], recovery_of=None,
    )
    reply = new_event(
        "message", sid, role="assistant", content="部分", model="m", channel="web",
        turn_ref=user.event_id, execution_ref="evt_exec_crash", **reply_extra,
    )
    return user, started, reply


# 回复形态 → 恢复补写的终态（state, reason）：未完成回复不能被记成 completed
_CRASH_WINDOW_TERMINALS = [
    ({"incomplete": True}, "failed", "stream_interrupted"),
    ({}, "completed", None),
    ({"execution_failed": True}, "failed", "provider_failed"),
]
_CRASH_WINDOW_IDS = ["incomplete", "complete", "execution-failed"]


@pytest.mark.parametrize("reply_extra,state,reason", _CRASH_WINDOW_TERMINALS,
                         ids=_CRASH_WINDOW_IDS)
def test_recover_closes_a_crash_window_turn_from_its_persisted_reply_without_regenerating(
    data_root, reply_extra, state, reason
):
    """崩溃落在「回复已落账」与「终态事件已写」之间：恢复按这条回复补写终态，证据指向它，
    不重新入队、不重新调用模型，重复投递同一条 user 也被跳过，再重启一次不重复补写。
    未完成回复收口为 failed/stream_interrupted（与存活时的流中断终态一致；崩溃的停止与
    流中断无法区分），不能被记成 completed——那会让运行状态与审计把被打断的一轮说成
    已完成。"""
    user, started, reply = _crash_window_events(reply_extra)

    async def scenario():
        await _write(data_root, [user, started, reply])
        queue = asyncio.Queue()
        llm = ScriptLLM([[_delta("不应答")]])
        kernel = _kernel(MemoryEventStore(data_root), llm, queue=queue)
        await kernel.recover()
        redelivered = [chunk async for chunk in kernel.handle_message(user)]
        # 再重启一次：终态已写，恢复不会重复补写
        await _kernel(MemoryEventStore(data_root), llm, queue=queue).recover()
        return kernel, queue, llm, redelivered

    kernel, queue, llm, redelivered = asyncio.run(scenario())

    terminals = [e for e in iter_events(data_root) if e.type == "turn_execution"]
    assert [e.payload["state"] for e in terminals] == ["started", state]
    assert terminals[-1].payload["reason"] == reason
    assert terminals[-1].payload["evidence_event_ids"] == [reply.event_id]
    assert queue.qsize() == 0
    assert llm.calls == 0 and redelivered == []
    assert user.event_id in kernel._terminal_turns


@pytest.mark.parametrize("reply_extra,state,reason", _CRASH_WINDOW_TERMINALS,
                         ids=_CRASH_WINDOW_IDS)
def test_run_view_of_a_crash_window_turn_follows_its_persisted_reply(
    reply_extra, state, reason
):
    """运行读模型（analyze_runs，启动期事件派生）与恢复补写的终态（executions.finish）口径
    一致：started 停留 + 有未完成回复 = failed/stream_interrupted；有 execution_failed 错误
    提示 = failed/provider_failed；有完整回复 = completed。"""
    user, started, reply = _crash_window_events(reply_extra)

    view = derive_run_views([user, started, reply])[user.event_id]

    assert (view.state, view.reason) == (state, reason)


def _store_only_kernel_sees_turn_as_terminal(data_root, events, user):
    """崩溃窗口收口后：一个没有进程内终态集合、只看持久读模型的内核，是否把这一轮当成已终态。"""
    async def scenario():
        await _write(data_root, events)
        store = InMemoryRunStore()
        store.start(execution_ref="evt_exec_crash", turn_ref=user.event_id,
                    session_id=user.session_id, idempotency_key=user.event_id)
        writer = MemoryEventStore(data_root)
        await _kernel(writer, ScriptLLM([[_delta("不应答")]]), run_store=store).recover()
        return _kernel(writer, ScriptLLM([[_delta("不应答")]]), run_store=store)

    return asyncio.run(scenario())._turn_is_terminal(user.event_id)


@pytest.mark.parametrize("reply_extra,state,reason", _CRASH_WINDOW_TERMINALS,
                         ids=_CRASH_WINDOW_IDS)
def test_recovered_crash_window_turn_is_not_retryable_in_the_persistent_run_store(
    data_root, reply_extra, state, reason
):
    """failed 终态不能让持久读模型把这一轮当成可重试：PgRunStore.start() 对 failed 行会
    重新开跑。启动对账把「已有回复的轮」写成非 failed（包括派生视图为 failed/stream_interrupted
    与 failed/provider_failed 的轮），所以只看读模型的内核也会跳过它。"""
    user, started, reply = _crash_window_events(reply_extra)

    assert _store_only_kernel_sees_turn_as_terminal(data_root, [user, started, reply], user)


def _later_round_failure_window(*, with_notice):
    """后一轮零产出失败的崩溃窗口：前序轮已展示文本先按未完成回复落账、错误提示随后落账，
    终态事件（turn_execution）都还没写。with_notice=False：崩在两次落账之间。"""
    sid, ref = "ses_crash_later", "evt_exec_crash"
    user = new_event("message", sid, role="user", content="上周三聊了什么", channel="web")
    shared = dict(turn_ref=user.event_id, execution_ref=ref)
    events = [
        user,
        new_event(
            "turn_execution", sid, turn_ref=user.event_id, execution_ref=ref,
            state="started", owner_ref=ref, reason=None, evidence_event_ids=[],
            recovery_of=None),
        new_event("tool_call", sid, call_id="call_1", tool_name="conversation_search",
                  args={"query": "杭州"}, **shared),
        new_event("tool_result", sid, call_id="call_1", ok=True, result="命中 1 条", **shared),
        new_event("message", sid, role="assistant", content="我去翻记录。", model="m",
                  channel="web", incomplete=True, **shared),
    ]
    if with_notice:
        events.append(new_event(
            "message", sid, role="assistant", content="【系统提示】模型调用失败",
            model="m", channel="web", execution_failed=True, **shared))
    return user, events


# 崩溃窗口 → 恢复补写的终态：最后一条已落账回复是未完成回复 = failed/stream_interrupted；
# 最后一条是错误提示 = failed/provider_failed。两种都不重新入队、不重新调用模型。
_LATER_ROUND_WINDOWS = [
    (False, "failed", "stream_interrupted"),
    (True, "failed", "provider_failed"),
]
_LATER_ROUND_WINDOW_IDS = ["before-notice", "after-notice"]


@pytest.mark.parametrize("with_notice,state,reason", _LATER_ROUND_WINDOWS,
                         ids=_LATER_ROUND_WINDOW_IDS)
def test_later_round_failure_crash_windows_close_from_the_last_persisted_reply(
    data_root, with_notice, state, reason
):
    user, events = _later_round_failure_window(with_notice=with_notice)

    async def scenario():
        await _write(data_root, events)
        queue = asyncio.Queue()
        llm = ScriptLLM([[_delta("不应答")]])
        kernel = _kernel(MemoryEventStore(data_root), llm, queue=queue)
        await kernel.recover()
        redelivered = [chunk async for chunk in kernel.handle_message(user)]
        return kernel, queue, llm, redelivered

    kernel, queue, llm, redelivered = asyncio.run(scenario())

    terminals = [e for e in iter_events(data_root) if e.type == "turn_execution"]
    assert [e.payload["state"] for e in terminals] == ["started", state]
    assert terminals[-1].payload["reason"] == reason
    assert terminals[-1].payload["evidence_event_ids"] == [events[-1].event_id]
    assert queue.qsize() == 0 and llm.calls == 0 and redelivered == []
    assert user.event_id in kernel._terminal_turns
    # 运行读模型（启动期事件派生）与恢复补写的终态口径一致
    view = derive_run_views(events)[user.event_id]
    assert (view.state, view.reason) == (state, reason)


@pytest.mark.parametrize("with_notice", [False, True], ids=_LATER_ROUND_WINDOW_IDS)
def test_recovered_later_round_failure_turn_is_not_retryable_in_the_persistent_run_store(
    data_root, with_notice
):
    user, events = _later_round_failure_window(with_notice=with_notice)

    assert _store_only_kernel_sees_turn_as_terminal(data_root, events, user)


def test_recover_requeues_a_dangling_turn_with_no_reply(data_root):
    """回归锚：进程崩溃在生成中途的「悬空且无回复」轮次（turn_execution 停在
    started、没有任何 assistant 回复事件）照常重新入队——未完成回复落账只是
    额外出口，不改变这一口径。"""
    user = new_event("message", "ses_dangling_old", role="user", content="长文", channel="web")
    started = new_event(
        "turn_execution", "ses_dangling_old", turn_ref=user.event_id,
        execution_ref="evt_exec_old_dangling", state="started",
        owner_ref="evt_exec_old_dangling", reason=None,
        evidence_event_ids=[], recovery_of=None,
    )
    call_event = new_event(
        "tool_call", "ses_dangling_old", call_id="call_old_dangling", tool_name="fake_tool",
        args={"title": "买牛奶"}, turn_ref=user.event_id, execution_ref="evt_exec_old_dangling",
    )
    result_event = new_event(
        "tool_result", "ses_dangling_old", call_id="call_old_dangling", ok=True,
        result="已记录", turn_ref=user.event_id, execution_ref="evt_exec_old_dangling",
    )

    async def scenario():
        await _write(data_root, [user, started, call_event, result_event])
        queue = asyncio.Queue()
        kernel = _kernel(MemoryEventStore(data_root), ScriptLLM([[_delta("重新回答")]]), queue=queue)
        await kernel.recover()
        return queue

    queue = asyncio.run(scenario())

    assert queue.qsize() == 1  # 没有回复事实：按悬空轮重入队


def test_restart_completed_turn_not_replayed(data_root):
    async def first_run():
        writer = MemoryEventStore(data_root)
        kernel = _kernel(writer, ScriptLLM([[_delta("答")]]))
        user = new_event("message", "ses_restart_done", role="user", content="问", channel="web")
        await writer.append(user)
        chunks = [chunk async for chunk in kernel.handle_message(user)]
        return user, chunks

    user, chunks = asyncio.run(first_run())
    assert "".join(chunk.delta for chunk in chunks) == "答"

    async def second_run():
        queue = asyncio.Queue()
        llm = ScriptLLM([[_delta("重复")]])
        kernel = _kernel(MemoryEventStore(data_root), llm, queue=queue)
        await kernel.recover()
        chunks = [chunk async for chunk in kernel.handle_message(user)]
        return chunks, llm, queue

    chunks, llm, queue = asyncio.run(second_run())

    assert chunks == []
    assert llm.calls == 0
    assert queue.qsize() == 0
    replies = [
        event for event in iter_events(data_root)
        if event.type == "message" and event.payload.get("role") == "assistant"
    ]
    assert len(replies) == 1


# ---------------------------------------------------------------- 单时间线（统一上下文）

class _SerialLLM:
    """两轮串行测试：记录同时进行中的生成数，并保留每轮组装拿到的上下文。"""

    model = "fake-chat"

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.contexts: list[list] = []
        self.first_started = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, ctx):
        index = len(self.contexts)
        self.contexts.append(list(getattr(ctx, "history", []) or []))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if index == 0:
                self.first_started.set()
                await self.release.wait()
            yield SimpleNamespace(delta=f"回答{index + 1}", call=None)
        finally:
            self.active -= 1


def test_rounds_from_different_source_markers_serialize_and_share_one_context(data_root):
    """一个服务端一条时间线：不同来源标记的轮共用一把轮锁（先到先跑、后到排队）
    和同一段折叠上下文（第二轮看得到第一轮的回答与用户消息）。"""
    from src.projections.folded import FoldedSession

    async def scenario():
        writer = MemoryEventStore(data_root)
        llm = _SerialLLM()
        kernel = _kernel(writer, llm, CountingBuilder())
        first = new_event("message", "ses_historical", role="user",
                          content="第一问", channel="web")
        second = new_event("message", "timeline", role="user",
                           content="第二问", channel="web")
        await writer.append(first)
        await writer.append(second)

        t1 = asyncio.create_task(kernel._run_turn(first))
        await asyncio.wait_for(llm.first_started.wait(), timeout=2)
        t2 = asyncio.create_task(kernel._run_turn(second))
        await asyncio.sleep(0.02)
        # 第一轮仍在生成：第二轮必须排队（同一把全局轮锁）
        assert len(llm.contexts) == 1
        assert llm.max_active == 1
        llm.release.set()
        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2)
        return kernel, llm

    kernel, llm = asyncio.run(scenario())

    assert llm.max_active == 1
    assert len(llm.contexts) == 2
    # 第二轮的历史视图包含第一轮的用户消息与回复（跨来源共享同一段上下文）
    second_history = "\n".join(str(getattr(m, "content", "")) for m in llm.contexts[1])
    assert "第一问" in second_history and "回答1" in second_history
    assert [m.content for m in kernel._folded.messages] == [
        "第一问", "回答1", "第二问", "回答2",
    ]


def test_recover_folds_null_proactive_and_old_sessions_into_one_state(data_root):
    """崩溃恢复把历史 ses_*、主动消息（session_id=None）与 timeline 事件折入同一个
    折叠态；主动消息不关闭未决的用户轮。"""
    async def scenario():
        writer = MemoryEventStore(data_root)
        events = [
            new_event("message", "ses_old", role="user", content="旧会话提问", channel="web"),
            new_event("message", "ses_old", role="assistant", content="旧会话回答",
                      model="m", channel="web"),
            new_event("message", None, role="assistant", content="主动提醒",
                      model="m", channel="terminal", proactive=True),
            new_event("message", "timeline", role="user", content="当前悬空提问", channel="web"),
        ]
        for event in events:
            await writer.append(event)
        queue = asyncio.Queue()
        kernel = _kernel(writer, ScriptLLM([[_delta("不该被调用")]]), queue=queue)
        await kernel.recover()
        return kernel, queue, events

    kernel, queue, events = asyncio.run(scenario())

    assert [m.content for m in kernel._folded.messages] == [
        "旧会话提问", "旧会话回答", "主动提醒", "当前悬空提问",
    ]
    assert kernel._proactive_publisher.fold is kernel._folded
    # 主动消息（assistant, None）不得关闭未决的用户轮：悬空提问仍重入队
    assert events[3].event_id in kernel._open_round_events
    assert queue.qsize() == 1


def test_proactive_publish_folds_into_shared_timeline_and_compressor_uses_timeline_marker(data_root):
    """主动消息并入唯一折叠态；上下文压缩落账用服务端时间线来源标记。"""
    class RecordingCompressor:
        def __init__(self) -> None:
            self.sids: list[str] = []

        def due(self, _session) -> bool:
            return True

        async def compress(self, sid, _session, _append) -> bool:
            self.sids.append(sid)
            return False

    async def scenario():
        writer = MemoryEventStore(data_root)
        compressor = RecordingCompressor()
        kernel = _kernel(writer, ScriptLLM([[_delta("好的")]]), compressor=compressor)
        published = await kernel.deliver_proactive(
            "记得喝水", model="fake-chat", decision_ref="evt_decision")
        user = new_event("message", "timeline", role="user", content="谢谢", channel="web")
        await writer.append(user)
        async for _chunk in kernel.handle_message(user):
            pass
        return kernel, published, compressor

    kernel, published, compressor = asyncio.run(scenario())

    assert published.session_id is None
    assert [m.content for m in kernel._folded.messages] == ["记得喝水", "谢谢", "好的"]
    assert compressor.sids == ["timeline"]


def test_runner_persists_native_image_reply_as_message_assets():
    """主模型自带生图：只回图片也能落成带图片附件的助手消息（不判沉默）。"""
    async def scenario():
        storage = MemoryStorage()
        image = {"data_b64": "aGVsbG8=", "media_type": "image/png"}
        llm = ScriptLLM([[SimpleNamespace(delta=None, call=None, images=[image])]])
        saved: list[dict] = []

        def save_images(images):
            saved.extend(images)
            return ["ast_" + "a" * 32]

        runner = AgentRunner(
            storage, llm, CountingBuilder(), FakeTools(storage),
            context_factory=_ctx_factory(),
            hooks=RunHooks(save_images=save_images),
            allow_silent=True,
            accumulate_rounds=True,
        )
        user = new_event("message", "ses_img", role="user", content="画一张图", channel="web")
        await _drain(runner, user)
        return storage, saved, runner

    storage, saved, runner = asyncio.run(scenario())

    assert saved == [{"data_b64": "aGVsbG8=", "media_type": "image/png"}]
    reply = storage.events[-1]
    assert reply.type == "message"
    assert reply.payload["role"] == "assistant"
    assert reply.payload["content"] == ""
    assert reply.payload["assets"] == ["ast_" + "a" * 32]
    assert reply.payload["asset_kind"] == "image"
    assert runner.result.state == "completed"
