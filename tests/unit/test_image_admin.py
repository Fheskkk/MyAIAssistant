"""生图渠道管理桥：设置页配置生图渠道/绑定模型，密钥只落本机密钥文件。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import yaml
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.common import runtime_secrets
from src.image import admin as image_admin
from src.image import providers as image_providers


def _bridge(tmp_path: Path, *, tracked: dict | None = None, reload_hook=None):
    tracked_path = tmp_path / "image.yaml"
    tracked_path.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {},
        **(tracked or {}),
    }), encoding="utf-8")
    overlay = tmp_path / "image.local.yaml"
    overlay.write_text("config_version: 1\nproviders: {}\n", encoding="utf-8")
    return image_admin.ImageAdminBridge(
        overlay,
        tracked_path=tracked_path,
        reload_hook=reload_hook,
        environ={},
    )


def test_image_provider_add_update_delete_use_the_runtime_secret_store(tmp_path):
    reloads: list[int] = []
    bridge = _bridge(tmp_path, reload_hook=lambda: reloads.append(1))

    status, body = bridge.add_provider({
        "name": "bailian",
        "vendor": "bailian_wanx",
        "base_url": "https://dashscope.aliyuncs.com/api/v1/",
        "api_key": "image-secret-1",
    })
    assert status == 201, body
    assert body["api_key_ref"] == "runtime:image/bailian"
    overlay_text = (tmp_path / "image.local.yaml").read_text(encoding="utf-8")
    assert "image-secret-1" not in overlay_text
    doc = yaml.safe_load(overlay_text)
    assert doc["providers"]["bailian"]["vendor"] == "bailian_wanx"
    assert doc["providers"]["bailian"]["base_url"] == "https://dashscope.aliyuncs.com/api/v1"
    assert doc["providers"]["bailian"]["api_key_ref"] == "runtime:image/bailian"
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    assert store.get("runtime:image/bailian") == "image-secret-1"
    assert reloads == [1]

    rows = bridge.view_providers()
    assert rows[0]["name"] == "bailian"
    assert rows[0]["vendor"] == "bailian_wanx"
    assert rows[0]["vendor_ok"] is True
    assert rows[0]["api_key_set"] is True
    assert "image-secret-1" not in repr(rows)

    status, _ = bridge.update_provider("bailian", {
        "base_url": "https://dashscope.aliyuncs.com/api/v1",
    })
    assert status == 200
    assert store.get("runtime:image/bailian") == "image-secret-1"

    status, _ = bridge.update_provider("bailian", {"api_key": "image-secret-2"})
    assert status == 200
    assert store.get("runtime:image/bailian") == "image-secret-2"

    status, body = bridge.delete_provider("bailian")
    assert status == 200, body
    assert store.get("runtime:image/bailian") is None
    assert bridge.view_providers() == []


def test_image_provider_and_binding_validation(tmp_path):
    bridge = _bridge(tmp_path)
    assert bridge.add_provider({
        "name": "bad", "vendor": "nope", "base_url": "https://x.test", "api_key": "k",
    })[0] == 400
    assert bridge.add_provider({
        "name": "Bad Name", "vendor": "openai_images",
        "base_url": "https://x.test", "api_key": "k",
    })[0] == 400
    assert bridge.add_provider({
        "name": "p1", "vendor": "openai_images",
        "base_url": "https://x.test/v1", "api_key": "k",
    })[0] == 201
    assert bridge.add_provider({
        "name": "p1", "vendor": "openai_images",
        "base_url": "https://x.test/v1", "api_key": "k",
    })[0] == 409

    assert bridge.set_binding({"model": "missing/model"})[0] == 400
    assert bridge.set_binding({"model": "bare-model"})[0] == 400
    status, body = bridge.set_binding({"model": "p1/gpt-image-1"})
    assert status == 200, body
    assert bridge.view_binding() == "p1/gpt-image-1"

    status, body = bridge.delete_provider("p1")
    assert status == 409
    assert "被生图绑定引用" in body["error"]

    status, body = bridge.set_binding({"model": ""})
    assert status == 200, body
    assert bridge.view_binding() == ""
    assert bridge.delete_provider("p1")[0] == 200


def test_image_admin_http_routes_roundtrip(tmp_path):
    bridge = _bridge(tmp_path)
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, image_admin=bridge,
    )
    client = TestClient(adapter.app)

    listed = client.get("/config/image/providers")
    assert listed.status_code == 200
    assert listed.json() == {
        "providers": [],
        "available_vendors": ["bailian_wanx", "openai_images"],
        "binding": "",
    }

    created = client.post("/config/image/providers", json={
        "name": "bailian",
        "vendor": "bailian_wanx",
        "base_url": "https://dashscope.aliyuncs.com/api/v1",
        "api_key": "http-secret",
    })
    assert created.status_code == 201, created.text
    assert "http-secret" not in created.text

    bound = client.put("/config/image/binding", json={
        "model": "bailian/wanx2.1-t2i-turbo",
    })
    assert bound.status_code == 200, bound.text
    view = client.get("/config/image/providers").json()
    assert view["binding"] == "bailian/wanx2.1-t2i-turbo"
    assert view["providers"][0]["api_key_set"] is True
    assert "http-secret" not in str(view)

    blocked = client.delete("/config/image/providers/bailian")
    assert blocked.status_code == 409
    assert client.put("/config/image/binding", json={"model": ""}).status_code == 200
    assert client.delete("/config/image/providers/bailian").status_code == 200


def test_image_client_resolves_runtime_secret_from_overlay(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    assert bridge.add_provider({
        "name": "compat",
        "vendor": "openai_images",
        "base_url": "https://images.test/v1",
        "api_key": "runtime-key-secret",
    })[0] == 201
    assert bridge.set_binding({"model": "compat/gpt-image-1"})[0] == 200

    monkeypatch.setattr(image_providers._paths, "local_config_dir", lambda environ=None: tmp_path)
    monkeypatch.setattr(
        image_providers, "sources",
        lambda: type("Src", (), {
            "explicit": None,
            "tracked": tmp_path / "image.yaml",
            "local": tmp_path / "image.local.yaml",
        })(),
    )
    cfg = image_providers.load_image_config()
    client = image_providers.build_image_client(cfg)
    assert client is not None
    assert client.model == "gpt-image-1"
    assert client.api_key == "runtime-key-secret"
    assert client.base_url == "https://images.test/v1"
