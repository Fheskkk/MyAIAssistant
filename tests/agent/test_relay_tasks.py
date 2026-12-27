"""对话任务接力：任务卡、执行工具面与回流契约。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.events import new_event, validate_payload
from src.kernel.background_tasks import BackgroundTaskService, InMemoryTaskStore
from src.kernel.task_supervisor import build_agent_runner_factory
from src.tools import builtin
from src.tools.registry import REGISTRY, ToolExecutor, render_schemas


class MemoryStorage:
    root = "/nonexistent/relay-tasks"

    def __init__(self):
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


class SchemaTools:
    def __init__(self, names):
        self._schemas = [SimpleNamespace(name=name) for name in names]

    def render_schemas(self):
        return list(self._schemas)


def test_task_card_round_trips_through_acceptance_event_and_recovery():
    async def scenario():
        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await service.create(
            session_id="ses_relay",
            instruction="查清版本差异",
            title="版本差异",
            scope="只比较当前两个版本",
            output_format="三条以内结论",
            acceptance=["包含版本号", "不修改文件"],
            user_original="帮我查一下这两个版本差在哪",
        )
        restored = BackgroundTaskService(InMemoryTaskStore(), None)
        await restored.recover(storage.events)
        return record, restored.get(record.task_id), storage.events[0]

    record, recovered, event = asyncio.run(scenario())

    expected = {
        "goal": "查清版本差异",
        "scope": "只比较当前两个版本",
        "output_format": "三条以内结论",
        "acceptance": ["包含版本号", "不修改文件"],
        "user_original": "帮我查一下这两个版本差在哪",
    }
    assert record.task_card == expected
    assert recovered.task_card == expected
    assert event.payload["task_card"] == expected


def test_concurrent_idempotent_create_emits_one_acceptance_and_one_task():
    async def scenario():
        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        return await asyncio.gather(*[
            service.create(
                session_id="ses_relay", instruction="同一任务",
                idempotency_key="same-dispatch",
            )
            for _ in range(3)
        ]), storage

    records, storage = asyncio.run(scenario())

    assert len({record.task_id for record in records}) == 1
    assert len(storage.events) == 1


def test_exact_session_listing_does_not_mix_system_or_other_sessions():
    async def scenario():
        service = BackgroundTaskService(InMemoryTaskStore(), MemoryStorage())
        first = await service.create(session_id="ses_a", instruction="A")
        second = await service.create(session_id="ses_b", instruction="B")
        system = await service.create(session_id=None, instruction="系统")
        return service, first, second, system

    service, first, second, system = asyncio.run(scenario())

    assert [record.task_id for record in service.list_session("ses_a")] == [first.task_id]
    assert [record.task_id for record in service.list_session(None)] == [system.task_id]
    assert second.task_id not in {record.task_id for record in service.list_session(None)}


def test_recovery_never_overrides_suppressed_with_task_ref_message():
    async def scenario():
        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        await service.transition(
            record.task_id, "succeeded", delivery_state="suppressed"
        )
        await storage.append(new_event(
            "message", "ses_relay", role="assistant", content="旧可见回复",
            channel="web", model="fake-chat", task_ref=record.task_id,
        ))
        restored = BackgroundTaskService(InMemoryTaskStore(), None)
        await restored.recover(storage.events)
        return restored, record

    restored, record = asyncio.run(scenario())

    assert restored.get(record.task_id).delivery_state == "suppressed"


def test_recovery_requires_present_decision_before_marking_delivered():
    async def scenario():
        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        reply = new_event(
            "message", "ses_relay", role="assistant", content="有文本但未决策",
            channel="web", model="fake-chat", task_ref=record.task_id,
        )
        await storage.append(reply)
        first = BackgroundTaskService(InMemoryTaskStore(), None)
        await first.recover(storage.events)
        await storage.append(new_event(
            "tool_result", "ses_relay", call_id="call_present", ok=True,
            result=json.dumps({"task_id": record.task_id, "decision": "present"}),
        ))
        second = BackgroundTaskService(InMemoryTaskStore(), None)
        await second.recover(storage.events)
        return first.get(record.task_id), second.get(record.task_id), reply

    undecided, presented, reply = asyncio.run(scenario())

    assert undecided.delivery_state == "pending"
    assert presented.delivery_state == "delivered"
    assert presented.result_ref == reply.event_id


def test_instruction_only_task_gets_a_complete_task_card():
    async def scenario():
        service = BackgroundTaskService(InMemoryTaskStore(), MemoryStorage())
        return await service.create(session_id="ses_relay", instruction="整理资料")

    record = asyncio.run(scenario())

    assert record.task_card["goal"] == "整理资料"
    assert record.task_card["user_original"] == "整理资料"
    assert record.task_card["scope"]
    assert record.task_card["output_format"]
    assert record.task_card["acceptance"]


@pytest.mark.parametrize("field", ["scope", "output_format", "user_original"])
def test_blank_task_card_fields_are_rejected(field):
    async def scenario():
        service = BackgroundTaskService(InMemoryTaskStore(), MemoryStorage())
        values = {
            "scope": "范围",
            "output_format": "文本",
            "user_original": "原话",
        }
        values[field] = "  "
        await service.create(
            session_id="ses_relay", instruction="目标", acceptance=["验收"], **values
        )

    with pytest.raises(ValueError, match=field):
        asyncio.run(scenario())


def test_actual_executor_hard_rejects_dialogue_controls(monkeypatch):
    async def scenario():
        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        monkeypatch.setitem(
            builtin._RUNTIME, "task_supervisor", SimpleNamespace(submit=lambda _id: None)
        )
        executor = ToolExecutor(
            storage, blocked={"dispatch_task", "resolve_delivery"}
        )
        result = await executor.execute(
            call_id="call_nested", tool_name="dispatch_task",
            args={
                "goal": "嵌套任务", "scope": "范围", "output_format": "文本",
                "acceptance": ["验收"], "user_original": "原话",
            },
            session_id="ses_relay",
        )
        return service, result

    service, result = asyncio.run(scenario())

    assert result.payload["ok"] is False
    assert service.list() == []


def test_dispatch_task_creates_and_submits_without_canned_reply(monkeypatch):
    async def scenario():
        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        submitted = []
        supervisor = SimpleNamespace(
            submit=lambda task_id: submitted.append(task_id)
        )

        async def submit(task_id):
            submitted.append(task_id)
            return True

        supervisor.submit = submit
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        monkeypatch.setitem(builtin._RUNTIME, "task_supervisor", supervisor)
        executor = ToolExecutor(storage, whitelist={"dispatch_task"})
        args = {
            "title": "版本差异",
            "goal": "查清版本差异",
            "scope": "只读",
            "output_format": "三条结论",
            "acceptance": ["包含版本号"],
            "user_original": "帮我查两个版本差在哪",
        }
        result = await executor.execute(
            call_id="call_dispatch", tool_name="dispatch_task", args=args,
            session_id="ses_relay", turn_ref="evt_same_turn",
        )
        replayed = await executor.execute(
            call_id="call_regenerated", tool_name="dispatch_task", args=args,
            session_id="ses_relay", turn_ref="evt_same_turn",
        )
        return service, submitted, result, replayed

    service, submitted, result, replayed = asyncio.run(scenario())
    payload = json.loads(result.payload["result"])
    record = service.get(payload["task_id"])

    assert result.payload["ok"] is True
    assert payload == {"task_id": record.task_id, "state": "accepted"}
    assert json.loads(replayed.payload["result"])["task_id"] == record.task_id
    assert len(service.list()) == 1
    assert "收到" not in result.payload["result"]
    assert submitted == [record.task_id, record.task_id]
    assert record.task_card["user_original"] == "帮我查两个版本差在哪"


class ScriptLLM:
    model = "fake-chat"

    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = 0
        self.contexts = []

    async def chat(self, ctx):
        self.calls += 1
        self.contexts.append(ctx)
        for chunk in self.chunks:
            yield chunk


class ActualTools:
    def __init__(self):
        self.executed = []

    def render_schemas(self):
        return [SimpleNamespace(name="web_search")]

    def prepare_args(self, _name, args):
        return dict(args)

    async def execute(self, **kwargs):
        self.executed.append(kwargs)
        raise AssertionError("主对话不得同步执行实际工具")


class NullRenderer:
    def render(self, _chunk):
        return None


def _control_call(**overrides):
    args = {
        "title": "版本差异",
        "goal": "查清版本差异",
        "scope": "只读",
        "output_format": "三条结论",
        "acceptance": ["包含版本号"],
        "user_original": "帮我查两个版本差在哪",
    }
    args.update(overrides)
    return SimpleNamespace(
        delta="",
        call=SimpleNamespace(tool_name="dispatch_task", call_id="call_dispatch", args=args),
    )


def test_kernel_dispatches_and_completes_silent_turn_without_empty_assistant(
    tmp_path, monkeypatch
):
    async def scenario():
        from src.kernel.kernel import Kernel

        storage = MemoryStorage()
        storage.root = tmp_path / "events"
        storage.root.mkdir()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        submitted = []

        async def submit(task_id):
            submitted.append(task_id)
            return True

        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        monkeypatch.setitem(
            builtin._RUNTIME, "task_supervisor", SimpleNamespace(submit=submit)
        )
        llm = ScriptLLM([_control_call()])
        kernel = Kernel(
            storage, asyncio.Queue(), llm,
            SimpleNamespace(build=lambda *_args, **_kwargs: SimpleNamespace(
                system="system", history=[], injected=[], tools=[], current=None,
                current_parts=[],
            )),
            NullRenderer(), tools=ActualTools(),
        )
        user = new_event(
            "message", "ses_relay", role="user",
            content="帮我查两个版本差在哪", channel="web",
        )
        chunks = [chunk async for chunk in kernel.handle_message(user)]
        return storage, service, submitted, llm, chunks, kernel

    storage, service, submitted, llm, chunks, kernel = asyncio.run(scenario())

    assert llm.calls == 1
    assert len(submitted) == 1
    assert not [chunk for chunk in chunks if getattr(chunk, "delta", None)]
    assert not [event for event in storage.events if event.type == "message"
                and event.payload.get("role") == "assistant"]
    terminal = [event for event in storage.events if event.type == "turn_execution"][-1]
    assert terminal.payload["state"] == "completed"
    assert terminal.payload["reason"] == "model_silent"
    assert [message.role for message in kernel._folded.messages] == ["user"]


def test_kernel_never_falls_back_to_synchronous_actual_tools():
    async def scenario():
        from src.kernel.kernel import Kernel

        storage = MemoryStorage()
        actual = ActualTools()
        llm = ScriptLLM([
            SimpleNamespace(delta="稍后再查", call=None),
            SimpleNamespace(
                delta="", call=SimpleNamespace(
                    tool_name="web_search", call_id="call_web", args={"query": "版本"}
                )
            ),
        ])
        kernel = Kernel(
            storage, asyncio.Queue(), llm,
            SimpleNamespace(build=lambda *_args, **_kwargs: SimpleNamespace(
                system="system", history=[], injected=[], tools=[], current=None,
                current_parts=[],
            )),
            NullRenderer(), tools=actual,
        )
        user = new_event("message", "ses_relay", role="user", content="查版本", channel="web")
        chunks = [chunk async for chunk in kernel._handle_message_body(user)]
        return actual, chunks

    actual, chunks = asyncio.run(scenario())

    assert actual.executed == []
    assert "".join(getattr(chunk, "delta", "") or "" for chunk in chunks) == "稍后再查"


def _resolve_call(task_id, decision="present", reason=""):
    return SimpleNamespace(
        delta="",
        call=SimpleNamespace(
            tool_name="resolve_delivery",
            call_id=f"call_resolve_{decision}",
            args={"task_id": task_id, "decision": decision, "reason": reason},
        ),
    )


def _relay_builder():
    return SimpleNamespace(build=lambda *_args, **_kwargs: SimpleNamespace(
        system="system", history=[], injected=[], tools=[], current=None,
        current_parts=[],
    ))


async def _completed_task(service, *, result="查到的原始结果"):
    record = await service.create(
        session_id="ses_relay", instruction="查版本", user_original="帮我查版本"
    )
    await service.transition(record.task_id, "running")
    await service.transition(record.task_id, "succeeded", result=result, progress="已完成")
    return record


def test_pending_result_rides_next_user_turn_and_is_presented_by_model(monkeypatch):
    async def scenario():
        from src.kernel.kernel import Kernel

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = ScriptLLM([
            SimpleNamespace(delta="差异主要有两点", call=None),
            _resolve_call(record.task_id),
        ])
        kernel = Kernel(
            storage, asyncio.Queue(), llm, _relay_builder(), NullRenderer(),
            tools=ActualTools(),
        )
        kernel.task_service = service
        user = new_event("message", "ses_relay", role="user", content="继续", channel="web")
        chunks = [chunk async for chunk in kernel._handle_message_body(user)]
        return service, record, llm, chunks, storage

    service, record, llm, chunks, storage = asyncio.run(scenario())

    assert llm.calls == 1
    injected_text = "\n".join(chunk.content for chunk in llm.contexts[0].injected)
    assert "查到的原始结果" in injected_text
    assert record.task_id in injected_text
    assert service.get(record.task_id).delivery_state == "delivered"
    reply = [event for event in storage.events if event.type == "message"
             and event.payload.get("role") == "assistant"][-1]
    assert reply.payload["content"] == "差异主要有两点"
    assert service.get(record.task_id).result_ref == reply.event_id


def test_model_can_suppress_stale_result_and_remain_silent(monkeypatch):
    async def scenario():
        from src.kernel.kernel import Kernel

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = ScriptLLM([_resolve_call(record.task_id, "suppress", "用户已改问其他问题")])
        kernel = Kernel(
            storage, asyncio.Queue(), llm, _relay_builder(), NullRenderer(),
            tools=ActualTools(),
        )
        kernel.task_service = service
        user = new_event("message", "ses_relay", role="user", content="换个话题", channel="web")
        chunks = [chunk async for chunk in kernel._handle_message_body(user)]
        return service, record, chunks, storage

    service, record, chunks, storage = asyncio.run(scenario())

    assert service.get(record.task_id).delivery_state == "suppressed"
    assert not [chunk for chunk in chunks if getattr(chunk, "delta", None)]
    assert not [event for event in storage.events if event.type == "message"
                and event.payload.get("role") == "assistant"]


def test_timeout_delivery_is_generated_by_model_not_fixed_template(monkeypatch):
    async def scenario():
        from src.kernel.kernel import Kernel

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        assert service.claim_delivery(record.task_id) is True
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = ScriptLLM([
            SimpleNamespace(delta="我查完了，差异是接口调整", call=None),
            _resolve_call(record.task_id),
        ])
        kernel = Kernel(
            storage, asyncio.Queue(), llm, _relay_builder(), NullRenderer(),
            tools=ActualTools(),
        )
        kernel.task_service = service
        reply = await kernel.deliver_background_task(service.get(record.task_id))
        return service, record, reply, llm, storage

    service, record, reply, llm, storage = asyncio.run(scenario())

    assert llm.calls == 1
    assert reply.payload["content"] == "我查完了，差异是接口调整"
    assert "我已完成「" not in reply.payload["content"]
    assert reply.payload["task_ref"] == record.task_id
    assert service.get(record.task_id).delivery_state == "delivered"
    assert not [event for event in storage.events if event.type == "message"
                and event.payload.get("role") == "user"
                and event.payload.get("task_ref") == record.task_id]


class _StreamInterruptedLLM:
    """先产出一段文本，再在同一轮里抛异常（模拟 provider 流式中断）。"""

    model = "fake-chat"

    def __init__(self, text: str, failure: Exception) -> None:
        self._text = text
        self._failure = failure
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        yield SimpleNamespace(delta=self._text, call=None)
        raise self._failure


def test_delivery_turn_stream_interruption_with_partial_text_persists_incomplete_reply(
    monkeypatch,
):
    """交付轮：接力交付不可被用户取消，唯一可达的
    部分文本出口是流中断（interrupted）。中断前已产出非空文本时，和对话轮一样
    落一条 incomplete=True 的 assistant 消息，折入折叠态并置回执锚点。
    这条未完成回复不算交付：只有 present 决策才关闭待交付，被中断的交付轮没有做出
    决策，任务回到 pending，下一个对话轮或重启恢复时重新交付（用户可能先看到残篇、
    随后再收到完整交付；换来的是完整结果不会因为一次断流丢掉）。"""
    async def scenario():
        from src.kernel.kernel import Kernel

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        assert service.claim_delivery(record.task_id) is True
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = _StreamInterruptedLLM("我查完了，差异主要是", RuntimeError("断流"))
        kernel = Kernel(
            storage, asyncio.Queue(), llm, _relay_builder(), NullRenderer(),
            tools=ActualTools(),
        )
        kernel.task_service = service
        reply = await kernel.deliver_background_task(service.get(record.task_id))
        return kernel, service, record, reply, storage

    kernel, service, record, reply, storage = asyncio.run(scenario())

    assert reply is not None
    assert reply.payload["content"] == "我查完了，差异主要是"
    assert reply.payload["incomplete"] is True
    assert reply.payload["task_ref"] == record.task_id
    assert "system_notice" not in reply.payload
    assert "execution_failed" not in reply.payload
    session = kernel._folded
    assert session is not None
    assert any(m.event_id == reply.event_id for m in session.messages)
    assert kernel._round_anchors.get("ses_relay") == reply.event_id
    # 未完成回复不是交付：任务回到待交付（状态与事件流两处对账一致）
    assert service.get(record.task_id).delivery_state == "pending"
    assert kernel.background_task_delivered(record.task_id) is False


def test_user_turn_wins_delivery_race_without_second_model_call(monkeypatch):
    async def scenario():
        from src.kernel.kernel import Kernel
        from src.kernel.run_dispatcher import TaskResultDispatcher

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = ScriptLLM([
            SimpleNamespace(delta="顺带交付结果", call=None),
            _resolve_call(record.task_id),
        ])
        kernel = Kernel(
            storage, asyncio.Queue(), llm, _relay_builder(), NullRenderer(),
            tools=ActualTools(),
        )
        kernel.task_service = service
        dispatcher = TaskResultDispatcher(service, kernel, delay=0.02)
        await dispatcher.schedule(record.task_id)
        user = new_event("message", "ses_relay", role="user", content="继续", channel="web")
        chunks = [chunk async for chunk in kernel._handle_message_body(user)]
        await dispatcher.wait_all()
        return llm, chunks, service, record

    llm, chunks, service, record = asyncio.run(scenario())

    assert llm.calls == 1
    assert "".join(getattr(chunk, "delta", "") or "" for chunk in chunks) == "顺带交付结果"
    assert service.get(record.task_id).delivery_state == "delivered"


def test_timeout_delivery_waits_for_session_lock(monkeypatch):
    async def scenario():
        from src.kernel.kernel import Kernel

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        assert service.claim_delivery(record.task_id) is True
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = ScriptLLM([
            SimpleNamespace(delta="交付结果", call=None),
            _resolve_call(record.task_id),
        ])
        kernel = Kernel(
            storage, asyncio.Queue(), llm, _relay_builder(), NullRenderer(),
            tools=ActualTools(),
        )
        kernel.task_service = service
        lock = asyncio.Lock()
        kernel._turn_lock = lock
        await lock.acquire()
        delivery = asyncio.create_task(
            kernel.deliver_background_task(service.get(record.task_id))
        )
        await asyncio.sleep(0)
        calls_while_locked = llm.calls
        lock.release()
        await delivery
        return calls_while_locked, llm.calls

    calls_while_locked, final_calls = asyncio.run(scenario())

    assert calls_while_locked == 0
    assert final_calls == 1


def test_dispatcher_schedules_silence_timeout_instead_of_immediate_delivery(monkeypatch):
    async def scenario():
        from src.kernel.kernel import Kernel
        from src.kernel.run_dispatcher import TaskResultDispatcher

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await _completed_task(service)
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = ScriptLLM([
            SimpleNamespace(delta="结果已经整理好", call=None),
            _resolve_call(record.task_id),
        ])
        kernel = Kernel(
            storage, asyncio.Queue(), llm, _relay_builder(), NullRenderer(),
            tools=ActualTools(),
        )
        kernel.task_service = service
        dispatcher = TaskResultDispatcher(service, kernel, delay=0.02)
        accepted = await dispatcher.schedule(record.task_id)
        immediate_calls = llm.calls
        await dispatcher.wait_all()
        return accepted, immediate_calls, llm, service, record

    accepted, immediate_calls, llm, service, record = asyncio.run(scenario())

    assert accepted is True
    assert immediate_calls == 0
    assert llm.calls == 1
    assert service.get(record.task_id).delivery_state == "delivered"


def test_supervisor_total_timeout_returns_failure_card_with_task_and_partial_work():
    async def scenario():
        from src.kernel.task_supervisor import TaskSupervisor

        class BlockingRunner:
            def __init__(self):
                self.tool_events = []

            async def run(self, _event):
                await asyncio.Event().wait()
                yield None

        service = BackgroundTaskService(InMemoryTaskStore(), MemoryStorage())
        record = await service.create(
            session_id="ses_relay", instruction="整理资料", user_original="帮我整理资料"
        )
        supervisor = TaskSupervisor(
            service, lambda _record: BlockingRunner(), total_timeout_s=0.01,
        )
        await supervisor.submit(record.task_id)
        await supervisor.wait_all()
        return service, record

    service, record = asyncio.run(scenario())
    final = service.get(record.task_id)
    failure = json.loads(final.result)

    assert final.state == "failed"
    assert final.error == "任务总时长超时"
    assert failure["task_card"]["user_original"] == "帮我整理资料"
    assert failure["failed_step"] == "model_generation"
    assert failure["partial"] == []


def test_folded_history_keeps_only_task_reference_not_cards_or_execution_results():
    from src.llm.translate import translate
    from src.projections.folded import FoldedSession

    session = FoldedSession("ses_relay")
    session.apply(new_event(
        "message", "ses_relay", role="user", content="原始问题", channel="web"
    ))
    session.apply(new_event(
        "tool_call", "ses_relay", call_id="call_dispatch",
        tool_name="dispatch_task", args={"goal": "很长的任务目标", "user_original": "原始问题"},
    ))
    session.apply(new_event(
        "tool_result", "ses_relay", call_id="call_dispatch", ok=True,
        result='{"task_id": "tsk_relay", "state": "accepted"}',
    ))
    session.apply(new_event(
        "tool_call", "ses_relay", call_id="call_actual", tool_name="web_search",
        args={"query": "秘密查询"}, task_ref="tsk_relay",
    ))
    session.apply(new_event(
        "tool_result", "ses_relay", call_id="call_actual", ok=True,
        result="很大的执行结果", task_ref="tsk_relay",
    ))
    session.apply(new_event(
        "background_task", "ses_relay", task_id="tsk_relay", state="succeeded",
        title="任务", instruction="很长的任务目标", result="很大的执行结果",
        result_ref="evt_delivery", delivery_state="delivered",
    ))
    history = session.history_budget(8000)
    rendered = translate(SimpleNamespace(
        system="system", history=history, injected=[], current=None,
    ))

    assert [entry.kind for entry in history] == ["message", "task"]
    assert history[0].content == "原始问题"
    assert "tsk_relay" in history[1].content
    assert "evt_delivery" in history[1].content
    assert "很长的任务目标" not in history[1].content
    assert "很大的执行结果" not in history[1].content
    assert "秘密查询" not in history[1].content
    assert rendered[-1]["role"] == "system"
    assert "call_actual" in session.tool_pairs
    snapshot = session.to_dict()
    assert snapshot["tool_pairs"] == {}
    assert "秘密查询" not in json.dumps(snapshot, ensure_ascii=False)
    assert "很大的执行结果" not in json.dumps(snapshot, ensure_ascii=False)


def test_dialogue_execution_factory_uses_real_tools_not_scheduled_read_only_tools():
    actual_tools = SchemaTools([
        "web_search", "intention_create", "dispatch_task", "accounting_add_transaction"])
    scheduled_tools = SchemaTools(["web_search"])
    refreshes = []
    # 执行器偏偏提供了被禁名单里的全部工具：工厂的 schema 过滤必须独立把它们剔掉
    task_tools = SchemaTools(["web_search", "intention_create", *sorted(RELAY_BLOCKED_LITERAL)])
    kernel = SimpleNamespace(
        _tools=actual_tools,
        _task_executor=task_tools,
        _task_llm=None,
        _llm=SimpleNamespace(model="fake"),
        _storage=MemoryStorage(),
        _builder=SimpleNamespace(),
        _refresh_intention_view=lambda: refreshes.append("refresh"),
    )
    record = SimpleNamespace(
        title="版本差异",
        instruction="查清版本差异",
        task_card={
            "goal": "查清版本差异",
            "scope": "只读",
            "output_format": "三条结论",
            "acceptance": ["包含版本号"],
            "user_original": "帮我查两个版本差在哪",
        },
    )

    runner = build_agent_runner_factory(kernel)(record)
    ctx = runner._context_factory([])

    assert runner._tools is task_tools
    assert runner._tools is not actual_tools
    assert runner._tools is not scheduled_tools
    assert {schema.name for schema in ctx.tools} == {"web_search", "intention_create"}
    assert "帮我查两个版本差在哪" in ctx.system
    assert "定时任务执行环" not in ctx.system
    runner._hooks.on_tool_round(None, None)
    assert refreshes == ["refresh"]


# ---------------------------------------------------------------- 接力任务的工具面
# 接力任务不得使用的工具：两个控制动作（嵌套派发与交付决策只属于主对话）、AI 账本写，以及
# claude_code（外部 claude CLI 子进程，能绕开读授权闸直接读盘；用户决定接力任务不再提供）。
# 下面是字面值：集合的任何增删都必须同时改本测试，而不是悄悄漂移。
RELAY_BLOCKED_LITERAL = frozenset({
    "dispatch_task", "resolve_delivery", "accounting_add_transaction", "claude_code",
    # AI 文档区（笔记）写类/不可逆工具：接力任务只读，只留
    # notes_list / notes_read / notes_search / notes_trash_list。
    "notes_write", "notes_mkdir", "notes_move", "notes_delete", "notes_restore",
    "notes_trash_empty",
})


@pytest.fixture
def isolated_builtin_runtime(monkeypatch):
    """Kernel / ToolExecutor 构造会把 storage 与白名单根绑进 builtin 的进程级运行时槽位：
    在副本上进行，不污染其他用例。"""
    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))


def _real_relay_kernel():
    """生产形态的接力装配：Kernel 自建 _task_executor，继承主执行器的根、基点与访问闸。"""
    from src.kernel.kernel import Kernel

    storage = MemoryStorage()
    kernel = Kernel(
        storage, asyncio.Queue(), SimpleNamespace(model="fake-chat"), _relay_builder(),
        NullRenderer(), tools=ToolExecutor(storage),
    )
    return kernel, storage


def _relay_context_tool_names(kernel):
    record = SimpleNamespace(title="整理笔记", instruction="整理笔记", task_card=None)
    runner = build_agent_runner_factory(kernel)(record)
    return {schema.name for schema in runner._context_factory([]).tools}


def test_relay_executor_refuses_claude_code_without_spawning_a_process(
    monkeypatch, isolated_builtin_runtime
):
    spawned = []

    async def fake_spawn(*args, **_kwargs):
        spawned.append(args)
        raise RuntimeError("测试里不得真的拉起子进程")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    async def scenario():
        kernel, storage = _real_relay_kernel()
        call = dict(tool_name="claude_code", args={"task": "整理笔记"}, session_id="ses_relay")
        # 对照：不设限的执行器会去拉起子进程，说明 spawned 记录器看得见 claude_code 的调用
        await ToolExecutor(storage).execute(call_id="call_control", **call)
        spawned_by_control = len(spawned)
        spawned.clear()
        refused = await kernel._task_executor.execute(call_id="call_relay", **call)
        return spawned_by_control, refused

    spawned_by_control, refused = asyncio.run(scenario())

    assert spawned_by_control == 1
    assert spawned == []  # 接力执行器没有把调用交给子进程
    assert refused.payload["ok"] is False
    # 拒绝文案不能说"只能在主对话中使用"：claude_code 在主对话里同样没有
    assert refused.payload["result"] == "拒绝：claude_code 在当前执行环境不可用"


def test_relay_tool_surface_is_the_registry_minus_the_shared_blocked_constant(
    isolated_builtin_runtime
):
    from src.kernel.task_supervisor import RELAY_TASK_BLOCKED_TOOL_NAMES

    kernel, _storage = _real_relay_kernel()
    registered = {schema.name for schema in render_schemas()}

    assert RELAY_TASK_BLOCKED_TOOL_NAMES == RELAY_BLOCKED_LITERAL
    assert RELAY_BLOCKED_LITERAL <= registered  # 工具仍然注册，只是不提供给接力任务
    expected = registered - RELAY_TASK_BLOCKED_TOOL_NAMES
    assert {schema.name for schema in kernel._task_executor.render_schemas()} == expected
    assert _relay_context_tool_names(kernel) == expected


def test_scheduled_task_ring_tool_surface_is_exactly_the_autonomous_whitelist(
    isolated_builtin_runtime
):
    from src.kernel import task_runner

    kernel, _storage = _real_relay_kernel()

    # 接口契约：基础只读四件 + 知识家族 + 笔记只读工具（任务体不写用户可见区域）。
    assert task_runner.AUTONOMOUS_BASE_TOOL_NAMES == frozenset({
        "web_search", "read_file", "list_files", "intention_list",
    })
    assert task_runner.AUTONOMOUS_TOOL_WHITELIST == frozenset({
        "web_search", "read_file", "list_files", "intention_list",
        "knowledge_libraries", "knowledge_search", "knowledge_read",
        "notes_list", "notes_read", "notes_search", "notes_trash_list",
    })
    exposed = {schema.name for schema in kernel._task_tools().render_schemas()}
    assert exposed == task_runner.AUTONOMOUS_TOOL_WHITELIST


def test_main_dialogue_whitelist_is_exactly_the_pinned_literal_set():
    from src.main import _dialogue_tool_whitelist

    assert _dialogue_tool_whitelist() == frozenset({
        "dispatch_task", "resolve_delivery",
        "accounting_list_categories", "accounting_list_transactions",
        "accounting_get_stats", "accounting_add_transaction",
        "conversation_search", "conversation_read",
        "knowledge_libraries", "knowledge_search", "knowledge_read",
        # A8：意图五件 + 定时任务三件 + 只读文件两件 + 预算延期一件
        # （写与高危边界不变；定时任务与意图是独立实体，006-scheduled-task-decouple）
        "intention_create", "intention_update", "intention_complete",
        "intention_cancel", "intention_list",
        "scheduled_task_create", "scheduled_task_cancel", "scheduled_task_list",
        "read_file", "list_files", "request_tool_extension",
        # AI 文档区（笔记）：主对话十件（写与清空回收站只发生在主对话）
        "notes_list", "notes_read", "notes_search", "notes_write", "notes_mkdir",
        "notes_move", "notes_delete", "notes_restore",
        "notes_trash_list", "notes_trash_empty",
        # 图库备注：主对话直调（列图只读 + 写备注；任务体白名单不含它们）
        "gallery_list", "gallery_update_note",
        # 看图回看对话图片、看屏实时截屏（能力在场时注册，模型可直接调用）
        "look_image", "look_at_screen",
        # 形象表情/动作（当前激活形象有对应能力时注册，模型可直接调用）
        "avatar_set_expression", "avatar_play_motion", "avatar_clear_expression",
        # 生图（配置了生图渠道且主对话模型不带生图能力时可用）
        "image_gen",
    })
