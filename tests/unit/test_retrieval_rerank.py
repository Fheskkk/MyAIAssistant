"""检索重排（标准 Rerank 协议）：真实 HTTP 形状、回包解析、顺序归一、失败与状态。

重排走专用 Rerank 端点（`{base}/rerank` 或 `{base}/v1/rerank`），**不再**用聊天模型
打分——本文件的客户端替身一律是 httpx.MockTransport（真实报文形状），不碰网络。
"""

from __future__ import annotations

import json

import httpx
import pytest

from src.common.chunk import Chunk
from src.llm.providers import ChatModelConfig
from src.llm.rerank import (
    ERR_EMPTY_RESULT,
    ERR_INDEX_INVALID,
    ERR_INVALID_RESPONSE,
    ERR_SCORE_INVALID,
    RerankClient,
    RerankResponseError,
    resolve_protocol,
)
from src.retrieval import Reranker, RetrievalPipeline
from src.retrieval.core import Candidate


def _config(model: str = "rerank-v3.5", *, api_key: str = "TESTKEY") -> ChatModelConfig:
    return ChatModelConfig(provider="cohere", base_url="https://api.cohere.com",
                           api_key=api_key, model=model)


def _transport(handler, calls: list | None = None) -> httpx.MockTransport:
    def _handle(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append({
                "method": request.method,
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content),
            })
        return handler(request)

    return httpx.MockTransport(_handle)


def _results(*pairs) -> httpx.Response:
    return httpx.Response(200, json={"results": [
        {"index": index, "relevance_score": score} for index, score in pairs]})


def _cands(*texts: str) -> list[Candidate]:
    return [Candidate(key=f"k{i}", chunk=Chunk(content=text), score=1.0 / i, source="fused")
            for i, text in enumerate(texts, start=1)]


@pytest.fixture(autouse=True)
def _isolated_channel_health():
    """渠道健康表是进程内单例：逐例清空，避免失败用例的冷却串到下一个用例。"""
    from src.llm import health

    health.configure(None)
    yield
    health.configure(None)


# ============================================================ 请求形状（真实报文）


def test_cohere_protocol_posts_the_standard_rerank_body():
    calls: list = []
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: _results((1, 0.91), (0, 0.12)), calls))

    pairs = client.rerank("喜欢猫吗", ["讨厌猫", "喜欢猫"])

    assert pairs == [(1, 0.91), (0, 0.12)]
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://api.cohere.com/v1/rerank"
    assert call["headers"]["authorization"] == "Bearer TESTKEY"
    assert call["body"] == {
        "model": "rerank-v3.5",
        "query": "喜欢猫吗",
        "documents": ["讨厌猫", "喜欢猫"],
        "top_n": 2,
    }


def test_tei_protocol_uses_the_bare_array_shape_and_its_own_path():
    calls: list = []
    client = RerankClient(_config("bge-reranker-v2-m3"), protocol="tei", transport=_transport(
        lambda _r: httpx.Response(200, json=[{"index": 0, "score": 0.7}]), calls))

    assert client.rerank("q", ["a"]) == [(0, 0.7)]
    assert calls[0]["url"] == "https://api.cohere.com/rerank"


def test_explicit_path_and_auth_header_override_the_defaults():
    calls: list = []
    client = RerankClient(
        _config(api_key="SECRET"), protocol="cohere", path="/v1/rerank",
        auth="header", auth_header="api-key",
        transport=_transport(lambda _r: _results((0, 0.5)), calls))

    client.rerank("q", ["a", "b"], top_n=1)

    assert calls[0]["url"] == "https://api.cohere.com/v1/rerank"
    assert calls[0]["headers"]["api-key"] == "SECRET"
    assert "authorization" not in calls[0]["headers"]
    assert calls[0]["body"]["top_n"] == 1


def test_auth_none_sends_no_authorization_header():
    calls: list = []
    client = RerankClient(_config(api_key=""), protocol="cohere", auth="none",
                          transport=_transport(lambda _r: _results((0, 0.1)), calls))

    client.rerank("q", ["a"])

    assert "authorization" not in calls[0]["headers"]


def test_top_n_defaults_to_the_document_count_and_empty_documents_skip_the_request():
    calls: list = []
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: _results((0, 0.1), (1, 0.05)), calls))

    assert client.rerank("q", []) == []
    assert calls == []
    client.rerank("q", ["a", "b"])
    assert calls[0]["body"]["top_n"] == 2


