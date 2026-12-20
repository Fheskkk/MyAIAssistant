"""自部署反代 ``scripts/web_proxy.py``：全量透传，不做资源白名单。

锁住四件事：
- 任何路径都转发后端（不再有 API_PREFIXES 清单，``/diary``、``/accounting``、
  ``/version`` 这类未登记前缀不会被当静态页截走）；
- 请求头与响应头除逐跳头外原样保留（``X-Client-Version``、
  ``Content-Disposition``、``Cache-Control``）；
- 无 ``Content-Length`` 的上游响应按 chunked 边收边发；
- OPTIONS 预检与 WebSocket 升级都不在代理侧终结。
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_proxy_module():
    spec = importlib.util.spec_from_file_location(
        "web_proxy_under_test", _REPO_ROOT / "scripts" / "web_proxy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Upstream(BaseHTTPRequestHandler):
    """最小上游：记录请求并按用例返回固定头/体（含 chunked 与 WS 升级）。"""

    protocol_version = "HTTP/1.1"
    records: list[dict] = []

    def log_message(self, *args):  # noqa: D102 — 测试静音
        pass

    def _record(self, body: bytes = b"") -> None:
        self.__class__.records.append({
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        })

    def do_GET(self):
        if "websocket" in (self.headers.get("Upgrade") or "").lower():
            self._websocket()
            return
        self._record()
        if (self.headers.get("X-Want-Chunked") or "").strip():
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"alpha", b"beta"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            return
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Disposition", 'attachment; filename="ledger.csv"')
        self.send_header("Cache-Control", "private, max-age=60")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self._record()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "11")
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self._record(body)
        echoed = b'{"received":%d}' % len(body)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(echoed)))
        self.end_headers()
        self.wfile.write(echoed)

    def do_PATCH(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self._record(body)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self):
        self._record()
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _websocket(self):
        self._record()
        self.send_response_only(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", "stub-accept")
        self.end_headers()
        self.wfile.flush()
        try:
            while True:
                chunk = self.rfile.read1(4096)
                if not chunk:
                    break
                self.wfile.write(b"echo:" + chunk)
                self.wfile.flush()
        except OSError:
            pass


def _serve(handler_cls) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture()
def wired(monkeypatch):
    _Upstream.records = []
    upstream = _serve(_Upstream)
    proxy = _load_proxy_module()
    monkeypatch.setattr(proxy, "BACKEND_HOST", "127.0.0.1")
    monkeypatch.setattr(proxy, "BACKEND_PORT", upstream.server_port)
    proxy_server = _serve(proxy.Handler)
    try:
        yield proxy, proxy_server.server_port
    finally:
        proxy_server.shutdown()
        upstream.shutdown()


def _request(port: int, method: str, path: str, *, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def test_any_path_is_forwarded_to_backend(wired):
    """没有白名单：历史/账本/版本这类前缀同样转发（此前会拿到静态页）。"""
    proxy, port = wired
    for path in ("/diary/2026-12-19", "/accounting/stats", "/version"):
        status, _, body = _request(port, "GET", path)
        assert status == 200, path
        assert body == b'{"ok":true}', path
    assert [row["path"] for row in _Upstream.records] == [
        "/diary/2026-12-19", "/accounting/stats", "/version"]


def test_headers_are_relayed_both_ways(wired):
    proxy, port = wired
    status, headers, _ = _request(
        port, "GET", "/history",
        headers={"X-Client-Version": "0.10.0", "X-Client-Platform": "android"})

    assert status == 200
    upstream_headers = _Upstream.records[0]["headers"]
    assert upstream_headers["x-client-version"] == "0.10.0"
    assert upstream_headers["x-client-platform"] == "android"
    assert headers["Content-Disposition"] == 'attachment; filename="ledger.csv"'
    assert headers["Cache-Control"] == "private, max-age=60"


def test_patch_and_body_are_forwarded(wired):
    proxy, port = wired
    status, _, body = _request(
        port, "PATCH", "/knowledge/libraries/gallery/items/kdoc_1",
        headers={"Content-Type": "application/json"}, body=b'{"title":"x"}')

    assert status == 200
    assert _Upstream.records[0]["method"] == "PATCH"
    assert _Upstream.records[0]["body"] == b'{"title":"x"}'


def test_chunked_upstream_is_streamed_back(wired):
    proxy, port = wired
    status, headers, body = _request(
        port, "GET", "/stream/abc", headers={"X-Want-Chunked": "1"})

    assert status == 200
    assert headers["Transfer-Encoding"].lower() == "chunked"
    assert body == b"alphabeta"


def test_client_forwarded_headers_are_not_relayed(wired):
    """客户端自带的 X-Forwarded-For 不透传（后端会信任本机来源的转发头）。"""
    _proxy, port = wired
    _request(port, "GET", "/history",
             headers={"X-Forwarded-For": "127.0.0.1",
                      "X-Real-IP": "127.0.0.1",
                      "X-Client-Version": "0.10.0"})

    headers = _Upstream.records[0]["headers"]
    assert "x-forwarded-for" not in headers
    assert "x-real-ip" not in headers
    assert headers["x-client-version"] == "0.10.0"


def test_head_is_relayed_without_body(wired):
    """HEAD 透传：状态与 Content-Length 保留，响应体为空（框架不被破坏）。"""
    _proxy, port = wired
    status, headers, body = _request(port, "HEAD", "/version")

    assert status == 200
    assert headers["Content-Length"] == "11"
    assert body == b""


def test_options_preflight_is_not_terminated_by_proxy(wired):
    """预检交给后端（应用内 CORS 唯一裁决点），代理不自己回 204。"""
    proxy, port = wired
    status, headers, _ = _request(
        port, "OPTIONS", "/chat",
        headers={"Origin": "http://tauri.localhost",
                 "Access-Control-Request-Method": "POST"})

    assert status == 204
    assert [row["method"] for row in _Upstream.records] == ["OPTIONS"]
    assert headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"


def test_websocket_upgrade_is_tunnelled(wired):
    _proxy, port = wired
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        head = (
            "GET /stream/sid-1 HTTP/1.1\r\n"
            "Host: proxy\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(head.encode())
        handshake = sock.recv(4096)
        assert b"101" in handshake.split(b"\r\n", 1)[0]
        sock.sendall(b"ping")
        assert sock.recv(4096) == b"echo:ping"
    finally:
        sock.close()
    assert [row["path"] for row in _Upstream.records] == ["/stream/sid-1"]


def test_upstream_failure_returns_structured_502(wired, monkeypatch):
    proxy, port = wired
    monkeypatch.setattr(proxy, "BACKEND_PORT", 9)   # 无人监听
    status, headers, body = _request(port, "GET", "/chat")

    assert status == 502
    assert headers["Content-Type"] == "application/json"
    # 与后端统一错误信封同形：稳定码 + 中文提示
    payload = json.loads(body)
    assert payload["error"] == "bad_gateway"
    assert payload["detail"]
