"""对话原文索引器：用内存替身 store 验证摄取、位点、批量、向量补齐与互斥语义。"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from loguru import logger

from src.events import Event
from src.llm import health
from src.llm.embedding import EmbeddingClient, EmbeddingDimensionError, EmbeddingResponseError
from src.llm.health import LLMTransportError, LLMUpstreamError
from src.recall import indexer as indexer_module
from src.recall.chunking import split_message
from src.recall.indexer import PROBE_TEXT, ConversationIndexer
from src.recall.types import ChunkRow, ConversationStore


class FakeStore:
    """内存版 ConversationStore（只实现索引器用到的面，行为对齐 PgConversationStore）。"""

    def __init__(self, events=()):
        self.events: list[tuple[int, Event]] = list(events)
        self.chunks: dict[tuple[str, int], ChunkRow] = {}
        self.vectors: dict[str, dict[tuple[str, int], list[float]]] = {}
        self.spaces: dict[str, dict] = {}
        self.cursor_seq = 0
        self.external_lock_held = False  # 模拟另一个进程持有 advisory lock
        self.fail_ensure = False
        self.ensure_calls = 0
        self.fetch_calls: list[tuple[int, int]] = []
        self.write_calls: list[tuple[int, int]] = []  # (rows, cursor)
        self.reset_calls = 0
        self.rejects: dict[str, dict[tuple[str, int], str]] = {}  # space_id → {(event_id, 段号): 原因}
        self.reject_calls: list[tuple[str, list]] = []

    # -- 并发
    @contextlib.contextmanager
    def lock(self, *, blocking: bool = True):
        if self.external_lock_held:
            if blocking:
                raise AssertionError("测试不应阻塞等待外部持锁者")
            yield False
            return
        self.external_lock_held = True
        try:
            yield True
        finally:
            self.external_lock_held = False

    # -- 摄取
    def cursor(self) -> int:
        return self.cursor_seq

    def fetch_messages_after(self, seq: int, limit: int):
        self.fetch_calls.append((seq, limit))
        return [(s, e) for s, e in self.events if s > seq][:limit]

    def write_chunks(self, rows, cursor: int) -> int:
        self.write_calls.append((len(rows), cursor))
        inserted = 0
        for row in rows:
            key = (row.event_id, row.chunk_index)
            if key not in self.chunks:
                self.chunks[key] = row
                inserted += 1
        self.cursor_seq = cursor
        return inserted

    def reset(self) -> None:
        self.reset_calls += 1
        self.chunks.clear()
        for space in self.vectors.values():
            space.clear()
        self.rejects.clear()
        self.cursor_seq = 0

    # -- 向量
    def ensure_space(self, embedder) -> str:
        self.ensure_calls += 1
        if self.fail_ensure:
            raise RuntimeError("embedding 探针失败")
        space_id = f"vspc_{embedder.model}_{embedder.dim}"
        space = self.spaces.setdefault(space_id, {"status": "active"})
        space["status"] = "active"
        self.vectors.setdefault(space_id, {})
        return space_id

    def _missing(self, space_id: str) -> list[ChunkRow]:
        have = self.vectors.get(space_id, {})
        refused = self.rejects.get(space_id, {})
        rows = [r for k, r in self.chunks.items()
                if k not in have and k not in refused and r.text.strip()]
        return sorted(rows, key=lambda r: (r.seq, r.chunk_index))

    def chunks_missing_vectors(self, space_id: str, limit: int):
        return self._missing(space_id)[:limit]

    def write_vectors(self, space_id: str, items) -> int:
        written = 0
        for event_id, chunk_index, vector in items:
            if (event_id, chunk_index) in self.chunks:
                self.vectors[space_id][(event_id, chunk_index)] = list(vector)
                written += 1
        return written

    def reject_chunks(self, space_id: str, items) -> int:
        self.reject_calls.append((space_id, list(items)))
        refused = self.rejects.setdefault(space_id, {})
        written = 0
        for event_id, chunk_index, reason in items:
            key = (event_id, chunk_index)
            if key in self.chunks and key not in refused:
                refused[key] = reason
                written += 1
        return written

    def missing_vector_count(self, space_id: str) -> int:
        return len(self._missing(space_id))

    def retire_other_spaces(self, space_id: str) -> int:
        deleted = 0
        for other, vectors in self.vectors.items():
            if other != space_id:
                deleted += len(vectors)
                vectors.clear()
                self.spaces[other]["status"] = "archived"
        for other, refused in self.rejects.items():
            if other != space_id:
                refused.clear()
        return deleted

    # -- 观测
    def stats(self, space_id):
        vectors = len(self.vectors.get(space_id, {})) if space_id else 0
        return {
            "messages": sum(1 for (_e, i) in self.chunks if i == 0),
            "chunks": len(self.chunks),
            "vectors": vectors,
            "missing_vectors": len(self._missing(space_id)) if space_id else 0,
            "rejected_vectors": len(self.rejects.get(space_id, {})) if space_id else 0,
            "cursor": self.cursor_seq,
            "latest_message_seq": max((s for s, _ in self.events), default=0),
        }


class FakeEmbedder:
    def __init__(self, model="fake-a", dim=4, *, batch_size=None, fail=False):
        self.model = model
        self.provider = "fake"
        self.dim = dim
        self.fail = fail
        self.calls: list[list[str]] = []
        if batch_size is not None:
            self.batch_size = batch_size

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("embedding service down")
        out = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            out.append([digest[i] / 255.0 for i in range(self.dim)])
        return out


def _message(seq: int, role: str, content, **extra) -> tuple[int, Event]:
    payload = {"role": role, "content": content, "channel": "web", **extra}
    if role == "assistant":
        payload.setdefault("model", "fake")
    event = Event(
        event_id=f"evt_{seq:04d}", ts=f"2026-12-13T10:{seq % 60:02d}:00+08:00",
        version=1, type="message", session_id="ses_a", payload=payload,
    )
    return seq, event


def _conversation(count: int, *, start: int = 1):
    """count 条普通问答消息（user/assistant 交替），seq 从 start 起。"""
    return [
        _message(start + i, "user" if i % 2 == 0 else "assistant", f"第 {start + i} 条消息的正文")
        for i in range(count)
    ]


@pytest.fixture
def warning_log():
    messages: list[str] = []
    handler = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    yield messages
    logger.remove(handler)


# ------------------------------------------------------------------ 摄取与位点


def test_sync_writes_chunks_and_advances_cursor():
    long_text = "这是一段很长的回答。" * 200  # 2000 字，切成多段
    store = FakeStore([
        _message(3, "user", "你好"),
        _message(5, "assistant", long_text),
        _message(9, "user", "谢谢"),
    ])

    result = ConversationIndexer(store).sync()

    parts = split_message(long_text)
    assert len(parts) > 1
    assert result["processed_messages"] == 3
    assert result["written_chunks"] == 2 + len(parts)
    assert result["cursor"] == 9
    assert store.cursor_seq == 9
    rebuilt = [store.chunks[("evt_0005", i)] for i in range(len(parts))]
    assert "".join(row.text for row in rebuilt) == long_text
    assert {(row.role, row.seq, row.ts_text) for row in rebuilt} == {
        ("assistant", 5, "2026-12-13T10:05:00+08:00")}
    assert store.chunks[("evt_0003", 0)].role == "user"
    assert store.chunks[("evt_0009", 0)].text == "谢谢"


def test_excluded_messages_advance_cursor_without_chunks():
    store = FakeStore([
        _message(1, "user", "保留的问题"),
        _message(2, "assistant", "【系统提示】模型调用失败", execution_failed=True),
        _message(3, "assistant", "工具调用达到上限", system_notice="tool_cap_fallback"),
        _message(4, "user", "   "),
    ])
    indexer = ConversationIndexer(store)

    result = indexer.sync()

    assert result["processed_messages"] == 4
    assert result["written_chunks"] == 1
    assert list(store.chunks) == [("evt_0001", 0)]
    assert result["cursor"] == store.cursor_seq == 4  # 被排除的消息也越过位点
    assert indexer.sync()["processed_messages"] == 0  # 不会反复读取


def test_cursor_resumes_where_previous_sync_stopped():
    store = FakeStore(_conversation(3))
    indexer = ConversationIndexer(store, max_messages=10)
    indexer.sync()
    store.events.extend(_conversation(2, start=4))
    store.fetch_calls.clear()

    result = indexer.sync()

    assert store.fetch_calls[0] == (3, 10)  # 从上次位点之后继续
    assert result["processed_messages"] == 2
    assert result["written_chunks"] == 2
    assert result["cursor"] == 5
    assert len(store.chunks) == 5


def test_each_batch_is_limited_and_time_budget_zero_means_one_batch_per_sync():
    store = FakeStore(_conversation(5))
    indexer = ConversationIndexer(store, max_messages=2, time_budget_s=0)

    processed = [indexer.sync()["processed_messages"] for _ in range(4)]

    assert processed == [2, 2, 1, 0]
    assert all(limit == 2 for _seq, limit in store.fetch_calls)
    assert store.write_calls == [(2, 2), (2, 4), (1, 5)]  # 每批同一事务推进位点
    assert store.cursor_seq == 5


def test_sync_loops_batches_until_caught_up_within_budget():
    store = FakeStore(_conversation(5))
    indexer = ConversationIndexer(store, max_messages=2, time_budget_s=60)

    result = indexer.sync()

    assert result["processed_messages"] == 5
    assert [call[0] for call in store.fetch_calls] == [0, 2, 4, 5]  # 最后一次读到空才停
    assert store.cursor_seq == 5


def test_time_budget_stops_between_batches(monkeypatch):
    ticks = iter(range(0, 1000, 10))  # 每次读时钟前进 10 秒
    monkeypatch.setattr(indexer_module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    store = FakeStore(_conversation(9))
    indexer = ConversationIndexer(store, max_messages=2, time_budget_s=15)

    result = indexer.sync()

    # t=0 起算，第 1 批后 t=10 未超时，第 2 批后 t=20 超时
    assert result["processed_messages"] == 4
    assert store.cursor_seq == 4


# ------------------------------------------------------------------ 向量补齐


def test_embeds_missing_chunks_in_embedder_batch_sizes():
    store = FakeStore(_conversation(7))
    embedder = FakeEmbedder(batch_size=3)
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()

    assert [len(call) for call in embedder.calls] == [3, 3, 1]
    assert result["embedded"] == 7
    assert result["space_id"] == indexer.space_id == "vspc_fake-a_4"
    assert len(store.vectors["vspc_fake-a_4"]) == 7
    embedder.calls.clear()
    assert indexer.sync()["embedded"] == 0
    assert embedder.calls == []  # 已补齐则不再请求


def test_max_embed_caps_vectors_per_sync():
    store = FakeStore(_conversation(12))
    embedder = FakeEmbedder(batch_size=100)
    indexer = ConversationIndexer(store, embedder, max_embed=5)

    embedded = [indexer.sync()["embedded"] for _ in range(4)]

    assert embedded == [5, 5, 2, 0]


def test_embed_false_only_writes_chunks():
    store = FakeStore(_conversation(3))
    embedder = FakeEmbedder()

    result = ConversationIndexer(store, embedder).sync(embed=False)

    assert result["written_chunks"] == 3
    assert result["embedded"] == 0
    assert embedder.calls == []
    assert store.ensure_calls == 0  # 连向量空间都不碰


def test_embed_failure_keeps_chunks_and_does_not_raise(warning_log):
    store = FakeStore(_conversation(4))
    embedder = FakeEmbedder(fail=True)
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()  # 不抛出

    assert result["written_chunks"] == 4
    assert result["embedded"] == 0
    assert store.cursor_seq == 4
    assert any("embedding" in message for message in warning_log)
    assert "service down" not in " ".join(warning_log)  # 日志只记异常类名，不带回包内容

    embedder.fail = False  # 服务恢复后下次同步补齐
    assert indexer.sync()["embedded"] == 4


@pytest.mark.parametrize("bad", [
    lambda texts: [[0.1, 0.2, 0.3, 0.4]] * (len(texts) + 1),  # 条数不符（对任意批大小都多一条）
    lambda texts: [[] for _ in texts],               # 空向量
    lambda texts: [[0.1] * 3 for _ in texts],        # 与声明维度不符
    lambda texts: [[0.1] * (4 if i else 5) for i, _ in enumerate(texts)],  # 同批维度不一
])
def test_malformed_embedding_reply_is_a_failure_not_a_write(bad, warning_log):
    store = FakeStore(_conversation(3))
    embedder = FakeEmbedder()
    embedder.embed = bad
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()

    assert result["embedded"] == 0
    assert store.vectors["vspc_fake-a_4"] == {}
    assert warning_log


def test_space_failure_is_not_fatal_and_recovers(warning_log):
    store = FakeStore(_conversation(3))
    store.fail_ensure = True
    indexer = ConversationIndexer(store, FakeEmbedder())

    assert indexer.space_id is None
    result = indexer.sync()
    assert result["written_chunks"] == 3
    assert result["embedded"] == 0
    assert warning_log

    store.fail_ensure = False
    assert indexer.sync()["embedded"] == 3
    assert indexer.space_id == "vspc_fake-a_4"


def test_switching_embedder_backfills_new_space_then_retires_old_one():
    store = FakeStore(_conversation(4))
    indexer = ConversationIndexer(store, FakeEmbedder(model="fake-a", dim=4), max_embed=2)
    indexer.sync()
    indexer.sync()  # 每次最多 2 段，两次补齐旧空间
    assert len(store.vectors["vspc_fake-a_4"]) == 4

    indexer.set_embedder(FakeEmbedder(model="fake-b", dim=6))
    first = indexer.sync()
    # 新空间还没补齐：旧空间向量继续保留，保证检索不空窗
    assert first["embedded"] == 2
    assert first["retired_vectors"] == 0
    assert len(store.vectors["vspc_fake-a_4"]) == 4
    assert store.spaces["vspc_fake-a_4"]["status"] == "active"

    second = indexer.sync()
    assert second["embedded"] == 2
    assert second["retired_vectors"] == 4
    assert store.vectors["vspc_fake-a_4"] == {}
    assert store.spaces["vspc_fake-a_4"]["status"] == "archived"
    assert len(store.vectors["vspc_fake-b_6"]) == 4


# ------------------------------------------------------------------ 确定性拒收：二分隔离与拒收记录


def _upstream_error(status: int, code: str = "") -> LLMUpstreamError:
    """走真实分类逻辑生成的上游错误（不经过渠道健康状态，避免测试之间互相污染）。"""
    request = httpx.Request("POST", "https://embedding.invalid/v1/embeddings")
    response = httpx.Response(
        status, request=request,
        json={"error": {"code": code, "type": code, "message": "rejected"}})
    return LLMUpstreamError(
        "上游拒收", request=request, response=response, provider="fake", model="fake-a",
        info=health.classify_response(response))


def _content_rejection() -> LLMUpstreamError:
    return _upstream_error(400, "data_inspection_failed")  # request_invalid：不暂停、不可重试


class PoisonEmbedder(FakeEmbedder):
    """请求里含 POISON 的文本时整个请求被拒绝（默认 400 内容审核）；其余照常。"""

    def __init__(self, *args, error=_content_rejection, **kwargs):
        super().__init__(*args, **kwargs)
        self.error = error
        self.enabled = True

    def embed(self, texts):
        if self.enabled and any("POISON" in text for text in texts):
            self.calls.append(list(texts))
            raise self.error()
        return super().embed(texts)


def _poisoned_conversation(count: int, poison_at: int):
    """count 条消息；第 poison_at 条（从 1 起）的正文含 POISON，会被 PoisonEmbedder 拒收。"""
    return [
        _message(i, "user" if i % 2 else "assistant",
                 "POISON 内容" if i == poison_at else f"第 {i} 条消息的正文")
        for i in range(1, count + 1)
    ]


SPACE = "vspc_fake-a_4"


def test_poison_chunk_is_isolated_and_rejected_while_the_others_get_vectors(warning_log):
    store = FakeStore(_poisoned_conversation(8, poison_at=3))
    embedder = PoisonEmbedder(batch_size=4)
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()

    assert result["embedded"] == 7 and result["rejected"] == 1
    assert set(store.vectors[SPACE]) == {(f"evt_{i:04d}", 0) for i in range(1, 9)} - {("evt_0003", 0)}
    assert store.rejects[SPACE] == {("evt_0003", 0): "request_invalid"}  # 只存原因码，不存原文
    assert store.missing_vector_count(SPACE) == 0
    # 含坏片段的请求只有：整批、含它的一半、它自己；探针请求恰好一次
    assert sum(1 for call in embedder.calls if any("POISON" in text for text in call)) == 3
    assert embedder.calls.count([PROBE_TEXT]) == 1
    rejected_logs = [message for message in warning_log if "拒收" in message]
    assert any("evt_0003" in message and "chunk_index=0" in message for message in rejected_logs)
    assert "POISON" not in " ".join(warning_log)  # 警告带 event_id 与 chunk_index，从不带原文


def test_a_probe_is_sent_once_per_failing_batch_and_never_for_a_healthy_one():
    # 批大小 4：第 1、2、3 批各含一个坏片段（第 2、6、10 条），第 4 批全部正常
    store = FakeStore([
        _message(i, "user" if i % 2 else "assistant",
                 "POISON 内容" if i in (2, 6, 10) else f"第 {i} 条消息的正文")
        for i in range(1, 17)
    ])
    embedder = PoisonEmbedder(batch_size=4)

    result = ConversationIndexer(store, embedder).sync()

    assert (result["embedded"], result["rejected"]) == (13, 3)
    assert embedder.calls.count([PROBE_TEXT]) == 3
    # 每个坏片段只多花整批、含它的一半、它自己三个请求
    assert sum(1 for call in embedder.calls if any("POISON" in text for text in call)) == 9
    assert set(store.rejects[SPACE]) == {("evt_0002", 0), ("evt_0006", 0), ("evt_0010", 0)}
    assert store.missing_vector_count(SPACE) == 0


class OutageEmbedder(FakeEmbedder):
    """前 healthy 个请求正常；之后所有请求（包括探针）都被 400，直到 down 置 False。"""

    def __init__(self, *args, healthy: int, **kwargs):
        super().__init__(*args, **kwargs)
        self.healthy = healthy
        self.down = True

    def embed(self, texts):
        if self.down and len(self.calls) >= self.healthy:
            self.calls.append(list(texts))
            raise _content_rejection()
        return super().embed(texts)


def test_an_outage_that_starts_after_a_successful_batch_records_no_rejects(warning_log):
    store = FakeStore(_conversation(12))
    embedder = OutageEmbedder(batch_size=4, healthy=1)  # 第 1 批成功，随后服务对一切请求返回 400
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()

    assert (result["embedded"], result["rejected"]) == (4, 0)
    # 第 2 批整批 400：前一批的成功不作数，先探一次；探针也 400 = 系统性故障，随即结束阶段
    assert [len(call) for call in embedder.calls] == [4, 4, 1]
    assert embedder.calls[-1] == [PROBE_TEXT]
    assert store.reject_calls == [] and store.rejects.get(SPACE, {}) == {}
    assert any("系统性故障" in message for message in warning_log)

    embedder.down = False  # 服务恢复：剩下的全部补齐，没有片段被永久拒收
    assert indexer.sync()["embedded"] == 8
    assert store.rejects.get(SPACE, {}) == {}
    assert store.missing_vector_count(SPACE) == 0


def test_rejected_chunk_is_not_requested_again_and_later_messages_are_not_blocked():
    store = FakeStore(_poisoned_conversation(6, poison_at=2))
    embedder = PoisonEmbedder(batch_size=4)
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    embedder.calls.clear()

    again = indexer.sync()

    assert again["embedded"] == again["rejected"] == 0
    assert embedder.calls == []  # 不再为它发请求，也没有别的缺向量

    store.events.extend(_conversation(2, start=7))
    later = indexer.sync()

    assert later["embedded"] == 2 and later["rejected"] == 0
    assert embedder.calls == [["第 7 条消息的正文", "第 8 条消息的正文"]]  # 只有新消息
    assert store.missing_vector_count(SPACE) == 0


def test_a_poison_chunk_at_the_head_of_the_queue_does_not_block_a_small_embed_window():
    store = FakeStore(_poisoned_conversation(7, poison_at=1))
    embedder = PoisonEmbedder(batch_size=64)
    indexer = ConversationIndexer(store, embedder, max_embed=2)

    embedded = [indexer.sync()["embedded"] for _ in range(5)]

    # 第 1 次的窗口是 [坏片段, 第 2 条]：坏的被隔离，其余照常；之后每次 2 条直到补齐
    assert embedded == [1, 2, 2, 1, 0]
    assert set(store.rejects[SPACE]) == {("evt_0001", 0)}
    assert store.missing_vector_count(SPACE) == 0


def test_a_lone_poison_chunk_is_rejected_once_a_probe_proves_the_service_accepts_requests():
    store = FakeStore(_conversation(3))
    embedder = PoisonEmbedder(batch_size=4)
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    store.events.append(_message(4, "user", "POISON 唯一的坏片段"))  # 最常见的情形：只剩它一个
    embedder.calls.clear()

    result = indexer.sync()

    assert result["rejected"] == 1 and result["embedded"] == 0
    assert embedder.calls == [["POISON 唯一的坏片段"], [PROBE_TEXT]]
    embedder.calls.clear()
    assert indexer.sync()["rejected"] == 0
    assert embedder.calls == []  # 之后不再重试


@pytest.mark.parametrize("error", [
    pytest.param(lambda: _upstream_error(429, "rate_limit_exceeded"), id="rate-limited"),
    pytest.param(lambda: _upstream_error(401, "invalid_api_key"), id="auth-failed"),
    pytest.param(lambda: _upstream_error(403, "forbidden"), id="permission-denied"),
    pytest.param(lambda: _upstream_error(404, "model_not_found"), id="model-not-found"),
    pytest.param(lambda: _upstream_error(500, "server_error"), id="upstream-5xx"),
    pytest.param(lambda: LLMTransportError(
        "连接失败", provider="fake", model="fake-a",
        info=health.classify_transport_error(httpx.ConnectError("boom"))), id="transport"),
    pytest.param(lambda: RuntimeError("HTTP 400 data_inspection_failed"), id="unclassified"),
])
def test_pause_class_and_transient_errors_end_the_stage_without_rejects(error, warning_log):
    store = FakeStore(_poisoned_conversation(6, poison_at=3))
    embedder = PoisonEmbedder(batch_size=2, error=error)
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()

    assert result["embedded"] == 2 and result["rejected"] == 0
    assert store.reject_calls == [] and store.rejects.get(SPACE, {}) == {}
    assert len(embedder.calls) == 2  # 第二批失败后既不探针、不二分，也不碰后面的批
    assert any("本次向量阶段结束" in message for message in warning_log)

    embedder.enabled = False  # 服务恢复：下次同步照常补齐，没有任何片段被误记为拒收
    assert indexer.sync()["embedded"] == 4
    assert store.rejects.get(SPACE, {}) == {}
    assert store.missing_vector_count(SPACE) == 0


@pytest.mark.parametrize("make_bad,reason", [
    pytest.param(lambda vector: [float("nan")] + vector[1:], "invalid_upstream_response",
                 id="nan"),
    pytest.param(lambda vector: [float("inf")] + vector[1:], "invalid_upstream_response",
                 id="inf"),
    pytest.param(lambda vector: vector[:3], "embedding_dimension_mismatch",
                 id="wrong-dimension"),
    pytest.param(lambda vector: [], "embedding_vector_empty", id="empty"),
])
def test_invalid_vector_for_one_chunk_is_rejected_and_the_rest_are_written(make_bad, reason):
    store = FakeStore([
        _message(1, "user", "第一条"), _message(2, "assistant", "BAD 内容"),
        _message(3, "user", "第三条"), _message(4, "assistant", "第四条"),
    ])
    embedder = FakeEmbedder(batch_size=4)
    healthy = embedder.embed

    def embed(texts):
        vectors = healthy(texts)
        return [make_bad(vector) if "BAD" in text else vector
                for text, vector in zip(texts, vectors)]

    embedder.embed = embed

    result = ConversationIndexer(store, embedder).sync()

    assert result["embedded"] == 3 and result["rejected"] == 1
    # 原因码取自错误码登记表，不另起新码
    assert store.rejects[SPACE] == {("evt_0002", 0): reason}
    assert set(store.vectors[SPACE]) == {("evt_0001", 0), ("evt_0003", 0), ("evt_0004", 0)}
    assert all(len(vector) == 4 for vector in store.vectors[SPACE].values())


def test_interrupted_isolation_keeps_written_vectors_and_confirmed_rejects():
    store = FakeStore(_poisoned_conversation(4, poison_at=2))
    embedder = PoisonEmbedder(batch_size=4)
    healthy = embedder.embed
    calls = []

    def embed(texts):
        calls.append(list(texts))
        # 第 1 次整批 400、第 2 次探针、第 3 次 [m1, m2] 400、第 4 次 [m1]、第 5 次 [m2] 400；
        # 第 6 次轮到 [m3, m4] 时渠道限流
        if len(calls) == 6:
            raise _upstream_error(429, "rate_limit_exceeded")
        return healthy(texts)

    embedder.embed = embed
    indexer = ConversationIndexer(store, embedder)

    first = indexer.sync()

    assert (first["embedded"], first["rejected"]) == (1, 1)
    assert set(store.vectors[SPACE]) == {("evt_0001", 0)}
    assert set(store.rejects[SPACE]) == {("evt_0002", 0)}  # 已逐个确认的拒收不因后面的限流丢失
    assert [row.event_id for row in store.chunks_missing_vectors(SPACE, 10)] == [
        "evt_0003", "evt_0004"]

    embedder.embed = healthy  # 限流解除：只补剩下的，不再请求已拒收的那条
    embedder.calls.clear()
    second = indexer.sync()
    assert (second["embedded"], second["rejected"]) == (2, 0)
    assert embedder.calls == [["第 3 条消息的正文", "第 4 条消息的正文"]]


def test_retiring_the_old_space_runs_once_only_rejected_chunks_remain_and_drops_their_rejects():
    store = FakeStore(_poisoned_conversation(4, poison_at=2))
    indexer = ConversationIndexer(store, PoisonEmbedder(model="fake-a", dim=4))
    indexer.sync()
    assert set(store.rejects["vspc_fake-a_4"]) == {("evt_0002", 0)}
    assert len(store.vectors["vspc_fake-a_4"]) == 3

    indexer.set_embedder(PoisonEmbedder(model="fake-b", dim=6))
    result = indexer.sync()

    # 新空间只剩一个被拒收的片段：不算缺向量，旧空间照常退役（向量与拒收记录一并清掉）
    assert (result["embedded"], result["rejected"]) == (3, 1)
    assert store.missing_vector_count("vspc_fake-b_6") == 0
    assert result["retired_vectors"] == 3
    assert store.vectors["vspc_fake-a_4"] == {} and store.rejects["vspc_fake-a_4"] == {}
    assert store.spaces["vspc_fake-a_4"]["status"] == "archived"
    assert set(store.rejects["vspc_fake-b_6"]) == {("evt_0002", 0)}  # 新空间自己的拒收保留


def test_rebuild_clears_rejects_and_tries_the_rejected_chunk_again():
    store = FakeStore(_poisoned_conversation(5, poison_at=2))
    embedder = PoisonEmbedder(batch_size=8)
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    assert set(store.rejects[SPACE]) == {("evt_0002", 0)}
    embedder.calls.clear()

    embedder.enabled = False  # 服务现在接受它了
    result = indexer.rebuild()

    assert (result["embedded"], result["rejected"]) == (5, 0)
    assert store.rejects.get(SPACE, {}) == {}  # reset 清掉了旧的拒收记录
    assert any("POISON" in text for call in embedder.calls for text in call)  # 重新尝试过它
    assert store.missing_vector_count(SPACE) == 0


def test_rebuild_records_a_chunk_the_service_still_rejects_again():
    store = FakeStore(_poisoned_conversation(5, poison_at=2))
    indexer = ConversationIndexer(store, PoisonEmbedder(batch_size=8))
    indexer.sync()
    assert indexer.status()["rejected_vectors"] == 1

    result = indexer.rebuild()

    # 重建先清空拒收记录；服务仍然拒收它，所以同步里再记一次，计数不会因重建回到 0
    assert (result["embedded"], result["rejected"]) == (4, 1)
    assert set(store.rejects[SPACE]) == {("evt_0002", 0)}
    assert indexer.status()["rejected_vectors"] == 1


# ---- 真实 EmbeddingClient + MockTransport：400 与各种坏回包都只隔离出坏片段，不依赖手造的异常


def _real_client(provider: str, handler, *, batch_size: int = 4) -> EmbeddingClient:
    # 渠道健康状态是进程级的：每个用例用独立的 provider 名，用完 health.clear
    config = SimpleNamespace(provider=provider, model="text-embedding-v3",
                             base_url="https://embedding.invalid/v1",
                             api_key="sk-test-000000", timeout=5)
    return EmbeddingClient(config, batch_size=batch_size, transport=httpx.MockTransport(handler))


def _never(text) -> bool:
    return False


def _always(text) -> bool:
    return True


def _items(inputs, change=None, bad=_never) -> list[dict]:
    """正常的 data 条目；bad 命中的文本经 change(item) 改坏，change 返回 None = 丢掉这一条。"""
    out = []
    for index, text in enumerate(inputs):
        item = {"object": "embedding", "index": index,
                "embedding": [1.0 + len(text) % 5, 0.25, 0.5, 0.75]}
        if change is not None and bad(text):
            item = change(item)
        if item is not None:
            out.append(item)
    return out


def _set(**fields):
    """把条目的若干字段改成给定值。"""
    return lambda item: {**item, **fields}


def _drop(item):
    return None


def _short_vector(item):
    return {**item, "embedding": item["embedding"][:3]}


def _nan_vector(item):
    return {**item, "embedding": [float("nan")] + item["embedding"][1:]}


def _json_reply(items) -> httpx.Response:
    return httpx.Response(200, json={"data": items, "model": "m"})


def _corrupt_items(change):
    """坏回包构造器：(请求里的文本, bad 谓词) → 把 bad 命中的条目经 change 改坏的 200 回包。"""
    return lambda inputs, bad: _json_reply(_items(inputs, change, bad))


def _nan_reply(inputs, bad) -> httpx.Response:
    # 标准库会输出裸 NaN（httpx 的 json= 参数不允许），个别真实服务也会这样回
    body = json.dumps({"data": _items(inputs, _nan_vector, bad)}).encode("utf-8")
    return httpx.Response(200, content=body, headers={"content-type": "application/json"})


_MODERATION_400 = {"error": {"message": "Input data may contain inappropriate content.",
                             "type": "data_inspection_failed", "param": None,
                             "code": "data_inspection_failed"}}

# 名字 → (坏回包构造器, 单个片段被隔离后记下的原因码)
REPLY_FAILURES = {
    "400-moderation": (lambda inputs, bad: httpx.Response(400, json=_MODERATION_400),
                       "request_invalid"),
    "dropped-item": (_corrupt_items(_drop), "embedding_count_mismatch"),
    "empty-vector": (_corrupt_items(_set(embedding=[])), "embedding_vector_empty"),
    "missing-array": (_corrupt_items(_set(embedding=None)), "embedding_index_invalid"),
    "not-json": (lambda inputs, bad: httpx.Response(200, content=b"<html>blocked</html>"),
                 "invalid_upstream_response"),
    "nan": (_nan_reply, "invalid_upstream_response"),
    "wrong-dimension": (_corrupt_items(_short_vector), "embedding_dimension_mismatch"),
}
# 客户端以首次观测到的维度为准：整个服务一律回另一个维度只是换了模型，不算失败
SYSTEMIC_CASES = [name for name in REPLY_FAILURES if name != "wrong-dimension"]


@pytest.mark.parametrize("case", list(REPLY_FAILURES))
def test_real_embedding_client_failure_for_one_chunk_is_isolated_end_to_end(case):
    corrupt, reason = REPLY_FAILURES[case]
    provider = f"fixr-recall-{case}"
    requests: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        requests.append(list(inputs))
        if any("POISON" in text for text in inputs):
            return corrupt(inputs, lambda text: "POISON" in text)
        return _json_reply(_items(inputs))

    store = FakeStore(_poisoned_conversation(6, poison_at=2))
    indexer = ConversationIndexer(store, _real_client(provider, handler))
    try:
        first = indexer.sync()
        assert (first["embedded"], first["rejected"]) == (5, 1)
        space = indexer.space_id
        assert store.rejects[space] == {("evt_0002", 0): reason}  # 坏片段按各自的原因码被隔离
        assert len(store.vectors[space]) == 5  # 其余片段照常拿到向量
        assert store.missing_vector_count(space) == 0

        requests.clear()
        again = indexer.sync()
        assert again["embedded"] == again["rejected"] == 0
        assert requests == []  # 不再向服务发任何请求
    finally:
        health.clear(provider)


@pytest.mark.parametrize("case", SYSTEMIC_CASES)
def test_real_embedding_client_that_fails_every_request_records_no_rejects(case, warning_log):
    """整个服务都在回这种坏回包（包括探针）：系统性故障，只结束阶段；恢复后全部补齐。"""
    corrupt, _reason = REPLY_FAILURES[case]
    provider = f"fixr-recall-all-{case}"
    broken = {"now": True}

    def handler(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        if broken["now"]:
            return corrupt(inputs, _always)
        return _json_reply(_items(inputs))

    store = FakeStore(_conversation(6))
    indexer = ConversationIndexer(store, _real_client(provider, handler))
    try:
        result = indexer.sync()
        space = indexer.space_id
        assert result["embedded"] == result["rejected"] == 0
        assert store.reject_calls == [] and store.rejects.get(space, {}) == {}
        assert any("系统性故障" in message for message in warning_log)

        broken["now"] = False
        assert indexer.sync()["embedded"] == 6
        assert store.rejects.get(space, {}) == {} and store.missing_vector_count(space) == 0
    finally:
        health.clear(provider)


# ---- EmbeddingClient 回包校验异常：类型与错误码

def _every_item(change):
    """回包构造器：每个条目都经 change 改坏。"""
    return lambda inputs: _json_reply(_items(inputs, change, _always))


CLIENT_REPLY_CASES = [
    pytest.param(lambda inputs: httpx.Response(200, content=b"<html>blocked</html>"),
                 "invalid_upstream_response", "不是合法 JSON", id="not-json"),
    pytest.param(lambda inputs: httpx.Response(200, json=[1, 2]),
                 "invalid_upstream_response", "非列表", id="json-array"),
    pytest.param(lambda inputs: httpx.Response(200, json={"error": {"message": "overloaded"}}),
                 "invalid_upstream_response", "非列表", id="no-data"),
    pytest.param(lambda inputs: httpx.Response(200, json={"data": {"0": []}}),
                 "invalid_upstream_response", "非列表", id="data-not-a-list"),
    pytest.param(lambda inputs: _json_reply(_items(inputs)[:-1]),
                 "embedding_count_mismatch", r"期望 2，得到 1", id="too-few"),
    pytest.param(lambda inputs: _json_reply(_items(inputs) * 2),
                 "embedding_count_mismatch", r"期望 2，得到 4", id="too-many"),
    pytest.param(lambda inputs: _json_reply(["x"] * len(inputs)),
                 "embedding_index_invalid", "缺 embedding 数组", id="item-not-an-object"),
    pytest.param(_every_item(_set(embedding=None)),
                 "embedding_index_invalid", "缺 embedding 数组", id="array-is-null"),
    pytest.param(_every_item(_set(index=7)),
                 "embedding_index_invalid", "index 非法：7", id="index-out-of-range"),
    pytest.param(_every_item(_set(index=0)),
                 "embedding_index_invalid", "index 非法：0", id="index-repeated"),
    pytest.param(_every_item(_set(index=True)),
                 "embedding_index_invalid", "index 非法：True", id="index-is-a-bool"),
    pytest.param(_every_item(_set(embedding=[])),
                 "embedding_vector_empty", "向量为空", id="empty-vector"),
    pytest.param(_every_item(_set(embedding=["a", 1])),
                 "invalid_upstream_response", "非数值", id="non-numeric-element"),
]


@pytest.mark.parametrize("make_reply,code,fragment", CLIENT_REPLY_CASES)
def test_embedding_client_reply_validation_errors_carry_a_registered_code(make_reply, code, fragment):
    provider = "fixr-client-codes"
    client = _real_client(provider, lambda request: make_reply(json.loads(request.content)["input"]))
    try:
        with pytest.raises(EmbeddingResponseError, match=fragment) as caught:
            client.embed(["第一条", "第二条"])
    finally:
        health.clear(provider)

    assert caught.value.code == code
    assert isinstance(caught.value, RuntimeError)  # 既有按 RuntimeError 处理回包异常的调用方不受影响


def test_embedding_dimension_drift_keeps_its_own_error_type():
    provider = "fixr-client-drift"
    sizes = iter([4, 3])

    def handler(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        return _json_reply([{**item, "embedding": item["embedding"][:next(sizes)]}
                            for item in _items(inputs)])

    client = _real_client(provider, handler)
    try:
        assert len(client.embed(["第一条"])[0]) == 4
        with pytest.raises(EmbeddingDimensionError) as caught:
            client.embed(["第二条"])
    finally:
        health.clear(provider)

    assert isinstance(caught.value, RuntimeError)
    assert not isinstance(caught.value, EmbeddingResponseError)  # 维度不一致不是回包形状问题


# ------------------------------------------------------------------ 互斥


def test_nonblocking_sync_skips_when_another_process_holds_the_lock():
    store = FakeStore(_conversation(3))
    store.external_lock_held = True
    indexer = ConversationIndexer(store, FakeEmbedder())

    result = indexer.sync(blocking=False)

    assert result["skipped"] == "busy"
    assert result["processed_messages"] == result["written_chunks"] == result["embedded"] == 0
    assert store.fetch_calls == [] and store.chunks == {}

    store.external_lock_held = False
    assert "skipped" not in indexer.sync(blocking=False)
    assert store.cursor_seq == 3


def test_nonblocking_sync_skips_while_a_sync_runs_in_this_process():
    store = FakeStore(_conversation(3))
    entered, release = threading.Event(), threading.Event()
    original = store.fetch_messages_after

    def gated_fetch(seq, limit):
        entered.set()
        assert release.wait(10)
        return original(seq, limit)

    store.fetch_messages_after = gated_fetch
    indexer = ConversationIndexer(store)
    results: list[dict] = []
    worker = threading.Thread(target=lambda: results.append(indexer.sync()))
    worker.start()
    try:
        assert entered.wait(10)
        skipped = indexer.sync(blocking=False)
    finally:
        release.set()
        worker.join(10)

    assert skipped["skipped"] == "busy"
    assert results[0]["processed_messages"] == 3


def test_blocking_syncs_in_one_process_are_serialized():
    store = FakeStore(_conversation(4))
    entered, release = threading.Event(), threading.Event()
    original = store.fetch_messages_after

    def gated_fetch(seq, limit):
        entered.set()
        assert release.wait(10)
        return original(seq, limit)

    store.fetch_messages_after = gated_fetch
    indexer = ConversationIndexer(store)
    results: list[dict] = []
    workers = [threading.Thread(target=lambda: results.append(indexer.sync())) for _ in range(2)]
    workers[0].start()
    assert entered.wait(10)
    workers[1].start()
    release.set()
    for worker in workers:
        worker.join(10)

    # 若两个同步重叠，两边都会从位点 0 开始各处理 4 条
    assert sorted(item["processed_messages"] for item in results) == [0, 4]


# ------------------------------------------------------------------ 重建与状态


def test_rebuild_resets_then_catches_up_everything_ignoring_budget():
    store = FakeStore(_conversation(9))
    embedder = FakeEmbedder(batch_size=4)
    indexer = ConversationIndexer(store, embedder, max_messages=2, max_embed=3, time_budget_s=0)
    indexer.sync()  # 预算为 0：只处理一批
    assert store.cursor_seq == 2

    result = indexer.rebuild()

    assert store.reset_calls == 1
    assert result["processed_messages"] == 9
    assert result["written_chunks"] == 9
    assert result["embedded"] == 9
    assert result["cursor"] == store.cursor_seq == 9
    assert result["space_id"] == "vspc_fake-a_4"
    assert len(store.chunks) == 9
    assert len(store.vectors["vspc_fake-a_4"]) == 9
    assert store.missing_vector_count("vspc_fake-a_4") == 0


def test_rebuild_drops_stale_chunks_instead_of_keeping_them():
    store = FakeStore(_conversation(3))
    indexer = ConversationIndexer(store, FakeEmbedder())
    indexer.sync()
    store.chunks[("evt_ghost", 0)] = ChunkRow("evt_ghost", 0, 99, "user", "x", "已不在事件流里的内容")

    indexer.rebuild()

    assert ("evt_ghost", 0) not in store.chunks
    assert len(store.chunks) == 3


def test_rebuild_terminates_when_embedding_keeps_failing(warning_log):
    store = FakeStore(_conversation(5))
    indexer = ConversationIndexer(store, FakeEmbedder(fail=True))

    result = indexer.rebuild()

    assert result["written_chunks"] == 5
    assert result["embedded"] == 0
    assert warning_log


def test_status_reports_stats_space_model_and_pending():
    store = FakeStore(_conversation(3))
    indexer = ConversationIndexer(store, FakeEmbedder(model="fake-a"))

    before = indexer.status()
    assert before["pending_messages"] is True
    assert before["cursor"] == 0 and before["latest_message_seq"] == 3
    assert before["space_id"] == "vspc_fake-a_4"
    assert before["embedding_model"] == "fake-a"

    indexer.sync()
    after = indexer.status()
    assert after["pending_messages"] is False
    assert after["messages"] == after["chunks"] == after["vectors"] == 3
    assert after["missing_vectors"] == 0
    assert after["cursor"] == after["latest_message_seq"] == 3

    store.events.extend(_conversation(1, start=4))
    assert indexer.status()["pending_messages"] is True


def test_status_never_sends_an_embedding_request_to_learn_the_dimension():
    embedder = FakeEmbedder(model="fake-a", dim=4)
    embedder.dim = None  # 真实客户端首次调用前还没观测到维度
    store = FakeStore(_conversation(2))
    indexer = ConversationIndexer(store, embedder)

    status = indexer.status()

    assert status["space_id"] is None and status["embedding_model"] == "fake-a"
    assert status["vectors"] == 0 and status["missing_vectors"] == 0
    assert embedder.calls == [] and store.ensure_calls == 0  # 状态查询不探测维度、不建空间

    embedder.dim = 4  # 首个同步或检索观测到维度之后
    assert indexer.status()["space_id"] == "vspc_fake-a_4"


def test_status_without_embedder_has_no_space_or_model():
    status = ConversationIndexer(FakeStore(_conversation(2))).status()
    assert status["space_id"] is None
    assert status["embedding_model"] is None
    assert status["vectors"] == 0 and status["missing_vectors"] == 0


def test_pg_store_implements_every_store_protocol_method_with_the_same_signature():
    """索引器、检索、阅读都只依赖 ConversationStore 协议：PG 实现不能漏方法或改参数。"""
    from src.recall.store import PgConversationStore

    def shape(function):
        return [(p.name, p.kind, p.default) for p in inspect.signature(function).parameters.values()]

    protocol_methods = [
        (name, member) for name, member in inspect.getmembers(ConversationStore, inspect.isfunction)
        if not name.startswith("_")
    ]
    assert len(protocol_methods) >= 20
    for name, member in protocol_methods:
        implementation = getattr(PgConversationStore, name, None)
        assert implementation is not None, f"PgConversationStore 缺少 {name}"
        assert shape(implementation) == shape(member), name
