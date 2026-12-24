"""装配根对共享检索件的接线：精排器、精排客户端与 embedding 批量上限取自
src.retrieval 的共享配置，状态源取自 embedding 状态声明；知识检索器及其管理面
数据源经装配根 helper 接到 HTTP 路由。替身配置与客户端，不碰网络，也不读真实配置。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.retrieval import Reranker, RetrievalConfig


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
    monkeypatch.setattr(
        main_module, "_rerank_binding",
        lambda pa=None, doc=None: (client, None, "rerank-v3.5", "cohere"))

    reranker = main_module._build_reranker()

    assert isinstance(reranker, Reranker)
    assert (reranker.client, reranker.candidates, reranker.oversample, reranker.timeout) == (
        client, 4, 2, 3.5)


def test_rerank_switch_in_the_config_wins_before_any_role_is_resolved(main_module, monkeypatch):
    resolved = []

    def _role_config(*args, **kwargs):
        resolved.append("role")
        return SimpleNamespace(provider="custom", base_url="https://x", api_key="k",
                               model="rerank-v3.5", timeout=None)

    monkeypatch.setattr(main_module, "_pa_role_config", _role_config)
    _use_config(monkeypatch, main_module, rerank=False)
    assert main_module._rerank_binding() == (None, "disabled", None, None)
    assert resolved == []

    _use_config(monkeypatch, main_module, rerank=True, rerank_protocol="cohere")
    client, reason, model, protocol = main_module._rerank_binding()
    assert reason is None and model == "rerank-v3.5" and protocol == "cohere"
    assert client.model == "rerank-v3.5" and client.path == "/v1/rerank"
    assert resolved == ["role"]


def test_rerank_binding_rejects_a_chat_model_and_never_falls_back(main_module, monkeypatch):
    """role=rerank 只接受「重排」类模型：聊天模型 = wrong_category（不回退 task_runner）。"""
    _use_config(monkeypatch, main_module, rerank=True, rerank_protocol="cohere")
    monkeypatch.setattr(
        main_module, "_pa_role_config",
        lambda *args, **kwargs: SimpleNamespace(
            provider="openai", base_url="https://api.openai.com/v1", api_key="k",
            model="gpt-4o-mini", timeout=None))
    pa = SimpleNamespace(view_models=lambda: [
        {"ref": "openai/gpt-4o-mini", "category": "文本"}])

    assert main_module._rerank_binding(pa) == (None, "wrong_category", "gpt-4o-mini", None)


def test_rerank_binding_reports_unbound_and_protocol_unconfigured(main_module, monkeypatch):
    _use_config(monkeypatch, main_module, rerank=True, rerank_protocol="")

    def _missing(*args, **kwargs):
        raise RuntimeError("角色未绑定")

    monkeypatch.setattr(main_module, "_pa_role_config", _missing)
    assert main_module._rerank_binding() == (None, "unbound", None, None)

    monkeypatch.setattr(
        main_module, "_pa_role_config",
        lambda *args, **kwargs: SimpleNamespace(
            provider="custom", base_url="https://x", api_key="k",
            model="custom-unknown-model", timeout=None))
    pa = SimpleNamespace(view_models=lambda: [
        {"ref": "custom/custom-unknown-model", "category": "重排"}])
    assert main_module._rerank_binding(pa) == (
        None, "protocol_unconfigured", "custom-unknown-model", None)


def test_rerank_binding_uses_the_registry_protocol_for_known_rerank_models(
        main_module, monkeypatch):
    _use_config(monkeypatch, main_module, rerank=True, rerank_protocol="")
    monkeypatch.setattr(
        main_module, "_pa_role_config",
        lambda *args, **kwargs: SimpleNamespace(
            provider="siliconflow", base_url="https://api.siliconflow.cn/v1",
            api_key="k", model="BAAI/bge-reranker-v2-m3", timeout=None))
    pa = SimpleNamespace(view_models=lambda: [
        {"ref": "siliconflow/BAAI/bge-reranker-v2-m3", "category": "重排"}])

    client, reason, _model, protocol = main_module._rerank_binding(pa)

    assert reason is None and protocol == "cohere"
    # 渠道 base_url 已带 /v1：路径不再重复版本段
    assert client.path == "/rerank"


def test_rerank_availability_maps_the_retriever_status(main_module):
    retriever = SimpleNamespace(retrieval_status=lambda: {
        "rerank": "cooldown", "rerank_model": "rerank-v3.5",
        "rerank_protocol": "cohere", "rerank_reason": None,
        "rerank_error": {"code": "rate_limited"}, "rerank_retry_at": "2026-01-01T00:00:00+00:00",
    })

    assert main_module._rerank_availability(retriever) == {
        "state": "cooldown", "model": "rerank-v3.5", "protocol": "cohere",
        "reason": None, "error": {"code": "rate_limited"},
        "retry_at": "2026-01-01T00:00:00+00:00",
    }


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
    拦不住装配根漏挂（/knowledge/embeddings/spaces 与 /config/rerank 同时 503）。"""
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

        def start_switch(self, space_id, payload=None):
            calls.append(("start_switch", space_id))
            return {"job_id": "vsw_wired", "space_id": space_id,
                    "kind": "switch", "status": "queued"}

        def retry(self, job_id):
            return {"job_id": job_id}

        def probe(self, space_id):
            calls.append(("probe", space_id))
            return {"space_id": space_id, "ok": True, "resumed": True}

        def archive_space(self, space_id):
            calls.append(("archive", space_id))
            return {"space_id": space_id, "status": "archived"}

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
    monkeypatch.delenv("ASSISTANT_API_TOKEN", raising=False)
    for name in ("_load_speech_params", "_load_asr_params", "_load_companion_config",
                 "_proactive_status_source"):
        monkeypatch.setattr(main_module, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_module, "_load_web_params", lambda: {})
    # 真实 WebAdapter 以 _DATA_ROOT 为资产根并在其下建 brand/：改指 tmp_path，不落项目 data/
    monkeypatch.setattr(main_module, "_DATA_ROOT", tmp_path)

    retriever = main_module._build_knowledge_retriever()
    sources = main_module._quality_sources(retriever, None)
    pairs, _factories = main_module._wire_multichannel_sensory(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), SimpleNamespace(),
        tts_client=None, asr_client=None, quality_sources=sources)
    client = TestClient(dict(pairs)["web"].app)
    # 该用例只验证装配根注入的数据源；用途查询的绑定面用替身（provider 桥不在本用例范围）
    dict(pairs)["web"]._provider_admin = SimpleNamespace(
        view_roles=lambda: {"rerank": "custom/rerank-v3.5"})

    spaces = client.get("/knowledge/embeddings/spaces")
    assert spaces.status_code == 200, spaces.text
    assert spaces.json() == {"spaces": [{"space_id": "sp_wired"}]}
    build = client.post("/knowledge/embeddings/spaces", json={"model": "m"})
    assert build.status_code == 200, build.text
    assert build.json() == {"job_id": "job_wired"}
    probe = client.post("/knowledge/embeddings/spaces/sp_wired/probe")
    assert probe.status_code == 200, probe.text
    assert probe.json() == {"space_id": "sp_wired", "ok": True, "resumed": True}
    switched = client.post("/knowledge/embeddings/spaces/sp_wired/switch")
    assert switched.status_code == 200, switched.text
    assert switched.json()["job_id"] == "vsw_wired"
    archived = client.post("/knowledge/embeddings/spaces/sp_wired/archive")
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived"] is True

    rerank = client.get("/config/rerank")
    assert rerank.status_code == 200, rerank.text
    # 精排状态由装配根接成「知识检索器自己的 retrieval_status」
    assert rerank.json()["status"]["plan"] == retriever.retrieval_status()["plan"]
    update = client.put("/config/rerank", json={"enabled": False})
    assert update.status_code == 200, update.text
    assert calls == ["list_spaces", ("start_build", {"model": "m"}),
                     ("probe", "sp_wired"), ("start_switch", "sp_wired"),
                     ("archive", "sp_wired"), "get_rerank",
                     ("set_rerank", {"enabled": False})]

    # 能力声明也由装配根接成「未绑定 embedding + 知识检索器自己的 retrieval_status」
    capabilities = client.get("/config/capabilities")
    assert capabilities.status_code == 200, capabilities.text
    assert capabilities.json()["embedding"] == {"model": "unconfigured"}
    assert capabilities.json()["retrieval"]["plan"] == retriever.retrieval_status()["plan"]
    # 重排状态在能力声明里可见（未装配重排器 = unconfigured，不是「看起来正常」）
    assert capabilities.json()["retrieval"]["rerank"] == "unconfigured"

    # 用途查询同时返回绑定与可用性（GET /config/roles 的加法字段）
    roles = client.get("/config/roles")
    assert roles.status_code == 200, roles.text
    assert "roles" in roles.json()
    assert roles.json()["availability"]["rerank"]["state"] == "unconfigured"


