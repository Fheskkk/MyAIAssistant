"""GET /healthz 存活探针：轻量、免 token、仅回环可访问。

三条边界：
- 回环来源（含 TestClient 的合成主机名）→ 200 + 单键 {"status":"ok"}；
- 设置了 ASSISTANT_API_TOKEN 也不要求令牌（探针在容器内部发起）；
- 非回环来源 → 404 JSON，不宣告路径存在，也不因令牌正确而放行。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter


def _client(tmp_path, *, host: str | None = None, token: str | None = None) -> TestClient:
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    if token is not None:
        adapter.api_token = token
    extra = {} if host is None else {"client": (host, 54321)}
    return TestClient(adapter.app, **extra)


def test_healthz_answers_on_loopback_without_token(tmp_path):
    response = _client(tmp_path).get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_does_not_require_token_even_when_configured(tmp_path):
    """探针不参与远程访问控制：配了令牌也照常答（否则容器健康依赖令牌轮换）。"""
    response = _client(tmp_path, host="127.0.0.1", token="s3cret").get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_is_hidden_from_non_loopback_clients(tmp_path):
    """非回环来源一律 404（不宣告存在）：探针不是公网健康页。"""
    response = _client(tmp_path, host="203.0.113.9").get("/healthz")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "ok" not in response.text


def test_healthz_stays_hidden_even_with_valid_token(tmp_path):
    """带正确令牌也不开放——回环门槛与令牌是两条独立判据。"""
    response = _client(tmp_path, host="203.0.113.9", token="s3cret").get(
        "/healthz", headers={"Authorization": "Bearer s3cret"})

    assert response.status_code == 404


def test_healthz_is_not_rewritten_into_a_page_by_static_mount(tmp_path):
    """挂载静态目录时，非回环 /healthz 仍是 404 JSON（不被 SPA 回退成页面）。"""
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    adapter.static_dir = str(static_dir)
    client = TestClient(adapter.app, client=("203.0.113.9", 54321))

    response = client.get(
        "/healthz", headers={"Accept": "text/html,application/xhtml+xml"})

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "spa" not in response.text
