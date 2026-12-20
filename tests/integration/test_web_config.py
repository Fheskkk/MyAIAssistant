"""PUT /config：在设置里切换聊天模型，请求体只认 {"roles": {"chat": "<模型引用>"}}。

只使用 tmp_path 里合成的 models.yaml（经 ASSISTANT_MODELS_YAML 指定）；不读真实
configs/，不访问网络或外部模型服务。
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from tests._memory_event_store import MemoryEventStore

_MODELS_YAML = """\
roles:
  chat: demo/base-model
providers:
  demo: {}
"""


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    models = tmp_path / "models.yaml"
    models.write_text(_MODELS_YAML, encoding="utf-8")
    monkeypatch.setenv("ASSISTANT_MODELS_YAML", str(models))
    monkeypatch.delenv("ASSISTANT_API_TOKEN", raising=False)
    root = tmp_path / "data"
    root.mkdir()
    adapter = WebAdapter(MemoryEventStore(root), asyncio.Queue())
    return TestClient(adapter.app)


def test_put_config_with_roles_chat_switches_chat_model(client: TestClient):
    before = client.get("/config").json()
    assert before["roles"]["chat"] == "demo/base-model", f"测试前提不成立：{before}"
    assert before["source"] == "file", f"测试前提不成立：{before}"

    response = client.put("/config", json={"roles": {"chat": "x/y"}})

    assert response.status_code == 200, f"切换聊天模型应成功，实际 {response.status_code} {response.text}"
    assert response.json() == {"roles": {"chat": "x/y"}, "status": "ok"}
    after = client.get("/config").json()
    assert after["roles"]["chat"] == "x/y", f"切换后 GET /config 应立即显示新模型，实际 {after}"
    assert (after["provider"], after["model"]) == ("x", "y"), f"模型引用应拆成 provider 与 model，实际 {after}"
    assert after["source"] == "override", f"切换后绑定来源应为 override，实际 {after}"


@pytest.mark.parametrize(
    "body",
    [
        {"model": "x/y"},
        {"chat": "x/y"},
        {"role": "chat", "model": "x/y"},
        {"roles": {"chat": {"web": "x/y"}}},
        {"roles": {"chat": ""}},
        {"roles": {"chat": "   "}},
        {"roles": "x/y"},
        {},
    ],
    ids=[
        "model-key",
        "chat-key",
        "role-and-model-keys",
        "per-channel-mapping",
        "empty-string",
        "blank-string",
        "roles-not-an-object",
        "empty-body",
    ],
)
def test_put_config_rejects_other_request_shapes_and_keeps_binding(client: TestClient, body: dict):
    response = client.put("/config", json=body)

    assert response.status_code == 400, f"请求体 {body} 应被拒绝（400），实际 {response.status_code} {response.text}"
    assert "roles.chat" in response.json()["detail"], f"400 应指出要用 roles.chat，实际 {response.json()}"
    unchanged = client.get("/config").json()
    assert unchanged["roles"]["chat"] == "demo/base-model", f"请求体 {body} 被拒绝后聊天模型不应变化，实际 {unchanged}"
    assert unchanged["source"] == "file", f"请求体 {body} 被拒绝后不应出现覆盖，实际 {unchanged}"
