"""定时任务执行环复用有界 AgentRunner（无 Docker，合成输入）。

冻结的行为：
- 任务环与对话环共用 AgentRunner（独立 budget=工具轮上限、系统提示词与只读
  工具白名单）；任务环不落 assistant chat 回复、不读信箱、不做渠道路由；
- SKIP / MESSAGE / degraded 三态与既有语义一致；
- 预算耗尽注入终态通告后收尾，仍无合法终态 → degraded；
- 模型失败重试 1 次后 degraded（永不静默）；
- 白名单外工具硬拒且工具本体零触达；
- (intention_ref, fire_at) 幂等：重复触发不重跑、不重复推送、不重复 tool_call；
- recur 在场时消费终态后重算 due_at（唯一合法重算点）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.adapters.clock import Clock
from src.common.timeutil import SHANGHAI
from src.events import new_event
from src.kernel.agent_runner import AgentRunner
from src.kernel import task_runner as task_runner_unit
from src.kernel.kernel import Kernel
from src.projections.intention_view import IntentionView
from src.projections.scheduled_task_view import ScheduledTaskView
from tests._memory_event_store import MemoryEventStore
from src.storage.reader import iter_events
from src.tools import registry as tools_registry


# ---------------------------------------------------------------- 测试替身


class ScriptTaskLLM:
    """按脚本逐轮产出的 task_runner 角色客户端；异常步 = 该次 chat 抛错。"""

    model = "fake-task"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.contexts = []

    async def chat(self, ctx):
        self.contexts.append(ctx)
        index = min(self.calls, len(self.script) - 1)
        step = self.script[index]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        for chunk in step:
            yield chunk


class MemoryStorage:
    def __init__(self) -> None:
        self.root = Path("/nonexistent/task-runner")
        self.events = []

    async def append(self, event):
        self.events.append(event)


class FakeTaskTools:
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
        )
        await self.storage.append(result)
        return result


class DummyBuilder:
    def build(self, *_args, **_kwargs):  # 任务环不经对话 ContextBuilder
        raise AssertionError("task ring must not use the chat context builder")


class RecordingRenderer:
    def __init__(self) -> None:
        self.chunks = []

    def render(self, chunk):
        self.chunks.append(chunk)


def _delta(text):
    return SimpleNamespace(delta=text, call=None)


def _call(name="intention_list", call_id="call_task", args=None):
    return SimpleNamespace(
        delta="", call=SimpleNamespace(tool_name=name, call_id=call_id,
                                      args=args or {}),
    )


def _seed_scheduled_task(writer, *, ref="sch_task_1", title="喝水提醒",
                         instruction="提醒我喝水", recur=None, max_rounds=None,
                         due_at=None):
    payload = {
        "task_id": ref,
        "title": title,
        "instruction": instruction,
        "due_at": due_at,
    }
    if recur:
        payload["recur"] = recur
    if max_rounds is not None:
        payload["max_rounds"] = max_rounds
    return new_event("scheduled_task_created", None, **payload)


async def _declare_reminder(tmp_path, **task):
    root = tmp_path / "data"
    root.mkdir()
    writer = MemoryEventStore(root)
    intention_view = IntentionView(root / "intention.json")
    view = ScheduledTaskView(root / "scheduled_tasks.json")
    now = datetime.now(SHANGHAI).replace(microsecond=0)
    task.setdefault("due_at", (now - timedelta(minutes=5)).isoformat())
    seed = _seed_scheduled_task(writer, **task)
    await writer.append(seed)
    intention_view.rebuild(root)
    view.rebuild(root)
    queue = asyncio.Queue()
    clock = Clock(writer, queue, intention_view, now=lambda: now,
                  scheduled_task_view=view)
    await clock.tick()
    if clock._soul.task is not None:
        await clock._soul.task
    reminder = queue.get_nowait()
    return root, writer, intention_view, view, queue, reminder


def _kernel(writer, queue, llm, intention_view, scheduled_task_view):
    return Kernel(
        writer, queue, llm, DummyBuilder(), RecordingRenderer(),
        intention_view=intention_view, scheduled_task_view=scheduled_task_view,
        task_llm=llm,
    )


def _events(root):
    return list(iter_events(root))


def _decisions(root):
    return [event for event in _events(root) if event.type == "task_decision"]


def _proactive_messages(root):
    return [
        event for event in _events(root)
        if event.type == "message" and event.payload.get("proactive") is True
    ]


def _run(tmp_path, llm, **task):
    async def scenario():
        root, writer, intention_view, view, queue, reminder = await _declare_reminder(
            tmp_path, **task)
        kernel = _kernel(writer, queue, llm, intention_view, view)
        await kernel.handle_proactive(reminder)
        return root, reminder, kernel

    return asyncio.run(scenario())


# ---------------------------------------------------------------- 任务环行为


def test_task_allow_produces_message_and_one_proactive(tmp_path):
    llm = ScriptTaskLLM([[_delta("该喝水了")]])
    root, reminder, _kernel_obj = _run(tmp_path, llm, ref="sch_allow")

    decision = _decisions(root)
    messages = _proactive_messages(root)

    assert len(decision) == 1
    assert decision[0].payload["verdict"] == "message"
    assert decision[0].payload["rounds_used"] == 1
    assert decision[0].payload["intention_ref"] == "sch_allow"
    assert decision[0].payload["fire_at"] == reminder.payload["fire_at"]
    assert decision[0].payload["model"] == "fake-task"
    assert decision[0].payload["max_rounds"] == task_runner_unit.TASK_BUDGET_DEFAULT
    assert decision[0].payload["triggered_at"]
    assert isinstance(decision[0].payload["duration_ms"], (int, float))

    assert set(reminder.payload) == {"fire_at", "text", "context", "intention_ref"}
    assert reminder.payload["intention_ref"] == "sch_allow"
    assert len(messages) == 1
    assert messages[0].payload["content"] == "该喝水了"
    assert messages[0].payload["intention_ref"] == "sch_allow"
    assert set(messages[0].payload) == {
        "role", "content", "model", "channel", "proactive", "intention_ref",
    }
    assert decision[0].payload["result_ref"] == messages[0].event_id

    # 独立系统提示词与只读白名单（任务 ctx 不经对话 ContextBuilder）
    ctx = llm.contexts[0]
    assert ctx.system.startswith("【系统指令】你是定时任务执行环")
    assert "提醒我喝水" in ctx.system
    assert {schema.name for schema in ctx.tools} <= task_runner_unit.AUTONOMOUS_TOOL_WHITELIST
    # 任务环不落 assistant chat 轮（唯一 assistant 是 proactive 消息）
    assistant = [
        event for event in _events(root)
        if event.type == "message" and event.payload.get("role") == "assistant"
    ]
    assert assistant == messages


def test_task_skip_records_reason_without_push(tmp_path):
    llm = ScriptTaskLLM([[_delta("SKIP: 今天已经喝过水")]])
    root, _reminder, _kernel_obj = _run(tmp_path, llm, ref="sch_skip")

    decision = _decisions(root)
    assert len(decision) == 1
    assert decision[0].payload["verdict"] == "skip"
    assert "已经喝过水" in decision[0].payload["reason"]
    assert decision[0].payload["rounds_used"] == 1
    assert _proactive_messages(root) == []


def test_task_budget_exhaustion_degrades_after_final_notice(tmp_path):
    llm = ScriptTaskLLM([
        [_call(call_id="call_1")],
        [_call(call_id="call_2")],
        [_call(call_id="call_3")],
    ])
    root, _reminder, _kernel_obj = _run(tmp_path, llm, ref="sch_budget", max_rounds=2)

    calls = [event for event in _events(root) if event.type == "tool_call"]
    decision = _decisions(root)
    messages = _proactive_messages(root)

    # 两个工具轮后进入终态轮；终态轮仍要工具 → 不执行，机械降级
    assert len(calls) == 2
    assert len(decision) == 1
    assert decision[0].payload["verdict"] == "degraded"
    assert decision[0].payload["rounds_used"] == 3
    assert len(messages) == 1
    assert "【定时任务降级】" in messages[0].payload["content"]
    assert decision[0].payload["result_ref"] == messages[0].event_id
    assert task_runner_unit.TASK_FINAL_NOTICE in llm.contexts[-1].system


def test_task_model_failure_degrades_after_retry(tmp_path):
    llm = ScriptTaskLLM([RuntimeError("provider down")])
    root, _reminder, _kernel_obj = _run(tmp_path, llm, ref="sch_fail")

    decision = _decisions(root)
    messages = _proactive_messages(root)
    assert llm.calls == 2  # 重试 1 次
    assert len(decision) == 1
    assert decision[0].payload["verdict"] == "degraded"
    assert decision[0].payload["rounds_used"] == 0
    assert len(messages) == 1
    assert "【定时任务降级】" in messages[0].payload["content"]
    assert len([_ for _ in _events(root) if _.type == "message"]) == 1


def test_task_dangerous_tool_is_rejected_and_not_executed(tmp_path):
    touched = []

    @tools_registry.tool(
        "dangerous_test_write", "测试用写工具", {"type": "object", "properties": {}},
    )
    def dangerous_test_write():
        touched.append("executed")
        return "executed"

    try:
        llm = ScriptTaskLLM([
            [_call(name="dangerous_test_write", call_id="call_danger")],
            [_delta("已完成")],
        ])
        root, _reminder, _kernel_obj = _run(tmp_path, llm, ref="sch_danger")

        results = [event for event in _events(root) if event.type == "tool_result"]
        assert touched == []
        assert len(results) == 1
        assert results[0].payload["ok"] is False
        assert "白名单" in results[0].payload["result"]
        assert _decisions(root)[0].payload["verdict"] == "message"
    finally:
        tools_registry.REGISTRY.pop("dangerous_test_write", None)


def test_task_duplicate_trigger_short_circuits(tmp_path):
    llm = ScriptTaskLLM([
        [_call(name="intention_list", call_id="call_dup")],
        [_delta("提醒一次")],
    ])

    async def scenario():
        root, writer, intention_view, view, queue, reminder = await _declare_reminder(
            tmp_path, ref="sch_dup")
        kernel = _kernel(writer, queue, llm, intention_view, view)
        await kernel.handle_proactive(reminder)
        duplicate = new_event(
            "reminder", None,
            fire_at=reminder.payload["fire_at"],
            text=reminder.payload["text"],
            context=reminder.payload["context"],
            intention_ref="sch_dup",
        )
        await kernel.handle_proactive(duplicate)
        return root

    root = asyncio.run(scenario())

    assert llm.calls == 2  # 首轮工具 + 终态轮；重复触发零新增
    assert len(_decisions(root)) == 1
    assert len(_proactive_messages(root)) == 1
    tool_calls = [event for event in _events(root) if event.type == "tool_call"]
    assert len(tool_calls) == 1


def test_task_recur_recomputes_next_fire(tmp_path):
    """recur 重算走 scheduled_task_rescheduled（不写 intention_updated——
    定时任务与意图完全独立，006-scheduled-task-decouple）。"""
    llm = ScriptTaskLLM([[_delta("每日提醒")]])
    root, reminder, _kernel_obj = _run(tmp_path, llm, ref="sch_recur", recur="daily")

    rescheduled = [
        event for event in _events(root)
        if event.type == "scheduled_task_rescheduled" and event.payload.get("task_id") == "sch_recur"
    ]
    assert rescheduled
    intention_updated = [
        event for event in _events(root) if event.type == "intention_updated"
    ]
    assert intention_updated == []  # 定时任务重算不污染 intention_updated
    old_fire = datetime.fromisoformat(reminder.payload["fire_at"])
    new_due = datetime.fromisoformat(rescheduled[0].payload["due_at"])
    assert new_due.date() == (old_fire + timedelta(days=1)).date()
    assert _decisions(root)[0].payload["verdict"] == "message"


def test_recurring_task_runs_again_at_the_next_occurrence(tmp_path):
    """重复任务不重启后台，到下一个周期也要照常执行。"""
    llm = ScriptTaskLLM([[_delta("每日提醒")]])

    async def scenario():
        root = tmp_path / "data"
        root.mkdir()
        writer = MemoryEventStore(root)
        intention_view = IntentionView(root / "intention.json")
        view = ScheduledTaskView(root / "scheduled_tasks.json")
        now = datetime.now(SHANGHAI).replace(microsecond=0)
        moment = {"now": now}
        await writer.append(_seed_scheduled_task(
            writer, ref="sch_repeat", recur="daily",
            due_at=(now - timedelta(minutes=5)).isoformat()))
        view.rebuild(root)
        queue = asyncio.Queue()
        clock = Clock(writer, queue, intention_view, now=lambda: moment["now"],
                      scheduled_task_view=view)
        kernel = _kernel(writer, queue, llm, intention_view, view)
        for day in range(2):
            moment["now"] = now + timedelta(days=day)
            await clock.tick()
            if clock._soul.task is not None:
                await clock._soul.task
            assert not queue.empty(), f"第 {day + 1} 天到点没有触发"
            await kernel.handle_proactive(queue.get_nowait())
        return root

    root = asyncio.run(scenario())

    assert len(_decisions(root)) == 2
    assert len(_proactive_messages(root)) == 2


def test_recurring_task_missed_during_downtime_runs_once_then_waits(tmp_path):
    """停机几天后只补跑一次，下次排到将来，不把错过的每一次都补发给用户。"""
    llm = ScriptTaskLLM([[_delta("每日提醒")]])
    long_ago = (datetime.now(SHANGHAI) - timedelta(days=5, minutes=5)).replace(microsecond=0)
    root, _reminder, _kernel_obj = _run(
        tmp_path, llm, ref="sch_missed", recur="daily", due_at=long_ago.isoformat())

    moved = [e for e in _events(root) if e.type == "scheduled_task_rescheduled"]
    assert len(moved) == 1
    assert datetime.fromisoformat(moved[0].payload["due_at"]) > datetime.now(SHANGHAI)


# ------------------------------------------------- AgentRunner 复用（任务模式入口）


def test_agent_runner_task_mode_reuses_bounded_loop():
    """同一 Runner 的任务入口：工具轮预算、无 assistant 落账、rounds_used 计数。"""

    async def scenario():
        storage = MemoryStorage()
        tools = FakeTaskTools(storage)
        llm = ScriptTaskLLM([
            [_call(name="intention_list", call_id="call_mode")],
            [_delta("完成")],
        ])
        runner = AgentRunner(
            storage, llm, None, tools,
            budget=2,
            budget_unit="tool_rounds",
            cap_hint="NOTICE",
            cap_fallback_text=None,
            persist_reply=False,
            context_factory=lambda _events: SimpleNamespace(
                system="sys", history=[], injected=[], tools=[], current=None,
            ),
        )
        user = new_event("message", None, role="user", content="任务", channel="web")
        chunks = [chunk async for chunk in runner.run(user)]
        return storage, tools, runner, chunks

    storage, tools, runner, chunks = asyncio.run(scenario())

    assert tools.executed == ["intention_list"]
    assert runner.result.state == "completed"
    assert runner.result.content == "完成"
    assert runner.result.rounds_used == 2
    assert [event.type for event in storage.events] == ["tool_call", "tool_result"]
    assert "".join(chunk.delta for chunk in chunks) == "完成"


# ----------------------------- 定时任务执行环继承主执行器根目录与授权


def test_task_ring_and_relay_executor_inherit_the_main_executors_roots_and_access_policy(
    tmp_path
):
    """_task_tools()（定时任务执行环）与 self._task_executor（对话接力执行器）
    都必须继承 Kernel 主执行器 self._tools 的真实 allowed_roots/base/
    access_policy——而不是各自按缺省（相对存储根目录的 data/、diary/，零访问闸）重新
    装配。这是修正"定时任务执行环现在拿不到正确根目录"的回归守卫。"""
    data_root = tmp_path / "data"
    data_root.mkdir()
    writer = MemoryEventStore(data_root)
    access_policy = SimpleNamespace(snapshot=lambda: None)
    main_tools = tools_registry.ToolExecutor(
        writer, base=tmp_path, allowed_roots=(data_root,),
        access_policy=access_policy,
    )

    kernel = Kernel(
        writer, asyncio.Queue(), object(), DummyBuilder(), RecordingRenderer(),
        tools=main_tools,
    )

    task_executor = kernel._task_executor
    task_tools = kernel._task_tools()

    for inherited in (task_executor, task_tools):
        assert inherited._roots == main_tools._roots
        assert inherited._base == main_tools._base
        assert inherited._access_policy is access_policy

    # 懒建单例：第二次取用同一个实例，不重复装配、不再次挤占全局工具运行时面。
    assert kernel._task_tools() is task_tools
