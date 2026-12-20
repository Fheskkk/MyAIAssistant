"""初始形象下载 HTTP 面：幂等、状态模型、跳过/重试与错误码（本地假 HTTP）。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.companion.avatar_store import AvatarStore
from src.companion.default_avatar import DefaultAvatarService
from src.companion.skins import load_companion
from tests.default_avatar_support import (
    FakeHTTPServer,
    avatar_zip,
    write_avatar,
    write_companion_configs,
)


def _build(tmp_path, configs, *, max_attempts=6):
    root = tmp_path / "avatars"
    root.mkdir(exist_ok=True)
    store = AvatarStore(root, configs_dir=configs)
    service = DefaultAvatarService(
        avatar_store=store,
        data_root=tmp_path,
        configs_dir=configs,
        sleep=asyncio.sleep,
        random_uniform=lambda _a, _b: 0.0,
        max_attempts=max_attempts,
    )
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path),
        asyncio.Queue(),
        avatars_root=root,
        companion_configs_dir=configs,
        default_avatar_service=service,
    )
    adapter.companion_config = load_companion(configs)
    return adapter, service, root


def _wait(client, predicate, timeout=8.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        last = client.get("/companion/default-avatar/status").json()
        if predicate(last):
            return last
        time.sleep(0.02)
    raise AssertionError(f"等待状态超时：{last}")


def test_ensure_is_idempotent_and_status_reports_ready(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        adapter, _service, _root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            idle = client.get("/companion/default-avatar/status")
            assert idle.status_code == 200
            assert idle.json()["status"] == "idle"
            assert idle.json()["enabled"] is True
            assert idle.json()["avatar_id"] == "hiyori"

            first = client.post("/companion/default-avatar/ensure")
            assert first.status_code == 200
            second = client.post("/companion/default-avatar/ensure")
            assert second.status_code == 200

            ready = _wait(client, lambda body: body["status"] == "ready")
            assert ready["progress"]["percent"] == 100.0
            assert ready["auto_activated"] is True

            listing = client.get("/companion/avatars").json()
            assert listing["active_avatar_id"] == "hiyori"
            assert [row["id"] for row in listing["avatars"]] == ["hiyori"]

            # 幂等：已就绪后 ensure 不再触网
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            assert _wait(client, lambda body: body["status"] == "ready")["status"] == "ready"

    assert server.hits == 1


def test_status_exposes_downloading_progress_without_duplicate_download(tmp_path):
    payload = avatar_zip()
    gate = threading.Event()
    with FakeHTTPServer(payload, gate=gate) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        adapter, _service, _root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            downloading = _wait(
                client, lambda body: body["status"] == "downloading"
            )
            assert set(downloading["progress"]) == {
                "downloaded_bytes", "total_bytes", "percent"
            }
            # 并发/重复 ensure 不另起下载
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            gate.set()
            assert _wait(client, lambda body: body["status"] == "ready")["status"] == "ready"

    assert server.hits == 1


def test_skip_persists_and_manual_retry_clears_it(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        adapter, _service, _root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            skipped = client.post("/companion/default-avatar/skip")
            assert skipped.status_code == 200
            assert skipped.json()["status"] == "skipped"
            assert skipped.json()["reason"] == "user_skipped"

            assert client.post("/companion/default-avatar/ensure").status_code == 200
            assert client.get("/companion/default-avatar/status").json()["status"] == "skipped"

            retried = client.post("/companion/default-avatar/retry")
            assert retried.status_code == 200
            ready = _wait(client, lambda body: body["status"] == "ready")
            assert ready["status"] == "ready"

    assert server.hits == 1


def test_skip_survives_adapter_restart(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        adapter, service, _root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            assert client.post("/companion/default-avatar/skip").status_code == 200

        # 新适配器/新服务共用同一状态根 → 跳过标记恢复
        restarted_adapter, _restarted, _root = _build(tmp_path, configs)
        with TestClient(restarted_adapter.app) as client:
            status = client.get("/companion/default-avatar/status").json()
            assert status["status"] == "skipped"
            assert status["skipped"] is True
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            assert client.get("/companion/default-avatar/status").json()["status"] == "skipped"

    assert server.hits == 0


def test_unconfigured_download_returns_declarative_state_and_409_on_retry(tmp_path):
    payload = avatar_zip()
    configs = write_companion_configs(
        tmp_path,
        server_url="http://127.0.0.1:9/avatar.zip",
        payload=payload,
        default_enabled=False,
    )
    adapter, _service, _root = _build(tmp_path, configs)

    with TestClient(adapter.app) as client:
        status = client.get("/companion/default-avatar/status")
        assert status.status_code == 200
        assert status.json()["enabled"] is False
        assert status.json()["reason"] == "disabled"

        ensured = client.post("/companion/default-avatar/ensure")
        assert ensured.status_code == 200
        assert ensured.json()["status"] == "idle"

        retried = client.post("/companion/default-avatar/retry")
        assert retried.status_code == 409
        assert retried.json()["error"] == "default_avatar_unconfigured"


def test_missing_service_is_503_for_all_endpoints(tmp_path):
    configs = write_companion_configs(tmp_path)
    root = tmp_path / "avatars"
    root.mkdir()
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path),
        asyncio.Queue(),
        avatars_root=root,
        companion_configs_dir=configs,
        default_avatar_service=None,
    )
    adapter.default_avatar_service = None  # 显式缺席
    adapter.companion_config = load_companion(configs)

    with TestClient(adapter.app) as client:
        for method, path in (
            ("get", "/companion/default-avatar/status"),
            ("post", "/companion/default-avatar/ensure"),
            ("post", "/companion/default-avatar/skip"),
            ("post", "/companion/default-avatar/retry"),
        ):
            response = getattr(client, method)(path)
            assert response.status_code == 503
            assert response.json()["error"] == "default_avatar_unavailable"


def test_failure_state_and_manual_retry_over_http(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            size_bytes=len(payload) + 1,
        )
        adapter, _service, _root = _build(tmp_path, configs, max_attempts=1)

        with TestClient(adapter.app) as client:
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            failed = _wait(client, lambda body: body["status"] == "failed")
            assert failed["error"]["code"] == "size_mismatch"
            assert failed["attempts"] == 1
            assert failed["retry_exhausted"] is True
            assert failed["next_retry_at"] is None

            assert client.post("/companion/default-avatar/retry").status_code == 200
            assert _wait(client, lambda body: body["status"] == "failed")["attempts"] == 1

    assert server.hits == 2


def test_existing_avatar_ready_and_not_overwritten_over_http(tmp_path):
    root = tmp_path / "avatars"
    root.mkdir()
    write_avatar(root, "hiyori")
    marker = root / "hiyori" / "user-own.txt"
    marker.write_text("keep", encoding="utf-8")

    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        adapter, _service, _root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            ensured = client.post("/companion/default-avatar/ensure")
            assert ensured.status_code == 200
            assert ensured.json()["status"] == "ready"
            assert ensured.json()["reason"] == "avatar_present"

    assert marker.read_text(encoding="utf-8") == "keep"
    assert server.hits == 0


def test_existing_custom_avatar_still_downloads_and_is_listed(tmp_path):
    root = tmp_path / "avatars"
    root.mkdir()
    write_avatar(root, "dafish")
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            active_skin="dafish",
        )
        adapter, service, _root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            ready = _wait(client, lambda body: body["status"] == "ready")
            assert ready["reason"] == "downloaded_active_exists"
            assert ready["auto_activated"] is False

            listing = client.get("/companion/avatars").json()
            assert listing["active_avatar_id"] == "dafish"
            assert listing["default_avatar_id"] == "hiyori"
            assert {row["id"] for row in listing["avatars"]} == {"dafish", "hiyori"}
            assert next(row for row in listing["avatars"] if row["id"] == "hiyori")["active"] is False
            assert client.get("/companion/config").json()["id"] == "dafish"

            manifest = client.get("/companion/resources/manifest").json()
            hiyori_resources = [
                item for item in manifest["resources"]
                if item.get("avatar_id") == "hiyori"
            ]
            assert any(
                item["path"].endswith(".model3.json") for item in hiyori_resources
            )

    assert server.hits == 1


def test_delete_default_tombstone_restart_and_restore(tmp_path):
    root = tmp_path / "avatars"
    root.mkdir()
    write_avatar(root, "dafish")
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            active_skin="dafish",
        )
        adapter, service, _root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            _wait(client, lambda body: body["status"] == "ready")
            deleted = client.delete("/companion/avatars/hiyori")
            assert deleted.status_code == 200
            assert deleted.json()["removed_by_user"] is True

            status = client.get("/companion/default-avatar/status").json()
            assert status["status"] == "skipped"
            assert status["removed_by_user"] is True
            assert status["reason"] == "deleted_by_user"
            listing = client.get("/companion/avatars").json()
            assert [row["id"] for row in listing["avatars"]] == ["dafish"]
            manifest = client.get("/companion/resources/manifest").json()
            assert not any(
                item.get("avatar_id") == "hiyori" for item in manifest["resources"]
            )
            assert server.hits == 1

        # 重启：墓碑恢复，不自动重下
        restarted_adapter, restarted, _root = _build(tmp_path, configs)
        with TestClient(restarted_adapter.app) as client:
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            assert client.get("/companion/default-avatar/status").json()["status"] == "skipped"
            assert server.hits == 1

            assert client.post("/companion/default-avatar/retry").status_code == 200
            restored = _wait(client, lambda body: body["status"] == "ready")
            assert restored["reason"] == "downloaded_active_exists"
            assert restored["removed_by_user"] is False
            assert restarted.store.active_id() == "dafish"
            listing = client.get("/companion/avatars").json()
            assert {row["id"] for row in listing["avatars"]} == {"dafish", "hiyori"}

    assert server.hits == 2


def test_delete_active_default_is_rejected_then_close_allows_delete(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        adapter, service, root = _build(tmp_path, configs)

        with TestClient(adapter.app) as client:
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            _wait(client, lambda body: body["status"] == "ready")
            assert service.store.active_id() == "hiyori"

            rejected = client.delete("/companion/avatars/hiyori")
            assert rejected.status_code == 409
            assert rejected.json()["error"] == "avatar_in_use"
            assert "请先切换到其他形象或关闭虚拟形象" in rejected.json()["detail"]
            assert (root / "hiyori" / "avatar.json").is_file()
            assert client.get("/companion/config").json()["id"] == "hiyori"
            assert client.get("/companion/default-avatar/status").json()["status"] == "ready"

            closed = client.post("/companion/avatars/deactivate")
            assert closed.status_code == 200
            assert closed.json()["active_avatar_id"] == ""
            assert client.get("/companion/config").status_code == 503

            deleted = client.delete("/companion/avatars/hiyori")
            assert deleted.status_code == 200
            assert deleted.json()["removed_by_user"] is True
            assert not (root / "hiyori").exists()
            listing = client.get("/companion/avatars").json()
            assert listing["avatars"] == []
            assert listing["active_avatar_id"] == ""
            status = client.get("/companion/default-avatar/status").json()
            assert status["status"] == "skipped"
            assert status["removed_by_user"] is True


def test_default_download_failure_leaves_current_avatar_usable(tmp_path):
    root = tmp_path / "avatars"
    root.mkdir()
    write_avatar(root, "dafish")
    payload = avatar_zip()
    with FakeHTTPServer(payload, status=500) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            active_skin="dafish",
        )
        adapter, service, _root = _build(tmp_path, configs, max_attempts=1)

        with TestClient(adapter.app) as client:
            assert client.post("/companion/default-avatar/ensure").status_code == 200
            failed = _wait(client, lambda body: body["status"] == "failed")
            assert failed["error"]["code"] == "http_status"
            assert service.store.active_id() == "dafish"
            config = client.get("/companion/config")
            assert config.status_code == 200
            assert config.json()["id"] == "dafish"
            listing = client.get("/companion/avatars").json()
            assert [row["id"] for row in listing["avatars"]] == ["dafish"]
