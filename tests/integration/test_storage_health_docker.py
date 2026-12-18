"""真实 PostgreSQL Docker 存储健康测试；默认跳过。"""

from __future__ import annotations

import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from src.storage import health as storage_health

REPO_ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until_healthy(env: dict[str, str], data_root: Path, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = storage_health.collect(env, data_root=data_root)
        if result["postgres"]["status"] == "ok":
            return
        time.sleep(1)
    raise AssertionError("PostgreSQL 在等待期限内未就绪")


@pytest.fixture(scope="module")
def compose_project(tmp_path_factory):
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")

    project = f"assistant-health-{uuid.uuid4().hex[:8]}"
    pg_port = _free_port()
    data_root = tmp_path_factory.mktemp("health-data")
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(pg_port),
        "POSTGRES_DB": "assistant",
        "POSTGRES_USER": "assistant",
        "POSTGRES_PASSWORD": "assistant",
        "ASSISTANT_POSTGRES_DSN": f"postgresql://assistant:assistant@127.0.0.1:{pg_port}/assistant",
    }
    try:
        subprocess.run(
            ["docker", "compose", "up", "-d", "postgres"],
            cwd=REPO_ROOT, env=env, check=True, timeout=240,
        )
        _wait_until_healthy(env, data_root)
        yield project, env, data_root
    finally:
        subprocess.run(
            ["docker", "compose", "down", "-v", "--remove-orphans"],
            cwd=REPO_ROOT, env=env, check=False, timeout=120,
        )


def test_real_postgres_health_restart_and_outage(compose_project):
    _project, env, data_root = compose_project
    import psycopg

    initial = storage_health.collect(env, data_root=data_root)
    assert initial["postgres"]["status"] == "ok"
    assert initial["postgres"]["pgvector"]["installed"] is True
    assert initial["assets"]["status"] == "ok"

    with psycopg.connect(env["ASSISTANT_POSTGRES_DSN"]) as conn:
        with conn.cursor() as cursor:
            cursor.execute("CREATE TABLE task02_probe (id int PRIMARY KEY)")
            cursor.execute("INSERT INTO task02_probe VALUES (1)")

    subprocess.run(
        ["docker", "compose", "restart", "postgres"],
        cwd=REPO_ROOT, env=env, check=True, timeout=120,
    )
    _wait_until_healthy(env, data_root)

    with psycopg.connect(env["ASSISTANT_POSTGRES_DSN"]) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM task02_probe")
            assert cursor.fetchone() == (1,)

    subprocess.run(["docker", "compose", "stop", "postgres"], cwd=REPO_ROOT, env=env, check=True)
    postgres_down = storage_health.collect(env, data_root=data_root)
    assert postgres_down["postgres"]["status"] == "error"
    assert postgres_down["assets"]["status"] == "ok"

    subprocess.run(["docker", "compose", "start", "postgres"], cwd=REPO_ROOT, env=env, check=True)
    _wait_until_healthy(env, data_root)
