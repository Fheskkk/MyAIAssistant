"""LLM 客户端用量采集与 llm_calls 遥测：流式/非流式、回退、失败、锚点与取消。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from src.llm import health
from src.llm import telemetry
from src.llm.embedding import EmbeddingClient
from src.llm.providers import (
    ChatModelConfig,
    LLMInjectionGuard,
    OpenAICompatClient,
)
from src.llm.vision import VisionClient


@pytest.fixture(autouse=True)
def _isolated_health(tmp_path):
    health.configure(tmp_path)
    yield
    health.configure(None)


@pytest.fixture()
def records(monkeypatch) -> list[dict]:
    captured: list[dict] = []
    monkeypatch.setattr(telemetry, "log_llm_call", lambda **fields: captured.append(fields))
    return captured


def _config(model: str = "test-model") -> ChatModelConfig:
    return ChatModelConfig(
        provider="test-provider",
        base_url="https://example.test/v1",
        api_key="test-key",
        model=model,
    )


def _ctx():
    return SimpleNamespace(
        system="system", history=[], injected=[], tools=[],
        current=None, current_parts=[],
    )


def _sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _consume_chat(client: OpenAICompatClient) -> str:
    parts: list[str] = []
    async for chunk in client.chat(_ctx()):
        if isinstance(chunk.delta, str):
            parts.append(chunk.delta)
    return "".join(parts)


def test_streaming_chat_requests_usage_and_logs_tokens_with_scope(records):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        text = (
            _sse({"choices": [{"delta": {"content": "你"}}]})
            + _sse({"choices": [{"delta": {"content": "好"}}]})
            + _sse({"choices": [], "usage": {
                "prompt_tokens": 1000, "completion_tokens": 200,
                "total_tokens": 1200,
                "prompt_tokens_details": {"cached_tokens": 300},
            }})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, text=text, headers={"content-type": "text/event-stream"})

    client = OpenAICompatClient(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(handler))
    client.role = "soul_refine"

    with telemetry.call_scope(session_id="sess-1", event_id="evt-1", attempt=1):
        answer = asyncio.run(_consume_chat(client))

    assert answer == "你好"
    assert bodies[0]["stream_options"] == {"include_usage": True}
    assert len(records) == 1
    record = records[0]
    assert record["ok"] is True and record["error"] == ""
    assert record["provider"] == "test-provider" and record["model"] == "test-model"
    assert record["role"] == "soul_refine"
    assert record["session_id"] == "sess-1" and record["event_id"] == "evt-1"
    assert record["attempt"] == 1
    assert record["completion_chars"] == 2
    assert record["prompt_tokens"] == 1000
    assert record["completion_tokens"] == 200
    assert record["total_tokens"] == 1200
    assert record["input_tokens"] == 700
    assert record["cache_read_tokens"] == 300
    assert record["cache_write_tokens"] == 0
    assert record["output_tokens"] == 200


def test_stream_options_rejection_falls_back_without_it_and_remembers(records):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {
                "message": "Unknown parameter: stream_options.include_usage",
                "type": "invalid_request_error",
            }})
        text = (
            _sse({"choices": [{"delta": {"content": "ok"}}]})
            + _sse({"choices": [], "usage": {
                "prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, text=text, headers={"content-type": "text/event-stream"})

    client = OpenAICompatClient(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(handler))

    assert asyncio.run(_consume_chat(client)) == "ok"
    assert len(bodies) == 2
    assert "stream_options" in bodies[0]
    assert "stream_options" not in bodies[1]
    assert records[0]["ok"] is True
    assert records[0]["input_tokens"] == 12 and records[0]["output_tokens"] == 3

    # 同一个客户端后续调用不再发送 stream_options
    assert asyncio.run(_consume_chat(client)) == "ok"
    assert len(bodies) == 3 and "stream_options" not in bodies[2]
    assert records[1]["ok"] is True


def test_streaming_failure_is_logged_and_reraised(records):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {
            "message": "invalid tool schema", "type": "invalid_request_error"}})

    client = OpenAICompatClient(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(handler))

    with pytest.raises(health.LLMUpstreamError):
        asyncio.run(_consume_chat(client))

    assert len(records) == 1
    record = records[0]
    assert record["ok"] is False
    assert record["error"]
    assert record["error_code"] == "request_invalid"
    assert record["http_status"] == 400
    assert record["error_type"] == "LLMUpstreamError"
    assert "input_tokens" not in record  # 没收到 usage 就不写 token 字段


def test_early_closed_stream_does_not_log(records):
    def handler(request: httpx.Request) -> httpx.Response:
        text = (
            _sse({"choices": [{"delta": {"content": "partial"}}]})
            + _sse({"choices": [{"delta": {"content": "more"}}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, text=text, headers={"content-type": "text/event-stream"})

    client = OpenAICompatClient(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(handler))

    async def consume_one_and_close():
        iterator = client.chat(_ctx())
        first = await iterator.__anext__()
        assert first.delta == "partial"
        await iterator.aclose()

    asyncio.run(consume_one_and_close())
    assert records == []


def test_non_streaming_review_guard_vision_embedding_log_usage(records):
    # review（OpenAICompatClient.review）
    def review_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"should_act": false, "reply": ""}'}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        })

    review_client = OpenAICompatClient(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(review_handler))
    review_client.role = "task_runner"
    decision = asyncio.run(review_client.review(_ctx()))
    assert decision.should_act is False
    assert records[-1]["ok"] is True
    assert records[-1]["role"] == "task_runner"
    assert records[-1]["input_tokens"] == 20 and records[-1]["output_tokens"] == 5

    # injection_guard
    def guard_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"verdict": "pass"}'}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 6},
        })

    guard = LLMInjectionGuard(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(guard_handler))
    assert asyncio.run(guard.scan("hello")) == "pass"
    assert records[-1]["role"] == "injection_guard"
    assert records[-1]["input_tokens"] == 30 and records[-1]["output_tokens"] == 6

    # vision
    def vision_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "一张图片"}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 8},
        })

    vision = VisionClient(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(vision_handler))
    assert vision.transcribe(b"img", mime="image/png", prompt="describe") == "一张图片"
    assert records[-1]["role"] == "vision"
    assert records[-1]["input_tokens"] == 40 and records[-1]["output_tokens"] == 8

    # embedding
    def embed_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "data": [{"index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 7, "total_tokens": 7},
        })

    embedder = EmbeddingClient(
        _config(), timeout=5, transport=httpx.MockTransport(embed_handler))
    assert embedder.embed(["hello"]) == [[0.1, 0.2]]
    assert records[-1]["role"] == "embedding"
    assert records[-1]["input_tokens"] == 7 and records[-1]["output_tokens"] == 0


def test_agent_runner_real_client_logs_usage_with_session_event_anchors(records):
    """主对话经 AgentRunner 消费真实客户端流：用量与 session/event/attempt 锚点只记一条。"""
    from src.events import new_event
    from src.kernel.agent_runner import AgentRunner

    class Storage:
        root = None

        def __init__(self) -> None:
            self.events: list = []

        async def append(self, event) -> None:
            self.events.append(event)

    def handler(request: httpx.Request) -> httpx.Response:
        text = (
            _sse({"choices": [{"delta": {"content": "answer"}}]})
            + _sse({"choices": [], "usage": {
                "prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, text=text, headers={"content-type": "text/event-stream"})

    client = OpenAICompatClient(
        _config("chat-model"), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(handler))
    storage = Storage()

    def factory(_events):
        return SimpleNamespace(
            system="system", history=[], injected=[], tools=[],
            current=None, current_parts=None)

    runner = AgentRunner(
        storage, client, None, SimpleNamespace(), budget=8,
        context_factory=factory)
    event = new_event("message", "sess-telemetry", role="user", content="hi")

    async def scenario():
        return [chunk async for chunk in runner.run(event)]

    chunks = asyncio.run(scenario())

    assert "".join(getattr(chunk, "delta", None) or "" for chunk in chunks) == "answer"
    assert len(records) == 1
    record = records[0]
    assert record["session_id"] == "sess-telemetry"
    assert record["event_id"] == event.event_id
    assert record["attempt"] == 1
    assert record["role"] == "chat" and record["model"] == "chat-model"
    assert record["provider"] == "test-provider"
    assert record["input_tokens"] == 11 and record["output_tokens"] == 3
    assert record["ok"] is True
