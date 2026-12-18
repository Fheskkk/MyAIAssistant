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

# 1x1 透明 PNG（品牌头像请求用，避免 404 噪音）
_AVATAR_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fcffff3f0300050001a5f645400000000049454e44ae426082"
)

# 监测页各端点的空态（与后端 monitor.py 的空态同形，演示布局够用）
_MONITOR = {
    "/monitor/storage": {
        "authority": {"events": "postgres", "vectors": "postgres", "assets": "filesystem"},
        "postgres": {"status": "error", "error": "health_check_failed"},
        "projection": {"status": "error", "error": "health_check_failed"},
        "assets": {"status": "ok", "files": 12, "bytes": 1048576, "by_category": {},
                   "stale_incoming": 0, "trash_files": 0, "duplicate_asset_ids": [],
                   "invalid_names": []},
    },
    "/monitor/eventstream": {
        "total": 0, "total_bytes": 0, "day_count": 0, "first_day": None,
        "last_day": None, "last_event_ts": None, "by_type": {}, "days": [],
    },
    "/monitor/projections": {
        "head": None, "soul_cursor": {"events": None},
        "snapshot": {"present": False, "last_applied": None, "tail_ts": None,
                     "mtime": None},
        "folded_sessions_count": None,
        "intention": {"open": 0, "done": 0, "cancelled": 0, "watermark_event_id": None,
                      "watermark_ts": None, "materialized_at": None},
        "throttle": {"fires_total": 0, "last_fire_per_topic": []},
    },
    "/monitor/refine": {
        "basis": "event_stream",
        "pipelines": {
            "soul": {"last_run_ts": None, "outputs_total": 0, "outputs_24h": 0,
                     "outputs_7d": 0, "intents_total": 0, "pending_intents": 0},
            "compressor": {"last_run_ts": None, "outputs_total": 0, "outputs_24h": 0,
                           "outputs_7d": 0},
            "tasks": {"last_run_ts": None, "outputs_total": 0, "outputs_24h": 0,
                      "outputs_7d": 0,
                      "verdicts": {"message": 0, "skip": 0, "degraded": 0},
                      "last_skip_reason": None, "last_degraded_ts": None},
        },
    },
    "/monitor/refine/status": {"updated_at": None, "nightly_at": "03:33", "pipelines": {}},
    "/monitor/tasks": {"total": 0, "runs": [], "source_present": False},
    "/monitor/llm": {
        "window": "24h", "since": None, "source_present": False, "calls": 0,
        "errors": 0, "error_rate": 0.0, "avg_latency_ms": None, "out_chars": 0,
        "tokens": None, "by_role": {}, "by_model": {},
        "latency_buckets": [{"label": "<500", "count": 0}, {"label": "<1000", "count": 0},
                            {"label": "<2000", "count": 0}, {"label": "<5000", "count": 0},
                            {"label": "<10000", "count": 0}, {"label": ">=10000", "count": 0}],
        "scan": {"files": 0, "lines": 0, "malformed_lines": 0, "truncated": False},
    },
    "/monitor/speech": {
        "window": 50, "rows": 0, "source_present": False,
        "tts": {"count": 0, "p50_first_ms": None, "p90_first_ms": None,
                "degraded_rate": None, "error_rate": None, "by_mode": {},
                "by_provider": {}},
        "asr": {"count": 0, "p50_first_ms": None, "p90_first_ms": None,
                "degraded_rate": None, "error_rate": None, "by_mode": {},
                "by_provider": {}},
        "persistence": {"count": 0, "ok": 0, "failed": 0, "p50_ms": None, "p90_ms": None},
        "playback": {"count": 0, "first_audio": {"p50_ms": None, "p95_ms": None},
                     "gaps": {"p50_ms": None, "p95_ms": None},
                     "prefetch_lag": {"p50_ms": None, "p95_ms": None},
                     "underruns": 0, "underrun_rate": None, "sequence_ok": True},
        "cancel": {"count": 0, "cancel_ms": {"p50_ms": None, "p95_ms": None},
                   "late_audio_dropped": 0, "endpoint_early_truncated": 0,
                   "last_generation": None},
        "scan": {"files": 0, "malformed_lines": 0, "truncated": False},
    },
    "/monitor/proactive": {
        "enabled": None, "interval_minutes": None,
        "decisions_24h": {"total": 0, "approved": 0,
                          "by_reason": {"approved": 0, "budget_exhausted": 0,
                                        "cooldown_active": 0, "no_fresh_intent": 0,
                                        "quiet_hours": 0, "source_decayed": 0}},
        "last_allow_ts": None, "last_decision_ts": None, "next_tick_eta": None,
        "timeline": [],
    },
}

