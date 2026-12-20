"""服务端持久随机身份（server_id）与 /identity 端点。

只使用 tmp_path 合成数据根；不读真实 data/、不访问网络。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.storage.server_identity import get_or_create_server_id

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read_identity(root) -> dict:
    return json.loads((root / "server_identity.json").read_text(encoding="utf-8"))


def test_server_id_is_unique_per_data_root(tmp_path):
    first = get_or_create_server_id(tmp_path / "one")
    second = get_or_create_server_id(tmp_path / "two")

    assert first != second
    assert uuid.UUID(first) != uuid.UUID(second)


def test_server_id_survives_restart_in_new_process(tmp_path):
    created = get_or_create_server_id(tmp_path)
    code = (
        "import sys;"
        "from src.storage.server_identity import get_or_create_server_id;"
        "print(get_or_create_server_id(sys.argv[1]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == created


def test_concurrent_first_boot_yields_single_identity(tmp_path):
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda _: get_or_create_server_id(tmp_path), range(8)))

    assert len(set(ids)) == 1
    assert _read_identity(tmp_path)["server_id"] == ids[0]


def test_concurrent_processes_yield_single_identity(tmp_path):
    code = (
        "import sys;"
        "from src.storage.server_identity import get_or_create_server_id;"
        "print(get_or_create_server_id(sys.argv[1]))"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path)],
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    outputs = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=60)
        assert process.returncode == 0, stderr
        outputs.append(stdout.strip())

    assert len(set(outputs)) == 1
    assert _read_identity(tmp_path)["server_id"] == outputs[0]


def test_identity_endpoint_returns_persistent_server_id(tmp_path):
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    client = TestClient(adapter.app)

    first = client.get("/identity")
    second = client.get("/identity")

    assert first.status_code == 200
    assert second.status_code == 200
    body = first.json()
    assert set(body) == {"server_id"}
    assert uuid.UUID(body["server_id"]).version == 4
    assert body["server_id"] == second.json()["server_id"]
    assert body["server_id"] == get_or_create_server_id(tmp_path)


def test_identity_endpoint_is_declaratively_absent_without_data_root():
    adapter = WebAdapter(SimpleNamespace(), asyncio.Queue())
    client = TestClient(adapter.app)

    response = client.get("/identity")

    assert response.status_code == 503
    body = response.json()
    assert body["error"] == "identity_unavailable" and body["detail"]