# ============================================================ 回包校验（解析失败可诊断）


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"nope": []}, ERR_INVALID_RESPONSE),
        ({"results": []}, ERR_EMPTY_RESULT),
        ({"results": [{"index": 5, "relevance_score": 0.3}]}, ERR_INDEX_INVALID),
        ({"results": [{"index": -1, "relevance_score": 0.3}]}, ERR_INDEX_INVALID),
        ({"results": [{"index": 0, "relevance_score": "高"}]}, ERR_SCORE_INVALID),
    ],
)
def test_broken_replies_raise_typed_errors(payload, code):
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: httpx.Response(200, json=payload)))

    with pytest.raises(RerankResponseError) as exc:
        client.rerank("q", ["a", "b"])

    assert exc.value.code == code


def test_tei_reply_must_be_an_array():
    client = RerankClient(_config(), protocol="tei", transport=_transport(
        lambda _r: httpx.Response(200, json={"results": []})))

    with pytest.raises(RerankResponseError) as exc:
        client.rerank("q", ["a"])

    assert exc.value.code == ERR_INVALID_RESPONSE


def test_non_json_reply_is_typed():
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: httpx.Response(200, text="<html>oops</html>")))

    with pytest.raises(RerankResponseError) as exc:
        client.rerank("q", ["a"])

    assert exc.value.code == ERR_INVALID_RESPONSE


# ============================================================ 协议解析（配置 / 注册表）


def test_protocol_resolution_prefers_config_then_registry_then_unconfigured():
    assert resolve_protocol("tei", "anything") == ("tei", "config")
    assert resolve_protocol("", "BAAI/bge-reranker-v2-m3") == ("cohere", "registry")
    assert resolve_protocol("", "gpt-4o-mini") == (None, "none")
    assert resolve_protocol("bogus", "x") == (None, "config")


# ============================================================ 重排器：顺序归一与失败纪律


def test_zero_based_index_is_normalized_to_the_internal_order():
    """上游 0-based 下标必须映射到候选本身——整体错位一位是最容易犯的错。"""
    calls: list = []
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: _results((2, 0.9), (0, 0.5)), calls))
    reranker = Reranker(client)

    ranked = reranker("q", _cands("甲", "乙", "丙"))

    assert [c.chunk.content for c in ranked] == ["丙", "甲", "乙"]
    assert calls[0]["body"]["documents"] == ["甲", "乙", "丙"]
    assert reranker.last_outcome == "ok" and reranker.state() == "enabled"


def test_candidates_without_a_score_keep_the_fused_order_tail():
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: _results((1, 0.8))))
    reranker = Reranker(client)

    assert [c.chunk.content for c in reranker("q", _cands("甲", "乙", "丙"))] == [
        "乙", "甲", "丙"]


def test_reranker_without_a_client_is_unconfigured_and_never_calls_upstream():
    reranker = Reranker(None, reason="protocol_unconfigured", bound_model="rerank-v3.5")

    assert reranker.available is False
    assert reranker.model == "rerank-v3.5"
    assert reranker.status()["state"] == "unconfigured"
    assert reranker.status()["reason"] == "protocol_unconfigured"
    with pytest.raises(RuntimeError):
        reranker("q", _cands("甲"))
    assert reranker.last_outcome is None


def test_non_2xx_surfaces_the_error_code_and_a_bounded_cooldown():
    calls: list = []
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: httpx.Response(401, json={"error": {"message": "bad key",
                                                      "code": "unauthorized"}}), calls))
    reranker = Reranker(client, error_cooldown=60.0)

    with pytest.raises(Exception) as exc:
        reranker("q", _cands("甲", "乙"))

    assert getattr(exc.value, "error_code", "") == "authentication_failed"
    status = reranker.status()
    assert status["state"] == "cooldown"
    assert status["last_error"]["code"] == "authentication_failed"
    assert status["last_error"]["message"]
    assert status["cooldown_seconds"] > 0 and status["retry_at"]

    # 冷却期内零上游请求（不放大错误），恢复路径是把配置改对（reset_cooldown）
    with pytest.raises(Exception) as again:
        reranker("q", _cands("甲", "乙"))
    assert getattr(again.value, "code", "") == "cooldown"
    assert len(calls) == 1

    reranker.reset_cooldown()
    assert reranker.cooldown_seconds == 0


