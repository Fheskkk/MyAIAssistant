"""静态托管 SPA 回退边界：缺失资源不得伪装成 200 HTML。

浏览器导航（Accept 含 text/html）仍回 index.html；fetch/img/script
等资源请求（Accept 不含 text/html）必须得到 404 JSON——否则缺失的
brand.json / 头像 PNG / Live2D 模型会被前端当成有效资源静默坏掉。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter


def _client(tmp_path) -> TestClient:
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    (static_dir / "app.js").write_text("console.log(1)", encoding="utf-8")
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    adapter.static_dir = str(static_dir)
    return TestClient(adapter.app)


def test_missing_asset_returns_404_for_resource_requests(tmp_path):
    client = _client(tmp_path)
    for path in ("/AI-头像.png", "/live2d/hiyori/Hiyori.model3.json"):
        response = client.get(path, headers={"Accept": "*/*"})
        assert response.status_code == 404, path
        assert response.headers["content-type"].startswith("application/json"), path


def test_generated_brand_json_is_served_from_persistent_brand_dir(tmp_path):
    client = _client(tmp_path)
    response = client.get("/brand.json", headers={"Accept": "*/*"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    payload = response.json()
    assert payload["ai_name"] == "zero"
    assert payload["user_name"] == "用户"
    assert payload["ai_avatar_custom"] is False
    assert payload["ai_avatar_url"].startswith("/zero-头像.png")
    assert (tmp_path / "brand" / "brand.json").is_file()
    assert (tmp_path / "brand" / "zero-头像.png").is_file()


def test_spa_navigation_still_gets_index_html(tmp_path):
    client = _client(tmp_path)
    response = client.get(
        "/settings/appearance",
        headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
    )
    assert response.status_code == 200
    assert response.text == "<html>spa</html>"


def test_unknown_api_path_answers_json_404_not_the_spa_shell(tmp_path):
    """首段是 API 前缀的未命中路径，连浏览器导航式请求（Accept 含 text/html）也只回
    JSON 404、不回 index.html：200 HTML 会让客户端把不存在的接口当成有效响应。"""
    client = _client(tmp_path)
    navigation = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    for path in ("/memory/does-not-exist", "/soul/does-not-exist", "/monitor/does-not-exist"):
        for headers in ({"Accept": "*/*"}, navigation):
            response = client.get(path, headers=headers)
            assert response.status_code == 404, (path, headers)
            assert response.headers["content-type"].startswith("application/json"), (path, headers)
    # 同前缀下真实存在的路由不受影响
    assert client.get("/memory/status").json() == {}


def test_existing_static_file_still_served(tmp_path):
    client = _client(tmp_path)
    response = client.get("/app.js", headers={"Accept": "*/*"})
    assert response.status_code == 200
    assert response.text == "console.log(1)"