_DIARY_ENTRIES = {
    "2026-12-19": "# 十二月十九日\n\n今天把桌面端最后一批版式收口。\n\n- 页头统一\n- 空态、加载、失败都能看懂\n- 操作行保持低对比度\n\n> 慢一点，也是在往前走。\n",
    "2026-12-18": "# 十二月十八日\n\n整理旧照片，顺手把图库的标签补全。\n",
    "2026-12-15": "# 十二月十五日\n\n周末去了河边，风很轻。\n",
}

_SOUL = {
    "files": [
        {
            "key": "identity", "file": "identity.md", "path": "data/soul/identity.md",
            "content": "# 身份\n\n名字：{{ai_name}}\n\n一个住在本机的个人助手。\n",
            "content_hash": "ch1", "version": "soul-v1", "mtime": None,
            "chars": 42, "capacity": 1200,
            "paragraphs": [
                {"target": {"version": "soul-v1", "start": 0, "end": 4, "text_hash": "h1",
                            "coordinate_system": "unicode-char-v1"},
                 "content": "# 身份", "lineage": "known", "added_refs": [], "inherited_refs": []},
                {"target": {"version": "soul-v1", "start": 5, "end": 20, "text_hash": "h2",
                            "coordinate_system": "unicode-char-v1"},
                 "content": "名字：{{ai_name}}", "lineage": "known", "added_refs": [], "inherited_refs": []},
                {"target": {"version": "soul-v1", "start": 21, "end": 42, "text_hash": "h3",
                            "coordinate_system": "unicode-char-v1"},
                 "content": "一个住在本机的个人助手。", "lineage": "known", "added_refs": [], "inherited_refs": []},
            ],
        },
        {
            "key": "values", "file": "values.md", "path": "data/soul/values.md",
            "content": "# 价值观\n\n诚实第一。\n\n不替用户做重大决定。\n",
            "content_hash": "ch2", "version": "soul-v2", "mtime": None,
            "chars": 26, "capacity": 1600,
            "paragraphs": [
                {"target": {"version": "soul-v2", "start": 0, "end": 5, "text_hash": "h4",
                            "coordinate_system": "unicode-char-v1"},
                 "content": "# 价值观", "lineage": "known", "added_refs": [], "inherited_refs": []},
                {"target": {"version": "soul-v2", "start": 6, "end": 26, "text_hash": "h5",
                            "coordinate_system": "unicode-char-v1"},
                 "content": "诚实第一。\n\n不替用户做重大决定。", "lineage": "known",
                 "added_refs": [], "inherited_refs": []},
            ],
        },
    ],
    "file_states": {
        "identity": {"state": "readable", "error": None},
        "values": {"state": "readable", "error": None},
    },
    "names": {"ai_name": "小助手", "user_name": "用户", "revision": 3, "state": "ok"},
    "render": {
        "state": "ok", "rendered_hash": "rh1",
        "file_versions": {"identity.md": "soul-v1", "values.md": "soul-v2"},
        "files": [
            {"file": "identity.md", "chars": 42, "capacity": 1200},
            {"file": "values.md", "chars": 26, "capacity": 1600},
        ],
        "total_chars": 68, "read_errors": [],
        "names": {"ai_name": "小助手", "user_name": "用户", "revision": 3, "state": "ok"},
        "observation": "preview",
    },
    "last_injection": None,
    "status": {},
}

