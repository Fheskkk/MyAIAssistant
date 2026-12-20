"""跨域预检测试：客户端真实使用的 HTTP 动词必须在 CORS 白名单里。

A9a 的库/图库条目编辑、相册/标签改名走 ``PATCH``；删除与清空走 ``DELETE``。
浏览器与安卓 WebView 对非简单请求会先发 ``OPTIONS`` 预检，``allow_methods``
少一个动词就会在预检阶段被拒，界面表现为“保存没反应 / 网络错误”。
本文件锁住这组动词，避免以后再加写面端点时漏改 CORS。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter

ORIGIN = "http://tauri.localhost"
CLIENT_HEADERS = ("authorization,content-type,x-client-version,x-client-platform,"
                  "x-request-id")


def _client(tmp_path) -> TestClient:
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    adapter.cors_origins = [ORIGIN]
    return TestClient(adapter.app)


def _preflight(client: TestClient, method: str):
    return client.options(
        "/knowledge/libraries/gallery/items/kdoc_probe",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": CLIENT_HEADERS,
        },
    )


def _allowed_methods(response) -> set[str]:
    raw = response.headers.get("access-control-allow-methods", "")
    return {item.strip().upper() for item in raw.split(",") if item.strip()}


def test_preflight_allows_patch_for_editing(tmp_path):
    """图库/库的编辑是 PATCH：预检必须通过（A9b/A9c 的保存按钮依赖它）。"""
    response = _preflight(_client(tmp_path), "PATCH")

    assert response.status_code == 200
    assert "PATCH" in _allowed_methods(response)
    assert response.headers["access-control-allow-origin"] == ORIGIN


def test_preflight_allows_every_method_clients_use(tmp_path):
    """客户端在 A9 里用到的动词一个都不能漏。"""
    client = _client(tmp_path)
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        response = _preflight(client, method)
        assert response.status_code == 200, method
        assert method in _allowed_methods(response), method


def test_preflight_allows_the_client_reported_headers(tmp_path):
    """安卓每个请求都带版本/平台头，预检要放行，否则 WebView 全量被拦。"""
    response = _preflight(_client(tmp_path), "PATCH")

    assert response.status_code == 200
    allowed = {
        item.strip().lower()
        for item in response.headers
        .get("access-control-allow-headers", "")
        .split(",")
        if item.strip()
    }
    assert {"authorization", "content-type", "x-client-version",
            "x-client-platform", "x-request-id"} <= allowed


def test_preflight_rejects_unlisted_origin(tmp_path):
    """白名单之外的来源仍然拿不到放行头（精确匹配，不放宽）。"""
    response = _client(tmp_path).options(
        "/knowledge/libraries/gallery/items/kdoc_probe",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "PATCH",
        },
    )

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