def test_knowledge_retriever_assembly_wires_per_library_spaces_and_events(
        main_module, monkeypatch):
    """装配根把逐库空间解析器/按空间暂停闸与生命周期事件写入口接进检索器。"""
    from src.knowledge import documents as knowledge_documents
    from src.storage import config as storage_config
    from src.storage import pg_embedding_spaces

    recorded: dict = {}

    class Store:
        def __init__(self, dsn, schema=None, **kwargs):
            recorded["store_kwargs"] = kwargs

        def iter_chunks(self):
            return []

    class Spaces:
        def __init__(self, dsn, schema=None, **kwargs):
            self.rerank_status_fn = None

        def active_space(self):
            return None

        def active_pause(self):
            recorded["active_pause"] = True
            return None

        def recall_store(self):
            return None

        def effective_space(self, library_id):
            recorded.setdefault("resolved", []).append(library_id)
            return None

        def store_for_space(self, space_id):
            recorded.setdefault("stores", []).append(space_id)
            return None

        def pause(self, space_id):
            recorded.setdefault("pauses", []).append(space_id)
            return None

    monkeypatch.setattr(
        storage_config, "resolve_storage_config",
        lambda: SimpleNamespace(dsn="postgresql://u:p@127.0.0.1:1/db", schema="wiring"))
    monkeypatch.setattr(knowledge_documents, "PGKnowledgeStore", Store)
    monkeypatch.setattr(pg_embedding_spaces, "EmbeddingSpaceService", Spaces)
    sink = []

    class Emitter:
        def emit(self, event_type, **payload):
            sink.append((event_type, payload))
            return True

    emitter = Emitter()
    retriever = main_module._build_knowledge_retriever(
        embedder_factory=lambda *args, **kwargs: None, events=emitter)

    assert recorded["store_kwargs"]["events"] is emitter
    assert retriever._multi_space is True
    assert retriever._space_resolver("lib_a") is None
    assert retriever._vector_store_for_space("vsp_1") is None
    assert retriever._pause_for_space("vsp_1") is None
    assert recorded["resolved"] == ["lib_a"]
    assert recorded["stores"] == ["vsp_1"]
    assert recorded["pauses"] == ["vsp_1"]

