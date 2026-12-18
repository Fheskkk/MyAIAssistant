"""LLM 管理写面与装载器使用运行时密钥，不依赖可写 .env。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from src.common import runtime_secrets
from src.llm import providers as llm_providers
from src.llm.provider_admin import ProviderAdminBridge


def _bridge(tmp_path: Path, *, providers: dict | None = None,
            roles: dict | None = None) -> ProviderAdminBridge:
    overlay = tmp_path / "models.local.yaml"
    tracked = tmp_path / "models.yaml"
    tracked_doc = {
        "config_version": 1,
        "providers": providers or {},
        "roles": roles or {},
    }
    tracked.write_text(yaml.safe_dump(tracked_doc, allow_unicode=True), encoding="utf-8")
    overlay.write_text(
        "config_version: 1\nproviders: {}\nroles: {}\n", encoding="utf-8")
    return ProviderAdminBridge(
        overlay, tracked_path=tracked, environ={},
        reload_hook=lambda: None, client_factory=lambda **_kwargs: None,
    )


def test_add_provider_writes_a_runtime_ref_and_leaves_env_untouched(tmp_path):
    env_file = tmp_path / ".env"
    original = "OPENAI_API_KEY=admin-managed\n"
    env_file.write_text(original, encoding="utf-8")
    bridge = _bridge(tmp_path)
    secret = "new-provider-secret"

    status, body = bridge.add_provider({
        "name": "custom", "base_url": "http://127.0.0.1:19000/v1",
        "api_key": secret,
    })

    assert status == 201, body
    assert body["api_key_ref"] == "runtime:providers/custom"
    doc = yaml.safe_load((tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert doc["providers"]["custom"] == {
        "base_url": "http://127.0.0.1:19000/v1",
        "api_key_ref": "runtime:providers/custom",
    }
    assert secret not in (tmp_path / "models.local.yaml").read_text(encoding="utf-8")
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    assert store.get("runtime:providers/custom") == secret
    assert bridge._environ == {}
    assert env_file.read_text(encoding="utf-8") == original


def test_url_edit_keeps_an_env_reference_and_a_new_key_replaces_it_with_a_runtime_ref(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("CUSTOM_API_KEY=old-secret\n", encoding="utf-8")
    bridge = _bridge(tmp_path, providers={
        "envref": {
            "base_url": "http://127.0.0.1:19001/v1",
            "api_key": "${CUSTOM_API_KEY}",
        },
    })

    status, _ = bridge.update_provider(
        "envref", {"base_url": "http://127.0.0.1:19002/v1"})
    assert status == 200
    doc = yaml.safe_load((tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert doc["providers"]["envref"]["api_key"] == "${CUSTOM_API_KEY}"

    status, _ = bridge.update_provider("envref", {"api_key": "replacement-secret"})
    assert status == 200
    doc = yaml.safe_load((tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert "api_key" not in doc["providers"]["envref"]
    assert doc["providers"]["envref"]["api_key_ref"] == "runtime:providers/envref"
    assert runtime_secrets.RuntimeSecretStore(
        tmp_path / "secrets.local.yaml").get("runtime:providers/envref") == "replacement-secret"
    assert env_file.read_text(encoding="utf-8") == "CUSTOM_API_KEY=old-secret\n"
    assert bridge._environ == {}


def test_delete_unreferenced_provider_removes_only_its_runtime_key(tmp_path):
    bridge = _bridge(tmp_path)
    for name in ("unused", "keep"):
        status, body = bridge.add_provider({
            "name": name, "base_url": "http://127.0.0.1:19000/v1",
            "api_key": f"{name}-secret",
        })
        assert status == 201, body

    status, _ = bridge.delete_provider("unused")

    assert status == 200
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    assert store.get("runtime:providers/unused") is None
    assert store.get("runtime:providers/keep") == "keep-secret"


def test_delete_guard_still_blocks_referenced_provider(tmp_path):
    bridge = _bridge(
        tmp_path,
        providers={"chat": {"base_url": "http://127.0.0.1:19000/v1", "api_key": ""}},
        roles={"chat": "chat/model"},
    )

    status, body = bridge.delete_provider("chat")

    assert status == 409
    assert "引用角色" in body["error"]


def test_loader_reads_runtime_ref_after_restart(monkeypatch, tmp_path):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    secret = "runtime-loader-secret"
    runtime_secrets.RuntimeSecretStore(config_dir / "secrets.local.yaml").set(
        "providers", "custom", secret)
    models_path = config_dir / "models.yaml"
    models_path.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {"custom": {
            "base_url": "http://127.0.0.1:19000/v1",
            "api_key_ref": "runtime:providers/custom",
        }},
        "roles": {"chat": "custom/test-model"},
    }), encoding="utf-8")
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(config_dir))

    config = llm_providers.load_chat_config(models_path, role="chat")

    assert config.api_key == secret
    assert secret not in models_path.read_text(encoding="utf-8")
    assert secret not in os.environ.values()


def test_merged_hot_reload_binding_reads_runtime_ref(monkeypatch, tmp_path):
    from src import main

    secret = "hot-reload-runtime-secret"
    runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml").set(
        "providers", "custom", secret)
    monkeypatch.setattr(llm_providers._paths, "local_config_dir", lambda: tmp_path)
    doc = {
        "providers": {"custom": {
            "base_url": "http://127.0.0.1:19000/v1",
            "api_key_ref": "runtime:providers/custom",
        }},
        "roles": {"chat": "custom/test-model"},
    }

    config = main._pa_config_from_doc(doc, "chat")

    assert config.api_key == secret
    assert config.provider == "custom"


def test_view_never_echoes_invalid_secret_shaped_ref(tmp_path):
    secret = "plaintext-accidentally-placed-in-ref"
    bridge = _bridge(tmp_path, providers={"custom": {
        "base_url": "http://127.0.0.1:19000/v1", "api_key_ref": secret,
    }})

    rows = bridge.view_providers()

    assert len(rows) == 1
    assert rows[0]["api_key_ref"] is None
    assert secret not in str(rows)


def test_corrupt_store_write_returns_safe_503_for_add_update_delete(tmp_path):
    bridge = _bridge(tmp_path, providers={"custom": {
        "base_url": "http://127.0.0.1:19000/v1",
        "api_key_ref": "runtime:providers/custom",
    }})
    secrets_path = tmp_path / "secrets.local.yaml"
    secrets_path.write_text("providers: [broken\n", encoding="utf-8")

    status, body = bridge.add_provider({
        "name": "newprovider", "base_url": "http://127.0.0.1:19001/v1",
        "api_key": "new-secret",
    })
    assert status == 503 and body["code"] == "config_write_failed"
    assert "new-secret" not in str(body)

    status, body = bridge.update_provider("custom", {"api_key": "updated-secret"})
    assert status == 503 and body["code"] == "config_write_failed"
    assert "updated-secret" not in str(body)

    status, body = bridge.delete_provider("custom")
    assert status == 503 and body["code"] == "config_write_failed"
    assert "部分生效" in body["error"]


def test_url_only_update_rejects_dual_refs_before_write(tmp_path):
    bridge = _bridge(tmp_path, providers={"custom": {
        "base_url": "http://127.0.0.1:19000/v1",
        "api_key": "${ADMIN_KEY}", "api_key_ref": "runtime:providers/custom",
    }})
    before = (tmp_path / "models.local.yaml").read_text(encoding="utf-8")

    status, body = bridge.update_provider(
        "custom", {"base_url": "http://127.0.0.1:19002/v1"})

    assert status == 400
    assert body["code"] == "invalid_key_reference"
    assert (tmp_path / "models.local.yaml").read_text(encoding="utf-8") == before


def test_provider_with_an_invalid_name_update_and_delete_are_controlled(tmp_path):
    bridge = _bridge(tmp_path, providers={"BadName": {
        "base_url": "http://127.0.0.1:19000/v1", "api_key": "plain-key",
    }})

    status, body = bridge.update_provider("BadName", {"api_key": "new-key"})
    assert status == 400 and body["code"] == "invalid_key_reference"
    assert "new-key" not in str(body)

    status, _ = bridge.delete_provider("BadName")
    assert status == 200  # 无 runtime 引用：删除不构造该名称的密钥引用。

    invalid_dir = tmp_path / "invalid-ref"
    invalid_dir.mkdir()
    bridge = _bridge(invalid_dir, providers={"BadName": {
        "base_url": "http://127.0.0.1:19000/v1",
        "api_key_ref": "runtime:providers/BadName",
    }})
    status, body = bridge.delete_provider("BadName")
    assert status == 400 and body["code"] == "invalid_key_reference"
    assert "部分生效" in body["error"]


def test_loader_rejects_dual_api_key_sources(tmp_path):
    models_path = tmp_path / "models.yaml"
    models_path.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {"custom": {
            "base_url": "http://127.0.0.1:19000/v1",
            "api_key": "${OPENAI_API_KEY}",
            "api_key_ref": "runtime:providers/custom",
        }},
        "roles": {"chat": "custom/test-model"},
    }), encoding="utf-8")

    with pytest.raises(RuntimeError, match="互斥"):
        llm_providers.load_chat_config(models_path, role="chat")
