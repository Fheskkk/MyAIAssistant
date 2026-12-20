"""首次安装配置状态（GET /config/setup-status 的数据面）回归测试。

不联网、不读真实 data/：模型文档一律写到 tmp_path，环境变量显式传入。
"""

from __future__ import annotations

import json

import yaml

from src.llm import setup as setup_unit


def _write_models(tmp_path, doc: dict) -> str:
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return str(path)


def _env(tmp_path, **extra) -> dict:
    env = {
        "ASSISTANT_LOCAL_CONFIG_DIR": str(tmp_path / "configs"),
        "ASSISTANT_DATA_DIR": str(tmp_path / "data"),
    }
    env.update({key: str(value) for key, value in extra.items()})
    return env


def _empty_doc() -> dict:
    return {"config_version": 1, "providers": {}, "roles": {}}


def test_empty_config_reports_chat_and_embedding_missing(tmp_path):
    path = _write_models(tmp_path, _empty_doc())

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    assert status["ready"] is False
    assert {item["role"] for item in status["items"]} == {
        "chat", "embedding", "rerank", "vision"}
    assert status["required_missing"] == ["chat", "embedding"]
    assert {item["role"] for item in status["missing"]} == {
        "chat", "embedding", "rerank", "vision"}
    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["required"] is True
    assert chat["state"] == "missing"
    assert chat["code"] == "config_unavailable"
    assert chat["reason"]
    assert status["config"]["providers"] == []
    # 空配置下也能完整序列化（客户端可直接渲染）
    json.dumps(status, ensure_ascii=False)


def test_configured_required_roles_make_ready_without_leaking_keys(tmp_path):
    doc = {
        "config_version": 1,
        "providers": {
            "openai": {
                "base_url": "https://api.openai.com/v1",
                "api_key": "${OPENAI_API_KEY}",
            },
        },
        "roles": {
            "chat": "openai/gpt-4o-mini",
            "embedding": "openai/text-embedding-3-small",
        },
    }
    path = _write_models(tmp_path, doc)
    secret = "sk-must-never-appear"

    status = setup_unit.build_setup_status(
        path=path, environ=_env(tmp_path, OPENAI_API_KEY=secret))

    assert status["ready"] is True
    assert status["required_missing"] == []
    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["state"] == "ready"
    assert chat["provider"] == "openai"
    assert chat["model"] == "gpt-4o-mini"
    # 可选能力缺席仍出现在 missing 里，但带 optional 标记且不阻塞 ready
    missing_roles = {item["role"] for item in status["missing"]}
    assert missing_roles == {"rerank", "vision"}
    assert all(item["optional"] is True for item in status["missing"])
    assert secret not in json.dumps(status, ensure_ascii=False)


def test_missing_env_key_is_named_but_value_never_returned(tmp_path):
    doc = {
        "config_version": 1,
        "providers": {
            "openai": {
                "base_url": "https://api.openai.com/v1",
                "api_key": "${OPENAI_API_KEY}",
            },
        },
        "roles": {"chat": "openai/gpt-4o-mini", "embedding": "openai/text-embedding-3-small"},
    }
    path = _write_models(tmp_path, doc)

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert status["ready"] is False
    assert chat["code"] == "api_key_missing"
    assert "OPENAI_API_KEY" in chat["reason"]
    assert chat["fix"]


def test_dangling_provider_binding_is_reported(tmp_path):
    doc = {
        "config_version": 1,
        "providers": {
            "openai": {"base_url": "https://api.openai.com/v1", "api_key": "local-noop"},
        },
        "roles": {"chat": "deleted/gpt-4o", "embedding": "openai/text-embedding-3-small"},
    }
    path = _write_models(tmp_path, doc)

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["code"] == "provider_not_found"
    assert "deleted" in chat["reason"]


def test_broken_or_missing_config_is_a_state_not_an_exception(tmp_path):
    status = setup_unit.build_setup_status(
        path=str(tmp_path / "not-there.yaml"), environ=_env(tmp_path))

    assert status["ready"] is False
    assert status["required_missing"] == ["chat", "embedding"]
    assert all(item["code"] == "config_invalid" for item in status["items"])
