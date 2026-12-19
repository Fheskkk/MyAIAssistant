"""接口文档面开关：/docs、/redoc、/openapi.json 出厂不注册。

服务端只提供 API——可交互接口清单属于开发设施。默认关闭时三条路径连路由都
不存在（回 404 JSON）；开发态 ASSISTANT_WEB_DOCS=1 才注册，且打开后仍走
Bearer token 认证闸（不再因为「静态面免鉴权」被漏放）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter

DOC_PATHS = ("/docs", "/redoc", "/openapi.json")


def _adapter(tmp_path) -> WebAdapter:
    return WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())


def _route_paths(adapter: WebAdapter) -> set[str]:
    return {getattr(route, "path", "") for route in adapter.app.routes}


def test_docs_are_not_registered_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("ASSISTANT_WEB_DOCS", raising=False)
    adapter = _adapter(tmp_path)

    assert not (set(DOC_PATHS) & _route_paths(adapter))
    client = TestClient(adapter.app)
    for path in DOC_PATHS:
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.headers["content-type"].startswith("application/json"), path


def test_docs_appear_only_with_explicit_dev_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_WEB_DOCS", "1")
    adapter = _adapter(tmp_path)

    assert set(DOC_PATHS) <= _route_paths(adapter)
    client = TestClient(adapter.app)
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/docs").status_code == 200


@pytest.mark.parametrize("value", ["0", "false", "", "  ", "off", "no"])
def test_docs_switch_ignores_non_truthy_values(tmp_path, monkeypatch, value):
    monkeypatch.setenv("ASSISTANT_WEB_DOCS", value)
    adapter = _adapter(tmp_path)

    assert not (set(DOC_PATHS) & _route_paths(adapter))


def test_enabled_docs_still_require_token(tmp_path, monkeypatch):
    """非回环来源 + 已配令牌：文档面要令牌，不能借静态面豁免白拿接口清单。"""
    monkeypatch.setenv("ASSISTANT_WEB_DOCS", "1")
    adapter = _adapter(tmp_path)
    adapter.api_token = "s3cret"
    client = TestClient(adapter.app, client=("203.0.113.9", 54321))

    assert client.get("/openapi.json").status_code == 401
    authorised = client.get(
        "/openapi.json", headers={"Authorization": "Bearer s3cret"})
    assert authorised.status_code == 200


def test_enabled_docs_are_not_exempted_by_static_mount(tmp_path, monkeypatch):
    """挂载静态目录后，/docs 仍按 API 面鉴权（此前会跳过认证直接返回页面）。"""
    monkeypatch.setenv("ASSISTANT_WEB_DOCS", "1")
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    adapter = _adapter(tmp_path)
    adapter.static_dir = str(static_dir)
    adapter.api_token = "s3cret"
    client = TestClient(adapter.app, client=("203.0.113.9", 54321))

    for path in DOC_PATHS:
        response = client.get(path)
        assert response.status_code == 401, path
        assert not response.headers["content-type"].startswith("text/html"), path
