"""空配置启动：运行所需模型缺席时装配降级、不抛启动错误。

直接验证装配根的角色装配函数（不发请求、不连数据库）；完整服务启动仍是
PG 依赖，由集成测试在设置 ASSISTANT_POSTGRES_DSN 时覆盖。
"""

from __future__ import annotations

import asyncio

import pytest
import yaml

import src.main as main
from src.llm import providers as llm_providers
from src.llm.errors import ModelNotConfiguredError
from src.retrieval import RetrievalConfig


@pytest.fixture
def empty_models(monkeypatch, tmp_path):
    """指名一个「providers/roles 全空」的 models 文件，隔离本机配置。"""
    path = tmp_path / "models.empty.yaml"
    path.write_text(
        yaml.safe_dump(
            {"config_version": 1, "providers": {}, "roles": {}},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ASSISTANT_MODELS_YAML", str(path))
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(tmp_path / "configs"))
    return path


def _consume(client) -> None:
    async def _run():
        async for _chunk in client.chat(object()):
            pass

    asyncio.run(_run())


def test_chat_model_missing_yields_explicit_placeholder(empty_models):
    client = main._build_chat_client()

    assert isinstance(client, llm_providers.UnconfiguredChatClient)
    with pytest.raises(ModelNotConfiguredError) as info:
        _consume(client)
    assert info.value.role == "chat"
    assert info.value.reason


def test_embedding_missing_degrades_to_none_instead_of_failing(empty_models):
    assert main._build_embedding_client() is None
    assert main._build_embedder_factory(None) is None


def test_other_optional_roles_do_not_block_assembly(empty_models, monkeypatch):
    monkeypatch.setattr(main.retrieval_config_unit, "load_retrieval_config",
                        lambda *args, **kwargs: RetrievalConfig())
    assert main._build_soul_client_for_service() is not None
    assert main._build_soul_client_for_service().role == "soul_refine"
    assert main._build_task_runner_client() is None
    assert main._build_vision_client() is None
    assert main._build_guard() is None
    reranker = main._build_reranker()
    assert reranker.client is None


def test_setup_status_source_reports_empty_config(empty_models):
    status = main._setup_status_source()()

    assert status["ready"] is False
    assert "chat" in status["required_missing"]
    assert "embedding" in status["required_missing"]
