#!/usr/bin/env python3
"""同源反代（由 systemd 服务托管）：全部路径原样转发给后端，不做资源分类。

监听与上游（环境变量；缺省与后端对齐）：
  ASSISTANT_PROXY_HOST          监听地址，缺省 127.0.0.1（不默认暴露到局域网/公网；
                                需要时显式设 0.0.0.0 并自行加网络访问控制/TLS）
  ASSISTANT_PROXY_PORT          监听端口，缺省 8888
  ASSISTANT_PROXY_BACKEND_PORT  上游后端端口；缺省取 ASSISTANT_WEB_PORT（与后端同一
                                EnvironmentFile 时自动一致），再缺省 8800（后端缺省端口）
  ASSISTANT_PROXY_BACKEND_HOST  上游后端地址，缺省 127.0.0.1
  ASSISTANT_PROXY_TIMEOUT       上游连接/读取超时秒，缺省 120（流式响应下是「相邻
                                数据块之间」的最大间隔，不是整个请求的总时长）

职责边界（只做协议透传）：
- 不托管静态文件或页面（本项目不含浏览器网页版，没有 SPA 回退）、不按路径清单
  区分 API 与页面：任何路径都转发后端，由后端的路由与鉴权决定能不能取（资源
  访问控制归应用内，不归反代）。
- 不实现 CORS、不终止 OPTIONS 预检：预检与跨源头由后端 CORSMiddleware 统一处理，
  避免两套白名单不一致。
- 请求头与响应头除逐跳头外原样保留（Authorization、X-Client-Version、
  Content-Disposition、Cache-Control、ETag、Range 相关头等）；客户端自带的
  Forwarded / X-Forwarded-* 不透传（防伪造本机来源），代理也不臆造。
- 响应体边收边发（不整块读入内存）；无 Content-Length 的上游响应按 chunked
  重新编码；WebSocket 升级按原始字节双向隧道。
"""
from __future__ import annotations

import http.client
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _env_port(*names: str, default: int) -> int:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            port = int(value)
            if not 0 < port < 65536:
                raise ValueError(f"{name} 不是合法端口")
            return port
    return default


def _env_timeout(default: float = 120.0) -> float:
    value = (os.environ.get("ASSISTANT_PROXY_TIMEOUT") or "").strip()
    if not value:
        return default
    seconds = float(value)
    if seconds <= 0:
        raise ValueError("ASSISTANT_PROXY_TIMEOUT 必须为正数")
    return seconds


BACKEND_HOST = (os.environ.get("ASSISTANT_PROXY_BACKEND_HOST") or "").strip() or "127.0.0.1"
BACKEND_PORT = _env_port("ASSISTANT_PROXY_BACKEND_PORT", "ASSISTANT_WEB_PORT", default=8800)
LISTEN_HOST = (os.environ.get("ASSISTANT_PROXY_HOST") or "").strip() or "127.0.0.1"
LISTEN_PORT = _env_port("ASSISTANT_PROXY_PORT", default=8888)
TIMEOUT = _env_timeout()

