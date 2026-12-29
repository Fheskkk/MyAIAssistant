"""逐库 embedding：多空间检索（分组/缓存/RRF/不串库/失败降级）与空间限定重建。

只用内存替身（假知识存储、假向量 store、假 embedder，维度故意不同：8 维 / 16 维），
不连 PostgreSQL、不调网络。
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan
from src.knowledge.retrieve_pg import (
    EMBED_PROBE_TEXT,
    PgKnowledgeRetriever,
    PgSpaceVectorRecaller,
    SPACE_GROUP_K_CAP,
)
from src.llm import health


def _global_plan(*, top_k: int = 5, bm25: bool = True, vector: bool = True,
                 rerank: bool = False, oversample: int = 1) -> LibraryPlan:
    retrieval = RetrievalPlan(
        bm25=bm25, vector=vector, rerank=rerank, top_k=top_k,
        rerank_oversample=oversample)
    return LibraryPlan(
        library_id="", name="",
        retrieval=retrieval, generation=GenerationPlan())


class _Embedder:
    def __init__(self, model: str, dim: int) -> None:
        self.model = model
        self.dim = dim
        self.calls = 0
        self.queries: list[str] = []

    def embed(self, texts):
        self.calls += 1
        batch = [str(text) for text in texts]
        self.queries.extend(batch)
        return [[0.1] * self.dim for _ in batch]


class _ChunkStore:
    def __init__(self, chunks) -> None:
        self.chunks = [dict(chunk) for chunk in chunks]
        self.iter_calls = 0

    def iter_chunks(self):
        self.iter_calls += 1
        return [dict(row) for row in self.chunks]

    def permanent_library_ids(self):
        return sorted({str(row["library_id"]) for row in self.chunks})


def _chunk(doc_id: str, library_id: str, text: str, *, seq: int = 0) -> dict:
    return {
        "doc_id": doc_id, "version": 1, "seq": seq, "text": text,
        "metadata": {"doc_id": doc_id, "library_id": library_id},
        "filename": f"{doc_id}.md", "library_id": library_id,
    }


class _ReadStore:
    """假向量 store：按库返回预置命中；断言查询向量维度与空间一致、过滤正确。"""

    def __init__(self, space_id: str, dim: int, hits_by_lib: dict) -> None:
        self.space_id = space_id
        self.space = SimpleNamespace(dimensions=dim)
        self.embedder = _Embedder(space_id, dim)
        self.hits_by_lib = hits_by_lib
        self.searches: list[dict] = []
        self.fail = False

    def search(self, vector, k=5, filters=None):
        if len(vector) != self.space.dimensions:
            raise AssertionError(
                f"查询向量 {len(vector)} 维发给了 {self.space_id}（{self.space.dimensions} 维）")
        self.searches.append({"k": k, "filters": filters, "dim": len(vector)})
        if self.fail:
            raise RuntimeError(f"space {self.space_id} down")
        if filters is None:
            libs = list(self.hits_by_lib)
        elif "library_id" in filters:
            libs = [filters["library_id"]]
        else:
            libs = list(filters.get("library_ids") or [])
        hits = []
        for library_id in libs:
            for row in self.hits_by_lib.get(library_id, []):
                hits.append(dict(row, metadata=dict(row["metadata"])))
        hits.sort(key=lambda item: -float(item["similarity"]))
        return hits[:k]


def _hit(doc_id: str, library_id: str, similarity: float, *, seq: int = 0) -> dict:
    return {
        "id": f"{doc_id}#1:{seq}",
        "document": f"{doc_id} 正文",
        "metadata": {
            "doc_id": doc_id, "version": 1, "seq": seq,
            "library_id": library_id, "filename": f"{doc_id}.md",
        },
        "similarity": similarity,
    }


def _resolver(spaces: dict):
    def resolve(library_id):
        info = spaces.get(str(library_id))
        if info is None:
            return None
        return {"space_id": info, "provider": "fake", "model": info, "dimensions": 8,
                "status": "active"}

    return resolve


def _multi_retriever(*, store, stores: dict, spaces: dict, plans=None,
                     global_plan=None, reranker=None, rerank_enabled=None, pause_gate=None):
    plan = global_plan or _global_plan()
    return PgKnowledgeRetriever(
        store, None, None,
        plans=plans or {},
        global_plan_provider=lambda: plan,
        reranker=reranker,
        rerank_enabled=rerank_enabled,
        space_resolver=_resolver(spaces),
        vector_store_for_space=lambda space_id: stores.get(space_id),
        space_pause_gate=pause_gate,
    )


def _seed_three_libraries():
    chunks = [
        _chunk("doc_a", "lib_a", "alpha 维护手册"),
        _chunk("doc_b", "lib_b", "beta 财务日历"),
        _chunk("doc_c", "lib_c", "gamma 宠物须知"),
    ]
    store = _ChunkStore(chunks)
    spaces = {"lib_a": "vsp_a", "lib_b": "vsp_b", "lib_c": "vsp_a"}
    stores = {
        "vsp_a": _ReadStore("vsp_a", 8, {
            "lib_a": [_hit("doc_a", "lib_a", 0.9)],
            "lib_c": [_hit("doc_c", "lib_c", 0.8)],
        }),
        "vsp_b": _ReadStore("vsp_b", 16, {
            "lib_b": [_hit("doc_b", "lib_b", 0.95)],
        }),
    }
    return store, stores, spaces


# ---------------------------------------------------------------- 检索


def test_cross_space_query_fans_out_per_space_and_fuses_all_groups_by_rank():
    store, stores, spaces = _seed_three_libraries()
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces,
        global_plan=_global_plan(bm25=False, vector=True, top_k=5))

    hits = retriever.retrieve("任意查询", 5, library_ids=None)

    # 每个空间各嵌一次 query，维度互不串用（8 维 / 16 维）
    embedder_a, embedder_b = stores["vsp_a"].embedder, stores["vsp_b"].embedder
    assert embedder_a.calls == 1 and embedder_b.calls == 1
    assert stores["vsp_a"].searches[0]["dim"] == 8
    assert stores["vsp_b"].searches[0]["dim"] == 16
    # 按库过滤：vsp_a 只查它负责的两个库，vsp_b 只查 lib_b
    assert set(stores["vsp_a"].searches[0]["filters"]["library_ids"]) == {"lib_a", "lib_c"}
    assert stores["vsp_b"].searches[0]["filters"] == {"library_id": "lib_b"}

    # 各组排名列表进同一 RRF：a1/b1 都是组内第 1 → 同分且高于组内第 2 的 c1
    docs = [hit.metadata["doc_id"] for hit in hits]
    assert docs == ["doc_a", "doc_b", "doc_c"]
    k = 60
    scores = {hit.metadata["doc_id"]: score for hit, score in zip(
        hits, [1 / (k + 1), 1 / (k + 1), 1 / (k + 2)])}
    assert abs(scores["doc_a"] - 1 / (k + 1)) < 1e-9
    assert abs(scores["doc_b"] - 1 / (k + 1)) < 1e-9
    assert abs(scores["doc_c"] - 1 / (k + 2)) < 1e-9

    by_doc = {hit.metadata["doc_id"]: hit for hit in hits}
    assert by_doc["doc_a"].metadata["space_id"] == "vsp_a"
    assert by_doc["doc_c"].metadata["space_id"] == "vsp_a"
    assert by_doc["doc_b"].metadata["space_id"] == "vsp_b"
    assert by_doc["doc_a"].metadata["library_id"] == "lib_a"
    assert by_doc["doc_b"].metadata["library_id"] == "lib_b"
    assert by_doc["doc_c"].metadata["library_id"] == "lib_c"
    # BM25 关闭：向量组各自是独立排名列表，RRF 融合
    assert retriever.last_chain["fusion"]["method"] == "rrf"
    assert retriever.last_chain["legs"] == {"vector": "ok"}


def test_single_library_query_only_uses_its_effective_space():
    store, stores, spaces = _seed_three_libraries()
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces, global_plan=_global_plan(bm25=False))
    before_a = len(stores["vsp_a"].searches)

    hits = retriever.retrieve("财务", 5, library_ids=["lib_b"])

    assert len(stores["vsp_a"].searches) == before_a  # 没碰别的空间
    assert stores["vsp_b"].searches[-1]["filters"] == {"library_id": "lib_b"}
    assert [hit.metadata["doc_id"] for hit in hits] == ["doc_b"]
    assert hits[0].metadata["space_id"] == "vsp_b"
    # 单组时保持旧标签，不破坏既有观测口径
    candidates = retriever.recall("财务", 5, library_ids=["lib_b"])
    assert set(candidates[0].ranks) == {"vector"}


def test_multi_library_same_space_uses_one_search_with_library_filter():
    store, stores, spaces = _seed_three_libraries()
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces, global_plan=_global_plan(bm25=False))

    hits = retriever.retrieve("查询", 5, library_ids=["lib_a", "lib_c"])

    assert stores["vsp_a"].embedder.calls == 1
    assert stores["vsp_b"].embedder.calls == 0
    assert stores["vsp_a"].searches[-1]["filters"] == {
        "library_ids": ["lib_a", "lib_c"]}
    assert {hit.metadata["library_id"] for hit in hits} == {"lib_a", "lib_c"}
    assert {hit.metadata["space_id"] for hit in hits} == {"vsp_a"}


def test_bm25_runs_once_and_rerank_runs_once_after_cross_space_fusion():
    store, stores, spaces = _seed_three_libraries()
    calls = {"bm25": 0, "rerank": 0, "rerank_candidates": None}

    class _CountingReranker:
        available = True
        candidates = 10
        oversample = 2
        last_outcome = None

        def __call__(self, query, candidates):
            calls["rerank"] += 1
            calls["rerank_candidates"] = len(candidates)
            return list(reversed(list(candidates)))

    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces,
        global_plan=_global_plan(bm25=True, vector=True, rerank=True, top_k=3,
                     oversample=2),
        reranker=_CountingReranker(),
    )

    hits = retriever.retrieve("查询", 3, library_ids=None)

    assert calls["rerank"] == 1  # 精排只对融合后的候选做一次
    assert len(hits) == 3
    expected_group_k = min(3 * 2, SPACE_GROUP_K_CAP)
    assert stores["vsp_a"].searches[-1]["k"] == expected_group_k
    assert stores["vsp_b"].searches[-1]["k"] == expected_group_k
    # BM25 腿与空间无关，只跑一次且参与融合
    assert retriever.last_chain["legs"] == {"bm25": "ok", "vector": "ok"}
    assert "bm25" in retriever.last_chain["chain"]
    assert "vector" in retriever.last_chain["chain"]
    assert retriever.last_chain["rerank"] == "ok"


def test_query_vectors_are_cached_per_space_within_a_request():
    store, stores, spaces = _seed_three_libraries()
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces, global_plan=_global_plan(bm25=False))
    recaller = PgSpaceVectorRecaller(
        retriever._group_builder(("lib_a", "lib_b", "lib_c")))

    recaller.ranked_lists("同一次请求查询", 5)
    recaller.ranked_lists("同一次请求查询", 5)

    assert stores["vsp_a"].embedder.calls == 1
    assert stores["vsp_b"].embedder.calls == 1
    # 同一召回器换了 query：缓存键带 query，不能复用旧查询的向量
    recaller.ranked_lists("另一个查询", 5)
    assert stores["vsp_a"].embedder.calls == 2
    assert stores["vsp_b"].embedder.calls == 2
    # 另一次 retrieve 是另一次请求：重新嵌一次（每个空间仍只嵌一次）
    retriever.retrieve("另一次请求", 5)
    assert stores["vsp_a"].embedder.calls == 3
    assert stores["vsp_b"].embedder.calls == 3


def test_single_space_group_failure_is_reported_as_partial_not_success():
    store, stores, spaces = _seed_three_libraries()
    stores["vsp_b"].fail = True
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces, global_plan=_global_plan(bm25=False))

    hits = retriever.retrieve("查询", 5, library_ids=["lib_a", "lib_b"])

    # 失败组不伪装成功：腿状态为 partial（降级计数），好组结果仍可用且不串库
    assert retriever.last_chain["legs"] == {"vector": "partial"}
    assert retriever.last_chain["chain"] == "none"
    assert [hit.metadata["doc_id"] for hit in hits] == ["doc_a"]
    assert hits[0].metadata["library_id"] == "lib_a"


def test_all_vector_groups_failing_degrades_to_bm25_with_error_leg():
    store, stores, spaces = _seed_three_libraries()
    stores["vsp_a"].fail = True
    stores["vsp_b"].fail = True
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces,
        global_plan=_global_plan(bm25=True, vector=True))

    hits = retriever.retrieve("alpha 维护", 5, library_ids=["lib_a", "lib_b"])

    assert retriever.last_chain["legs"] == {"bm25": "ok", "vector": "error"}
    assert hits and all(hit.metadata["doc_id"] == "doc_a" for hit in hits)


def test_vector_unavailable_for_library_skips_only_that_group():
    store, stores, spaces = _seed_three_libraries()
    del stores["vsp_b"]  # lib_b 的空间模型不可用
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces, global_plan=_global_plan(bm25=False))

    hits = retriever.retrieve("查询", 5, library_ids=["lib_a", "lib_b"])

    assert retriever.last_chain["legs"] == {"vector": "ok"}
    assert [hit.metadata["library_id"] for hit in hits] == ["lib_a"]


# ---------------------------------------------------------------- 重建


class _WriteStore(_ReadStore):
    def __init__(self, space_id: str, dim: int) -> None:
        super().__init__(space_id, dim, {})
        self.existing: dict[str, dict] = {}
        self.upserts: list[list[str]] = []
        self.deleted: list[list[str]] = []

    def existing_map(self):
        return dict(self.existing)

    def existing_keys(self):
        return set(self.existing)

    def upsert(self, chunks, vectors):
        rows = list(chunks)
        vectors = list(vectors)
        assert len(rows) == len(vectors)
        keys = []
        for chunk, vector in zip(rows, vectors):
            if len(vector) != self.space.dimensions:
                raise AssertionError("upsert 维度与空间不一致")
            self.existing[chunk["chunk_key"]] = {
                "text": chunk["text"], "dims": len(vector)}
            keys.append(chunk["chunk_key"])
        self.upserts.append(keys)
        return len(rows)

    def delete_docs_in_space(self, doc_ids):
        self.deleted.append(list(doc_ids))
        for key in list(self.existing):
            if key.split("#")[0] in set(doc_ids):
                self.existing.pop(key, None)
        return 0


def _write_env():
    chunks = [
        _chunk("doc_a", "lib_a", "alpha 一"),
        _chunk("doc_a", "lib_a", "alpha 二", seq=1),
        _chunk("doc_b", "lib_b", "beta 一"),
        _chunk("doc_c", "lib_c", "gamma 一"),
    ]
    store = _ChunkStore(chunks)
    spaces = {"lib_a": "vsp_a", "lib_b": "vsp_b", "lib_c": "vsp_a"}
    stores = {"vsp_a": _WriteStore("vsp_a", 8), "vsp_b": _WriteStore("vsp_b", 16)}
    return store, stores, spaces


def test_full_rebuild_only_deletes_and_writes_its_own_library_in_target_space():
    store, stores, spaces = _write_env()
    # 预置所有库的向量：重建 lib_a 不得动 lib_c（同空间）或 lib_b（另一空间）
    stores["vsp_a"].upsert([
        {"chunk_key": "doc_a#1:0", "text": "alpha 一"},
        {"chunk_key": "doc_a#1:1", "text": "alpha 二"},
        {"chunk_key": "doc_c#1:0", "text": "gamma 一"},
    ], [[0.0] * 8, [0.0] * 8, [0.0] * 8])
    stores["vsp_b"].upsert([
        {"chunk_key": "doc_b#1:0", "text": "beta 一"},
    ], [[0.0] * 16])
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    report = retriever.reindex(library_ids=["lib_a"], full=True)

    assert report["space_id"] == "vsp_a"
    assert report["embedded"] == 2 and report["chunks"] == 2
    assert stores["vsp_a"].deleted == [["doc_a"]]
    assert stores["vsp_b"].deleted == []
    assert set(stores["vsp_a"].existing) == {
        "doc_a#1:0", "doc_a#1:1", "doc_c#1:0"}
    assert set(stores["vsp_b"].existing) == {"doc_b#1:0"}
    # 只把 lib_a 的 chunk 写进 vsp_a，维度 8；vsp_b 未被触碰
    rewritten = [key for batch in stores["vsp_a"].upserts[1:] for key in batch]
    assert sorted(rewritten) == ["doc_a#1:0", "doc_a#1:1"]
    assert len(stores["vsp_b"].upserts) == 1  # 只有预置的那一次


def test_global_reindex_groups_each_library_to_its_effective_space():
    store, stores, spaces = _write_env()
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    report = retriever.reindex()

    assert report["embedded"] == 4
    assert set(report["spaces"]) == {"vsp_a", "vsp_b"}
    assert set(stores["vsp_a"].existing) == {
        "doc_a#1:0", "doc_a#1:1", "doc_c#1:0"}
    assert set(stores["vsp_b"].existing) == {"doc_b#1:0"}
    assert stores["vsp_a"].embedder.dim == 8
    assert stores["vsp_b"].embedder.dim == 16


def test_reindex_rejects_space_id_not_matching_effective_space():
    store, stores, spaces = _write_env()
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    with pytest.raises(ValueError) as excinfo:
        retriever.reindex(library_ids=["lib_a"], full=True, space_id="vsp_b")
    assert str(excinfo.value) == "embedding_space_incompatible"
    assert stores["vsp_b"].deleted == []
    assert stores["vsp_b"].existing == {}


def test_reindex_skips_paused_space_without_upstream_call_or_delete():
    store, stores, spaces = _write_env()
    stores["vsp_b"].upsert([
        {"chunk_key": "doc_b#1:0", "text": "beta 一"},
    ], [[0.0] * 16])
    pause = {"code": "upstream_timeout", "label": "上游超时"}
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces,
        pause_gate=lambda sid: dict(pause) if sid == "vsp_b" else None)

    report = retriever.reindex()

    assert report["paused"] is True
    assert report["pause"]["code"] == "upstream_timeout"
    assert [item["space_id"] for item in report["paused_spaces"]] == ["vsp_b"]
    assert stores["vsp_b"].embedder.calls == 0
    assert stores["vsp_b"].existing == {"doc_b#1:0": {"text": "beta 一", "dims": 16}}
    assert stores["vsp_a"].embedder.calls >= 1

    single = retriever.reindex(library_ids=["lib_b"], full=True)
    assert single["paused"] is True
    assert stores["vsp_b"].deleted == []
    assert stores["vsp_b"].embedder.calls == 0


def test_missing_mode_only_embeds_missing_changed_or_dim_mismatched_chunks():
    store, stores, spaces = _write_env()
    chunks = store.iter_chunks()
    # 同文本同维度（已存在）、文本变化（需重嵌）、维度不符（需重嵌）
    stores["vsp_a"].upsert([
        {"chunk_key": "doc_a#1:0", "text": "alpha 一"},
        {"chunk_key": "doc_a#1:1", "text": "旧文本"},
        {"chunk_key": "doc_c#1:0", "text": "gamma 一"},
    ], [[0.0] * 8, [0.0] * 8, [0.0] * 8])
    stores["vsp_a"].existing["doc_a#1:0"]["dims"] = 8
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    report = retriever.reindex(library_ids=["lib_a"], full=False)

    assert report["existing"] == 1 and report["embedded"] == 1
    assert stores["vsp_a"].upserts[-1] == ["doc_a#1:1"]
    assert stores["vsp_a"].deleted == []

    # 维度不符：向量维度不是空间声明维度 → 也按缺失重嵌
    stores["vsp_a"].existing["doc_a#1:0"]["dims"] = 4
    report = retriever.reindex(library_ids=["lib_a"], full=False)
    assert report["embedded"] == 1
    assert stores["vsp_a"].upserts[-1] == ["doc_a#1:0"]


def test_group_candidate_k_is_capped_for_large_top_k():
    store, stores, spaces = _seed_three_libraries()
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces,
        global_plan=_global_plan(bm25=False, top_k=500))

    retriever.retrieve("查询", 500, library_ids=["lib_a", "lib_b"])

    # 行为：即使方案 top_k 很大，每组 k 也被全局上限封顶（不按 500 扫）
    assert stores["vsp_a"].searches[-1]["k"] == 100
    assert stores["vsp_b"].searches[-1]["k"] == 100
    assert SPACE_GROUP_K_CAP == 100


def test_reindex_rejects_space_id_without_library_scope():
    store, stores, spaces = _write_env()
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    with pytest.raises(ValueError) as excinfo:
        retriever.reindex(space_id="vsp_a")
    assert str(excinfo.value) == "library_ids_required_for_space_id"
    assert stores["vsp_a"].upserts == []
    assert stores["vsp_b"].upserts == []


def test_legacy_single_space_reindex_validates_space_id():
    store, stores, spaces = _write_env()
    vector_store = stores["vsp_a"]
    retriever = PgKnowledgeRetriever(
        store, vector_store, vector_store.embedder,
        global_plan_provider=lambda: _global_plan(bm25=False))

    with pytest.raises(ValueError) as excinfo:
        retriever.reindex(library_ids=["lib_a"], space_id="vsp_b")
    assert str(excinfo.value) == "embedding_space_incompatible"
    assert vector_store.upserts == []

    report = retriever.reindex(library_ids=["lib_a"], space_id="vsp_a")
    assert report["embedded"] == 2
    assert set(vector_store.existing) == {"doc_a#1:0", "doc_a#1:1"}

def test_paused_space_group_is_skipped_without_upstream_call_and_marked_partial():
    store, stores, spaces = _seed_three_libraries()
    pause = {"code": "upstream_timeout", "label": "上游超时"}
    retriever = _multi_retriever(
        store=store, stores=stores, spaces=spaces,
        global_plan=_global_plan(bm25=False),
        pause_gate=lambda sid: dict(pause) if sid == "vsp_b" else None,
    )

    hits = retriever.retrieve("查询", 5, library_ids=["lib_a", "lib_b"])

    assert stores["vsp_b"].embedder.calls == 0  # 暂停空间不再打上游
    assert retriever.last_chain["legs"] == {"vector": "partial"}
    assert [hit.metadata["doc_id"] for hit in hits] == ["doc_a"]


def test_default_plan_and_unknown_library_generation_use_global_plan_provider():
    """default 库退役后，不限定库/未知库的默认参数来自 global_plan_provider，不丢全局配置。"""
    store, stores, spaces = _seed_three_libraries()
    plan = LibraryPlan(
        library_id="", name="",
        retrieval=RetrievalPlan(bm25=True, vector=False, rerank=False, top_k=7),
        generation=GenerationPlan(system_prompt="全局模板", max_context_chars=1200),
    )
    retriever = PgKnowledgeRetriever(
        store, None, None, plans={}, global_plan_provider=lambda: plan,
        space_resolver=_resolver(spaces),
        vector_store_for_space=lambda sid: stores.get(sid))

    assert retriever.default_plan().retrieval.top_k == 7
    assert retriever.plan_for(None).generation.system_prompt == "全局模板"
    assert retriever.generation_plan("不存在的库").max_context_chars == 1200


def _invalid_request_error() -> health.LLMUpstreamError:
    request = httpx.Request("POST", "https://embedding.invalid/v1/embeddings")
    response = httpx.Response(
        400, request=request,
        json={"error": {"code": "request_invalid", "type": "invalid_request_error",
                        "message": "The parameter is invalid."}})
    info = health.classify_response(response)
    assert info.error_code == "request_invalid" and not info.pause and not info.retryable
    return health.LLMUpstreamError(
        "上游拒收", request=request, response=response,
        provider="fake", model="fake-a", info=info)


class _PoisonEmbedder(_Embedder):
    def __init__(self, model: str, dim: int, *, poison=(), batch_size: int = 1,
                 fail_all: bool = False) -> None:
        super().__init__(model, dim)
        self.poison = set(poison)
        self.batch_size = batch_size
        self.fail_all = fail_all

    def embed(self, texts):
        batch = [str(text) for text in texts]
        self.calls += 1
        self.queries.extend(batch)
        if self.fail_all or any(text in self.poison for text in batch):
            raise _invalid_request_error()
        return [[0.1] * self.dim for _ in batch]


def _poison_env(*, poison_text: str = "坏片段", batch_size: int = 1,
                fail_all: bool = False):
    chunks = [
        _chunk("doc_a", "lib_a", "好片段一"),
        _chunk("doc_a", "lib_a", poison_text, seq=1),
        _chunk("doc_c", "lib_a", "好片段二"),
    ]
    store = _ChunkStore(chunks)
    spaces = {"lib_a": "vsp_a"}
    vector_store = _WriteStore("vsp_a", 8)
    vector_store.embedder = _PoisonEmbedder(
        "vsp_a", 8, poison=(poison_text,), batch_size=batch_size,
        fail_all=fail_all)
    return store, {"vsp_a": vector_store}, spaces


def test_one_rejected_chunk_is_skipped_and_the_rest_of_the_space_keeps_embedding():
    store, stores, spaces = _poison_env()
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    report = retriever.reindex()

    assert report["embedded"] == 2
    assert report["skipped_chunks"] == 1
    assert report["spaces"]["vsp_a"]["embedded"] == 2
    assert report["spaces"]["vsp_a"]["skipped_chunks"] == 1
    assert set(stores["vsp_a"].existing) == {"doc_a#1:0", "doc_c#1:0"}


def test_rejected_chunk_inside_a_batch_is_isolated_for_library_scoped_rebuild():
    store, stores, spaces = _poison_env(batch_size=3)
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    report = retriever.reindex(library_ids=["lib_a"], full=True)

    assert report["embedded"] == 2 and report["skipped_chunks"] == 1
    assert set(stores["vsp_a"].existing) == {"doc_a#1:0", "doc_c#1:0"}
    # 确认拒收前发过探针证明服务可用，且坏片段没有被写入
    assert "坏片段" not in {item["text"] for item in stores["vsp_a"].existing.values()}
    assert EMBED_PROBE_TEXT in stores["vsp_a"].embedder.queries
    assert "坏片段" in stores["vsp_a"].embedder.queries


def test_rejection_of_everything_still_fails_the_space_without_skipping_chunks():
    store, stores, spaces = _poison_env(fail_all=True)
    retriever = _multi_retriever(store=store, stores=stores, spaces=spaces)

    with pytest.raises(RuntimeError, match="reindex_failed"):
        retriever.reindex()

    assert stores["vsp_a"].upserts == []
    assert stores["vsp_a"].existing == {}
