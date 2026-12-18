"""聊天头像 HTTP 面：公开品牌文件、认证上传/删除、PNG 校验与改名接口。

名字的运行期权威是独立名称记录（state/identity_names.json）；这里用 write_names
直接写入记录。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import unquote

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.brand.names import write_names

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"
AUTH = {"Authorization": "Bearer secret"}


def _client(tmp_path, *, ai_name="小助手", user_name="测试用户") -> TestClient:
    write_names(tmp_path, ai_name=ai_name, user_name=user_name, actor="user")
    static = tmp_path / "dist"
    static.mkdir()
    (static / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
    )
    adapter.static_dir = str(static)
    adapter.api_token = "secret"
    return TestClient(adapter.app)


def test_get_config_brand_reports_names_revision_and_state(tmp_path):
    client = _client(tmp_path)
    response = client.get("/config/brand", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["names_revision"] == 1
    assert response.json()["names_state"] == "ok"


def test_brand_endpoints_require_auth_and_validate_png(tmp_path):
    client = _client(tmp_path)
    assert client.get("/config/brand").status_code == 401
    assert client.post(
        "/config/brand/avatar/ai",
        headers=AUTH,
        files={"file": ("avatar.png", b"not png", "image/png")},
    ).status_code == 400
    assert client.post(
        "/config/brand/avatar/nobody",
        headers=AUTH,
        files={"file": ("avatar.png", PNG, "image/png")},
    ).status_code == 400
    assert client.post(
        "/config/brand/avatar/ai",
        headers={**AUTH, "Content-Type": "application/json"},
        content=b"{}",
    ).status_code == 400


def test_put_brand_names_success_updates_payload_brand_json_and_avatar_url(tmp_path):
    client = _client(tmp_path)
    client.post(
        "/config/brand/avatar/ai",
        headers=AUTH,
        files={"file": ("avatar.png", PNG, "image/png")},
    )

    response = client.put(
        "/config/brand/names", headers=AUTH, json={"ai_name": "新名"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ai_name"] == "新名"
    assert body["names_revision"] == 2
    assert "新名" in unquote(body["ai_avatar_url"])
    assert body["ai_avatar_custom"] is True  # 改名后自定义头像随文件搬运

    saved = json.loads((tmp_path / "brand" / "brand.json").read_text(encoding="utf-8"))
    assert saved["ai_name"] == "新名"
    assert (tmp_path / "brand" / "新名-头像.png").read_bytes() == PNG


def test_put_brand_names_requires_auth(tmp_path):
    client = _client(tmp_path)
    response = client.put("/config/brand/names", json={"ai_name": "新名"})
    assert response.status_code == 401


def test_put_brand_names_invalid_name_returns_400_with_field_and_reason(tmp_path):
    client = _client(tmp_path)
    response = client.put(
        "/config/brand/names", headers=AUTH, json={"ai_name": "a/b"},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "invalid_name"
    assert body["field"] == "ai_name"
    assert body["reason"] == "forbidden_character"


def test_put_brand_names_conflict_on_stale_expected_revision(tmp_path):
    client = _client(tmp_path)
    response = client.put(
        "/config/brand/names",
        headers=AUTH,
        json={"ai_name": "新名", "expected_revision": 0},
    )
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "names_revision_conflict"
    assert body["current_revision"] == 1


def test_put_brand_names_unavailable_when_record_is_corrupt(tmp_path):
    client = _client(tmp_path)
    (tmp_path / "state" / "identity_names.json").write_bytes(b"not json")

    response = client.put(
        "/config/brand/names", headers=AUTH, json={"ai_name": "新名"},
    )
    assert response.status_code == 503
    assert response.json()["error"] == "names_unavailable"


def test_put_brand_names_non_object_body_is_invalid_content(tmp_path):
    client = _client(tmp_path)
    response = client.put(
        "/config/brand/names",
        headers={**AUTH, "Content-Type": "application/json"},
        content=b"[1, 2]",
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"


def test_put_brand_names_expected_revision_wrong_type_is_invalid_content(tmp_path):
    client = _client(tmp_path)
    response = client.put(
        "/config/brand/names",
        headers=AUTH,
        json={"ai_name": "新名", "expected_revision": "1"},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"


def test_put_brand_names_expected_revision_true_is_invalid_content(tmp_path):
    client = _client(tmp_path)
    response = client.put(
        "/config/brand/names",
        headers=AUTH,
        json={"ai_name": "新名", "expected_revision": True},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"


def test_concurrent_put_brand_names_never_returns_500(tmp_path):
    """域锁争用（F1）下，并发 PUT 只应得到文档化的状态码，绝不是裸异常 500。"""
    import threading

    client = _client(tmp_path)
    statuses: list[int] = []
    lock = threading.Lock()

    def attempt(name: str) -> None:
        response = client.put("/config/brand/names", headers=AUTH, json={"ai_name": name})
        with lock:
            statuses.append(response.status_code)

    threads = [
        threading.Thread(target=attempt, args=(f"并发名{i}",)) for i in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(statuses) == 8
    assert all(code in (200, 409, 503) for code in statuses)