_SOUL_HISTORY = {
    "items": [
        {"version": "soul-v0", "file": "identity.md", "request_id": "req_1",
         "actor": "refine", "trigger": "nightly",
         "reason": "近期对话里多次确认了这条身份描述。",
         "body_state": "available", "diff": "- 一个助手\n+ 一个住在本机的个人助手。",
         "source_refs": []},
    ],
    "next_cursor": None,
}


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
        if path == "/config":
            return self._json({"ok": True})
        if path == "/config/providers":
            return self._json({"providers": [
                {"name": "deepseek", "base_url": "https://api.deepseek.com",
                 "api_key_set": True, "source": "config",
                 "health": {"status": "ok", "errors": []}},
                {"name": "local", "base_url": "http://127.0.0.1:11434/v1",
                 "api_key_set": False, "source": "config",
                 "health": {"status": "ok", "errors": []}},
            ]})
        if path.startswith("/config/providers/") and path.endswith("/models"):
            return self._json({"models": [
                {"id": "deepseek-chat", "owned_by": "deepseek"},
                {"id": "deepseek-reasoner", "owned_by": "deepseek"},
            ]})
        if path == "/config/models":
            return self._json({"models": [
                {"ref": "deepseek/deepseek-chat", "category": "对话",
                 "input_modalities": ["text"], "output_modalities": ["text"],
                 "price": {"input": 0.001, "output": 0.002}},
                {"ref": "deepseek/deepseek-reasoner", "category": "推理",
                 "input_modalities": ["text"], "output_modalities": ["text"],
                 "price": {"input": 0.002, "output": 0.008}},
            ]})
        if path == "/config/roles":
            return self._json({"roles": {
                "chat": "deepseek/deepseek-chat",
                "memory": "deepseek/deepseek-chat",
                "summary": "deepseek/deepseek-chat",
            }})
        if path.startswith("/config/speech"):
            return self._json({})
        if path == "/config/rerank":
            return self._json({})
        if path in ("/brand", "/config/brand"):
            return self._json({"ai_name": "小助手", "user_name": "Will"})
        if path == "/mcp/servers":
            return self._json({"servers": [
                {"name": "filesystem", "command": "npx", "enabled": True,
                 "state": "ready", "tools": 4},
            ]})
        if path.endswith("头像.png"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(_AVATAR_PNG)))
            self._cors()
            self.end_headers()
            self.wfile.write(_AVATAR_PNG)
            return
        if path.startswith("/monitor/"):
            return self._json(_MONITOR.get(path.split("?")[0], {}))
        if path == "/companion/config":
            return self._json({"state": "unavailable", "reason": "未启用"})
        if path == "/accounting/summary":
            return self._json({"total": 0})
        if path == "/accounting/meta":
            return self._json({"earliest_date": "2026-12-01", "latest_date": "2026-12-19"})
        if path == "/accounting/categories":
            return self._json({"items": [
                {"id": "c1", "name": "餐饮", "emoji": "🍜", "type": "EXPENSE",
                 "parent_id": None, "sort_order": 0, "is_deleted": False},
                {"id": "c2", "name": "交通", "emoji": "🚇", "type": "EXPENSE",
                 "parent_id": None, "sort_order": 1, "is_deleted": False},
                {"id": "c3", "name": "工资", "emoji": "💰", "type": "INCOME",
                 "parent_id": None, "sort_order": 0, "is_deleted": False},
            ]})
        if path == "/accounting/transactions":
            return self._json({"total": 2, "has_more": False, "items": [
                {"id": "t2", "type": "INCOME", "amount_minor": 1200000, "amount": "12000.00",
                 "category_id": "c3", "category_name": "工资", "parent_category_name": None,
                 "date": "2026-12-15", "note": "十二月工资",
                 "created_at_ms": 1765800000000, "updated_at_ms": 1765800000000},
                {"id": "t1", "type": "EXPENSE", "amount_minor": 4650, "amount": "46.50",
                 "category_id": "c1", "category_name": "餐饮", "parent_category_name": None,
                 "date": "2026-12-19", "note": "晚饭 · 番茄牛腩",
                 "created_at_ms": 1766100000000, "updated_at_ms": 1766100000000},
            ]})
        if path == "/accounting/stats":
            return self._json({
                "expense_total_minor": 4650, "income_total_minor": 1200000,
                "balance_minor": 1195350,
                "category_totals": {
                    "EXPENSE": [{"category_id": "c1", "name": "餐饮", "emoji": "🍜",
                                 "parent_name": None, "total_minor": 4650}],
                    "INCOME": [{"category_id": "c3", "name": "工资", "emoji": "💰",
                                "parent_name": None, "total_minor": 1200000}],
                },
                "daily_totals": {
                    "EXPENSE": [{"date": "2026-12-19", "total_minor": 4650}],
                    "INCOME": [{"date": "2026-12-15", "total_minor": 1200000}],
                },
            })
        if path == "/diary/calendar":
            entries = [
                {"date": day, "version": f"v-{day}", "ai_status": "read",
                 "chars": len(text)}
                for day, text in _DIARY_ENTRIES.items()
            ]
            return self._json({"entries": entries})
        if path.startswith("/diary/"):
            day = path.rsplit("/", 1)[-1]
            text = _DIARY_ENTRIES.get(day, "")
            return self._json({
                "date": day, "exists": bool(text), "markdown": text,
                "version": f"v-{day}" if text else None,
                "updated_at": "2026-12-19T21:00:00+08:00" if text else None,
                "ai_status": "read" if text else "absent",
            })
        if path == "/soul":
            return self._json(_SOUL)
        if path == "/soul/history":
            return self._json(_SOUL_HISTORY)
        if path == "/identity":
            return self._json({"server_id": "srv_demo"})
        if path == "/version":
            return self._json({"version": "0.10.0", "min_pc_version": "",
                               "min_android_version": ""})
        if path == "/health":
            return self._json({"status": "ok"})
        if path == "/history/search":
            return self._json({"total": 2, "items": [
                {"event_id": "evt_3", "role": "assistant",
                 "ts": "2026-12-19T09:12:00+08:00",
                 "excerpt": "今晚想吃点什么？我可以帮你从冰箱里的食材想几个做法。",
                 "before": [{"event_id": "evt_2", "role": "user",
                             "content": "冰箱里还有番茄、鸡蛋和一点牛肉。"}],
                 "after": []},
                {"event_id": "evt_2", "role": "user",
                 "ts": "2026-12-19T09:11:30+08:00",
                 "excerpt": "冰箱里还有番茄、鸡蛋和一点牛肉。",
                 "before": [{"event_id": "evt_1", "role": "assistant",
                             "content": "记下了。要我现在帮你整理成一份清单吗？"}],
                 "after": []},
            ]})
        if path == "/history":
            return self._json({"messages": [
                {"event_id": "evt_3", "ts": "2026-12-19T09:12:00+08:00",
                 "role": "assistant", "content": "今晚想吃点什么？我可以帮你从冰箱里的食材想几个做法。"},
                {"event_id": "evt_2", "ts": "2026-12-19T09:11:30+08:00",
                 "role": "user", "content": "冰箱里还有番茄、鸡蛋和一点牛肉。"},
                {"event_id": "evt_1", "ts": "2026-12-19T09:11:00+08:00",
                 "role": "assistant", "content": "记下了。要我现在帮你整理成一份清单吗？",
                 "incomplete": True},
            ], "total": 3, "has_more": False, "next_cursor": None})
        return self._json({"error": "not_found", "detail": f"假后端未实现：{path}"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        self._json({"status": "ok"})

    def do_DELETE(self) -> None:  # noqa: N802
        self._json({"deleted": "ok", "status": "ok"})


if __name__ == "__main__":
    port = int(os.environ.get("MOCK_PORT", "8899"))
    os.makedirs(os.path.dirname(MODE_FILE), exist_ok=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