def test_knowledge_embedding_probe_route_maps_success_failure_and_errors(
        tmp_path, monkeypatch):
    """向量空间手动检测路由：未装配 503；检测成功/失败都是 200 结果；空间不存在/参数非法/故障映射。"""
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter

    monkeypatch.setattr("src.storage.pg_event_store.postgres_config", lambda: None)
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    client = TestClient(adapter.app)

    response = client.post("/knowledge/embeddings/spaces/sp_1/probe")
    assert response.status_code == 503
    body = response.json()
    assert body["error"] == "embedding_spaces_unavailable"
    assert body["detail"]

    seen: list[str] = []

    def probe(space_id: str) -> dict:
        seen.append(space_id)
        return {"space_id": space_id, "ok": True, "resumed": True, "pause": None}

    adapter.embedding_probe_source = probe
    response = client.post("/knowledge/embeddings/spaces/sp_1/probe")
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert response.json()["resumed"] is True
    assert seen == ["sp_1"]

    # 检测失败是结果（200 + ok=false + 原因），不是服务端故障
    adapter.embedding_probe_source = lambda space_id: {
        "space_id": space_id, "ok": False, "resumed": False,
        "pause": {"code": "upstream_timeout", "label": "上游超时"},
        "reason": {"code": "upstream_timeout", "label": "上游超时"},
    }
    failed = client.post("/knowledge/embeddings/spaces/sp_1/probe")
    assert failed.status_code == 200
    assert failed.json()["ok"] is False
    assert failed.json()["reason"]["code"] == "upstream_timeout"

    # 空间不存在 → 404；参数非法 → 400；其它异常 → 503
    def missing(space_id: str) -> dict:
        raise KeyError(space_id)

    adapter.embedding_probe_source = missing
    assert client.post("/knowledge/embeddings/spaces/nope/probe").status_code == 404

    def invalid(space_id: str) -> dict:
        raise ValueError("invalid_space")

    adapter.embedding_probe_source = invalid
    assert client.post("/knowledge/embeddings/spaces/sp_1/probe").status_code == 400

    def broken(space_id: str) -> dict:
        raise RuntimeError("pg down")

    adapter.embedding_probe_source = broken
    assert client.post("/knowledge/embeddings/spaces/sp_1/probe").status_code == 503


