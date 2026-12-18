"""存储健康检查、配置选择与 Compose 合同测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.adapters.web import monitor as web_monitor
from src.storage import asset_backend_name
from src.storage import health as storage_health

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeCursor:
    def __init__(self):
        self._sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, sql, *_args):
        self._sql = sql

    def fetchone(self):
        if "SELECT version()" in self._sql:
            return ("PostgreSQL 16.4 on x86_64",)
        if "pg_extension" in self._sql:
            return ("0.8.0",)
        if "max(seq)" in self._sql:
            return (5,)
        if "projection_offsets" in self._sql:
            return (3,)
        return None

    def fetchall(self):
        return []


class _FakeConnection:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def cursor(self):
        return _FakeCursor()


def _env() -> dict[str, str]:
    return {
        "ASSISTANT_POSTGRES_DSN": "postgresql://assistant:super-secret@127.0.0.1:55432/assistant",
    }


def test_storage_health_reports_postgres_and_local_directory(tmp_path):
    result = storage_health.collect(
        _env(), pg_connect=lambda *_args, **_kwargs: _FakeConnection(),
        data_root=tmp_path,
    )

    assert result["authority"] == {
        "events": "postgres",
        "vectors": "postgres",
        "assets": "filesystem",
    }
    assert result["postgres"]["status"] == "ok"
    assert result["postgres"]["version"] == "PostgreSQL 16.4 on x86_64"
    assert result["postgres"]["pgvector"] == {"installed": True, "version": "0.8.0"}
    assert result["assets"]["status"] == "ok"
    assert result["assets"]["files"] == 0
    assert "super-secret" not in json.dumps(result)


def test_postgres_failure_does_not_hide_local_assets_and_secrets_stay_out(tmp_path):
    def failing_connect(_dsn, **_kwargs):
        raise RuntimeError("postgresql://assistant:super-secret@127.0.0.1:55432/assistant")

    result = storage_health.collect(
        _env(), pg_connect=failing_connect, data_root=tmp_path,
    )

    assert result["postgres"]["status"] == "error"
    assert result["postgres"]["error"] == "health_check_failed"
    assert result["assets"]["status"] == "ok"
    assert "super-secret" not in json.dumps(result)


def test_health_distinguishes_projection_lag(tmp_path):
    env = {
        **_env(),
        "ASSISTANT_EVENT_STORE": "postgres",
        "ASSISTANT_RETRIEVAL_STORE": "postgres",
        "ASSISTANT_POSTGRES_SCHEMA": "task19",
    }
    result = storage_health.collect(
        env, pg_connect=lambda *_args, **_kwargs: _FakeConnection(),
        data_root=tmp_path,
    )

    assert result["authority"] == {
        "events": "postgres",
        "vectors": "postgres",
        "assets": "filesystem",
    }
    assert result["projection"] == {
        "status": "lagging",
        "lag_events": 2,
        "applied_seq": 3,
    }


def test_filesystem_health_counts_current_assets_and_incoming(tmp_path):
    from src.storage.assets import AssetStore

    store = AssetStore(tmp_path)
    store.save(b"x", "png")
    store.incoming.mkdir(parents=True, exist_ok=True)
    stale_part = store.incoming / "stale.part"
    stale_part.write_bytes(b"partial")
    old_time = __import__("time").time() - 90000
    __import__("os").utime(stale_part, (old_time, old_time))

    result = storage_health.collect(
        {**_env(), "ASSISTANT_ASSET_STORE": "filesystem"},
        pg_connect=lambda *_args, **_kwargs: _FakeConnection(),
        data_root=tmp_path,
    )
    assert result["authority"]["assets"] == "filesystem"
    assert result["projection"]["status"] == "lagging"
    assert result["assets"]["status"] == "ok"
    assert result["assets"]["files"] == 1
    assert result["assets"]["stale_incoming"] == 1
    assert str(tmp_path) not in json.dumps(result)


def test_asset_store_selector_has_one_filesystem_implementation():
    assert asset_backend_name({}) == "filesystem"
    assert asset_backend_name({"ASSISTANT_ASSET_STORE": "filesystem"}) == "filesystem"
    for unsupported in ("s3", "gcs", "azure"):
        with pytest.raises(ValueError):
            asset_backend_name({"ASSISTANT_ASSET_STORE": unsupported})


def test_monitor_storage_route_returns_health(monkeypatch, tmp_path):
    expected = {
        "authority": {"events": "postgres", "vectors": "postgres", "assets": "filesystem"},
        "postgres": {"status": "ok"},
        "assets": {"status": "ok", "files": 0},
    }
    monkeypatch.setattr(web_monitor, "storage_health", lambda: expected)
    storage = type("Storage", (), {"root": tmp_path})()
    adapter = WebAdapter(storage, asyncio.Queue())

    response = TestClient(adapter.app).get("/monitor/storage")

    assert response.status_code == 200
    assert response.json() == expected


def test_compose_defines_only_postgres_backend_and_loopback_ports():
    compose_path = REPO_ROOT / "compose.yaml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    assert set(compose["services"]) == {"postgres", "backend"}
    assert "pgvector" in compose["services"]["postgres"]["image"]
    assert compose["services"]["postgres"]["volumes"]
    assert compose["services"]["postgres"]["healthcheck"]
    assert compose["services"]["backend"]["user"] in {"10001:10001", "10001"}
    assert compose["services"]["backend"]["volumes"]

    for service_name in ("postgres", "backend"):
        for port in compose["services"][service_name]["ports"]:
            assert str(port).startswith("127.0.0.1:")

    assert set(compose["volumes"]) == {"assistant-pg-data", "assistant-runtime"}

    init_sql = (REPO_ROOT / "deploy/postgres/initdb/01-pgvector.sql").read_text(encoding="utf-8")
    assert "CREATE EXTENSION IF NOT EXISTS vector" in init_sql
