"""真实 PostgreSQL run store 集成测试（Docker；默认跳过）。

运行：ASSISTANT_RUN_DOCKER_TESTS=1 python -m pytest tests/integration/test_agent_runs.py -q
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.events import new_event
from src.projections.conversations import message_view
from src.storage.runs import PgRunStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def postgres_dsn():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")

    port = _free_port()
    project = f"assistant-task10-{uuid.uuid4().hex[:8]}"
    env = {**os.environ, "COMPOSE_PROJECT_NAME": project, "ASSISTANT_POSTGRES_PORT": str(port)}
    dsn = f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant"
    try:
        subprocess.run(["docker", "compose", "up", "-d", "postgres"], cwd=REPO_ROOT, env=env, check=True)
        import psycopg

        for _attempt in range(60):
            try:
                with psycopg.connect(dsn, connect_timeout=1) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT 1")
                        cursor.fetchone()
                break
            except psycopg.OperationalError:
                import time

                time.sleep(1)
        else:
            raise AssertionError("PostgreSQL 未就绪")
        yield dsn
    finally:
        subprocess.run(
            ["docker", "compose", "down", "-v", "--remove-orphans"],
            cwd=REPO_ROOT,
            env=env,
            check=False,
        )


def test_pg_run_store_start_update_idempotent_and_stale(postgres_dsn):
    schema = f"task10_{uuid.uuid4().hex[:8]}"
    store = PgRunStore(postgres_dsn, schema=schema)
    first = store.start(
        execution_ref="evt_exec_1", turn_ref="evt_user_1",
        session_id="ses_1", idempotency_key="evt_user_1",
    )
    assert first.state == "running"

    duplicate = store.start(
        execution_ref="evt_exec_2", turn_ref="evt_user_1",
        session_id="ses_1", idempotency_key="evt_user_1",
    )
    assert duplicate.execution_ref == "evt_exec_1"
    assert duplicate.state == "running"

    store.update("evt_exec_1", "completed")
    assert store.get_by_turn("evt_user_1").state == "completed"

    # completed 幂等：同 idempotency key 再 start 不重开
    again = store.start(
        execution_ref="evt_exec_3", turn_ref="evt_user_1",
        session_id="ses_1", idempotency_key="evt_user_1",
    )
    assert again.state == "completed"
    assert again.execution_ref == "evt_exec_1"

    # stale started/running → failed
    store.start(
        execution_ref="evt_exec_stale", turn_ref="evt_user_2",
        session_id="ses_2", idempotency_key="evt_user_2",
    )
    stale = store.recover_stale(reason="stale_started")
    assert [row.turn_ref for row in stale] == ["evt_user_2"]
    assert store.get_by_turn("evt_user_2").state == "failed"
    assert store.get_by_turn("evt_user_2").reason == "stale_started"


def test_pg_kernel_restart_and_idempotency(postgres_dsn, tmp_path):
    schema = f"task10_{uuid.uuid4().hex[:8]}"
    os.environ["ASSISTANT_EVENT_STORE"] = "postgres"
    os.environ["ASSISTANT_POSTGRES_DSN"] = postgres_dsn
    os.environ["ASSISTANT_POSTGRES_SCHEMA"] = schema
    try:
        from src.storage.pg_event_store import OutboxQueue, PgEventStore

        store = PgEventStore(
            postgres_dsn, root=tmp_path, schema=schema, message_view=message_view)
        run_store = PgRunStore(postgres_dsn, schema=schema)

        from src.kernel.kernel import Kernel

        class Tools:
            def __init__(self):
                self.executed = []

            def prepare_args(self, _name, args):
                return dict(args)

            async def execute(self, *, call_id, tool_name, args, session_id, turn_ref, **_kwargs):
                self.executed.append(tool_name)
                result = new_event(
                    "tool_result", session_id, call_id=call_id, ok=True,
                    result="已记录", turn_ref=turn_ref,
                )
                await store.append(result)
                return result

        class LLM:
            model = "fake-chat"

            def __init__(self):
                self.calls = 0

            async def chat(self, _ctx):
                self.calls += 1
                if self.calls == 1:
                    yield SimpleNamespace(
                        delta="",
                        call=SimpleNamespace(
                            tool_name="intention_create", call_id="call_pg",
                            args={"title": "买牛奶", "horizon": "today"},
                        ),
                    )
                else:
                    yield SimpleNamespace(delta="已经记下", call=None)

        class Builder:
            def build(self, session, event, with_current=True):
                return SimpleNamespace(
                    system="system", history=list(session.messages), injected=[], tools=[],
                    current=event if with_current else None, current_parts=None,
                )

        async def scenario():
            kernel = Kernel(
                store, OutboxQueue(store), LLM(), Builder(), None,
                tools=Tools(), run_store=run_store,
            )
            user = new_event("message", "ses_pg_run", role="user", content="记一下", channel="web")
            await store.append(user)
            chunks = [chunk async for chunk in kernel.handle_message(user)]
            duplicate = [chunk async for chunk in kernel.handle_message(user)]
            return kernel, user, chunks, duplicate

        kernel, user, chunks, duplicate = asyncio.run(scenario())
        # 工具被拒后模型仍会收到 tool_result 并给出最终回复；这里保护的是首轮
        # 正常收尾、重复投递被忽略，而不是首轮没有文本。
        assert "".join(getattr(c, "delta", "") for c in chunks) == "已经记下"
        assert duplicate == []
        assert run_store.get_by_turn(user.event_id).state == "completed"
    finally:
        for key in ("ASSISTANT_EVENT_STORE", "ASSISTANT_POSTGRES_DSN", "ASSISTANT_POSTGRES_SCHEMA"):
            os.environ.pop(key, None)