def test_knowledge_embedding_job_switch_and_retry_routes_map_success_and_errors(
        tmp_path, monkeypatch):
    """规范 /knowledge/embeddings/* 的作业/切换/重试路由：未装配 503；
    成功透传结果；对象不存在 404、参数非法 400、故障 503 的稳定映射。"""
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter

    monkeypatch.setattr("src.storage.pg_event_store.postgres_config", lambda: None)
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    client = TestClient(adapter.app)

    for method, path in (
        ("get", "/knowledge/embeddings/jobs/job_1"),
        ("post", "/knowledge/embeddings/spaces/sp_1/switch"),
        ("post", "/knowledge/embeddings/jobs/job_1/retry"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 503
        assert response.json()["error"] == "embedding_spaces_unavailable"

    adapter.embedding_job_source = lambda job_id: {"job_id": job_id, "status": "running"}
    adapter.embedding_switch_source = lambda space_id: {"space_id": space_id, "active": True}
    adapter.embedding_retry_source = lambda job_id: {"job_id": job_id, "status": "queued"}

    job = client.get("/knowledge/embeddings/jobs/job_1")
    assert job.status_code == 200, job.text
    assert job.json() == {"job_id": "job_1", "status": "running"}
    switch = client.post("/knowledge/embeddings/spaces/sp_1/switch")
    assert switch.status_code == 200, switch.text
    assert switch.json() == {"space_id": "sp_1", "active": True}
    retry = client.post("/knowledge/embeddings/jobs/job_1/retry")
    assert retry.status_code == 200, retry.text
    assert retry.json() == {"job_id": "job_1", "status": "queued"}

    def missing(_value: str) -> dict:
        raise KeyError("missing")

    adapter.embedding_job_source = missing
    adapter.embedding_switch_source = missing
    adapter.embedding_retry_source = missing
    assert client.get("/knowledge/embeddings/jobs/nope").status_code == 404
    assert client.post("/knowledge/embeddings/spaces/nope/switch").status_code == 404
    assert client.post("/knowledge/embeddings/jobs/nope/retry").status_code == 404

    def invalid(_value: str) -> dict:
        raise ValueError("invalid_request")

    adapter.embedding_switch_source = invalid
    adapter.embedding_retry_source = invalid
    assert client.post("/knowledge/embeddings/spaces/sp_1/switch").status_code == 400
    assert client.post("/knowledge/embeddings/jobs/job_1/retry").status_code == 400

    def broken(_value: str) -> dict:
        raise RuntimeError("pg down")

    adapter.embedding_job_source = broken
    adapter.embedding_switch_source = broken
    adapter.embedding_retry_source = broken
    assert client.get("/knowledge/embeddings/jobs/job_1").status_code == 503
    assert client.post("/knowledge/embeddings/spaces/sp_1/switch").status_code == 503
    assert client.post("/knowledge/embeddings/jobs/job_1/retry").status_code == 503
