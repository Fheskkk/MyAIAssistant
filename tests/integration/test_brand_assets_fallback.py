"""品牌公开文件投递边界 + 「本服务端不托管网页」回归面。

PC/安卓客户端在根路径取 ``brand.json`` 与 ``<名字>-头像.png``（``<img>``
带不了 Authorization），由 404 重写中间件从持久品牌目录投递；除此之外根路径
一律 JSON 404——没有 SPA 静态目录、没有 index.html 深链兜底、没有浏览器登录页。
缺失资源不得伪装成 200 HTML（否则品牌头像/Live2D 模型会被客户端当成有效资源
静默坏掉）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter

NAVIGATION = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


def _client(tmp_path) -> TestClient:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
    )
    return TestClient(adapter.app)


def test_missing_asset_returns_404_json_for_resource_requests(tmp_path):
    client = _client(tmp_path)
    for path in ("/AI-头像.png", "/live2d/hiyori/Hiyori.model3.json"):
        response = client.get(path, headers={"Accept": "*/*"})
        assert response.status_code == 404, path
        assert response.headers["content-type"].startswith("application/json"), path


def test_generated_brand_json_and_avatar_are_served_from_persistent_brand_dir(tmp_path):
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

    avatar = client.get("/zero-头像.png", headers={"Accept": "*/*"})
    assert avatar.status_code == 200
    assert avatar.headers["content-type"].startswith("image/png")


def test_browser_navigation_never_gets_an_html_page(tmp_path):
    """浏览器导航式请求（Accept 含 text/html）也一律 JSON 404：无 SPA 壳。"""
    client = _client(tmp_path)
    for path in ("/", "/settings/appearance", "/index.html", "/chat-history"):
        response = client.get(path, headers=NAVIGATION)
        assert response.status_code == 404, path
        assert response.headers["content-type"].startswith("application/json"), path
        assert "<html" not in response.text.lower(), path


def test_unknown_api_path_answers_json_404(tmp_path):
    """API 首段未命中同样只回 JSON 404（导航式请求也不例外）。"""
    client = _client(tmp_path)
    for path in ("/memory/does-not-exist", "/soul/does-not-exist", "/monitor/does-not-exist"):
        for headers in ({"Accept": "*/*"}, NAVIGATION):
            response = client.get(path, headers=headers)
            assert response.status_code == 404, (path, headers)
            assert response.headers["content-type"].startswith("application/json"), (path, headers)
    # 同前缀下真实存在的路由不受影响
    assert client.get("/recall/status").json() == {}


def test_removed_static_dir_env_is_ignored(tmp_path, monkeypatch):
    """ASSISTANT_WEB_STATIC_DIR 已随浏览器网页版移除：设置它也不再托管任何页面。"""
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    monkeypatch.setenv("ASSISTANT_WEB_STATIC_DIR", str(static_dir))

    client = _client(tmp_path)
    for path in ("/", "/index.html", "/settings"):
        response = client.get(path, headers=NAVIGATION)
        assert response.status_code == 404, path
        assert "<html" not in response.text.lower(), path
