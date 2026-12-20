"""/soul 管理面 HTTP：GET /soul、/soul/history*、/soul/operations/{request_id} 三类只读路由。
灵魂写入（preview/submit）不经 HTTP 暴露，其校验由 tests/unit/test_soul_operations.py 守护。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.kernel.assembly import soul_operation_service
from src.storage import governance as durable

AUTH = {"Authorization": "Bearer secret"}


def _adapter_and_client(tmp_path):
    soul = tmp_path / "soul"
    soul.mkdir()
    (soul / "identity.md").write_text("# 身份\n\n我是小助手。\n", encoding="utf-8")
    (soul / "values.md").write_text("# 价值观\n\n诚实第一。\n", encoding="utf-8")
    (soul / "relationship.md").write_text("# 关系\n\n平静。\n", encoding="utf-8")
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path)
    # A4 起适配器不自装灵魂管理服务：装配根（生产 main / 本测试）显式注入。
    adapter.soul_operations = soul_operation_service(SimpleNamespace(root=tmp_path))
    adapter.api_token = "secret"
    return adapter, TestClient(adapter.app)


def _client(tmp_path) -> TestClient:
    return _adapter_and_client(tmp_path)[1]


def test_get_soul_returns_three_files_and_names(tmp_path):
    client = _client(tmp_path)

    response = client.get("/soul", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert {f["file"] for f in body["files"]} == {"identity.md", "values.md", "relationship.md"}
    assert "names" in body and {"ai_name", "user_name", "revision", "state"} <= set(body["names"])
    assert "mode" not in body["render"]
    assert "budget_tokens" not in body["render"]
    assert "clipped" not in body["render"]


# ------------------------------------------------ GET /soul/history：查询参数与响应形状
#
# 灵魂页只读后 /soul/history* 是唯一对外的灵魂历史面；错误码登记表里的
# invalid_limit/invalid_content/invalid_target/invalid_cursor 在这条
# 路由上仍在使用，这里按当前码值守住 400 响应体。

_HISTORY_ITEM_KEYS = {"version", "file", "request_id", "intent_id", "actor", "trigger", "reason",
                      "prompt_version", "before_version", "after_version", "source_refs",
                      "body_state", "diff"}


def _completed_operation(request_id="req_1", before="soul-v0", after="soul-v1"):
    """账本里一条已完成的操作（没有正文快照文件，body_state 为 unavailable）。"""
    return {
        "request_id": request_id, "status": "completed", "actor": "refine", "trigger": "nightly",
        "intent_id": "evt_1", "prompt_version": "soul-refine-v3", "fingerprint": "fp",
        "error": None, "retryable": False, "seq": 1,
        "rewrites": [{"file": "values.md", "action": "replace", "new_text": "新",
                      "reason": "测试改写"}],
        "before_bodies": {"values.md": "旧"}, "after_bodies": {"values.md": "新"},
        "before_versions": {"values.md": before}, "after_versions": {"values.md": after},
        "before_metadata": {"values.md": {}}, "metadata": {"values.md": {}},
        "diffs": [{"file": "values.md", "diff": "-旧\n+新\n"}],
    }


@pytest.mark.parametrize("query, error", [
    ("limit=abc", "invalid_limit"),
    ("limit=1.5", "invalid_limit"),
    ("limit=0", "invalid_content"),
    ("limit=-1", "invalid_content"),
    ("limit=101", "invalid_content"),
    ("file=nope.md", "invalid_target"),
    ("cursor=zzz", "invalid_cursor"),
])
def test_soul_history_rejects_bad_query_parameters_with_a_stable_400_code(tmp_path, query, error):
    client = _client(tmp_path)

    response = client.get(f"/soul/history?{query}", headers=AUTH)

    assert response.status_code == 400
    body = response.json()
    # 统一错误信封：error 是稳定码，detail 是中文提示（本轮契约变更）。
    assert body["error"] == error
    assert isinstance(body.get("detail"), str) and body["detail"]


def test_soul_history_answers_the_documented_shape_and_accepts_the_limit_boundaries(tmp_path):
    client = _client(tmp_path)
    durable.write_state(tmp_path, "soul_versions", {"operations": {"req_1": _completed_operation()}})

    for limit in (1, 100):
        response = client.get(f"/soul/history?limit={limit}&file=values.md", headers=AUTH)

        assert response.status_code == 200, limit
        body = response.json()
        assert set(body) == {"items", "next_cursor"} and body["next_cursor"] is None
        (item,) = body["items"]
        assert set(item) == _HISTORY_ITEM_KEYS
        assert (item["request_id"], item["file"], item["version"]) == ("req_1", "values.md", "soul-v1")
        assert item["reason"] == ["测试改写"] and item["body_state"] == "unavailable"
    detail = client.get("/soul/history/soul-v1", headers=AUTH)
    assert detail.status_code == 200 and detail.json()["request_id"] == "req_1"
    assert client.get("/soul/history/no-such-version", headers=AUTH).status_code == 404


@pytest.mark.parametrize("path", ["/soul/history", "/soul/history/soul-v1", "/soul/operations/req_1"])
def test_soul_read_routes_run_the_blocking_service_call_off_the_event_loop(tmp_path, path):
    """history/history_version/status 同步读取并解析整本账本（150 条操作约 4.4 MB）：
    放进线程执行，不占住事件循环（同 _sensitive_admin 等管理面的口径）。"""
    adapter, client = _adapter_and_client(tmp_path)
    ran_on_the_loop = []

    def probe(*_args, **_kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            ran_on_the_loop.append(False)
        else:
            ran_on_the_loop.append(True)
        return {"items": [], "next_cursor": None}

    adapter.soul_operations = SimpleNamespace(history=probe, history_version=probe, status=probe)

    response = client.get(path, headers=AUTH)

    assert response.status_code == 200
    assert ran_on_the_loop == [False]
