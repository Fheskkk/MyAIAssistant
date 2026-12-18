"""检索 LLM 精排器（retrieval/rerank）：回包解析、重排顺序与失败纪律。

模型客户端用内存替身，不碰网络；精排管线契约（RetrievalPipeline 读取 available /
candidates / oversample / last_outcome）也在这里用同一个替身覆盖。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.common.chunk import Chunk
from src.retrieval import LLMReranker, RetrievalPipeline
from src.retrieval.core import Candidate
from src.retrieval.rerank import (
    RERANK_SNIPPET_CHARS,
    RERANK_SYSTEM_PROMPT,
    parse_order,
    render_user_prompt,
)


def _cands(*texts: str) -> list[Candidate]:
    return [
        Candidate(key=f"k{i}", chunk=Chunk(content=text), score=1.0 / i, source="fused")
        for i, text in enumerate(texts, start=1)
    ]


class _Client:
    """chat(ctx) 流式替身：回包拆成两段流出；可注入异常或延迟；记录收到的上下文。"""

    model = "fake-rerank"

    def __init__(self, reply: str = "", *, error: Exception | None = None, delay: float = 0.0):
        self.reply = reply
        self.error = error
        self.delay = delay
        self.seen: list = []

    async def chat(self, ctx):
        self.seen.append(ctx)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        middle = len(self.reply) // 2
        for piece in (self.reply[:middle], self.reply[middle:]):
            yield SimpleNamespace(delta=piece)


# ============================================================ 回包解析


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"order": ["c2", "c1"]}', [1, 0]),
        ('```json\n{"order": ["c3", "c1"]}\n```', [2, 0]),
        ('["c2", 3]', [1, 2]),
        ('{"ids": [2, "3", {"id": "c1"}]}', [1, 2, 0]),
        ('{"ranking": ["c1", "c1", "c2"]}', [0, 1]),  # 重复编号只留首次
        ('{"order": ["c1", "c9", "c0", true]}', [0]),  # 越界与布尔丢弃
        ("先说明：c3 最相关，其次 c1。", [2, 0]),  # JSON 不可解析：按出现序扫 c<数字>
        # 值内裸引号：修复重扫后按 order 取（不能退化成按出现序扫 c3 c2 c1）
        ('{"reason": "c3 只是他说"好"了[1]", "order": ["c2", "c1"]}', [1, 0]),
    ],
)
def test_parse_order_accepts_the_tolerated_reply_shapes(raw, expected):
    assert parse_order(raw, 3) == expected


@pytest.mark.parametrize("raw", ["", "没有相关候选", '{"order": []}', '{"order": ["c9"]}'])
def test_parse_order_rejects_replies_without_a_valid_candidate(raw):
    with pytest.raises(ValueError):
        parse_order(raw, 3)


def test_render_user_prompt_numbers_candidates_and_truncates_snippets():
    prompt = render_user_prompt(
        "喜欢猫吗", _cands("第一条\n换行", "x" * (RERANK_SNIPPET_CHARS + 50)))

    assert prompt.split("\n") == [
        "查询：喜欢猫吗",
        "候选：",
        "c1. 第一条 换行",
        "c2. " + "x" * RERANK_SNIPPET_CHARS,
    ]


# ============================================================ 精排器


def test_reranker_puts_named_candidates_first_and_keeps_the_rest_in_fused_order():
    client = _Client('{"order": ["c3", "c1"]}')
    reranker = LLMReranker(client)
    items = _cands("甲", "乙", "丙", "丁")

    ranked = reranker("查询", items)

    assert [c.chunk.content for c in ranked] == ["丙", "甲", "乙", "丁"]
    assert reranker.last_outcome == "ok"
    assert reranker.available is True and reranker.model == "fake-rerank"
    ctx = client.seen[0]
    assert ctx.system == RERANK_SYSTEM_PROMPT and '"order"' in ctx.system
    assert ctx.current.payload["content"] == render_user_prompt("查询", items)


def test_reranker_without_a_client_is_absent_and_raises():
    reranker = LLMReranker()

    assert reranker.available is False and reranker.model is None
    with pytest.raises(RuntimeError):
        reranker("查询", _cands("甲"))
    assert reranker.last_outcome is None


@pytest.mark.parametrize(
    ("client", "timeout", "error_type"),
    [
        (_Client(error=RuntimeError("boom")), 8.0, RuntimeError),
        (_Client("没有合法编号"), 8.0, ValueError),
        (_Client('{"order": ["c1"]}', delay=5.0), 0.05, TimeoutError),
    ],
    ids=["client-error", "no-valid-id", "timeout"],
)
def test_reranker_failures_raise_and_are_recorded_until_the_next_success(client, timeout, error_type):
    reranker = LLMReranker(client, timeout=timeout)

    with pytest.raises(error_type):
        reranker("查询", _cands("甲", "乙"))
    assert reranker.last_outcome == "error"

    reranker.client = _Client('{"order": ["c2"]}')  # provider 热载：客户端属性赋值即换入
    assert [c.chunk.content for c in reranker("查询", _cands("甲", "乙"))] == ["乙", "甲"]
    assert reranker.last_outcome == "ok"


def test_reranker_can_be_called_from_inside_a_running_event_loop():
    reranker = LLMReranker(_Client('{"order": ["c2"]}'))

    async def retrieve_like_the_sync_context_builder():
        return reranker("查询", _cands("甲", "乙"))

    ranked = asyncio.run(retrieve_like_the_sync_context_builder())

    assert [c.chunk.content for c in ranked] == ["乙", "甲"]


# ============================================================ 与检索管线的契约


class _Recaller:
    name = "bm25"

    def recall(self, query, k):
        return [
            {"id": f"d{i}", "document": f"文档{i}", "score": 3.0 - i, "metadata": {}}
            for i in range(3)
        ]


def test_pipeline_applies_the_reranker_order_and_reports_the_chain():
    reranker = LLMReranker(_Client('{"order": ["c3"]}'), candidates=3, oversample=2)
    pipeline = RetrievalPipeline([_Recaller()], reranker=reranker)

    result = pipeline.retrieve("查询", k=3)

    assert [chunk.content for chunk in result] == ["文档2", "文档0", "文档1"]
    assert result.chain["chain"] == "bm25+rerank" and result.chain["rerank"] == "ok"
    assert result.chain["recall_k"] == 6 and result.chain["reranked"] == 3
    assert pipeline.status()["rerank"] == "enabled"
    assert pipeline.status()["rerank_model"] == "fake-rerank"


def test_pipeline_falls_back_to_fused_order_when_the_reranker_fails():
    reranker = LLMReranker(_Client(error=RuntimeError("boom")))
    pipeline = RetrievalPipeline([_Recaller()], reranker=reranker)

    result = pipeline.retrieve("查询", k=3)

    assert [chunk.content for chunk in result] == ["文档0", "文档1", "文档2"]
    assert result.chain["rerank"] == "error"
    assert pipeline.status()["rerank"] == "failed_last"
