"""渠道/模型启停的 HTTP 读写面与 setup-status / chat 阻断口径（合成配置，零网络）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import yaml
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.llm.provider_admin import ProviderAdminBridge


def _make(tmp_path):
    tracked = tmp_path / "models.yaml"
    tracked.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {
            "custom": {
                "base_url": "http://127.0.0.1:19000/v1",
                "api_key": "local-noop",
            },
        },
        "roles": {
            "chat": "custom/chat-model",
            "embedding": "custom/embed-model",
        },
    }, allow_unicode=True), encoding="utf-8")
    overlay = tmp_path / "models.local.yaml"
    overlay.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {},
        "roles": {},
        "model_library": {
            "custom/chat-model": {
                "category": "文本",
                "input_modalities": ["文本"],
                "output_modalities": ["文本"],
                "price": {"input": 1},
                "enabled": True,
            },
            "custom/embed-model": {
                "category": "向量",
                "input_modalities": ["文本"],
                "output_modalities": ["向量"],
                "price": {},
                "enabled": True,
            },
        },
    }, allow_unicode=True), encoding="utf-8")
    bridge = ProviderAdminBridge(
        overlay,
        tracked_path=tracked,
        environ={},
        http_get=lambda url, **kwargs: {"data": [{"id": "chat-model"}]},
    )
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, provider_admin=bridge,
    )

    import src.main as main

    adapter._setup_status_source = main._setup_status_source(bridge)
    adapter.role_availability_source = lambda: main._role_availability(
        SimpleNamespace(retrieval_status=lambda: {"rerank": "unconfigured"}), bridge)
    return adapter, bridge, overlay


def _overlay(overlay) -> dict:
    return yaml.safe_load(overlay.read_text(encoding="utf-8"))


def test_provider_and_model_enabled_read_write_faces(tmp_path):
    adapter, _bridge, overlay = _make(tmp_path)
    client = TestClient(adapter.app)

    rows = client.get("/config/providers").json()["providers"]
    assert rows[0]["enabled"] is True
    models = client.get("/config/models").json()["models"]
    assert all(row["enabled"] is True for row in models)

    response = client.put("/config/providers/custom", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert _overlay(overlay)["providers"]["custom"]["enabled"] is False
    rows = client.get("/config/providers").json()["providers"]
    assert rows[0]["enabled"] is False

    response = client.put("/config/models", json={
        "provider": "custom", "model": "chat-model", "category": "文本",
        "input_modalities": ["文本"], "output_modalities": ["文本"],
        "price": {"input": 1}, "enabled": False,
    })
    assert response.status_code == 200, response.text
    assert response.json()["model"]["enabled"] is False
    models = client.get("/config/models").json()["models"]
    assert next(row for row in models if row["ref"] == "custom/chat-model")["enabled"] is False
    assert next(row for row in models if row["ref"] == "custom/embed-model")["enabled"] is True

    # 非布尔拒绝 400，不落盘、不静默转换
    bad = client.put("/config/providers/custom", json={"enabled": "false"})
    assert bad.status_code == 400, bad.text
    assert "enabled" in bad.json()["detail"]
    bad_model = client.put("/config/models", json={
        "provider": "custom", "model": "chat-model", "enabled": 0,
    })
    assert bad_model.status_code == 400, bad_model.text
    assert _overlay(overlay)["providers"]["custom"]["enabled"] is False

    # 拉取模型清单仍返回字符串数组，并带渠道启停标志
    pulled = client.get("/config/providers/custom/models")
    assert pulled.status_code == 200, pulled.text
    assert pulled.json() == {"models": ["chat-model"], "enabled": False}

    # 绑定到停用模型的用途改绑被拒绝
    bind = client.put("/config/roles/chat", json={"model": "custom/chat-model"})
    assert bind.status_code == 400, bind.text
    assert "已停用" in bind.json()["detail"]

    # 渠道启停与角色可用性摘要
    roles = client.get("/config/roles").json()
    assert roles["availability"]["roles"]["chat"]["state"] == "disabled"
    assert "custom" in roles["availability"]["roles"]["chat"]["reason"]
    assert roles["availability"]["roles"]["embedding"]["state"] == "disabled"


def test_disabled_binding_blocks_chat_with_clear_reason_and_recovers(tmp_path):
    adapter, _bridge, _overlay = _make(tmp_path)
    client = TestClient(adapter.app)
    calls: list[dict] = []

    async def _ingest(*args, **kwargs):
        calls.append(kwargs)
        raise AssertionError("停用对话模型时不应进入消息摄取")

    adapter._ingest_chat = _ingest  # noqa: SLF001 — 测试缝

    assert client.put("/config/providers/custom", json={"enabled": False}).status_code == 200

    status = client.get("/config/setup-status").json()
    assert status["ready"] is False
    assert status["required_missing"] == ["chat", "embedding"]
    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["state"] == "disabled"
    assert chat["code"] == "provider_disabled"
    assert "custom" in chat["reason"]

    blocked = client.post("/chat", json={"session_id": "ses_x", "text": "你好"})
    assert blocked.status_code == 503, blocked.text
    body = blocked.json()
    assert body["error"] == "model_not_configured"
    assert "渠道 custom 已停用" in body["reason"]
    assert "渠道 custom 已停用" in body["detail"]
    assert calls == []

    # 重新启用后状态与发送恢复（渠道停用不删除绑定）
    assert client.put("/config/providers/custom", json={"enabled": True}).status_code == 200
    status = client.get("/config/setup-status").json()
    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["state"] == "ready"
    assert status["ready"] is True
    assert status["required_missing"] == []
