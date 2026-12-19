"""LLM 渠道、模型库与用途绑定的写面约束（全部使用临时目录）。"""

from __future__ import annotations

from pathlib import Path

import yaml

from src.llm.provider_admin import ProviderAdminBridge


def _bridge(tmp_path: Path) -> tuple[ProviderAdminBridge, list[dict]]:
    tracked = tmp_path / "models.yaml"
    tracked.write_text(
        yaml.safe_dump({
            "config_version": 1,
            "providers": {
                "custom": {
                    "base_url": "http://127.0.0.1:19000/v1",
                    "api_key": "",
                },
            },
            "roles": {},
        }, allow_unicode=True),
        encoding="utf-8",
    )
    overlay = tmp_path / "models.local.yaml"
    overlay.write_text(
        "config_version: 1\nproviders: {}\nroles: {}\n", encoding="utf-8")
    callbacks: list[dict] = []
    bridge = ProviderAdminBridge(
        overlay,
        tracked_path=tracked,
        environ={},
        reload_hook=lambda: callbacks.append({"reload": True}),
        client_factory=lambda **kwargs: callbacks.append(kwargs),
    )
    return bridge, callbacks


def test_set_role_rejects_model_outside_library_without_write_or_reload(tmp_path):
    bridge, callbacks = _bridge(tmp_path)

    status, body = bridge.set_role("chat", "custom/not-in-library")

    assert status == 400, body
    assert "模型库" in body["error"]
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"] == {}
    assert callbacks == []


def test_set_role_accepts_model_added_to_library(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)
    status, body = bridge.upsert_model({
        "provider": "custom",
        "model": "manual-model",
    })
    assert status == 201, body

    status, body = bridge.set_role("chat", "custom/manual-model")

    assert status == 200, body
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"]["chat"] == "custom/manual-model"


def test_set_role_rejects_a_chat_model_for_the_rerank_purpose(tmp_path):
    """重排是标准 Rerank 协议 + 专用重排模型：聊天/向量类模型写面直接拒绝。"""
    bridge, callbacks = _bridge(tmp_path)
    assert bridge.upsert_model({"provider": "custom", "model": "chat-model",
                                "category": "文本"})[0] == 201

    status, body = bridge.set_role("rerank", "custom/chat-model")

    assert status == 400, body
    assert "重排" in body["error"] and "文本" in body["error"]
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"] == {}
    assert callbacks == []


def test_set_role_accepts_a_rerank_category_model_for_the_rerank_purpose(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)
    assert bridge.upsert_model({"provider": "custom", "model": "bge-reranker-v2-m3",
                                "category": "重排"})[0] == 201

    status, body = bridge.set_role("rerank", "custom/bge-reranker-v2-m3")

    assert status == 200, body
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"]["rerank"] == "custom/bge-reranker-v2-m3"


def test_provider_and_model_views_expose_channel_health(tmp_path):
    from src.llm import health

    health.configure(tmp_path)
    try:
        bridge, _callbacks = _bridge(tmp_path)
        status, body = bridge.upsert_model({
            "provider": "custom",
            "model": "manual-model",
        })
        assert status == 201, body
        health.record_failure("custom", "manual-model", health.FailureInfo(
            error_code="insufficient_quota",
            error_source="billing",
            retryable=False,
            pause=True,
            http_status=403,
            provider_code="insufficient_quota",
            message="Free quota exhausted",
            retry_after_s=60,
        ))

        providers = bridge.view_providers()
        provider = next(row for row in providers if row["name"] == "custom")
        assert provider["health"]["status"] == "paused"
        assert provider["health"]["errors"][0]["error_code"] == "insufficient_quota"

        models = bridge.view_models()
        model = next(row for row in models if row["ref"] == "custom/manual-model")
        assert model["health"]["status"] == "paused"
        assert model["health"]["next_probe_at"]

        # 改配渠道后旧冷却立即复位，下一次调用可立即探测。
        status, body = bridge.update_provider(
            "custom", {"base_url": "http://127.0.0.1:19001/v1"})
        assert status == 200, body
        assert health.provider_health("custom")["status"] == "ok"
        assert health.model_state("custom", "manual-model") is None
    finally:
        health.configure(None)


def test_set_role_rejects_an_unknown_role(tmp_path):
    bridge, callbacks = _bridge(tmp_path)
    status, body = bridge.upsert_model({"provider": "custom", "model": "manual-model"})
    assert status == 201, body
    callbacks.clear()

    status, body = bridge.set_role("memory_extract", "custom/manual-model")

    assert status == 400, body
    assert body["error"].startswith("未知 role：memory_extract")
    assert "memory_extract" not in body["error"].partition("装配根已知角色：")[2]
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert "memory_extract" not in overlay["roles"]
    assert callbacks == []
