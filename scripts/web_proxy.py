#!/usr/bin/env python3
"""同源反代（由 systemd 服务托管）：静态 dist + API/WS 转发后端。

监听与上游（环境变量；缺省与后端对齐）：
  ASSISTANT_PROXY_HOST          监听地址，缺省 127.0.0.1（不默认暴露到局域网/公网；
                                需要时显式设 0.0.0.0 并自行加网络访问控制/TLS）
  ASSISTANT_PROXY_PORT          监听端口，缺省 8888
  ASSISTANT_PROXY_BACKEND_PORT  上游后端端口；缺省取 ASSISTANT_WEB_PORT（与后端同一
                                EnvironmentFile 时自动一致），再缺省 8800（后端缺省端口）
  ASSISTANT_PROXY_BACKEND_HOST  上游后端地址，缺省 127.0.0.1
"""
from pathlib import Path
import http.server, urllib.request, urllib.error, os, posixpath, socket, threading
from urllib.parse import unquote

DIST = str(Path(__file__).resolve().parents[1] / "frontend" / "dist")
def _env_port(*names: str, default: int) -> int:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            port = int(value)
            if not 0 < port < 65536:
                raise ValueError(f"{name} 不是合法端口")
            return port
    return default


BACKEND_HOST = (os.environ.get("ASSISTANT_PROXY_BACKEND_HOST") or "").strip() or "127.0.0.1"
BACKEND_PORT = _env_port("ASSISTANT_PROXY_BACKEND_PORT", "ASSISTANT_WEB_PORT", default=8800)
BACKEND = f"http://{BACKEND_HOST}:{BACKEND_PORT}"
LISTEN_HOST = (os.environ.get("ASSISTANT_PROXY_HOST") or "").strip() or "127.0.0.1"
LISTEN_PORT = _env_port("ASSISTANT_PROXY_PORT", default=8888)
# 与后端共用精确 Origin 白名单；缺省不开放跨源，通配符永不过闸。
CORS_ORIGINS = tuple(dict.fromkeys(
    origin.strip()
    for origin in os.environ.get("ASSISTANT_WEB_CORS_ORIGINS", "").split(",")
    if origin.strip() and origin.strip() != "*"
))
CORS_METHODS = "GET, POST, PUT, DELETE, OPTIONS"
CORS_HEADERS = "Authorization, Content-Type"
# 前端消费的后端路由面白名单：这些前缀转发到后端，其余路径按静态文件处理，缺席
# 落 SPA 回退（index.html）——漏登记的后端端点会拿到 HTML 而不是 JSON。
# /session（会话分配）与 /sessions 互不为前缀，需分别登记。
API_PREFIXES = ("/chat", "/history", "/session", "/sessions", "/config", "/files", "/mcp", "/stream", "/ws",
                "/companion", "/audio", "/images", "/assets", "/memory", "/soul", "/monitor",
                "/tasks", "/identity", "/knowledge", "/recall")

