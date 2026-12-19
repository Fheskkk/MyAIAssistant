"""embedding 客户端：出厂批大小与「单批有限重试」的边界。

覆盖的契约（src/llm/embedding.py）：
- 出厂 ``EMBEDDING_BATCH_SIZE = 1``（用户要求默认 1）；
- 超时/网络/限流/5xx 只在本批内短重试，总尝试次数封顶 ``EMBEDDING_MAX_ATTEMPTS``；
- 回包校验失败（条数/维度/空向量）是确定性坏结果，一次都不重试；
- 重试用尽后原样上抛，由调用方（向量空间构建面）落「已暂停」。

全部用 httpx MockTransport，零网络；health 状态在用例间复位（进程内全局）。
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import httpx
import pytest

from src.llm import embedding as embedding_unit
from src.llm import health as health_unit
from src.llm.embedding import (
    EMBEDDING_BATCH_SIZE,
    EMBEDDING_MAX_ATTEMPTS,
    EmbeddingClient,
    EmbeddingResponseError,
)


@pytest.fixture(autouse=True)
def _isolated_health():
    """health 是进程内全局单例：每个用例前后复位，避免冷却状态串场。"""
    health_unit.configure(None)
    yield
    health_unit.configure(None)


def _client(handler, *, batch_size: int | None = None) -> EmbeddingClient:
    config = SimpleNamespace(
        provider="fake", model="fake-embed", base_url="http://fake.local/v1",
        api_key="k", timeout=1.0,
    )
    kwargs = {"transport": httpx.MockTransport(handler)}
    if batch_size is not None:
        kwargs["batch_size"] = batch_size
    return EmbeddingClient(config, **kwargs)


def _ok(count: int, dim: int = 4) -> httpx.Response:
    return httpx.Response(200, json={
        "data": [
            {"index": index, "embedding": [float(index + 1)] * dim}
            for index in range(count)
        ],
    })


# ------------------------------------------------------------------ 出厂默认


def test_factory_batch_size_is_one_by_user_request():
    assert EMBEDDING_BATCH_SIZE == 1
    assert inspect.signature(EmbeddingClient).parameters["batch_size"].default \
        == EMBEDDING_BATCH_SIZE


def test_default_client_sends_one_text_per_request():
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = request.read().decode("utf-8")
        sizes.append(payload.count('"'))
        return _ok(1)

    client = _client(handler)
    client.embed(["a", "b", "c"])
    # 三条文本 = 三次请求 = 每次一条（不是一次请求三条）
    assert len(sizes) == 3


def test_explicit_batch_size_still_batches():
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read().decode("utf-8"))
        sizes.append(len(body["input"]))
        return _ok(len(body["input"]))

    client = _client(handler, batch_size=2)
    vectors = client.embed(["a", "b", "c", "d", "e"])
    assert sizes == [2, 2, 1]
    assert len(vectors) == 5


# ------------------------------------------------------------------ 有限重试


def test_transient_timeouts_are_retried_then_succeed_within_budget():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < EMBEDDING_MAX_ATTEMPTS:
            raise httpx.ConnectTimeout("upstream timeout", request=request)
        return _ok(1)

    client = _client(handler)
    vectors = client.embed(["hello"])
    assert attempts["n"] == EMBEDDING_MAX_ATTEMPTS
    assert vectors == [[1.0, 1.0, 1.0, 1.0]]


def test_retry_budget_is_finite_and_the_error_is_reraised():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        raise httpx.ConnectTimeout("upstream timeout", request=request)

    client = _client(handler)
    with pytest.raises(health_unit.LLMTransportError) as excinfo:
        client.embed(["hello"])

    assert attempts["n"] == EMBEDDING_MAX_ATTEMPTS, "不能无限重试上游"
    assert excinfo.value.error_code == "upstream_timeout"
    # 渠道级失败带 pause=True：构建面据此把空间标为「已暂停」
    assert excinfo.value.pause is True


def test_server_errors_are_retried_within_budget_then_raised():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(503, json={"error": {"message": "busy"}})

    client = _client(handler)
    with pytest.raises(health_unit.LLMUpstreamError) as excinfo:
        client.embed(["hello"])

    assert attempts["n"] == EMBEDDING_MAX_ATTEMPTS
    assert excinfo.value.error_code == "upstream_unavailable"


def test_auth_failure_is_also_bounded():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    client = _client(handler)
    with pytest.raises(health_unit.LLMUpstreamError) as excinfo:
        client.embed(["hello"])

    assert attempts["n"] == EMBEDDING_MAX_ATTEMPTS
    assert excinfo.value.error_code == "authentication_failed"
    assert excinfo.value.pause is True


def test_request_level_400_is_not_retried():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(400, json={"error": {"message": "bad input"}})

    client = _client(handler)
    with pytest.raises(health_unit.LLMUpstreamError) as excinfo:
        client.embed(["hello"])

    assert attempts["n"] == 1, "请求级错误重试也不会变好"
    assert excinfo.value.pause is False


def test_malformed_payload_is_never_retried():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(200, json={"data": []})  # 条数不符：确定性坏结果

    client = _client(handler)
    with pytest.raises(EmbeddingResponseError) as excinfo:
        client.embed(["hello"])

    assert attempts["n"] == 1
    assert excinfo.value.code == "embedding_count_mismatch"
