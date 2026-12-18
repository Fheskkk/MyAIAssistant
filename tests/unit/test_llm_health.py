"""LLM 渠道错误分类、冷却续跑与主对话的停轮行为。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from src.events import new_event, validate_payload
from src.kernel.agent_runner import AgentRunner, RunHandle
from src.llm import health
from src.llm.providers import ChatModelConfig, OpenAICompatClient

QUOTA_BODY = {
    "error": {
        "message": (
            'Free quota exhausted. To continue accessing the model on a paid basis, '
            'please add funds or disable the "use free tier only" mode in the management console.'
        ),
        "type": "insufficient_quota",
        "param": None,
        "code": "insufficient_quota",
    },
    "request_id": "req-quota-test",
}


def _config(model: str = "deepseek-v4.1-flash-1017") -> ChatModelConfig:
    return ChatModelConfig(
        provider="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="test-key",
        model=model,
    )


def _ctx():
    return SimpleNamespace(
        system="system", history=[], injected=[], tools=[],
        current=None, current_parts=[],
    )


def _quota_response() -> httpx.Response:
    request = httpx.Request(
        "POST", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
    return httpx.Response(403, json=QUOTA_BODY, request=request)


def _quota_error(retry_at: str | None = None) -> health.LLMUpstreamError:
    response = _quota_response()
    info = health.classify_response(response)
    return health.LLMUpstreamError(
        "quota", request=response.request, response=response,
        provider="dashscope", model="deepseek-v4.1-flash-1017",
        info=info, retry_at=retry_at,
    )


def test_classify_dashscope_quota_is_billing_and_not_retryable():
    info = health.classify_response(_quota_response())

    assert info.error_code == "insufficient_quota"
    assert info.error_source == "billing"
    assert info.pause is True
    assert info.retryable is True
    assert info.max_attempts == 3
    assert info.http_status == 403
    assert info.provider_code == "insufficient_quota"
    assert info.request_id == "req-quota-test"
    assert "Free quota exhausted" in info.message


def test_classify_400_is_request_level_without_channel_cooldown():
    request = httpx.Request("POST", "https://example.test/v1/chat/completions")
    response = httpx.Response(
        400, json={"error": {"message": "invalid tool schema"}}, request=request)

    info = health.classify_response(response)

    assert info.error_code == "request_invalid"
    assert info.pause is False
    assert info.retryable is False


def test_authentication_failure_pauses_whole_provider(tmp_path):
    health.configure(tmp_path)
    try:
        health.record_failure("dashscope", "model-a", health.FailureInfo(
            error_code="authentication_failed",
            error_source="auth",
            retryable=False,
            pause=True,
            http_status=401,
            provider_code="invalid_api_key",
            message="invalid api key",
            retry_after_s=60,
        ))

        provider = health.provider_health("dashscope")
        assert provider["status"] == "paused"
        assert provider["errors"][0]["model"] == "*"
        with pytest.raises(health.LLMChannelUnavailableError):
            health.ensure_available("dashscope", "model-b")
    finally:
        health.configure(None)


def test_channel_cooldown_short_circuits_then_resumes_after_probe(monkeypatch, tmp_path):
    health.configure(tmp_path)
    now = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(health, "_now", lambda: now)
    calls: list[int] = []
    healthy = False

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if healthy:
            return httpx.Response(
                200,
                text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
                headers={"content-type": "text/event-stream"},
            )
        return _quota_response()

    client = OpenAICompatClient(
        _config(), timeout=5, max_tokens=8,
        transport=httpx.MockTransport(handler),
    )

    async def consume():
        return [chunk async for chunk in client.chat(_ctx())]

    try:
        with pytest.raises(health.LLMUpstreamError) as failed:
            asyncio.run(consume())
        assert failed.value.error_code == "insufficient_quota"
        assert failed.value.pause is True
        state = health.model_state("dashscope", "deepseek-v4.1-flash-1017")
        assert state["status"] == "paused"
        assert state["next_probe_at"]
        probe_at = datetime.fromisoformat(state["next_probe_at"]).astimezone(
            health.SHANGHAI)
        assert probe_at.date().isoformat() == "2026-12-09"
        assert (probe_at.hour, probe_at.minute) == (0, 0)

        with pytest.raises(health.LLMChannelUnavailableError):
            asyncio.run(consume())
        assert len(calls) == 1  # 冷却期内没有再次请求上游

        # 18:00 上海 → 次日 00:00 后才允许再次探测（不是 15 分钟）。
        monkeypatch.setattr(health, "_now", lambda: now + timedelta(hours=7))
        healthy = True
        chunks = asyncio.run(consume())
        assert "".join(chunk.delta or "" for chunk in chunks) == "ok"
        assert len(calls) == 2
        recovered = health.model_state("dashscope", "deepseek-v4.1-flash-1017")
        assert recovered["status"] == "ok"
        assert recovered["error_code"] is None
    finally:
        health.configure(None)


class _MemoryStorage:
    def __init__(self) -> None:
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


class _NoTools:
    async def execute(self, **_kwargs):  # pragma: no cover - 本轮不会触发工具
        raise AssertionError("no tool expected")


class _FailingLLM:
    model = "deepseek-v4.1-flash-1017"

    def __init__(self, error):
        self.error = error
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        raise self.error
        yield  # pragma: no cover


def test_agent_runner_attempts_quota_three_times_and_surfaces_code():
    retry_at = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    error = _quota_error(retry_at=retry_at)
    llm = _FailingLLM(error)
    storage = _MemoryStorage()

    def context_factory(_tool_events):
        return _ctx()

    async def scenario():
        runner = AgentRunner(
            storage, llm, None, _NoTools(),
            budget=5, context_factory=context_factory,
            handle=RunHandle("", "sess_quota"), max_chat_attempts=2,
        )
        user = new_event("message", "sess_quota", role="user",
                         content="你好", channel="web")
        async for _chunk in runner.run(user):
            pass
        return runner

    runner = asyncio.run(scenario())

    assert llm.calls == 3  # 余额类错误重试预算 = 3
    assert runner.result.state == "failed"
    assert runner.result.reason == "provider_failed"
    assert "额度不足" in runner.result.content
    assert "insufficient_quota" in runner.result.content
    assert "已重试 2 次" in runner.result.content
    assert runner.result.failure is error
    reply = storage.events[0]
    assert reply.payload["execution_failed"] is True
    assert reply.payload["error_code"] == "insufficient_quota"
    assert reply.payload["error_source"] == "billing"
    assert reply.payload["retry_at"] == retry_at


def test_classify_transport_errors_are_retryable_network_failures():
    connect = health.classify_transport_error(httpx.ConnectError("boom"))
    timeout = health.classify_transport_error(httpx.ReadTimeout("slow"))

    assert connect.error_code == "connection_failed"
    assert connect.error_source == "network"
    assert connect.retryable is True
    assert connect.max_attempts == 10
    assert timeout.error_code == "upstream_timeout"
    assert timeout.max_attempts == 10


def test_agent_runner_retries_network_ten_times(monkeypatch):
    monkeypatch.setattr(health, "retry_delay", lambda *_args: 0)
    info = health.classify_transport_error(httpx.ConnectError("boom"))
    error = health.LLMTransportError(
        "network", provider="dashscope", model="qwen-test", info=info)
    llm = _FailingLLM(error)
    storage = _MemoryStorage()

    async def scenario():
        runner = AgentRunner(
            storage, llm, None, _NoTools(),
            budget=5, context_factory=lambda _events: _ctx(),
            handle=RunHandle("", "sess_net"), max_chat_attempts=2,
        )
        user = new_event("message", "sess_net", role="user",
                         content="你好", channel="web")
        async for _chunk in runner.run(user):
            pass
        return runner

    runner = asyncio.run(scenario())

    assert llm.calls == 10  # 网络类重试预算 = 10
    assert runner.result.state == "failed"
    assert "连接失败" in runner.result.content
    assert "已重试 9 次" in runner.result.content
    assert storage.events[0].payload["error_code"] == "connection_failed"
