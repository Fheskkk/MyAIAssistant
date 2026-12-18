"""对话原文检索（recall/search）与共享 BM25 内核：内存替身 store，纯逻辑，不碰数据库与网络。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from loguru import logger

from src.recall.search import POOL_FACTOR, POOL_MIN, ConversationRetriever
from src.recall.types import ChunkRow, VectorHit
from src.retrieval.bm25 import BM25Index

CST = timezone(timedelta(hours=8))
BASE = datetime(2026, 12, 1, 10, 0, 0, tzinfo=CST)


def at(minutes: int) -> datetime:
    return BASE + timedelta(minutes=minutes)


# ============================================================ BM25 内核：搬移兼容与增量


def _corpus(count: int) -> list[tuple[str, str]]:
    return [
        (f"d{i}", f"第{i}号示例城今天{'晴' if i % 3 == 0 else '雨'}天气 FastAPI v{i % 5} 备忘" + "海边" * (i % 4))
        for i in range(count)
    ]


@pytest.mark.parametrize("params", [{}, {"k1": 1.2, "b": 0.5}])
def test_bm25_add_scores_exactly_like_a_one_shot_build(params):
    docs = _corpus(40)
    one_shot = BM25Index(docs, **params)
    incremental = BM25Index(docs[:7], **params)
    incremental.search("示例城", 5)  # 查询之后再追加：惰性重算必须在下一次查询前生效
    incremental.add(docs[7:19])
    incremental.search("fastapi", 5)
    incremental.add(iter(docs[19:]))  # 生成器也行

    assert len(incremental) == len(one_shot) == 40
    for query in ("示例城", "fastapi", "海边 天气", "v3", "晴", "完全无关的词"):
        assert incremental.search(query, 100) == one_shot.search(query, 100)


def test_bm25_add_edge_cases():
    index = BM25Index([])
    assert index.search("海边", 5) == []
    index.add([])
    assert len(index) == 0 and index.search("海边", 5) == []

    index.add([("a", "海边的风"), ("b", "山里的雨")])
    assert [doc for doc, _ in index.search("海边", 5)] == ["a"]
    index.add([("c", "海边海边")])
    assert [doc for doc, _ in index.search("海边", 5)] == ["c", "a"]  # 新文档参与排序，idf 随之刷新


# ============================================================ 替身


class FakeCorpusStore:
    """只实现检索腿用到的语料与向量面；记录 iter_corpus 的 after_seq 以证明增量。"""

    def __init__(self) -> None:
        self.rows: list[ChunkRow] = []
        self.iter_calls: list[int] = []
        self.vector_calls: list[dict] = []
        self.vector_hits: list[VectorHit] = []
        self.vector_error: Exception | None = None
        self.iter_error: Exception | None = None
        self.honor_exclusion = True  # False：模拟漏排 exclude_event_ids 的存储实现（检索器自己兜底）
        self._seq = 10
        self._minute = 0

    def add(self, event_id: str, role: str, *chunks: str, seq: int | None = None,
            ts: datetime | None = None, ts_text: str | None = None) -> int:
        """追加一条消息（每个字符串一个 chunk）；返回它的 seq。"""
        if seq is None:
            seq = self._seq
            self._seq += 10
        if ts_text is None:
            ts_text = (ts or at(self._minute)).isoformat(timespec="microseconds")
            self._minute += 1
        for index, text in enumerate(chunks):
            self.rows.append(ChunkRow(event_id, index, seq, role, ts_text, text))
        return seq

    def max_seq(self) -> int:
        return max((row.seq for row in self.rows), default=0)

    def corpus_fingerprint(self):
        return len(self.rows), self.max_seq()

    def iter_corpus(self, after_seq: int = 0):
        self.iter_calls.append(after_seq)
        if self.iter_error is not None and after_seq > 0:
            raise self.iter_error
        return iter(sorted((r for r in self.rows if r.seq > after_seq),
                           key=lambda r: (r.seq, r.chunk_index)))

    def vector_search(self, space_id, vector, k, *, role=None, since=None, until=None,
                      exclude_event_ids=None):
        self.vector_calls.append({"space_id": space_id, "vector": vector, "k": k,
                                  "role": role, "since": since, "until": until,
                                  "exclude_event_ids": tuple(exclude_event_ids or ())})
        if self.vector_error is not None:
            raise self.vector_error
        skipped = set(exclude_event_ids or ()) if self.honor_exclusion else set()
        # 与真实存储一致：排除先于取前 k 个（vector_hits 视作已按相似度降序）
        return [hit for hit in self.vector_hits if hit.event_id not in skipped][:k]


class FakeEmbedder:
    def __init__(self, vector=(1.0, 0.0), error: Exception | None = None, empty: bool = False):
        self.vector = list(vector)
        self.error = error
        self.empty = empty
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.error is not None:
            raise self.error
        return [] if self.empty else [list(self.vector) for _ in texts]


class FakeIndexer:
    def __init__(self, embedder=None, space_id=None) -> None:
        self.embedder = embedder
        self.space_id = space_id


def make(store: FakeCorpusStore | None = None, embedder=None, space_id=None):
    store = store or FakeCorpusStore()
    indexer = FakeIndexer(embedder, space_id)
    return ConversationRetriever(store, indexer), store, indexer


@pytest.fixture
def logged_warnings():
    messages: list[str] = []
    handler = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    yield messages
    logger.remove(handler)


def rrf(*ranks: int, k: int = 60) -> float:
    return sum(1.0 / (k + rank) for rank in ranks)


def events(results) -> list[str]:
    return [event_id for event_id, _chunk, _score in results]


# ============================================================ 关键词腿


def test_keyword_leg_returns_chunk_ids_by_relevance_with_rrf_scores():
    retriever, store, _ = make()
    store.add("e1", "user", "beach trip with friends")
    store.add("e2", "assistant", "beach beach party tonight")
    store.add("e3", "user", "cook dinner tonight")

    results = retriever.search("beach", 5)

    assert [(e, c) for e, c, _ in results] == [("e2", 0), ("e1", 0)]
    assert [s for _e, _c, s in results] == pytest.approx([rrf(1), rrf(2)])


def test_chinese_query_matches_chinese_chunks():
    retriever, store, _ = make()
    store.add("e1", "user", "今天讨论项目排期")
    store.add("e2", "assistant", "我们周末去海边玩吧")

    assert events(retriever.search("海边", 5)) == ["e2"]


def test_appended_messages_are_added_incrementally_and_match_a_fresh_build():
    retriever, store, indexer = make()
    store.add("e1", "user", "beach trip with friends")
    store.add("e2", "assistant", "beach beach party tonight")
    retriever.search("beach", 5)
    old_max = store.max_seq()

    store.add("e3", "user", "beach picnic planning")
    store.add("e4", "assistant", "mountain hiking notes", "beach beach beach reminder")
    incremental = retriever.search("beach", 10)

    assert store.iter_calls == [0, old_max]  # 只读旧最大 seq 之后的 chunk
    assert {"e3", "e4"} <= set(events(incremental))
    assert incremental == ConversationRetriever(store, indexer).search("beach", 10)
    retriever.search("beach", 10)
    assert store.iter_calls == [0, old_max, 0]  # 最后一条 0 是上面那个全新检索器；老检索器没有再读


def test_removed_chunks_trigger_a_full_rebuild_and_stop_matching():
    retriever, store, _ = make()
    store.add("e1", "user", "beach trip")
    store.add("e2", "assistant", "beach party")
    assert set(events(retriever.search("beach", 5))) == {"e1", "e2"}

    store.rows = [row for row in store.rows if row.event_id != "e1"]

    assert events(retriever.search("beach", 5)) == ["e2"]
    assert store.iter_calls == [0, 0]


def test_late_chunk_without_a_new_max_seq_triggers_a_full_rebuild():
    retriever, store, _ = make()
    store.add("e1", "user", "beach trip")
    store.add("e2", "assistant", "party tonight")
    retriever.search("beach", 5)

    store.add("e9", "user", "beach late arrival", seq=15)  # 条数增加，最大 seq 不变

    assert set(events(retriever.search("beach", 5))) == {"e1", "e9"}
    assert store.iter_calls == [0, 0]


def test_non_append_insert_next_to_a_new_tail_is_caught_by_the_count_check():
    retriever, store, _ = make()
    store.add("e1", "user", "beach trip", seq=10)
    store.add("e2", "assistant", "party tonight", seq=20)
    retriever.search("beach", 5)

    store.add("e3", "user", "beach in the middle", seq=15)  # 插在旧范围内
    store.add("e4", "assistant", "beach at the end", seq=30)  # 同时有新尾巴：条数与最大 seq 都增大

    assert set(events(retriever.search("beach", 5))) == {"e1", "e3", "e4"}
    assert store.iter_calls == [0, 20, 0]  # 增量只补到 e4，条数对不上，改全量重建


def test_rebuild_that_drops_old_rows_and_adds_more_does_not_leave_stale_chunks():
    retriever, store, _ = make()
    store.add("e1", "user", "alpha", seq=10)
    store.add("e2", "assistant", "beta", seq=20)
    store.add("e3", "user", "stale content here", seq=30)
    assert events(retriever.search("stale", 5)) == ["e3"]

    # 重建后 e3 不再入库（比如摄取范围收窄），同时又进来三条新消息：条数与最大 seq 都比缓存大
    store.rows = [row for row in store.rows if row.event_id != "e3"]
    for seq in (40, 50, 60):
        store.add(f"n{seq}", "user", f"fresh {seq}", seq=seq)

    assert retriever.search("stale", 5) == []
    assert events(retriever.search("fresh", 5)) != []
    assert store.iter_calls == [0, 30, 0]


def test_failed_incremental_read_drops_the_cache_and_recovers_without_duplicates():
    retriever, store, indexer = make()
    store.add("e1", "user", "beach trip")
    retriever.search("beach", 5)

    store.add("e2", "assistant", "beach party")
    store.iter_error = RuntimeError("连接中断")
    with pytest.raises(RuntimeError):
        retriever.search("beach", 5)

    store.iter_error = None
    recovered = retriever.search("beach", 5)

    assert sorted(events(recovered)) == ["e1", "e2"]  # 没有重复
    assert store.iter_calls == [0, 10, 0]  # 增量读失败后缓存作废，下一次全量重建
    assert recovered == ConversationRetriever(store, indexer).search("beach", 5)


# ============================================================ 过滤


def _filter_fixture():
    retriever, store, _ = make()
    store.add("e1", "user", "beach plan", ts=at(0))
    store.add("e2", "assistant", "beach is great", ts=at(1))
    store.add("e3", "user", "beach again", ts=at(2))
    store.add("e4", "assistant", "beach beach", ts=at(3))
    return retriever


def test_role_filter():
    retriever = _filter_fixture()

    assert set(events(retriever.search("beach", 10, role="user"))) == {"e1", "e3"}
    assert set(events(retriever.search("beach", 10, role="assistant"))) == {"e2", "e4"}
    assert set(events(retriever.search("beach", 10, role=""))) == {"e1", "e2", "e3", "e4"}


def test_since_is_inclusive_and_until_is_exclusive():
    retriever = _filter_fixture()

    assert set(events(retriever.search("beach", 10, since=at(1)))) == {"e2", "e3", "e4"}
    assert set(events(retriever.search("beach", 10, until=at(3)))) == {"e1", "e2", "e3"}
    assert set(events(retriever.search("beach", 10, since=at(1), until=at(3),
                                       role="assistant"))) == {"e2"}
    assert retriever.search("beach", 10, since=at(3), until=at(3)) == []


def test_time_bounds_compare_as_instants_across_time_zones():
    retriever = _filter_fixture()
    utc_since = datetime(2026, 12, 1, 2, 1, tzinfo=timezone.utc)  # 即北京时间 10:01

    assert set(events(retriever.search("beach", 10, since=utc_since))) == {"e2", "e3", "e4"}


def test_unparseable_chunk_time_fails_closed_under_time_filters_only():
    retriever, store, _ = make()
    store.add("e1", "user", "beach plan", ts_text="not-a-time")
    store.add("e2", "user", "beach again", ts=at(5))

    assert set(events(retriever.search("beach", 10))) == {"e1", "e2"}
    assert events(retriever.search("beach", 10, since=at(0))) == ["e2"]
    assert events(retriever.search("beach", 10, until=at(10))) == ["e2"]


def test_filtered_search_still_fills_k_when_better_matches_are_filtered_out():
    retriever, store, _ = make()
    for index in range(30):  # 得分更高的 assistant 消息远多于召回数
        store.add(f"a{index}", "assistant", f"beach beach beach {index}", ts=at(index))
    for index in range(3):
        store.add(f"u{index}", "user", f"beach x{index}", ts=at(100 + index))
    assert 30 > max(POOL_MIN, 3 * POOL_FACTOR)

    assert sorted(events(retriever.search("beach", 3, role="user"))) == ["u0", "u1", "u2"]
    assert sorted(events(retriever.search("beach", 3, since=at(100)))) == ["u0", "u1", "u2"]


# ============================================================ 向量腿


def test_vector_leg_embeds_the_query_and_passes_filters_to_the_store():
    embedder = FakeEmbedder(vector=(0.25, 0.75))
    retriever, store, _ = make(embedder=embedder, space_id="vspc_x")
    store.add("e1", "user", "beach trip", ts=at(0))
    store.vector_hits = [VectorHit("e9", 0, 0.91)]
    store.add("e9", "assistant", "seaside holiday plans", ts=at(1))

    results = retriever.search("beach", 5, since=at(0), until=at(9), role="assistant")

    assert embedder.calls == [["beach"]]
    assert store.vector_calls == [{
        "space_id": "vspc_x", "vector": [0.25, 0.75],
        "k": max(POOL_MIN, 5 * POOL_FACTOR),
        "role": "assistant", "since": at(0), "until": at(9),
        "exclude_event_ids": (),
    }]
    assert ("e9", 0) in [(e, c) for e, c, _ in results]  # 只有向量腿命中的也在结果里


def test_vector_leg_is_off_without_embedder_or_space_id():
    for embedder, space_id in ((None, "vspc_x"), (FakeEmbedder(), None), (FakeEmbedder(), "")):
        retriever, store, _ = make(embedder=embedder, space_id=space_id)
        store.add("e1", "user", "beach trip")

        assert events(retriever.search("beach", 5)) == ["e1"]
        assert store.vector_calls == []
        if embedder is not None:
            assert embedder.calls == []


def test_embed_failure_degrades_only_the_vector_leg(logged_warnings):
    embedder = FakeEmbedder(error=RuntimeError("embedding 服务不可用"))
    retriever, store, _ = make(embedder=embedder, space_id="vspc_x")
    store.add("e1", "user", "beach trip")

    assert events(retriever.search("beach", 5)) == ["e1"]
    assert store.vector_calls == []
    assert any("向量腿失败" in message and "RuntimeError" in message for message in logged_warnings)


def test_vector_search_failure_degrades_only_the_vector_leg(logged_warnings):
    retriever, store, _ = make(embedder=FakeEmbedder(), space_id="vspc_x")
    store.add("e1", "user", "beach trip")
    store.vector_error = ConnectionError("pgvector 暂不可用")

    assert events(retriever.search("beach", 5)) == ["e1"]
    assert len(store.vector_calls) == 1
    assert any("向量腿失败" in message for message in logged_warnings)


def test_empty_embedding_result_skips_the_vector_search():
    retriever, store, _ = make(embedder=FakeEmbedder(empty=True), space_id="vspc_x")
    store.add("e1", "user", "beach trip")

    assert events(retriever.search("beach", 5)) == ["e1"]
    assert store.vector_calls == []


def test_vector_only_results_work_when_the_keyword_leg_finds_nothing():
    retriever, store, _ = make(embedder=FakeEmbedder(), space_id="vspc_x")
    store.add("e1", "user", "seaside holiday plans")
    store.vector_hits = [VectorHit("e1", 0, 0.8)]

    assert retriever.search("beach", 5) == [("e1", 0, pytest.approx(rrf(1)))]


# ============================================================ 融合与结果形态


def test_fusion_rewards_agreement_between_the_legs_and_sorts_descending():
    retriever, store, _ = make(embedder=FakeEmbedder(), space_id="vspc_x")
    store.add("A", "user", "beach beach beach")  # 关键词腿：A > B > C（同长，词频 3 > 2 > 1）
    store.add("B", "user", "beach beach party")
    store.add("C", "user", "beach party party")
    store.vector_hits = [VectorHit("C", 0, 0.9), VectorHit("A", 0, 0.8)]  # 向量腿：C > A

    results = retriever.search("beach", 5)

    assert [(e, c) for e, c, _ in results] == [("A", 0), ("C", 0), ("B", 0)]
    assert [s for _e, _c, s in results] == pytest.approx([rrf(1, 2), rrf(3, 1), rrf(2)])
    scores = [s for _e, _c, s in results]
    assert scores == sorted(scores, reverse=True)


def test_search_covers_at_most_k_messages_and_keeps_all_their_hit_chunks():
    retriever, store, _ = make()
    store.add("long", "assistant", "beach one", "beach two", "beach three")
    store.add("e2", "user", "beach beach beach")
    store.add("e3", "user", "beach party")
    store.add("e4", "user", "beach picnic")

    results = retriever.search("beach", 2)

    chosen = set(events(results))
    assert len(chosen) == 2
    matching = {(row.event_id, row.chunk_index) for row in store.rows if row.event_id in chosen}
    assert {(e, c) for e, c, _ in results} == matching  # 选中消息的命中 chunk 一个不少
    scores = [s for _e, _c, s in results]
    assert scores == sorted(scores, reverse=True)


# ============================================================ 排除（触发本轮检索的用户提问）


def test_excluded_message_is_dropped_before_k_is_counted():
    retriever, store, _ = make()
    store.add("question", "user", "beach beach beach where did we go")  # 刚落账的提问：关键词最密
    store.add("e1", "user", "beach trip with friends")
    store.add("e2", "assistant", "beach party tonight")

    assert events(retriever.search("beach", 1)) == ["question"]  # 不排除时 k=1 只剩提问自己
    assert events(retriever.search("beach", 1, exclude=["question"])) == ["e2"]
    assert events(retriever.search("beach", 2, exclude={"question"})) == ["e2", "e1"]


def test_exclusion_drops_every_hit_chunk_of_the_message_and_keeps_the_order_of_the_rest():
    retriever, store, _ = make()
    store.add("long", "user", "beach one", "beach two", "beach three")
    store.add("e1", "user", "beach beach trip")
    store.add("e2", "assistant", "beach party tonight")
    everything = retriever.search("beach", 10)
    assert {event for event in events(everything)} == {"long", "e1", "e2"}

    results = retriever.search("beach", 10, exclude=["long"])

    assert "long" not in events(results)
    assert [(e, c) for e, c, _ in results] == [(e, c) for e, c, _ in everything if e != "long"]


# ------------------------------------------------------------ 排除在召回池形成之前（长提问不饿死旧命中）


@pytest.mark.parametrize("role,older", [
    pytest.param(None, {"old1", "old2"}, id="no-role-filter"),
    pytest.param("user", {"old1"}, id="role-filter"),
])
def test_a_long_excluded_message_cannot_fill_the_keyword_pool_and_starve_older_hits(role, older):
    retriever, store, _ = make()
    store.add("old1", "user", "我们聊过海边旅行的计划")
    store.add("old2", "assistant", "海边的行程已经安排好了")
    # 触发本轮的提问是一大段粘贴文本：chunk 比一条腿的召回池还多，且每段都比旧消息更贴近检索词
    store.add("question", "user", *[f"海边 海边 笔记第{i}段 海边 海边的天气" for i in range(30)])
    assert 30 > max(POOL_MIN, 5 * POOL_FACTOR)

    assert set(events(retriever.search("海边", 5, role=role))) == {"question"}  # 不排除：池子被它占满

    assert set(events(retriever.search("海边", 5, role=role, exclude=["question"]))) == older


def test_a_long_excluded_message_cannot_fill_the_vector_pool_either():
    retriever, store, _ = make(embedder=FakeEmbedder(), space_id="vspc_x")
    store.add("old1", "user", "seaside holiday plans")  # 只被向量腿命中
    store.add("question", "user", *[f"completely different words {i}" for i in range(30)])
    store.vector_hits = [VectorHit("question", i, 0.99 - i / 1000) for i in range(30)]
    store.vector_hits.append(VectorHit("old1", 0, 0.5))
    assert 30 > max(POOL_MIN, 1 * POOL_FACTOR)

    assert set(events(retriever.search("beach", 1))) == {"question"}  # 不排除：向量腿的池子被它占满
    assert events(retriever.search("beach", 1, exclude=["question"])) == ["old1"]


def test_exclusion_still_holds_when_the_store_does_not_apply_it():
    retriever, store, _ = make(embedder=FakeEmbedder(), space_id="vspc_x")
    store.honor_exclusion = False  # 存储实现漏排：检索器融合后的兜底仍要生效
    store.add("question", "user", "completely different words")
    store.add("e1", "user", "beach trip")
    store.vector_hits = [VectorHit("question", 0, 0.99), VectorHit("e1", 0, 0.8)]

    assert events(retriever.search("beach", 5, exclude=["question"])) == ["e1"]
