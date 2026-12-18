#!/usr/bin/env python3
"""预览用本地 Mock LLM（OpenAI 兼容最小集，仓库外临时脚本，不进 Git）。

只服务远程预览演示：不接真实模型，不产生任何外部请求。
端点：
  POST /v1/chat/completions   （支持 stream=true 的 SSE 流式增量）
  POST /v1/embeddings         （确定性伪向量，维度 1536）
  GET  /v1/models
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIM = 1536
# QA 起包用：端口可由环境变量覆盖（缺省 8899，与预览实例一致）


def embed(text: str) -> list[float]:
    seed = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], 16)
    rnd = random.Random(seed)
    vec = [rnd.uniform(-1, 1) for _ in range(DIM)]
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [round(v / norm, 6) for v in vec]


def reply_text(payload: dict) -> str:
    messages = payload.get("messages") or []
    user_text = ""
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                user_text = content
            elif isinstance(content, list):
                user_text = " ".join(
                    part.get("text", "") for part in content if isinstance(part, dict)
                )
            break
    user_text = (user_text or "").strip()
    if not user_text:
        return "我在。你想聊点什么？"
    if payload.get("response_format", {}).get("type") == "json_object":
        return json.dumps({"result": "preview", "note": "mock"}, ensure_ascii=False)
    return (
        f"这是本地预览用的模拟回复，不是真实模型输出。\n\n"
        f"我收到了你的消息：「{user_text[:200]}」\n\n"
        f"这次验证的目标是界面与链路：消息能发出、能流式返回、能落库并重新拉取历史。"
        f"换成真实模型渠道后，这里就是模型的真实回答。"
    )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003 - 静音访问日志
        pass

    def _json(self, code: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._json(200, {"object": "list", "data": [
                {"id": "preview-chat", "object": "model", "owned_by": "preview"},
                {"id": "preview-embedding", "object": "model", "owned_by": "preview"},
            ]})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": {"message": "bad json"}})
            return

        path = self.path.split("?", 1)[0].rstrip("/")
        if path.endswith("/embeddings"):
            inputs = payload.get("input")
            if isinstance(inputs, str):
                inputs = [inputs]
            data = [
                {"object": "embedding", "index": i, "embedding": embed(str(text))}
                for i, text in enumerate(inputs or [])
            ]
            self._json(200, {
                "object": "list",
                "model": payload.get("model") or "preview-embedding",
                "data": data,
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            })
            return

        if not path.endswith("/chat/completions"):
            self._json(404, {"error": {"message": "not found"}})
            return

        text = reply_text(payload)
        model = payload.get("model") or "preview-chat"
        completion_id = f"chatcmpl-preview-{int(time.time() * 1000)}"
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            chunks = [text[i:i + 12] for i in range(0, len(text), 12)] or [""]
            for chunk in chunks:
                frame = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [{"index": 0, "delta": {"content": chunk}, "finish_reason": None}],
                }
                self.wfile.write(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.02)
            done = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            self.wfile.write(f"data: {json.dumps(done, ensure_ascii=False)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        self._json(200, {
            "id": completion_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("MOCK_LLM_PORT", "8899"))), Handler).serve_forever()
