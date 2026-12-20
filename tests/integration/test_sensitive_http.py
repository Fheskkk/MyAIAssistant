"""敏感来源治理 HTTP 面（/memory/sensitive/*）：预览、登记请求、状态/重试/撤销与资产盘点。

只使用 tmp_path 合成数据根与替身定位器，不连数据库、不读真实 data/。请求账本走真实的
deletion_control（flock，Linux/WSL 才有 fcntl）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.storage import deletion_control
from src.storage import governance as durable
from src.storage.sensitive_sources import SensitiveGovernance, managed_assets

CHUNK_ASSETS = [
    {"kind": "event", "id": "evt_1", "state": "immutable", "event_type": "message"},
    {"kind": "conversation_chunk", "id": "evt_1", "state": "located", "count": 2},
]


class FakeLocator:
    """替身 PG 定位器：事件 evt_1 在对话原文库里有两个 chunk，其余一律没有。"""

    def conversation(self, event_ids):
        hit = "evt_1" in event_ids
        return {"assets": list(CHUNK_ASSETS) if hit else [],
                "matched": {"source_event_ids": {"evt_1"} if hit else set()}}

    def event_copies(self, event_ids, paths):
        return {"assets": [], "matched": {}}

    def documents(self, paths, doc_ids):
        return {"assets": [], "matched": {}}


def make_client(tmp_path, *, service="real"):
    root = tmp_path / "data"
    root.mkdir(exist_ok=True)
    adapter = WebAdapter(SimpleNamespace(root=root), asyncio.Queue())
    if service == "real":
        adapter.sensitive_governance = SensitiveGovernance(
            root, locator=FakeLocator(), soul_paragraphs=lambda: [])
        adapter.sensitive_assets_source = lambda: managed_assets(root)
    elif service is not None:
        adapter.sensitive_governance = service
        adapter.sensitive_assets_source = service.assets
    return TestClient(adapter.app), root


def submit_body(**overrides):
    return {"confirm": True, "request_id": "req_1", "scope": {"source_event_ids": ["evt_1"]},
            **overrides}


def assert_error(response, status: int, code: str) -> None:
    """统一错误信封断言：HTTP 状态 + 稳定码 + 非空中文提示。"""
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"] == code, body
    assert isinstance(body.get("detail"), str) and body["detail"], body


def test_every_route_answers_503_when_the_governance_service_is_not_wired(tmp_path):
    client, _root = make_client(tmp_path, service=None)

    calls = [
        client.post("/memory/sensitive/preview", json={}),
        client.post("/memory/sensitive/requests", json=submit_body()),
        client.get("/memory/sensitive/requests/req_1"),
        client.post("/memory/sensitive/requests/req_1/retry"),
        client.post("/memory/sensitive/requests/req_1/undo"),
        client.get("/memory/sensitive/assets"),
    ]

    assert [call.status_code for call in calls] == [503] * 6
    assert {call.json()["error"] for call in calls} == {"sensitive_unavailable"}
    erase = client.post("/memory/sensitive/erase", json={})
    assert_error(erase, 409, "hard_delete_unavailable")


def test_preview_returns_the_plan_without_recording_anything(tmp_path):
    client, root = make_client(tmp_path)

    wrapped = client.post("/memory/sensitive/preview", json={"scope": {"source_event_ids": ["evt_1"]}})
    flat = client.post("/memory/sensitive/preview", json={"source_event_ids": ["evt_1"]})

    assert wrapped.status_code == flat.status_code == 200
    body = wrapped.json()
    assert body["status"] == "located"
    assert body["counts"] == {"event": 1, "conversation_chunk": 2}
    assert body["hard_delete_available"] is False
    assert flat.json() == body
    assert deletion_control.current_generation(root) == 0


@pytest.mark.parametrize(("body", "code"), [
    ({"scope": {}}, "invalid_scope"),
    ({"scope": {"mem_ids": ["mem_1"]}}, "invalid_scope"),
    ({"scope": {"source_paths": ["../x.md"]}}, "invalid_scope"),
    ({"scope": {"source_event_ids": ["evt_1"], "source_versions": ["nope"]}},
     "invalid_source_version"),
])
def test_preview_rejects_unusable_scopes_with_a_short_code(tmp_path, body, code):
    client, _root = make_client(tmp_path)

    response = client.post("/memory/sensitive/preview", json=body)

    assert_error(response, 400, code)


def test_submit_status_retry_and_undo_round_trip(tmp_path):
    client, root = make_client(tmp_path)

    submitted = client.post("/memory/sensitive/requests", json=submit_body())
    assert submitted.status_code == 200
    record = submitted.json()
    assert record["status"] == "located" and record["destructive_actions"] == 0
    assert record["status"] != "completed"

    assert client.get("/memory/sensitive/requests/req_1").json() == record
    assert client.get("/memory/sensitive/requests/missing").status_code == 404
    assert client.post("/memory/sensitive/requests", json=submit_body()).json() == record  # 幂等

    retried = client.post("/memory/sensitive/requests/req_1/retry")
    assert retried.status_code == 200 and retried.json()["status"] == "located"
    assert client.post("/memory/sensitive/requests/missing/retry").status_code == 404

    undone = client.post("/memory/sensitive/requests/req_1/undo")
    assert undone.status_code == 200 and undone.json()["status"] == "revoked"
    assert client.post("/memory/sensitive/requests/req_1/undo").json()["status"] == "revoked"
    assert client.post("/memory/sensitive/requests/missing/undo").status_code == 404
    assert deletion_control.load(root)["barrier"] == {"active": False, "request_id": None}

    # 已撤销的请求 id 不能再重试或重新提交
    for response in (client.post("/memory/sensitive/requests/req_1/retry"),
                     client.post("/memory/sensitive/requests", json=submit_body())):
        assert_error(response, 409, "request_revoked")


@pytest.mark.parametrize(("body", "status", "code"), [
    ({"request_id": "r", "scope": {"source_event_ids": ["evt_1"]}}, 400, "confirm_required"),
    ({"confirm": True, "scope": {"source_event_ids": ["evt_1"]}}, 400, "invalid_request_id"),
    ({"confirm": True, "request_id": "r", "scope": {}}, 400, "invalid_scope"),
    ({"confirm": True, "request_id": "r", "scope": {"source_event_ids": ["evt_1"]},
      "mode": "hard_delete"}, 409, "hard_delete_unavailable"),
])
def test_submit_rejections_map_to_short_codes(tmp_path, body, status, code):
    client, root = make_client(tmp_path)

    response = client.post("/memory/sensitive/requests", json=body)

    assert_error(response, status, code)
    assert deletion_control.current_generation(root) == 0


def test_reusing_a_request_id_for_another_scope_is_a_conflict(tmp_path):
    client, _root = make_client(tmp_path)
    assert client.post("/memory/sensitive/requests", json=submit_body()).status_code == 200

    response = client.post("/memory/sensitive/requests",
                           json=submit_body(scope={"source_event_ids": ["evt_2"]}))

    assert_error(response, 409, "request_id_reused")


@pytest.mark.parametrize(("scope", "code"), [
    pytest.param({"mem_ids": ["mem_1"]}, "invalid_scope", id="scope-with-memory-ids-only"),
    pytest.param({"source_event_ids": ["evt_1"], "source_versions": ["nope"]},
                 "invalid_source_version", id="bad-source-version"),
])
def test_retry_of_a_recorded_scope_that_cannot_be_located_again_is_a_conflict_and_changes_nothing(
        tmp_path, scope, code):
    """账本里记录的请求范围已无法重新定位（例如手改过的账本）。这是与请求现状冲突，不是请求体
    写错，所以重试回 409，不是预览与提交用的 400。"""
    client, root = make_client(tmp_path)
    deletion_control.record_barrier(root, {
        "request_id": "hand_1", "actor": "user", "trigger": "admin", "mode": "retire",
        "reason": "", "created_ts": 1.0, "scope": scope, "assets": []})
    ledger = root / "state" / "deletion_control.json"
    before = ledger.read_bytes()

    response = client.post("/memory/sensitive/requests/hand_1/retry")

    assert_error(response, 409, code)
    assert ledger.read_bytes() == before


def test_a_busy_barrier_answers_503_for_submit_retry_and_undo(tmp_path):
    client, root = make_client(tmp_path)
    assert client.post("/memory/sensitive/requests", json=submit_body()).status_code == 200

    with durable.domain_lock(root, "deletion_control"):
        responses = [
            client.post("/memory/sensitive/requests", json=submit_body(request_id="req_2")),
            client.post("/memory/sensitive/requests/req_1/retry"),
            client.post("/memory/sensitive/requests/req_1/undo"),
        ]

    for response in responses:
        assert_error(response, 503, "barrier_busy")
    assert deletion_control.read_request(root, "req_2") is None
    assert deletion_control.read_request(root, "req_1")["status"] == "located"


class ThreadProbe:
    """记录每个控制面方法是在事件循环线程里还是在工作线程里被调用。"""

    def __init__(self):
        self.calls = []

    def _probe(self, name, result):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.calls.append((name, "worker"))
        else:
            self.calls.append((name, "event_loop"))
        return result

    def preview(self, scope):
        return self._probe("preview", {"status": "no_match"})

    def submit(self, body):
        return self._probe("submit", {"status": "no_match"})

    def status(self, request_id):
        return self._probe("status", {"status": "no_match"})

    def retry(self, request_id):
        return self._probe("retry", {"status": "no_match"})

    def undo(self, request_id):
        return self._probe("undo", {"status": "revoked"})

    def assets(self):
        return self._probe("assets", [])


def test_blocking_service_calls_never_run_on_the_event_loop(tmp_path):
    probe = ThreadProbe()
    client, _root = make_client(tmp_path, service=probe)

    client.post("/memory/sensitive/preview", json={"scope": {}})
    client.post("/memory/sensitive/requests", json=submit_body())
    client.get("/memory/sensitive/requests/req_1")
    client.post("/memory/sensitive/requests/req_1/retry")
    client.post("/memory/sensitive/requests/req_1/undo")
    client.get("/memory/sensitive/assets")

    assert probe.calls == [(name, "worker") for name in
                           ("preview", "submit", "status", "retry", "undo", "assets")]


class BrokenService(ThreadProbe):
    def preview(self, scope):
        raise ValueError("secret detail that must not reach the client")

    def submit(self, body):
        raise RuntimeError("dsn=postgresql://u:hunter2@h/db")


def test_unexpected_failures_answer_a_generic_code_without_leaking_the_message(tmp_path):
    client, _root = make_client(tmp_path, service=BrokenService())

    preview = client.post("/memory/sensitive/preview", json={"scope": {}})
    submit = client.post("/memory/sensitive/requests", json=submit_body())

    for response in (preview, submit):
        assert_error(response, 503, "state_unreadable")
        assert "secret" not in response.text and "hunter2" not in response.text


def test_the_asset_inventory_lists_tables_and_stores(tmp_path):
    client, _root = make_client(tmp_path)

    response = client.get("/memory/sensitive/assets")

    assert response.status_code == 200
    items = response.json()["items"]
    kinds = {item["kind"] for item in items}
    assert {"store", "database_table"} <= kinds
    assert {item["table"] for item in items if item["kind"] == "database_table"} >= {
        "events", "conversation_chunks", "knowledge_chunk_vectors"}
    assert all(item["disposal"] == "pending" for item in items)