# 逐跳头（RFC 9110 §7.6.1）：只在单段连接内有意义，不能跨代理转发。
# Upgrade/Connection 在 WebSocket 分支按原始字节隧道处理，不在此列。
HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
})
# 来源声明类请求头由代理自己持有：客户端自带的 X-Forwarded-* / Forwarded 不
# 透传（后端 uvicorn 信任来自 127.0.0.1 的转发头，透传等于允许客户端伪造
# 「我来自本机」）；代理也不臆造，后端看到的仍是代理的地址。
_CLIENT_OWNED_HEADERS = frozenset({
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-forwarded-port", "x-real-ip",
})
CHUNK_SIZE = 65536


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self): self._handle("GET")
    def do_HEAD(self): self._handle("HEAD")
    def do_POST(self): self._handle("POST")
    def do_PUT(self): self._handle("PUT")
    def do_PATCH(self): self._handle("PATCH")
    def do_DELETE(self): self._handle("DELETE")
    # 预检不在代理侧结束：原样转给后端，由应用内 CORS 裁决。
    def do_OPTIONS(self): self._handle("OPTIONS")

    def _handle(self, method: str) -> None:
        if "websocket" in (self.headers.get("Upgrade") or "").lower():
            self._tunnel_ws()
            return
        self._proxy(method)

    # ------------------------------------------------------------ 普通 HTTP

    def _proxy(self, method: str) -> None:
        conn = http.client.HTTPConnection(BACKEND_HOST, BACKEND_PORT, timeout=TIMEOUT)
        try:
            chunked_request = "chunked" in (
                self.headers.get("Transfer-Encoding") or "").lower()
            conn.putrequest(method, self.path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", self.headers.get("Host") or f"{BACKEND_HOST}:{BACKEND_PORT}")
            for name, value in self.headers.items():
                lowered = name.lower()
                if (lowered in HOP_BY_HOP or lowered == "host"
                        or lowered in _CLIENT_OWNED_HEADERS):
                    continue
                conn.putheader(name, value)
            if chunked_request:
                conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            self._forward_request_body(conn, chunked_request)
            response = conn.getresponse()
            self._relay_response(response, method)
        except (OSError, http.client.HTTPException):
            self._send_bad_gateway()
        finally:
            conn.close()

    def _forward_request_body(self, conn: http.client.HTTPConnection,
                              chunked: bool) -> None:
        """请求体边读边转（分块上传不整块进内存）。"""
        if chunked:
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                size = int(line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    self._drain_trailers()
                    conn.send(b"0\r\n\r\n")
                    break
                data = self.rfile.read(size)
                self.rfile.read(2)   # 块尾 CRLF
                conn.send(b"%x\r\n%s\r\n" % (len(data), data))
            return
        length = int(self.headers.get("Content-Length") or 0)
        remaining = length
        while remaining > 0:
            data = self.rfile.read(min(CHUNK_SIZE, remaining))
            if not data:
                break
            remaining -= len(data)
            conn.send(data)

    def _drain_trailers(self) -> None:
        while True:
            line = self.rfile.readline(65536)
            if not line or line in (b"\r\n", b"\n"):
                return

    def _relay_response(self, response: http.client.HTTPResponse, method: str) -> None:
        """响应状态与头原样回写，响应体分块转发（不整块缓冲）。"""
        self.send_response_only(response.status, response.reason)
        no_body = method == "HEAD" or response.status in (204, 304) or 100 <= response.status < 200
        length = response.getheader("Content-Length")
        for name, value in response.getheaders():
            if name.lower() in HOP_BY_HOP:
                continue
            self.send_header(name, value)
        reencode_chunked = length is None and not no_body
        if reencode_chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if no_body:
            return
        while True:
            data = response.read(CHUNK_SIZE)
            if not data:
                break
            if reencode_chunked:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            else:
                self.wfile.write(data)
        if reencode_chunked:
            self.wfile.write(b"0\r\n\r\n")

    def _send_bad_gateway(self) -> None:
        """上游不可达：回结构化 502（不暴露上游地址与异常细节）。

        body 与后端统一错误信封同形：``error`` 稳定码 + ``detail`` 中文提示
        （代理不 import 服务端 errors 注册表，保持轻量独立）。
        """
        body = (
            '{"error":"bad_gateway","detail":"上游服务不可达"}'
        ).encode("utf-8")
        try:
            self.send_response_only(502, "Bad Gateway")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    # -------------------------------------------------------------- WebSocket

    def _tunnel_ws(self) -> None:
        """WS 升级隧道：urllib/http.client 不会透传 101，原始 socket 双向透传。"""
        try:
            upstream = socket.create_connection((BACKEND_HOST, BACKEND_PORT), timeout=TIMEOUT)
            # connect 阶段保留超时语义；WS 长连静默是常态，IO 转阻塞——链路死活
            # 由 WS 协议层 ping/pong 承担，代理不重复计时。
            upstream.settimeout(None)
            head = [f"GET {self.path} HTTP/1.1"]
            for name, value in self.headers.items():
                if name.lower() == "host":
                    head.append(f"Host: {value}" if value else f"Host: {BACKEND_HOST}:{BACKEND_PORT}")
                else:
                    head.append(f"{name}: {value}")
            upstream.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
            self.close_connection = True
            threading.Thread(target=self._pump, args=(self.connection, upstream), daemon=True).start()
            self._pump(upstream, self.connection)
        except OSError:
            pass

    @staticmethod
    def _pump(src, dst) -> None:
        try:
            while True:
                chunk = src.recv(CHUNK_SIZE)
                if not chunk:
                    break
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            # shutdown 先于 close——FIN 立即到达对端（浏览器 close 事件 → 前端
            # 重连退避启动）+ 唤醒对端泵线程阻塞中的 recv（双向半开根治）。
            for sock in (src, dst):
                try: sock.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                try: sock.close()
                except OSError: pass

    def log_message(self, *a): pass


def main() -> None:
    """反代服务入口（直接运行本脚本；import 本模块不启动服务）。"""
    ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
