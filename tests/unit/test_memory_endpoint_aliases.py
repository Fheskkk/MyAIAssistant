"""A7 命名收口：新旧路径等价、deprecated 标记与内部诊断面行为。

契约见 .agent/docs/notes/design/observability.md：
- `GET /recall/status` 为规范路径，`GET /memory/status` 保留为 deprecated 兼容面；
- `/knowledge/embeddings/*` 为规范路径，`/memory/embedding/*` 保留为 deprecated 兼容面；
- `/memory/sensitive/*` 保留为内部诊断/运维面（不新增用户入口、不发明删除行为）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter


def _client(tmp_path, monkeypatch) -> tuple[WebAdapter, TestClient]:
    # 无 PG 的事件存储配置：与生产缺省一致（端点照常 200/503，不连库）
    monkeypatch.setattr("src.storage.pg_event_store.postgres_config", lambda: None)
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    return adapter, TestClient(adapter.app)


# ---------------------------------------------------------------- 对话原文索引


def test_recall_status_matches_deprecated_memory_status(tmp_path, monkeypatch):
    adapter, client = _client(tmp_path, monkeypatch)

    # 未装配数据源：两条路径都返回 {}（键缺席，不伪造 0）
    assert client.get("/recall/status").json() == {}
    assert client.get("/memory/status").json() == {}

    status = {"messages": 3, "chunks": 4, "vectors": 4, "pending_messages": False}
    adapter.conversation_index_source = lambda: dict(status)
    assert client.get("/recall/status").json() == {"conversation_index": status}
    assert client.get("/memory/status").json() == client.get("/recall/status").json()


def test_recall_status_source_failure_does_not_break_the_endpoint(tmp_path, monkeypatch):
    adapter, client = _client(tmp_path, monkeypatch)

    def broken():
        raise RuntimeError("pg down")

    adapter.conversation_index_source = broken
    for path in ("/recall/status", "/memory/status"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json() == {}


# ---------------------------------------------------------------- 知识向量空间


def test_knowledge_embeddings_match_deprecated_memory_embedding_paths(tmp_path, monkeypatch):
    adapter, client = _client(tmp_path, monkeypatch)

    # 数据源缺席：新旧路径都是声明式 503，错误码一致
    for old, new in (
        ("/memory/embedding/spaces", "/knowledge/embeddings/spaces"),
        ("/memory/embedding/jobs/job_1", "/knowledge/embeddings/jobs/job_1"),
    ):
        old_response = client.get(old)
        new_response = client.get(new)
        assert old_response.status_code == new_response.status_code == 503
        # 请求编号每次不同：只比较契约字段（error/detail）
        assert ({k: v for k, v in old_response.json().items()
                 if k != "request_id"}
                == {k: v for k, v in new_response.json().items()
                    if k != "request_id"})

    adapter.embedding_spaces_source = lambda: {"spaces": [{"space_id": "sp_1"}]}
    adapter.embedding_build_source = lambda payload: {"job_id": "job_1", "payload": payload}
    adapter.embedding_job_source = lambda job_id: {"job_id": job_id, "status": "done"}
    adapter.embedding_switch_source = lambda space_id: {"space_id": space_id}
    adapter.embedding_retry_source = lambda job_id: {"job_id": job_id, "status": "queued"}

    assert client.get("/knowledge/embeddings/spaces").json() == client.get(
        "/memory/embedding/spaces").json() == {"spaces": [{"space_id": "sp_1"}]}
    assert client.post("/knowledge/embeddings/spaces", json={"model": "m"}).json() == {
        "job_id": "job_1", "payload": {"model": "m"}}
    assert client.get("/knowledge/embeddings/jobs/job_1").json() == {
        "job_id": "job_1", "status": "done"}
    assert client.post("/knowledge/embeddings/spaces/sp_1/switch").json() == {
        "space_id": "sp_1"}
    assert client.post("/knowledge/embeddings/jobs/job_1/retry").json() == {
        "job_id": "job_1", "status": "queued"}
    # 旧路径仍打到同一实现（同一份响应）
    assert client.get("/memory/embedding/jobs/job_1").json() == {
        "job_id": "job_1", "status": "done"}
    assert client.post("/memory/embedding/spaces/sp_1/switch").json() == {
        "space_id": "sp_1"}


# ---------------------------------------------------------------- 手动检测（暂停 → 恢复）


def test_probe_route_maps_success_failure_and_errors(tmp_path, monkeypatch):
    adapter, client = _client(tmp_path, monkeypatch)

    # 数据源缺席：新旧路径都 503
    for path in ("/knowledge/embeddings/spaces/sp_1/probe",
                 "/memory/embedding/spaces/sp_1/probe"):
        response = client.post(path)
        assert response.status_code == 503
        body = response.json()
        assert body["error"] == "embedding_spaces_unavailable"
        assert body["detail"]

    seen: list[str] = []

    def probe(space_id: str) -> dict:
        seen.append(space_id)
        return {"space_id": space_id, "ok": True, "resumed": True, "pause": None}

    adapter.embedding_probe_source = probe
    for path in ("/knowledge/embeddings/spaces/sp_1/probe",
                 "/memory/embedding/spaces/sp_1/probe"):
        response = client.post(path)
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        assert response.json()["resumed"] is True
    assert seen == ["sp_1", "sp_1"], "新旧路径共用同一实现"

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


# ---------------------------------------------------------------- OpenAPI 标记


def test_only_legacy_paths_are_marked_deprecated(tmp_path, monkeypatch):
    _adapter, client = _client(tmp_path, monkeypatch)
    # 文档面出厂不注册：直接读 app 的 schema（/openapi.json 需开发开关）
    paths = client.app.openapi()["paths"]

    legacy_ops = [
        ("/memory/status", "get"),
        ("/memory/embedding/spaces", "get"),
        ("/memory/embedding/spaces", "post"),
        ("/memory/embedding/jobs/{job_id}", "get"),
        ("/memory/embedding/spaces/{space_id}/switch", "post"),
        ("/memory/embedding/jobs/{job_id}/retry", "post"),
        ("/memory/embedding/spaces/{space_id}/probe", "post"),
    ]
    for path, method in legacy_ops:
        assert paths[path][method].get("deprecated") is True, (path, method)

    canonical_ops = [
        ("/recall/status", "get"),
        ("/knowledge/embeddings/spaces", "get"),
        ("/knowledge/embeddings/spaces", "post"),
        ("/knowledge/embeddings/jobs/{job_id}", "get"),
        ("/knowledge/embeddings/spaces/{space_id}/switch", "post"),
        ("/knowledge/embeddings/jobs/{job_id}/retry", "post"),
        ("/knowledge/embeddings/spaces/{space_id}/probe", "post"),
        ("/knowledge/embeddings/spaces/{space_id}/archive", "post"),
    ]
    for path, method in canonical_ops:
        assert not paths[path][method].get("deprecated"), (path, method)


# ---------------------------------------------------------------- 内部诊断面


def test_sensitive_endpoints_stay_internal_without_inventing_deletion(tmp_path, monkeypatch):
    _adapter, client = _client(tmp_path, monkeypatch)

    # 治理服务未装配：声明式 503，不伪造成功
    assert client.get("/memory/sensitive/assets").status_code == 503
    assert client.post("/memory/sensitive/preview", json={}).status_code == 503

    # 物理擦除未启用：始终 409，不冒充已彻底删除
    erase = client.post("/memory/sensitive/erase", json={})
    assert erase.status_code == 409
    body = erase.json()
    assert body["error"] == "hard_delete_unavailable" and body["detail"]

    # 内部面保留：没有改路径，也没有新增用户入口
    paths = client.app.openapi()["paths"]
    assert "/memory/sensitive/assets" in paths
    assert "/privacy/sources/assets" not in paths


def test_archive_space_endpoint_protects_in_use_and_archives_free(tmp_path, monkeypatch):
    adapter, client = _client(tmp_path, monkeypatch)

    # 数据源缺席：声明式 503
    assert client.post("/knowledge/embeddings/spaces/sp_1/archive").status_code == 503

    def archive(space_id):
        if space_id == "busy":
            raise ValueError("space_in_use")
        if space_id == "working":
            raise ValueError("space_busy")
        if space_id == "missing":
            raise KeyError(space_id)
        return {"space_id": space_id, "status": "archived", "is_default": False}

    adapter.embedding_archive_source = archive

    busy = client.post("/knowledge/embeddings/spaces/busy/archive")
    assert busy.status_code == 409
    assert busy.json()["error"] == "space_in_use"

    working = client.post("/knowledge/embeddings/spaces/working/archive")
    assert working.status_code == 409
    assert working.json()["error"] == "space_busy"

    missing = client.post("/knowledge/embeddings/spaces/missing/archive")
    assert missing.status_code == 404
    assert missing.json()["error"] == "not_found"

    ok = client.post("/knowledge/embeddings/spaces/free/archive")
    assert ok.status_code == 200
    assert ok.json() == {
        "archived": True,
        "space": {"space_id": "free", "status": "archived", "is_default": False},
    }
