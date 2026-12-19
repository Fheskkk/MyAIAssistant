"""静态托管默认关闭：不设置变量 = 服务端不托管网页（只提供 API）。

两处一起守：
- 装配根解析 ``src.main._resolve_web_static_dir``：未设置/空串 → None；
- 适配器行为：未挂载时浏览器式导航（Accept: text/html）也拿 404 JSON，
  而不是某个 ``index.html`` 壳。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter


def test_unset_env_means_no_static_hosting(monkeypatch):
    from src.main import _resolve_web_static_dir

    monkeypatch.delenv("ASSISTANT_WEB_STATIC_DIR", raising=False)
    assert _resolve_web_static_dir() is None


def test_empty_env_means_no_static_hosting(monkeypatch):
    from src.main import _resolve_web_static_dir

    monkeypatch.setenv("ASSISTANT_WEB_STATIC_DIR", "   ")
    assert _resolve_web_static_dir() is None


def test_explicit_env_is_passed_through(monkeypatch):
    from src.main import _resolve_web_static_dir

    monkeypatch.setenv("ASSISTANT_WEB_STATIC_DIR", " /srv/assistant/dist ")
    assert _resolve_web_static_dir() == "/srv/assistant/dist"


def test_unmounted_adapter_never_returns_a_page(tmp_path, monkeypatch):
    """未挂载静态面：浏览器导航式请求也只拿到 404 JSON（服务端不发页面）。"""
    monkeypatch.delenv("ASSISTANT_WEB_STATIC_DIR", raising=False)
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    assert adapter.static_dir is None

    response = TestClient(adapter.app).get(
        "/settings/appearance",
        headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
    )

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text.lower()
