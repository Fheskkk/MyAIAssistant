"""装配根对共享检索件的接线：精排器、精排客户端与 embedding 批量上限取自
src.retrieval 的共享配置，状态源取自 embedding 状态声明；知识检索器及其管理面
数据源经装配根 helper 接到 HTTP 路由。替身配置与客户端，不碰网络，也不读真实配置。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.retrieval import LLMReranker, RetrievalConfig


@pytest.fixture
def main_module():
    import src.main as main

    return main


def _use_config(monkeypatch, main_module, **overrides):
    config = RetrievalConfig(**overrides)
    monkeypatch.setattr(
        main_module.retrieval_config_unit, "load_retrieval_config", lambda *args, **kwargs: config)
    return config


def test_reranker_takes_budget_from_the_shared_config_and_keeps_a_swappable_client(
        main_module, monkeypatch):
    _use_config(monkeypatch, main_module, rerank_candidates=4, rerank_oversample=2,
                rerank_timeout=3.5)
    client = object()
    monkeypatch.setattr(main_module, "_build_rerank_client", lambda pa=None, doc=None: client)

    reranker = main_module._build_reranker()

    assert isinstance(reranker, LLMReranker)
    assert (reranker.client, reranker.candidates, reranker.oversample, reranker.timeout) == (
        client, 4, 2, 3.5)


def test_rerank_switch_in_the_config_wins_before_any_role_is_resolved(main_module, monkeypatch):
    resolved = []
    monkeypatch.setattr(
        main_module, "_pa_role_config",
        lambda *args, **kwargs: resolved.append("role") or SimpleNamespace(model="r"))
    monkeypatch.setattr(
        main_module.llm_providers, "make_client",
        lambda config, role: ("client", config.model, role))

    _use_config(monkeypatch, main_module, rerank=False)
    assert main_module._build_rerank_client() is None
    assert resolved == []

    _use_config(monkeypatch, main_module, rerank=True)
    assert main_module._build_rerank_client() == ("client", "r", "rerank")
    assert resolved == ["role"]


def test_embedding_client_gets_the_configured_batch_size(main_module, monkeypatch):
    _use_config(monkeypatch, main_module, embedding_batch_size=7)
    made = SimpleNamespace(batch_size=64)
    monkeypatch.setattr(
        main_module, "_pa_role_config", lambda *args, **kwargs: SimpleNamespace(model="m"))
    monkeypatch.setattr(main_module.llm_providers, "make_client", lambda config, role: made)

    assert main_module._build_embedding_client() is made
    assert made.batch_size == 7


def test_capability_status_declares_the_bound_embedding_model_and_the_retrieval_chain(
        main_module):
    retriever = SimpleNamespace(retrieval_status=lambda: {"chain": "bm25"})

    out = main_module._capability_status_source(SimpleNamespace(model="m"), retriever)()

    # embedding 段只声明当前绑定的模型：没有记忆向量库，也就没有失配计数
    assert out == {"embedding": {"model": "m"}, "retrieval": {"chain": "bm25"}}
    bare = main_module._capability_status_source(None, object())()
    assert bare == {"embedding": {"model": "unconfigured"}, "retrieval": None}


def test_embedding_and_rerank_routes_reach_the_knowledge_admin_through_the_main_assembly(
        main_module, monkeypatch, tmp_path):
    """装配根的真实 helper 链：_build_knowledge_retriever → _quality_sources →
    _wire_multichannel_sensory → 真实 WebAdapter。HTTP 单测直接给适配器挂数据源，
    拦不住装配根漏挂（/memory/embedding/spaces 与 /config/rerank 同时 503）。"""
    from fastapi.testclient import TestClient

    from src.knowledge import documents as knowledge_documents
    from src.storage import config as storage_config
    from src.storage import pg_embedding_spaces

    calls: list = []

    class Store:  # PGKnowledgeStore 替身：装配只扫描 chunk 补嵌，不碰 PG
        def __init__(self, dsn, schema=None, **_kwargs):
            pass

        def iter_chunks(self):
            return []

    class Spaces:  # EmbeddingSpaceService 替身：记录管理面实际落到的入口
        def __init__(self, dsn, schema=None, **_kwargs):
            self.rerank_status_fn = None

        def active_space(self):
            return None

        def active_pause(self):
            # 检索器的暂停闸：真实实现读 vector_space_pauses，这里恒「未暂停」
            return None

        def recall_store(self):
            return None

        def list_spaces(self):
            calls.append("list_spaces")
            return {"spaces": [{"space_id": "sp_wired"}]}

        def start_build(self, payload):
            calls.append(("start_build", payload))
            return {"job_id": "job_wired"}

        def job(self, job_id):
            return {"job_id": job_id}

        def switch(self, space_id):
            return {"space_id": space_id}

        def retry(self, job_id):
            return {"job_id": job_id}

        def probe(self, space_id):
            calls.append(("probe", space_id))
            return {"space_id": space_id, "ok": True, "resumed": True}

        def get_rerank(self):
            calls.append("get_rerank")
            return {"enabled": True, "status": self.rerank_status_fn()}

        def set_rerank(self, payload):
            calls.append(("set_rerank", payload))
            return {"enabled": bool(payload.get("enabled"))}

    monkeypatch.setattr(
        storage_config, "resolve_storage_config",
        lambda: SimpleNamespace(dsn="postgresql://u:p@127.0.0.1:1/db", schema="wiring"))
    monkeypatch.setattr(knowledge_documents, "PGKnowledgeStore", Store)
    monkeypatch.setattr(pg_embedding_spaces, "EmbeddingSpaceService", Spaces)
    monkeypatch.setenv("ASSISTANT_ENABLE_WEB", "1")
    monkeypatch.delenv("ASSISTANT_ENABLE_FEISHU", raising=False)
    monkeypatch.delenv("ASSISTANT_API_TOKEN", raising=False)
    for name in ("_load_speech_params", "_load_asr_params", "_load_companion_config",
                 "_proactive_status_source", "_resolve_web_static_dir"):
        monkeypatch.setattr(main_module, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_module, "_load_web_params", lambda: {})
    # 真实 WebAdapter 以 _DATA_ROOT 为资产根并在其下建 brand/：改指 tmp_path，不落项目 data/
    monkeypatch.setattr(main_module, "_DATA_ROOT", tmp_path)

    retriever = main_module._build_knowledge_retriever()
    sources = main_module._quality_sources(retriever, None)
    pairs, _factories = main_module._wire_multichannel_sensory(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), SimpleNamespace(), SimpleNamespace(),
        tts_client=None, asr_client=None, quality_sources=sources)
    client = TestClient(dict(pairs)["web"].app)

    spaces = client.get("/memory/embedding/spaces")
    assert spaces.status_code == 200, spaces.text
    assert spaces.json() == {"spaces": [{"space_id": "sp_wired"}]}
    build = client.post("/memory/embedding/spaces", json={"model": "m"})
    assert build.status_code == 200, build.text
    assert build.json() == {"job_id": "job_wired"}
    probe = client.post("/memory/embedding/spaces/sp_wired/probe")
    assert probe.status_code == 200, probe.text
    assert probe.json() == {"space_id": "sp_wired", "ok": True, "resumed": True}

    rerank = client.get("/config/rerank")
    assert rerank.status_code == 200, rerank.text
    # 精排状态由装配根接成「知识检索器自己的 retrieval_status」
    assert rerank.json()["status"]["plan"] == retriever.retrieval_status()["plan"]
    update = client.put("/config/rerank", json={"enabled": False})
    assert update.status_code == 200, update.text
    assert calls == ["list_spaces", ("start_build", {"model": "m"}),
                     ("probe", "sp_wired"), "get_rerank",
                     ("set_rerank", {"enabled": False})]

    # 能力声明也由装配根接成「未绑定 embedding + 知识检索器自己的 retrieval_status」
    capabilities = client.get("/config/capabilities")
    assert capabilities.status_code == 200, capabilities.text
    assert capabilities.json()["embedding"] == {"model": "unconfigured"}
    assert capabilities.json()["retrieval"]["plan"] == retriever.retrieval_status()["plan"]
