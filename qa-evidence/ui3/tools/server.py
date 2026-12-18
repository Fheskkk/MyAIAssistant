#!/usr/bin/env python3
"""UI3 记忆页视觉验证用的最小假后端（只在本机临时跑，不入仓库）。

只实现记忆页会用到的只读端点 + CORS；场景由 /tmp/ui3-mock/mode.txt 决定，
改文件即切换场景，无需重启（截图脚本逐场景写文件）。
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

MODE_FILE = "/tmp/ui3-mock/mode.txt"


def mode() -> str:
    try:
        with open(MODE_FILE, encoding="utf-8") as handle:
            return handle.read().strip() or "rich"
    except OSError:
        return "rich"


def libraries(empty: bool = False) -> list[dict]:
    def index(documents: int, failed: int, chunks: int, vectors: int, missing: int,
              state: str) -> dict:
        return {
            "state": state, "documents": documents, "failed_documents": failed,
            "chunks": chunks, "vectors": vectors, "missing_vectors": missing,
            "space_id": "sp_demo", "last_indexed_at": "2026-12-18T21:00:00+08:00",
            "job": None,
        }
    if empty:
        zero = index(0, 0, 0, 0, 0, "empty")
        return [
            {"library_id": "default", "name": "默认知识库", "type": "text", "type_label": "文本",
             "builtin": None, "source_kind": "upload", "status": "active", "ai_access": True,
             "index": zero},
            {"library_id": "diary", "name": "日记", "type": "text", "type_label": "文本",
             "builtin": "diary", "source_kind": "diary", "status": "active", "ai_access": False,
             "index": zero},
            {"library_id": "gallery", "name": "图库", "type": "image", "type_label": "图片",
             "builtin": "gallery", "source_kind": "gallery", "status": "active", "ai_access": False,
             "index": zero},
        ]
    return [
        {"library_id": "default", "name": "默认知识库", "type": "text", "type_label": "文本",
         "builtin": None, "source_kind": "upload", "status": "active", "ai_access": True,
         "index": index(3, 1, 42, 40, 2, "partial")},
        {"library_id": "notes", "name": "笔记", "type": "text", "type_label": "文本",
         "builtin": None, "source_kind": "upload", "status": "active", "ai_access": False,
         "index": index(2, 0, 18, 18, 0, "ready")},
        {"library_id": "reading", "name": "读物", "type": "mixed", "type_label": "混合",
         "builtin": None, "source_kind": "upload", "status": "active", "ai_access": False,
         "index": index(1, 0, 9, 9, 0, "ready")},
        {"library_id": "diary", "name": "日记", "type": "text", "type_label": "文本",
         "builtin": "diary", "source_kind": "diary", "status": "active", "ai_access": False,
         "index": index(26, 0, 260, 260, 0, "ready")},
        {"library_id": "gallery", "name": "图库", "type": "image", "type_label": "图片",
         "builtin": "gallery", "source_kind": "gallery", "status": "active", "ai_access": False,
         "index": index(12, 0, 12, 12, 0, "ready")},
    ]


def documents(count: int | None = None) -> list[dict]:
    rows = [
        {"doc_id": "kdoc_1", "filename": "产品需求-记忆页.md", "library_id": "default",
         "content_type": "text/markdown", "ext": "md", "size": 2048, "status": "ready",
         "error": None, "chunk_count": 14, "created_at": "2026-12-18T09:10:00+08:00",
         "updated_at": "2026-12-18T21:00:00+08:00", "version": 2},
        {"doc_id": "kdoc_2", "filename": "旧版接口说明.pdf", "library_id": "default",
         "content_type": "application/pdf", "ext": "pdf", "size": 51200, "status": "ready",
         "error": None, "chunk_count": 26, "created_at": "2026-12-16T14:00:00+08:00",
         "updated_at": "2026-12-16T14:00:00+08:00", "version": 1},
        {"doc_id": "kdoc_3", "filename": "空文件.txt", "library_id": "default",
         "content_type": "text/plain", "ext": "txt", "size": 0, "status": "failed",
         "error": "空文本（无可用正文）", "chunk_count": 0,
         "created_at": "2026-12-15T10:00:00+08:00",
         "updated_at": "2026-12-15T10:00:00+08:00", "version": 1},
        {"doc_id": "kdoc_4", "filename": "会议纪要-1218.md", "library_id": "notes",
         "content_type": "text/markdown", "ext": "md", "size": 1024, "status": "ready",
         "error": None, "chunk_count": 8, "created_at": "2026-12-18T19:00:00+08:00",
         "updated_at": "2026-12-18T19:00:00+08:00", "version": 1},
        {"doc_id": "kdoc_5", "filename": "读书笔记.md", "library_id": "notes",
         "content_type": "text/markdown", "ext": "md", "size": 3072, "status": "ready",
         "error": None, "chunk_count": 10, "created_at": "2026-12-12T08:00:00+08:00",
         "updated_at": "2026-12-12T08:00:00+08:00", "version": 1},
        {"doc_id": "kdoc_6", "filename": "pgvector 使用指南.md", "library_id": "reading",
         "content_type": "text/markdown", "ext": "md", "size": 4096, "status": "ready",
         "error": None, "chunk_count": 9, "created_at": "2026-12-10T08:00:00+08:00",
         "updated_at": "2026-12-10T08:00:00+08:00", "version": 1},
        {"doc_id": "kdoc_diary", "filename": "2026-12-01.md", "library_id": "diary",
         "content_type": "text/markdown", "ext": "md", "size": 64, "status": "ready",
         "error": None, "chunk_count": 1, "created_at": "2026-12-01T22:00:00+08:00",
         "updated_at": "2026-12-01T22:00:00+08:00", "version": 1},
    ]
    if count:
        rows = [
            {"doc_id": f"kdoc_long_{i}", "filename": f"批量资料-{i:03d}.md",
             "library_id": "default", "content_type": "text/markdown", "ext": "md",
             "size": 1024 + i, "status": "ready", "error": None, "chunk_count": 2,
             "created_at": "2026-12-01T08:00:00+08:00",
             "updated_at": "2026-12-01T08:00:00+08:00", "version": 1}
            for i in range(count)
        ]
    return rows


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:  # 安静
        return

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,PATCH,OPTIONS")

    def _json(self, body: dict, status: int = 200) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self._cors()
        self.end_headers()
        self.wfile.write(payload)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        scenario = mode()
        if scenario == "failure":
            return self._json({"error": "unavailable", "detail": "假后端：整体失败场景"}, 503)
        if path == "/recall/status":
            if scenario == "recall-missing":
                return self._json({})
            if scenario == "empty":
                return self._json({"conversation_index": {
                    "messages": 0, "chunks": 0, "vectors": 0,
                    "missing_vectors": 0, "pending_messages": False}})
            return self._json({"conversation_index": {
                "messages": 1284, "chunks": 3310, "vectors": 3308,
                "missing_vectors": 2, "pending_messages": True,
                "space_id": "sp_demo", "embedding_model": "bge-m3"}})
        if path == "/knowledge/libraries":
            empty = scenario == "empty"
            return self._json({"default_library_id": "default",
                               "libraries": libraries(empty=empty),
                               "count": len(libraries(empty=empty))})
        if path == "/knowledge/files":
            if scenario == "empty":
                return self._json({"documents": [], "count": 0})
            if scenario == "long":
                rows = documents(count=120)
                return self._json({"documents": rows, "count": len(rows)})
            rows = documents()
            if scenario == "old-server":
                # 模拟旧服务端：不带 updated_at（桌面应只在此时提示字段缺失）
                rows = [{k: v for k, v in row.items() if k != "updated_at"} for row in rows]
            return self._json({"documents": rows, "count": len(rows)})
        if path == "/knowledge/libraries/gallery/storage":
            if scenario == "partial":
                return self._json({"error": "pg_failed", "detail": "假后端：图库占用失败"}, 503)
            if scenario == "empty":
                return self._json({"items": 0, "bytes": 0, "trash_items": 0,
                                   "trash_bytes": 0, "albums": [], "unfiled": {"items": 0, "bytes": 0}})
            return self._json({"items": 12, "bytes": 1048576, "trash_items": 3,
                               "trash_bytes": 524288, "albums": [],
                               "unfiled": {"items": 12, "bytes": 1048576}})
        if path == "/knowledge/access":
            return self._json({"state": "ready", "revision": 1, "libraries": [
                {"library_id": "default", "name": "默认知识库", "ai_access": True},
                {"library_id": "notes", "name": "笔记", "ai_access": False},
            ]})
        if path.startswith("/knowledge/libraries/") and path.endswith("/index"):
            return self._json({"state": "partial", "documents": 3, "failed_documents": 1,
                               "chunks": 42, "vectors": 40, "missing_vectors": 2,
                               "space_id": "sp_demo", "last_indexed_at": None, "job": None})
        if path == "/identity":
            return self._json({"server_id": "srv_demo"})
        if path == "/version":
            return self._json({"version": "0.10.0", "min_pc_version": "",
                               "min_android_version": ""})
        if path == "/health":
            return self._json({"status": "ok"})
        if path == "/history":
            return self._json({"messages": [], "total": 0, "next_cursor": None})
        return self._json({"error": "not_found", "detail": f"假后端未实现：{path}"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        self._json({"status": "ok"})

    def do_DELETE(self) -> None:  # noqa: N802
        self._json({"deleted": "ok", "status": "ok"})


if __name__ == "__main__":
    port = int(os.environ.get("MOCK_PORT", "8899"))
    os.makedirs(os.path.dirname(MODE_FILE), exist_ok=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
