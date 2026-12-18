"""接力任务环的工具结果回传：任务 runner 的影子会话必须看得见自己刚执行的工具往返。

接力任务的 tool_call / tool_result 事件带任务所属会话 id 与 task_ref（AgentRunner 从触发事件
复制），而 runner 的影子会话没有会话归属（session_id=None）。折叠态只为「本会话且不带 task_ref」
的 tool_call 建历史条目，原事件直接 apply 进影子就什么也看不到：第二轮起上下文与首轮相同，
模型重复同一调用、写类工具被多次执行，直到看门狗按「同一动作连续重复」终止任务。

这里用真实 Kernel、真实 ToolExecutor 和真实 build_agent_runner_factory；替身模型只在看得见
工具结果时才收尾，看不见就重复调用（与真实模型在结果没回传时的表现一致）。只用合成数据与
内存替身，不连数据库、不读真实 data/。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.events import new_event, validate_payload
from src.kernel.background_tasks import BackgroundTaskService, InMemoryTaskStore
from src.kernel.kernel import _TOOL_RESULT_WARNING, Kernel
from src.kernel.task_supervisor import TaskSupervisor, build_agent_runner_factory
from src.llm.translate import translate
from src.tools import builtin
from src.tools import registry as tools_registry

SESSION = "ses_relay"
TASK_ID = "tsk_relay_demo"
RESULT_MARK = "RELAY_SAVED_MARK"
ITEM = "午饭"
RESULT_TEXT = f"{RESULT_MARK} {ITEM}"


class MemoryStorage:
    root = "/nonexistent/relay-tool-results"

    def __init__(self):
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


class NullRenderer:
    def render(self, _chunk):
        return None


@pytest.fixture(autouse=True)
def isolated_builtin_runtime(monkeypatch):
    """Kernel / ToolExecutor 构造会把 storage 绑进 builtin 运行时：在副本上进行，不污染其他用例。"""
    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))


@pytest.fixture
def write_tool(monkeypatch):
    """注册一个写类测试工具（仅本用例可见），返回每次执行的参数记录。"""
    calls = []

    def relay_probe_write(item):
        calls.append(item)
        return f"{RESULT_MARK} {item}"

    monkeypatch.setitem(tools_registry.REGISTRY, "relay_probe_write", tools_registry.ToolEntry(
        schema=tools_registry.ToolSchema(
            name="relay_probe_write", description="测试用写类工具",
            parameters={"type": "object", "properties": {"item": {"type": "string"}}}),
        fn=relay_probe_write))
    return calls


class SeeingLLM:
    """看得见带标记的工具消息才收尾；看不见就再发起同一次工具调用。"""

    model = "fake-relay"

    def __init__(self, finish="已记录，任务完成。"):
        self.finish = finish
        self.seen = []  # 每次模型调用所见的 translate(ctx)

    async def chat(self, ctx):
        messages = translate(ctx)
        self.seen.append(messages)
        if any(m.get("role") == "tool" and RESULT_MARK in str(m.get("content"))
               for m in messages):
            yield SimpleNamespace(delta=self.finish, call=None)
        else:
            yield SimpleNamespace(delta="", call=SimpleNamespace(
                tool_name="relay_probe_write", call_id=f"call_relay{len(self.seen)}",
                args={"item": ITEM}))


class FlagGuard:
    """注入检测替身：把每个工具结果都判为 flag，并记录被扫描的文本。"""

    def __init__(self):
        self.scanned = []

    def scan(self, text):
        self.scanned.append(text)
        return "flag"


class PassGuard:
    def scan(self, _text):
        return "pass"


class BrokenGuard:
    def scan(self, _text):
        raise RuntimeError("guard down")


def _record():
    return SimpleNamespace(
        title="记一笔", instruction="记一笔午饭", task_card=None,
        session_id=SESSION, task_id=TASK_ID)


async def _run_relay(llm, *, guard=None, refreshed=None):
    """生产形态的接力 runner（真实 Kernel / ToolExecutor / 工厂），按 _drive 的方式触发一次。"""
    storage = MemoryStorage()
    kernel = Kernel(storage, asyncio.Queue(), llm, SimpleNamespace(), NullRenderer(), guard=guard)
    if refreshed is not None:
        kernel._refresh_intention_view = lambda: refreshed.append(1)
    record = _record()
    runner = build_agent_runner_factory(kernel, budget=6, repeat_limit=3)(record)
    event = new_event(
        "message", SESSION, role="user", content=record.instruction, channel="web",
        task_ref=TASK_ID)
    async for _chunk in runner.run(event):
        pass
    return storage, runner


def test_relay_round_two_sees_the_round_one_tool_result_and_the_task_completes(write_tool):
    llm = SeeingLLM()

    _storage, runner = asyncio.run(_run_relay(llm))

    assert len(llm.seen) == 2
    # 首轮只有任务入口那条用户消息；第二轮在它之后补上完整的工具往返，不会凭空多出用户消息
    assert [m["role"] for m in llm.seen[0]] == ["system", "user"]
    assert [m["role"] for m in llm.seen[1]] == ["system", "user", "assistant", "tool"]
    call = llm.seen[1][2]["tool_calls"][0]
    assert call["function"]["name"] == "relay_probe_write"
    assert llm.seen[1][3]["tool_call_id"] == call["id"]  # 协议序列按 call_id 配对
    assert llm.seen[1][3]["content"] == RESULT_TEXT
    # 任务以最后一轮文本收尾，没有被看门狗终止
    assert runner.result.state == "completed"
    assert runner.result.content == llm.finish
    assert write_tool == [ITEM]


def test_relay_task_succeeds_with_the_final_text_and_the_write_tool_runs_exactly_once(write_tool):
    async def scenario():
        storage = MemoryStorage()
        llm = SeeingLLM()
        kernel = Kernel(storage, asyncio.Queue(), llm, SimpleNamespace(), NullRenderer())
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await service.create(
            session_id=SESSION, instruction="记一笔午饭", user_original="帮我记一笔午饭")
        supervisor = TaskSupervisor(
            service, build_agent_runner_factory(kernel, budget=6, repeat_limit=3),
            idle_timeout_s=5, total_timeout_s=20)
        await supervisor.submit(record.task_id)
        await supervisor.wait_all()
        return service.get(record.task_id), llm

    task, llm = asyncio.run(scenario())

    # 结果看不见时，写类工具会连续执行到看门狗终止（任务失败、账会记重）
    assert write_tool == [ITEM]
    assert task.state == "succeeded"
    assert task.result == llm.finish


def test_relay_persisted_tool_events_keep_the_session_and_task_ref(write_tool):
    storage, runner = asyncio.run(_run_relay(SeeingLLM()))

    tool_events = [e for e in storage.events if e.type in ("tool_call", "tool_result")]
    assert [e.type for e in tool_events] == ["tool_call", "tool_result"]
    # 影子里喂的是副本：落盘事件（与执行体留的轨迹）逐字保留任务所属会话与 task_ref
    assert {e.session_id for e in tool_events} == {SESSION}
    assert {e.payload.get("task_ref") for e in tool_events} == {TASK_ID}
    assert runner.tool_events == tool_events


def test_relay_guard_flagged_result_reaches_the_model_with_a_warning_but_not_the_disk(write_tool):
    guard = FlagGuard()
    llm = SeeingLLM()

    storage, runner = asyncio.run(_run_relay(llm, guard=guard))

    # 注入检测点②：flag 副本（头部警告行）只进回传视图，原文仍在其后
    assert guard.scanned == [RESULT_TEXT]
    assert len(llm.seen) == 2
    assert llm.seen[1][3]["content"] == _TOOL_RESULT_WARNING + RESULT_TEXT
    # 落盘的 tool_result 与执行体留的轨迹不带警告行
    persisted = [e for e in storage.events if e.type == "tool_result"]
    assert [e.payload["result"] for e in persisted] == [RESULT_TEXT]
    assert persisted[0].payload["task_ref"] == TASK_ID
    assert runner.result.state == "completed"


@pytest.mark.parametrize("guard", [None, PassGuard(), BrokenGuard()],
                         ids=["no-guard", "guard-passes", "guard-raises"])
def test_relay_guard_absent_passing_or_broken_never_changes_what_the_model_sees(write_tool, guard):
    llm = SeeingLLM()

    _storage, runner = asyncio.run(_run_relay(llm, guard=guard))

    # 护栏缺席、放行或自身故障都是降级放行：回传的就是原文，任务照常完成
    assert llm.seen[1][3]["content"] == RESULT_TEXT
    assert runner.result.state == "completed"


def test_relay_refreshes_the_intention_view_after_each_tool_round(write_tool):
    refreshed = []

    asyncio.run(_run_relay(SeeingLLM(), refreshed=refreshed))

    assert refreshed == [1]  # 一次工具往返 = 一次刷新（影子喂入搬进同一个钩子后不能丢）