def test_timeout_is_enforced_by_the_wall_clock_guard():
    """上游卡住时检索按墙钟护栏放弃（MockTransport 不吃 httpx timeout，这里直接
    用一个慢客户端验证护栏本身；httpx 侧 timeout 由构造面单点设置）。"""
    import time

    class _SlowClient:
        model = "rerank-v3.5"
        protocol = "cohere"

        def rerank(self, query, documents, top_n=None):
            time.sleep(1.5)  # 超过护栏 timeout + 线程 join 余量
            return [(0, 0.9)]

    reranker = Reranker(_SlowClient(), timeout=0.05, error_cooldown=0.0)

    with pytest.raises(TimeoutError):
        reranker("q", _cands("甲", "乙"))

    assert reranker.status()["last_error"]["code"] == "rerank_timeout"


def test_client_rejects_a_missing_timeout_explicitly():
    with pytest.raises(ValueError):
        RerankClient(_config(), protocol="cohere", timeout=None)
    with pytest.raises(ValueError):
        RerankClient(_config(), protocol="cohere", path="rerank")
    with pytest.raises(ValueError):
        RerankClient(_config(), protocol="cohere", auth="header")
    with pytest.raises(ValueError):
        RerankClient(_config(), protocol="bogus", path="/rerank")


def test_parse_failure_is_recorded_for_the_management_plane():
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: httpx.Response(200, json={"results": []})))
    reranker = Reranker(client, error_cooldown=0.0)

    with pytest.raises(RerankResponseError):
        reranker("q", _cands("甲"))

    assert reranker.status()["last_error"]["code"] == ERR_EMPTY_RESULT


# ============================================================ 与检索管线的契约


class _Recaller:
    name = "bm25"

    def recall(self, query, k):
        return [
            {"id": f"d{i}", "document": f"文档{i}", "score": 3.0 - i, "metadata": {}}
            for i in range(3)
        ]


def _pipeline(reranker, *, enabled=None):
    from src.retrieval.core import RerankGate

    return RetrievalPipeline([_Recaller()], reranker=RerankGate(reranker, enabled))


def test_pipeline_applies_the_upstream_scores_and_reports_the_chain():
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: _results((2, 0.99), (0, 0.4))))
    reranker = Reranker(client, candidates=3, oversample=2)
    pipeline = _pipeline(reranker)

    result = pipeline.retrieve("查询", k=3)

    assert [chunk.content for chunk in result] == ["文档2", "文档0", "文档1"]
    assert result.chain["chain"] == "bm25+rerank" and result.chain["rerank"] == "ok"
    assert result.chain["recall_k"] == 6 and result.chain["reranked"] == 3
    status = pipeline.status()
    assert status["rerank"] == "enabled"
    assert status["rerank_model"] == "rerank-v3.5"
    assert status["rerank_protocol"] == "cohere"


def test_pipeline_falls_back_to_fused_order_and_reports_failed_last():
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: httpx.Response(500, json={"error": {"message": "boom"}})))
    reranker = Reranker(client, error_cooldown=0.0)
    pipeline = _pipeline(reranker)

    result = pipeline.retrieve("查询", k=3)

    assert [chunk.content for chunk in result] == ["文档0", "文档1", "文档2"]
    assert result.chain["rerank"] == "error"
    assert pipeline.status()["rerank"] == "failed_last"
    assert pipeline.status()["rerank_error"]["code"] == "upstream_unavailable"


def test_pipeline_reports_off_when_the_user_switches_rerank_off():
    client = RerankClient(_config(), protocol="cohere", transport=_transport(
        lambda _r: _results((0, 0.1))))
    pipeline = _pipeline(Reranker(client), enabled=lambda: False)

    result = pipeline.retrieve("查询", k=3)

    assert [chunk.content for chunk in result] == ["文档0", "文档1", "文档2"]
    assert result.chain["rerank"] == "absent"
    status = pipeline.status()
    assert status["rerank"] == "off" and status["rerank_reason"] == "disabled"


def test_pipeline_reports_unconfigured_without_calling_anything():
    pipeline = _pipeline(Reranker(None, reason="unbound"))

    result = pipeline.retrieve("查询", k=3)

    assert [chunk.content for chunk in result] == ["文档0", "文档1", "文档2"]
    status = pipeline.status()
    assert status["rerank"] == "unconfigured"
    assert status["rerank_reason"] == "unbound"
