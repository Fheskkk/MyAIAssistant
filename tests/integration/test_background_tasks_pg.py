"""后台任务 PostgreSQL 持久化与交付幂等（Docker；默认跳过）。

运行：ASSISTANT_RUN_DOCKER_TESTS=1 python -m pytest tests/integration/test_background_tasks_pg.py -q
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import uuid
from pathlib import Path

import pytest

from src.kernel.background_tasks import BackgroundTaskService, PgTaskStore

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
    project = f"assistant-task12-{uuid.uuid4().hex[:8]}"
    env = {**os.environ, "COMPOSE_PROJECT_NAME": project,
           "ASSISTANT_POSTGRES_PORT": str(port),
           # 显式覆盖仓库 .env，避免测试误用生产 PG 凭据
           "POSTGRES_DB": "assistant", "POSTGRES_USER": "assistant",
           "POSTGRES_PASSWORD": "assistant"}
    dsn = f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant"
    try:
        subprocess.run(["docker", "compose", "up", "-d", "postgres"],
                       cwd=REPO_ROOT, env=env, check=True)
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
            cwd=REPO_ROOT, env=env, check=False,
        )


def _service(dsn):
    schema = f"task12_{uuid.uuid4().hex[:8]}"
    return BackgroundTaskService(PgTaskStore(dsn, schema=schema), None)


def test_pg_task_persistence_duplicate_create_and_delivery_claim(postgres_dsn):
    async def scenario():
        service = _service(postgres_dsn)
        first = await service.create(
            session_id="ses_pg", instruction="整理资料", title="整理资料",
            idempotency_key="pg-idem-1",
        )
        duplicate = await service.create(
            session_id="ses_pg", instruction="整理资料", title="整理资料",
            idempotency_key="pg-idem-1",
        )
        await service.transition(first.task_id, "running")
        await service.transition(
            first.task_id, "succeeded", result="完成", progress="已完成")
        claim_once = service.claim_delivery(first.task_id)
        claim_twice = service.claim_delivery(first.task_id)
        service.mark_delivered(first.task_id)
        return service, first, duplicate, claim_once, claim_twice

    service, first, duplicate, claim_once, claim_twice = asyncio.run(scenario())

    assert duplicate.task_id == first.task_id
    assert service.get(first.task_id).state == "succeeded"
    assert service.get(first.task_id).task_card["goal"] == "整理资料"
    assert service.get(first.task_id).task_card["user_original"] == "整理资料"
    assert claim_once is True
    assert claim_twice is False       # 同一任务的交付只允许领取一次
    assert service.get(first.task_id).delivery_state == "delivered"


def test_pg_stale_running_recovery_is_deterministic(postgres_dsn):
    async def scenario():
        service = _service(postgres_dsn)
        stale = await service.create(
            session_id="ses_pg", instruction="中断任务", title="中断任务")
        queued = await service.create(
            session_id="ses_pg", instruction="排队任务", title="排队任务")
        await service.transition(stale.task_id, "running")
        records = await service.recover()
        return service, stale, queued, records

    service, stale, queued, records = asyncio.run(scenario())

    states = {record.task_id: record.state for record in records}
    assert states[stale.task_id] == "failed"
    assert states[queued.task_id] == "queued"
    assert service.get(stale.task_id).error == "stale_after_restart"

    # 重启后再次恢复不得把 failed 改回 running / 重复执行
    async def second_recover():
        return await service.recover()

    again = asyncio.run(second_recover())
    states_again = {record.task_id: record.state for record in again}
    assert states_again[stale.task_id] == "failed"
    assert states_again[queued.task_id] == "queued"
