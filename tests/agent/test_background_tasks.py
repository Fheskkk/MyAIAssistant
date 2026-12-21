"""持久后台任务、TaskSupervisor 与主对话统一交付（无 Docker）。

冻结的行为：
- 任务提交返回 202，列表与详情展示 queued 状态；
- 状态机 queued/running/waiting_for_input/succeeded/failed/cancelled；
- 执行体只写任务事实，不直接发聊天消息；终态先登记沉默计时，不立即交付；
- 同一会话的新消息可与执行并行；取消被接受后才进入 cancelled；
- 重启恢复：queued 继续、stale running 机械失败、已完成不重跑、不重复投递；
- 呈现/丢弃由主模型决策，未决策结果保持待交付。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from src.events import new_event, validate_payload
from src.kernel.background_tasks import (
    TERMINAL_TASK_STATES,
    BackgroundTaskService,
    InMemoryTaskStore,
)
from src.kernel.kernel import Kernel
from src.kernel.run_dispatcher import TaskResultDispatcher
from src.kernel.task_supervisor import TaskSupervisor
from src.storage.reader import iter_events


# ---------------------------------------------------------------- 测试替身


class MemoryStorage:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path("/nonexistent/background-tasks")
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


class FakeRunner:
    """可控后台执行体：可阻塞、可产出文本、可被取消。"""

    def __init__(self, *, content="整理完成", state="completed", reason=None,
                 started=None, release=None) -> None:
        self.content = content
        self.state = state
        self.reason = reason
        self.started = started
        self.release = release
        self.executed: list[str] = []
        self.cancelled = False
        self.result = SimpleNamespace(state=state, content=content, reason=reason)

    async def run(self, event):
        self.executed.append(str(event.payload.get("content") or ""))
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            await self.release.wait()
        if self.content:
            yield SimpleNamespace(delta=self.content, call=None)

    async def cancel(self, reason="user_stop"):
        self.cancelled = True
        if self.release is not None:
            self.release.set()


class ScriptLLM:
    model = "fake-chat"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def chat(self, _ctx):
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        for chunk in self.script[index]:
            yield chunk


class FakeTools:
    def prepare_args(self, _name, args):
        return dict(args)

    async def execute(self, **_kwargs):
        raise AssertionError("后台任务测试不应触达工具执行")


class DummyBuilder:
    def build(self, _session, event, with_current=True):
        return SimpleNamespace(
            system="system", history=[], injected=[], tools=[],
            current=event if with_current else None, current_parts=None,
        )


class NullRenderer:
    def render(self, _chunk):
        return None


def _delta(text):
    return SimpleNamespace(delta=text, call=None)


def _make_service(storage=None):
    return BackgroundTaskService(InMemoryTaskStore(), storage)


async def _wait_until(predicate, *, timeout=2.0):
    async def _poll():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=timeout)


# ---------------------------------------------------------------- 服务/状态机


def test_supervisor_runs_task_and_schedules_result_without_speaking():
    async def scenario():
        storage = MemoryStorage()
        service = _make_service(storage)
        runner = FakeRunner(content="资料整理完了")
        supervisor = TaskSupervisor(service, lambda _record: runner)
        kernel = Kernel(
            storage, asyncio.Queue(), ScriptLLM([[_delta("好的")]]),
            DummyBuilder(), NullRenderer(), tools=FakeTools(),
        )
        dispatcher = TaskResultDispatcher(service, kernel)
        supervisor._deliver = dispatcher.schedule

        record = await service.create(
            session_id="ses_bg", instruction="整理资料", title="整理资料",
        )
        assert await supervisor.submit(record.task_id) is True
        await supervisor.wait_all()

        final = service.get(record.task_id)
        # 重复登记沉默计时幂等，但不立即生成聊天消息。
        assert await dispatcher.schedule(record.task_id) is True
        messages = [
            event for event in storage.events
            if event.type == "message"
            and event.payload.get("role") == "assistant"
            and event.payload.get("task_ref") == record.task_id
        ]
        return final, runner, messages

    final, runner, messages = asyncio.run(scenario())

    assert final is not None
    assert final.state == "succeeded"
    assert final.terminal is True
    assert final.progress == "已完成"
    assert final.delivery_state == "pending"
    assert runner.executed and "整理资料" in runner.executed[0]
    assert messages == []


def test_cancel_queued_task_is_accepted_without_running_worker():
    async def scenario():
        storage = MemoryStorage()
        service = _make_service(storage)
        runner = FakeRunner(started=asyncio.Event())
        supervisor = TaskSupervisor(service, lambda _record: runner)
        kernel = Kernel(
            storage, asyncio.Queue(), ScriptLLM([[_delta("好")]]),
            DummyBuilder(), NullRenderer(), tools=FakeTools(),
        )
        dispatcher = TaskResultDispatcher(service, kernel)
        supervisor._deliver = dispatcher.schedule

        record = await service.create(
            session_id="ses_bg", instruction="整理资料", title="整理资料",
        )
        accepted = await supervisor.cancel(record.task_id)
        submitted = await supervisor.submit(record.task_id)
        await supervisor.wait_all()
        return accepted, submitted, runner, service.get(record.task_id), storage

    accepted, submitted, runner, final, storage = asyncio.run(scenario())

    assert accepted is True
    assert submitted is False
    assert runner.executed == []          # 未启动执行体 = 零副作用
    assert final.state == "cancelled"
    assert final.terminal is True
    messages = [
        event for event in storage.events
        if event.type == "message" and event.payload.get("task_ref") == final.task_id
    ]
    assert final.delivery_state == "pending"
    assert messages == []


def test_cancel_race_completed_wins_or_cancelled_wins_deterministically():
    async def scenario():
        storage = MemoryStorage()
        service = _make_service(storage)
        started = asyncio.Event()
        release = asyncio.Event()
        runner = FakeRunner(
            started=started, release=release, content="后台结果")
        supervisor = TaskSupervisor(service, lambda _record: runner)
        record = await service.create(
            session_id="ses_bg", instruction="长任务", title="长任务",
        )
        await supervisor.submit(record.task_id)
        await asyncio.wait_for(started.wait(), timeout=2)

        # 执行体先完成 → 完成态已提交，随后取消被拒（409 语义）
        await service.transition(
            record.task_id, "succeeded", result="后台结果", progress="已完成")
        refused = await supervisor.cancel(record.task_id)
        release.set()
        await supervisor.wait_all()
        completed = service.get(record.task_id)

        # 另一任务：取消先提交 → 执行体完成结果不覆盖取消
        release2 = asyncio.Event()
        started2 = asyncio.Event()
        runner2 = FakeRunner(started=started2, release=release2, content="迟到结果")
        supervisor2 = TaskSupervisor(service, lambda _record: runner2)
        record2 = await service.create(
            session_id="ses_bg", instruction="长任务2", title="长任务2",
        )
        await supervisor2.submit(record2.task_id)
        await asyncio.wait_for(started2.wait(), timeout=2)
        accepted = await supervisor2.cancel(record2.task_id)
        release2.set()
        await supervisor2.wait_all()
        cancelled = service.get(record2.task_id)
        return refused, completed, accepted, cancelled

    refused, completed, accepted, cancelled = asyncio.run(scenario())

    assert refused is False
    assert completed.state == "succeeded"
    assert accepted is True
    assert cancelled.state == "cancelled"
    assert runner_final_state(cancelled) is True


def runner_final_state(record) -> bool:
    return record.terminal


def test_restart_recovery_resumes_queued_and_never_repeats_side_effects():
    async def first_run():
        storage = MemoryStorage()
        service = _make_service(storage)
        done = await service.create(
            session_id="ses_bg", instruction="已完成任务", title="已完成任务",
        )
        await service.transition(done.task_id, "running")
        await service.transition(
            done.task_id, "succeeded", result="完成", progress="已完成")

        stale = await service.create(
            session_id="ses_bg", instruction="运行中任务", title="运行中任务",
        )
        await service.transition(stale.task_id, "running")

        queued = await service.create(
            session_id="ses_bg", instruction="排队任务", title="排队任务",
        )
        return storage, done, stale, queued

    storage, done, stale, queued = asyncio.run(first_run())

    async def restart():
        service = BackgroundTaskService(InMemoryTaskStore(), None)
        await service.recover(storage.events)
        runner = FakeRunner(content="排队任务完成")
        supervisor = TaskSupervisor(service, lambda _record: runner)
        await supervisor.recover()
        await supervisor.wait_all()
        return service, runner

    service, runner = asyncio.run(restart())

    done_after = service.get(done.task_id)
    stale_after = service.get(stale.task_id)
    queued_after = service.get(queued.task_id)

    # 已完成不重跑、不重复产生执行体副作用
    assert done_after.state == "succeeded"
    assert stale_after.state == "failed"
    assert stale_after.error == "stale_after_restart"
    assert queued_after.state == "succeeded"
    assert runner.executed and "排队任务" in runner.executed[0]
    assert len(runner.executed) == 1


def test_main_chat_continues_while_background_task_runs(tmp_path):
    async def scenario():
        storage = MemoryStorage(root=tmp_path / "data")
        (tmp_path / "data").mkdir()
        service = _make_service(storage)
        started = asyncio.Event()
        release = asyncio.Event()
        runner = FakeRunner(started=started, release=release, content="后台完成")
        supervisor = TaskSupervisor(service, lambda _record: runner)
        kernel = Kernel(
            storage, asyncio.Queue(), ScriptLLM([[_delta("主对话回答")]]),
            DummyBuilder(), NullRenderer(), tools=FakeTools(),
        )
        dispatcher = TaskResultDispatcher(service, kernel)
        supervisor._deliver = dispatcher.schedule

        record = await service.create(
            session_id="ses_bg", instruction="长任务", title="长任务",
        )
        await supervisor.submit(record.task_id)
        await asyncio.wait_for(started.wait(), timeout=2)
        assert service.get(record.task_id).state == "running"

        user = new_event(
            "message", "ses_bg", role="user", content="同时问一句", channel="web")
        chunks = [chunk async for chunk in kernel.handle_message(user)]
        chat_text = "".join(getattr(chunk, "delta", "") for chunk in chunks)

        release.set()
        await supervisor.wait_all()
        return chat_text, service.get(record.task_id), storage

    chat_text, final, storage = asyncio.run(scenario())

    assert chat_text == "主对话回答"
    assert final.state == "succeeded"
    assert final.delivery_state == "pending"
    messages = [
        event for event in storage.events
        if event.type == "message" and event.payload.get("task_ref") == final.task_id
    ]
    assert messages == []


# ---------------------------------------------------------------- HTTP 面


def test_task_routes_accept_query_and_cancel(tmp_path):
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter

    service = BackgroundTaskService(InMemoryTaskStore(), None)
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        task_service=service,
    )
    client = TestClient(adapter.app)

    created = client.post(
        "/tasks",
        json={"instruction": "整理资料", "title": "整理资料"},
    )
    assert created.status_code == 202
    body = created.json()
    assert body["state"] == "accepted"
    task_id = body["task_id"]
    assert task_id.startswith("tsk_")

    listed = client.get("/tasks")
    assert listed.status_code == 200
    assert [item["task_id"] for item in listed.json()["tasks"]] == [task_id]
    assert listed.json()["tasks"][0]["state"] == "queued"
    # 单时间线：任务公开视图不再暴露 session_id
    assert "session_id" not in listed.json()["tasks"][0]

    detail = client.get(f"/tasks/{task_id}")
    assert detail.status_code == 200
    assert detail.json()["state"] == "queued"
    assert "instruction" not in detail.json()

    cancelled = client.post(f"/tasks/{task_id}/cancel")
    assert cancelled.status_code == 202
    assert cancelled.json() == {"task_id": task_id, "state": "accepted"}
    assert client.get(f"/tasks/{task_id}").json()["state"] == "cancelled"

    again = client.post(f"/tasks/{task_id}/cancel")
    assert again.status_code == 409
    assert client.get("/tasks/tsk_missing").status_code == 404


def test_task_routes_degrade_503_without_service(tmp_path):
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter

    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    client = TestClient(adapter.app)

    assert client.get("/tasks").status_code == 503
    assert client.post("/tasks", json={"instruction": "x"}).status_code == 503
    assert client.post("/tasks/tsk_x/cancel").status_code == 503
