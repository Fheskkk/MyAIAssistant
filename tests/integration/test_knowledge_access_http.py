"""GET/PUT /knowledge/access 与 GET /knowledge/libraries 的 ai_access 新字段。

只用 tmp_path 合成数据根与内存替身：不连 PostgreSQL。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.knowledge.access import LibraryAccess, LibraryCatalog

AUTH = {"Authorization": "Bearer secret"}


def _plan(library_id, name):
    return SimpleNamespace(library_id=library_id, name=name)


def _catalog(*, plans=None, registry=None, pg_ids=None):
    return LibraryCatalog(
        plans=lambda: dict(plans or {}),
        registry=lambda: dict(registry or {}),
        pg_library_ids=lambda: list(pg_ids or []),
    )


def _client(tmp_path, *, access=None):
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        library_access=access,
    )
    adapter.api_token = "secret"
    return TestClient(adapter.app)


def test_get_access_unavailable_when_not_wired(tmp_path):
    client = _client(tmp_path, access=None)

    response = client.get("/knowledge/access", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {"state": "unavailable", "revision": 0, "libraries": []}


def test_get_access_pending_before_init(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    client = _client(tmp_path, access=access)

    response = client.get("/knowledge/access", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "pending"
    assert all(row["ai_access"] is False for row in body["libraries"])


def test_put_access_success_then_get_reflects_it(tmp_path):
    catalog = _catalog(plans={"work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()
    client = _client(tmp_path, access=access)

    response = client.put(
        "/knowledge/access/work", headers=AUTH, json={"ai_access": False},
    )

    assert response.status_code == 200
    body = response.json()
    row = next(item for item in body["libraries"] if item["library_id"] == "work")
    assert row["ai_access"] is False
    assert body["revision"] == 2

    follow_up = client.get("/knowledge/access", headers=AUTH).json()
    row = next(item for item in follow_up["libraries"] if item["library_id"] == "work")
    assert row["ai_access"] is False


def test_put_access_unknown_library_404(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    access.ensure()
    client = _client(tmp_path, access=access)

    response = client.put(
        "/knowledge/access/ghost", headers=AUTH, json={"ai_access": True},
    )

    assert response.status_code == 404
    assert response.json()["error"] == "unknown_library"


def test_put_access_revision_conflict_409(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    access.ensure()
    client = _client(tmp_path, access=access)

    response = client.put(
        "/knowledge/access/work", headers=AUTH,
        json={"ai_access": False, "expected_revision": 99},
    )

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "library_access_revision_conflict"
    assert body["current_revision"] == 1


def test_put_access_unavailable_when_access_not_wired(tmp_path):
    client = _client(tmp_path, access=None)

    response = client.put(
        "/knowledge/access/work", headers=AUTH, json={"ai_access": True},
    )

    assert response.status_code == 503
    assert response.json()["error"] == "library_access_unavailable"


def test_put_access_non_object_body_is_invalid_content(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    access.ensure()
    client = _client(tmp_path, access=access)

    response = client.put(
        "/knowledge/access/work",
        headers={**AUTH, "Content-Type": "application/json"},
        content=b"[1, 2]",
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"


def test_put_access_ai_access_not_bool_is_invalid_content(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    access.ensure()
    client = _client(tmp_path, access=access)

    response = client.put(
        "/knowledge/access/work", headers=AUTH, json={"ai_access": "yes"},
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"


def test_put_access_expected_revision_bool_is_invalid_content(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    access.ensure()
    client = _client(tmp_path, access=access)

    response = client.put(
        "/knowledge/access/work", headers=AUTH,
        json={"ai_access": True, "expected_revision": True},
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"


def test_access_endpoints_require_auth(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    access.ensure()
    client = _client(tmp_path, access=access)

    assert client.get("/knowledge/access").status_code == 401
    assert client.put("/knowledge/access/work", json={"ai_access": True}).status_code == 401


# 手改过的 revision（与 tests/unit/test_library_access.py 的 _BAD_REVISIONS 同一批）：记录形状
# 不合法。当初的缺陷是 int(...) 抛 ValueError/TypeError，HTTP 层 500。
_BAD_REVISION_JSON = {
    "string": '"abc"', "list": "[1]", "object": "{}", "negative": "-1", "bool": "true",
    "float": "1.5", "numeric-string": '"3"',
}


@pytest.mark.parametrize(
    "revision_json", list(_BAD_REVISION_JSON.values()), ids=list(_BAD_REVISION_JSON))
def test_a_malformed_revision_in_the_record_is_unavailable_over_http_and_the_file_stays_untouched(
        tmp_path, revision_json):
    """GET 200 + state=unavailable（revision 0、全部未授权），PUT 503 library_access_unavailable
    （带不带 expected_revision 都一样），不 500，用户手改的文件原样保留。"""
    raw = ('{"schema_version": 1, "revision": %s, "libraries": {"work": {"ai_access": true}}}'
           % revision_json).encode("utf-8")
    (tmp_path / "state").mkdir()
    record = tmp_path / "state" / "library_access.json"
    record.write_bytes(raw)
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    client = _client(tmp_path, access=access)

    view = client.get("/knowledge/access", headers=AUTH)
    put = client.put("/knowledge/access/work", headers=AUTH, json={"ai_access": False})
    put_with_revision = client.put(
        "/knowledge/access/work", headers=AUTH,
        json={"ai_access": False, "expected_revision": 0})

    assert view.status_code == 200
    body = view.json()
    assert body["state"] == "unavailable" and body["revision"] == 0
    # A9a：内置图库恒在授权目录里（默认未授权）；default 已退役，排序 diary 第一。
    assert [row["library_id"] for row in body["libraries"]] == [
        "diary", "gallery", "work"]
    assert all(row["ai_access"] is False for row in body["libraries"])
    for response in (put, put_with_revision):
        assert response.status_code == 503
        body = response.json()
        assert body["error"] == "library_access_unavailable"
        assert body["detail"]
    assert record.read_bytes() == raw


def _real_plan(library_id, name):
    from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan

    return LibraryPlan(
        library_id=library_id, name=name,
        retrieval=RetrievalPlan(), generation=GenerationPlan(),
    )


def test_knowledge_libraries_lists_ai_access_additively(tmp_path, monkeypatch):
    from src.knowledge import config as knowledge_config

    plans = {"home": _real_plan("home", "家"), "work": _real_plan("work", "工作")}
    monkeypatch.setattr(knowledge_config, "load_library_plans", lambda *a, **k: plans)
    access = LibraryAccess(tmp_path, _catalog(plans=plans))
    access.ensure()
    access.set_access("work", False, actor="user")
    client = _client(tmp_path, access=access)

    response = client.get("/knowledge/libraries", headers=AUTH)

    assert response.status_code == 200
    body = {row["library_id"]: row["ai_access"] for row in response.json()["libraries"]}
    assert body == {"home": True, "work": False}


def test_knowledge_libraries_ai_access_false_when_access_not_wired(tmp_path, monkeypatch):
    from src.knowledge import config as knowledge_config

    plans = {"work": _real_plan("work", "工作")}
    monkeypatch.setattr(knowledge_config, "load_library_plans", lambda *a, **k: plans)
    client = _client(tmp_path, access=None)

    response = client.get("/knowledge/libraries", headers=AUTH)

    assert response.status_code == 200
    assert all(row["ai_access"] is False for row in response.json()["libraries"])


def test_put_access_emits_library_updated_event(tmp_path):
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    catalog = _catalog(plans={"work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()
    sink = EventSink()
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        library_access=access, knowledge_events=LifecycleEvents(sink=sink),
    )
    adapter.api_token = "secret"
    client = TestClient(adapter.app)

    response = client.put(
        "/knowledge/access/work", headers=AUTH, json={"ai_access": False})

    assert response.status_code == 200
    events = sink.of_type("knowledge_library_updated")
    assert len(events) == 1
    assert events[0].payload == {
        "library_id": "work", "changed_keys": ["ai_access"],
        "before": {"ai_access": True}, "after": {"ai_access": False},
    }


def test_retired_default_access_is_not_listed_and_cannot_be_toggled(tmp_path):
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    access.ensure()
    client = _client(tmp_path, access=access)

    view = client.get("/knowledge/access", headers=AUTH).json()
    assert "default" not in [row["library_id"] for row in view["libraries"]]
    response = client.put(
        "/knowledge/access/default", headers=AUTH, json={"ai_access": True})
    assert response.status_code == 404
    assert response.json()["error"] == "unknown_library"
