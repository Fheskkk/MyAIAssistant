"""web 面：配置状态端点与缺对话模型时的 503。

只构造 WebAdapter 的鸭子面依赖（无 PG、无网络），状态源用替身。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter


def _status(ready: bool, *, chat_missing: bool = False) -> dict:
    items = [
        {
            "role": "chat",
            "label": "对话模型",
            "required": True,
            "optional": False,
            "state": "missing" if chat_missing else "ready",
            "code": "role_not_configured" if chat_missing else "ok",
            "reason": "未绑定对话模型（roles.chat 缺席）" if chat_missing else "已就绪",
            "provider": None,
            "model": None,
            "fix": "在设置页绑定对话模型",
        },
        {
            "role": "embedding",
            "label": "向量模型",
            "required": True,
            "optional": False,
            "state": "ready",
            "code": "ok",
            "reason": "已就绪",
            "provider": None,
            "model": None,
            "fix": "在设置页绑定向量模型",
        },
    ]
    missing = [item for item in items if item["state"] != "ready"]
    return {
        "schema_version": 1,
        "ready": ready,
        "summary": "配置已就绪" if ready else "还缺：对话模型",
        "missing": missing,
        "required_missing": [item["role"] for item in missing],
        "items": items,
        "config": {"source": "local", "providers": [], "roles": {}},
    }


def _adapter(tmp_path, status_source) -> WebAdapter:
    return WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, setup_status_source=status_source,
    )


def test_setup_status_endpoint_returns_renderable_contract(tmp_path):
    client = TestClient(_adapter(tmp_path, lambda: _status(False, chat_missing=True)).app)

    response = client.get("/config/setup-status")

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is False
    assert body["required_missing"] == ["chat"]
    assert {item["role"] for item in body["items"]} == {"chat", "embedding"}
    for item in body["items"]:
        assert {"role", "label", "required", "reason"} <= set(item)


def test_setup_status_unknown_source_is_null_ready(tmp_path):
    client = TestClient(_adapter(tmp_path, None).app)

    body = client.get("/config/setup-status").json()

    assert body["ready"] is None
    assert body["config"]["source"] == "unavailable"


def test_chat_returns_503_model_not_configured_without_ingesting(tmp_path):
    calls: list[dict] = []
    adapter = _adapter(tmp_path, lambda: _status(False, chat_missing=True))

    async def _ingest(*args, **kwargs):
        calls.append(kwargs)
        raise AssertionError("缺对话模型时不应进入消息摄取")

    adapter._ingest_chat = _ingest  # noqa: SLF001 — 测试缝
    client = TestClient(adapter.app)

    response = client.post(
        "/chat", json={"session_id": "ses_x", "text": "你好"})

    assert response.status_code == 503
    body = response.json()
    assert body["error"] == "model_not_configured"
    assert body["code"] == "model_not_configured"
    assert body["setup_status"] == "/config/setup-status"
    assert calls == []


def test_chat_still_accepts_when_required_models_ready(tmp_path):
    adapter = _adapter(tmp_path, lambda: _status(True))

    async def _ingest(session_id, text, **_kwargs):
        return SimpleNamespace(session_id=session_id, event_id="evt_1"), False

    adapter._ingest_chat = _ingest  # noqa: SLF001 — 测试缝
    client = TestClient(adapter.app)

    response = client.post(
        "/chat", json={"session_id": "ses_x", "text": "你好"})

    assert response.status_code == 202
    assert response.json()["status"] == "accepted"


def test_chat_not_blocked_when_status_is_unknown(tmp_path):
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(),
                         assets_root=tmp_path)

    async def _ingest(session_id, text, **_kwargs):
        return SimpleNamespace(session_id=session_id, event_id="evt_1"), False

    adapter._ingest_chat = _ingest  # noqa: SLF001 — 测试缝
    client = TestClient(adapter.app)

    response = client.post(
        "/chat", json={"session_id": "ses_x", "text": "你好"})

    assert response.status_code == 202