MIME = {".html": "text/html", ".js": "text/javascript", ".css": "text/css",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json"}

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _is_api(self):
        # /assets 双面路由优先裁决：dist 在场文件（前端 bundle /assets/index-*.js）走静态，
        # 缺席才按后端 GET /assets/{ast_id} 转发（语音资产回听）——与 vite dev
        # 代理全转不同，生产 dist 同名目录有静态占用，全转则 SPA 主 bundle 404 白屏。
        if self.path.startswith("/assets/"):
            name = posixpath.normpath(unquote(self.path.split("?", 1)[0]).lstrip("/"))
            dist_root = os.path.realpath(DIST)
            fp = os.path.realpath(os.path.join(DIST, name))
            return not (fp.startswith(dist_root + os.sep) and os.path.isfile(fp))
        return any(self.path.startswith(p) for p in API_PREFIXES)

    def _is_ws(self):
        return "websocket" in (self.headers.get("Upgrade") or "").lower()

    def _send_cors_headers(self):
        if not CORS_ORIGINS:
            return
        self.send_header("Vary", "Origin")
        origin = self.headers.get("Origin")
        if origin in CORS_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)

    def do_OPTIONS(self):
        # 预检在代理侧结束，不经后端认证；仅精确白名单 Origin 获得跨源头。
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._send_cors_headers()
        if self.headers.get("Origin") in CORS_ORIGINS:
            self.send_header("Access-Control-Allow-Methods", CORS_METHODS)
            self.send_header("Access-Control-Allow-Headers", CORS_HEADERS)
        self.end_headers()

    def do_GET(self):
        if self._is_api() and self._is_ws():
            self._tunnel_ws()
        else:
            self._proxy_or_file("GET")
    def do_POST(self): self._proxy_or_file("POST")
    def do_PUT(self): self._proxy_or_file("PUT")
    def do_DELETE(self): self._proxy_or_file("DELETE")

    def _tunnel_ws(self):
        """WS 升级隧道：urllib 不会 101，原始 socket 双向透传。"""
        try:
            upstream = socket.create_connection((BACKEND_HOST, BACKEND_PORT), timeout=10)
            # connect 阶段保留 10s 语义；WS 长连静默是常态，
            # IO 转阻塞——链路死活由 WS 协议层 ping/pong 承担，代理不重复计时
            # （否则 connect 的 timeout=10 残留为 IO 超时，静默满 10s 隧道即拆）。
            upstream.settimeout(None)
            head = [f"GET {self.path} HTTP/1.1"]
            for k, v in self.headers.items():
                head.append(f"Host: {BACKEND_HOST}:{BACKEND_PORT}" if k.lower() == "host" else f"{k}: {v}")
            upstream.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
            self.close_connection = True
            threading.Thread(target=self._pump, args=(self.connection, upstream), daemon=True).start()
            self._pump(upstream, self.connection)
        except OSError:
            pass

    @staticmethod
    def _pump(src, dst):
        try:
            while True:
                chunk = src.recv(65536)
                if not chunk:
                    break
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            # shutdown 先于 close——FIN 立即到达对端（浏览器
            # close 事件 → 前端重连退避启动）+ 唤醒对端泵线程阻塞中的 recv
            # （双向半开根治；各自独立 try/except OSError 包裹）。
            for s in (src, dst):
                try: s.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                try: s.close()
                except OSError: pass

    def _proxy_or_file(self, method):
        if self._is_api():
            body = None
            if method in ("POST", "PUT"):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else None
            req = urllib.request.Request(BACKEND + self.path, data=body, method=method)
            for h in ("Content-Type", "Authorization"):
                if self.headers.get(h): req.add_header(h, self.headers[h])
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    self._relay(r.status, r.read(), r.headers.get("Content-Type", "application/json"))
            except urllib.error.HTTPError as e:
                self._relay(e.code, e.read(), e.headers.get("Content-Type", "application/json"))
        elif method == "GET":
            # 头像等非 ASCII 文件名：请求线是 percent-encode 形态，须先解码再映射磁盘；
            # realpath 含围（越界路径如 ../.env 一律落 SPA 回退，绝不读 DIST 之外）。
            name = posixpath.normpath(unquote(self.path.split("?", 1)[0]).lstrip("/"))
            dist_root = os.path.realpath(DIST)
            fp = os.path.realpath(os.path.join(DIST, name)) if name else ""
            if not name or not fp.startswith(dist_root + os.sep) or not os.path.isfile(fp):
                fp = os.path.join(dist_root, "index.html")  # SPA 回退（含越界与缺席）
            ext = os.path.splitext(fp)[1]
            with open(fp, "rb") as f:
                self._relay(200, f.read(), MIME.get(ext, "application/octet-stream"))

    def _relay(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a): pass


def main() -> None:
    """反代服务入口（直接运行本脚本；import 本模块不启动服务）。"""
    http.server.ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
