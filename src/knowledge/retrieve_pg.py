"""knowledge/retrieve_pg.py ——PostgreSQL 知识 chunk 的混合检索（知识域入口）。

 我是：知识域的检索器——`knowledge_documents`/`knowledge_chunks` 为正文权威，
pgvector 为向量召回；BM25 腿、向量腿、RRF、rerank 复用 `src/retrieval` 公共
内核。我不是：对话原文检索——回忆过去的对话归 `src/recall/`。

逐库方案：`knowledge.libraries.<id>.retrieval` 控制 BM25/向量开关、RRF、精排、
候选与 top-k；单库查询使用该库方案，多库/全库在方案一致时复用，否则使用
全局默认方案。逻辑库共用同一组表，不建每库 collection。
"""

from __future__ import annotations

from src.knowledge.config import (
    GenerationPlan,
    LibraryPlan,
    RetrievalPlan,
    load_library_plans,
)
from src.retrieval import bm25 as _bm25
from src.retrieval import (
    Candidate,
    RetrievalPipeline,
    RetrievalResult,
    RerankGate,
)
from src.storage.pg_vector_store import chunk_key

SOURCE_KNOWLEDGE = "knowledge"


def _knowledge_metadata(row: dict, *, space_id: str | None = None) -> dict:
    raw = dict(row.get("metadata") or {})
    original_source = str(raw.get("source") or "")
    metadata = {
        **raw,
        "doc_id": str(row["doc_id"]),
        "library_id": str(row["library_id"]),
        "filename": str(row.get("filename") or raw.get("filename") or ""),
        "chunk_index": int(row["seq"]),
        "version": int(row["version"]),
        "source": SOURCE_KNOWLEDGE,
    }
    if original_source and original_source != SOURCE_KNOWLEDGE:
        metadata.setdefault("ingest_source", original_source)
    if space_id:
        metadata["space_id"] = space_id
    return metadata


def _library_set(library_ids) -> tuple[str, ...] | None:
    """归一检索范围：None/空 = 全库；字符串 = 单库；其余 = 去重保序列表。"""
    if library_ids is None:
        return None
    if isinstance(library_ids, str):
        text = library_ids.strip()
        return (text,) if text else None
    try:
        items = tuple(dict.fromkeys(
            str(item).strip() for item in library_ids if str(item).strip()
        ))
    except TypeError:
        return None
    return items or None


class PgBM25Recaller:
    """知识 chunk 的 CJK BM25 腿（每次查询重建索引：删除/新增即时可见）。"""

    name = "bm25"

    def __init__(self, store, k1: float = _bm25.DEFAULT_K1,
                 b: float = _bm25.DEFAULT_B, *, library_ids=None,
                 space_id: str | None = None) -> None:
        self._store = store
        self._k1 = float(k1)
        self._b = float(b)
        self._library_ids = _library_set(library_ids)
        self._space_id = space_id

    def recall(self, query, k: int) -> list[dict]:
        rows = self._store.iter_chunks()
        if self._library_ids is not None:
            allowed = set(self._library_ids)
            rows = [row for row in rows if str(row["library_id"]) in allowed]
        by_key = {
            chunk_key(row["doc_id"], row["version"], row["seq"]): row for row in rows
        }
        index = _bm25.BM25Index(
            ((key, row["text"]) for key, row in by_key.items()),
            k1=self._k1, b=self._b,
        )
        return [
            {
                "id": key,
                "document": by_key[key]["text"],
                "metadata": _knowledge_metadata(
                    by_key[key], space_id=self._space_id),
                "score": float(score),
            }
            for key, score in index.search(query, k)
        ]


class PgVectorRecaller:
    """知识 chunk 的 pgvector 向量腿（query 现嵌；腿异常由上层降级）。"""

    name = "vector"

    def __init__(self, vector_store, embedder, provider=None, *,
                 library_ids=None) -> None:
        self._vector_store = vector_store
        self._embedder = embedder
        self._provider = provider
        self._library_ids = _library_set(library_ids)

    def recall(self, query, k: int) -> list[dict]:
        store = self._vector_store
        embedder = self._embedder
        if self._provider is not None:
            store = self._provider()
            embedder = getattr(store, "embedder", None) if store is not None else None
        if store is None or embedder is None:
            return []
        vectors = embedder.embed([str(query or "")])
        if not vectors:
            return []
        filters = None
        if self._library_ids is not None:
            if len(self._library_ids) == 1:
                filters = {"library_id": self._library_ids[0]}
            else:
                filters = {"library_ids": list(self._library_ids)}
        hits = store.search(vectors[0], k, filters=filters)
        out: list[dict] = []
        for hit in hits:
            metadata = _knowledge_metadata(
                {
                    "doc_id": hit["metadata"].get("doc_id"),
                    "version": hit["metadata"].get("version", 1),
                    "seq": hit["metadata"].get("seq", hit["metadata"].get("chunk_index", 0)),
                    "filename": hit["metadata"].get("filename"),
                    "library_id": hit["metadata"]["library_id"],
                    "metadata": hit["metadata"],
                },
                space_id=store.space_id,
            )
            out.append({
                **hit,
                "metadata": metadata,
                "score": float(hit.get("similarity", 0.0) or 0.0),
            })
        return out


class PgKnowledgeRetriever:
    """知识库检索器：按逐库方案执行 BM25/向量 → RRF → 可选精排。

    `retrieve(query, k=None, library_ids=None)`；`k` 缺省取方案 `top_k`，
    显式 `k` 作为上限收紧。
    """

    name = "pg_knowledge"

    def __init__(self, knowledge_store, vector_store=None, embedder=None, *,
                 plans: dict[str, LibraryPlan] | None = None,
                 plan_provider=None, reranker=None, vector_store_provider=None,
                 rerank_enabled=None, embedding_pause_gate=None,
                 embedder_enabled=None) -> None:
        self._store = knowledge_store
        self._vector_store = vector_store
        self._embedder = embedder
        self._vector_store_provider = vector_store_provider
        self._plans = dict(plans or {})
        self._plan_provider = plan_provider
        self._base_reranker = reranker
        self._rerank_enabled = rerank_enabled
        # 向量空间暂停闸（() -> 暂停描述 | None；装配根注入）：暂停期间上传钩子、
        # 启动补嵌与逐库重建一律不向上游发请求，返回 paused 报告由调用方落作业状态。
        self._embedding_pause_gate = embedding_pause_gate
        # 启停闸（(provider, model) -> bool；装配根注入）：补嵌批次间复查，
        # 模型在途被停用即停手，不再向上游发请求。
        self._embedder_enabled = embedder_enabled
        self._last_pipeline: RetrievalPipeline | None = None
        self._last_plan: LibraryPlan | None = None
        self._default_pipeline = self._build_pipeline(
            self.default_plan(), None)

    # -------------------------------------------------------------- 方案解析

    def plans(self) -> dict[str, LibraryPlan]:
        """当前生效方案（构造注入优先；provider 在场时按其结果刷新）。"""
        if self._plan_provider is not None:
            try:
                loaded = self._plan_provider()
                if isinstance(loaded, dict) and loaded:
                    self._plans = dict(loaded)
            except Exception:  # noqa: BLE001 — 方案装载失败沿用上轮快照
                pass
        if not self._plans:
            self._plans = {plan.library_id: plan for plan in load_library_plans().values()}
        return self._plans

    def default_plan(self) -> LibraryPlan:
        plans = self.plans()
        return plans.get("default") or LibraryPlan(
            library_id="default", name="默认知识库",
            retrieval=RetrievalPlan(), generation=GenerationPlan(),
        )

    def generation_plan(self, library_id: str | None) -> GenerationPlan:
        plans = self.plans()
        key = str(library_id or "").strip() or "default"
        plan = plans.get(key) or plans.get("default")
        return plan.generation if plan is not None else GenerationPlan()

    def plan_for(self, library_ids=None) -> LibraryPlan:
        """选择本次查询方案：单库用该库；多库一致时复用；否则全局默认。"""
        ids = _library_set(library_ids)
        plans = self.plans()
        default = self.default_plan()
        if not ids:
            return default
        if len(ids) == 1:
            return plans.get(ids[0], default)
        selected = [plans.get(item, default) for item in ids]
        first = selected[0]
        if all(item.retrieval == first.retrieval for item in selected[1:]):
            return first
        return default

    # -------------------------------------------------------------- 索引维护

    @property
    def legs(self) -> dict:
        pipeline = self._last_pipeline or self._default_pipeline
        return dict(pipeline.legs)

    def _active_vector(self):
        """当前有效 (vector_store, embedder)：provider 在场时每次动态取（模型停用/
        空间不可用 = (None, None)，绝不回退到构造期旧 store/embedder）；否则沿用
        构造注入的固定组合（测试/无管理面场景）。"""
        if self._vector_store_provider is not None:
            try:
                store = self._vector_store_provider()
            except Exception:  # noqa: BLE001 — 空间装配失败 = 不可用（降级关键词）
                store = None
            embedder = getattr(store, "embedder", None) if store is not None else None
            return store, embedder
        return self._vector_store, self._embedder

    def set_embedder(self, client) -> None:
        """embedding 热载换入/停用缝：更新构造期 embedder，丢弃旧向量 store 引用并
        按当前有效空间重建默认管线（停用 = None → 状态面与检索即时不可用）。"""
        self._embedder = client
        if self._vector_store_provider is not None:
            self._vector_store = None
        self._last_pipeline = None
        self._default_pipeline = self._build_pipeline(self.default_plan(), None)

    @property
    def space_id(self) -> str | None:
        store, _embedder = self._active_vector()
        return store.space_id if store is not None else None

    def space_info(self) -> dict | None:
        """当前有效空间的描述（A9a 库响应里的 ``embedding`` 显示块用）。

        空间未就绪/模型停用/读取失败返回 ``None``——库详情按「向量空间不可用」显示，
        不阻断库元信息读取。
        """
        store, _embedder = self._active_vector()
        if store is None:
            return None
        try:
            return dict(store.space_info() or {})
        except Exception:  # noqa: BLE001 — 读空间失败 = 不可用
            return None

    @property
    def knowledge_store(self):
        """检索所用的 PGKnowledgeStore（授权目录与 knowledge_read 续读共用）。"""
        return self._store

    def index(self) -> dict:
        return self.reindex()

    def reindex(self, *, library_ids=None, full: bool = False) -> dict:
        """当前 ready chunk → 向量空间（增量：只 embedding 新 chunk_key）。

        ``library_ids`` 在场 = 只处理这些库的切片（A9a 逐库重建：重建一个库
        不动其他库的向量）；缺省 = 全量，行为与 A1 后逐字一致。
        ``full=True`` = 先删这些文档在当前空间的向量再重嵌（``mode=full``）。

        当前空间处于「已暂停」时直接返回 ``{"paused": True, "pause": {...}}`` 且
        不发任何 embedding 请求（不删向量、不写库）：暂停语义是「停手等人工检测」，
        后台路径（启动补嵌、上传钩子、逐库重建）都必须尊重它。
        """
        pause = None
        if self._embedding_pause_gate is not None:
            try:
                pause = self._embedding_pause_gate()
            except Exception:  # noqa: BLE001 — 暂停状态读失败不冒充已暂停（照常补嵌）
                pause = None
        if pause is not None:
            return {"chunks": 0, "existing": 0, "embedded": 0, "space_id": None,
                    "paused": True, "pause": dict(pause)}
        ids = _library_set(library_ids)
        rows = self._store.iter_chunks()
        if ids is not None:
            allowed = set(ids)
            rows = [row for row in rows if str(row["library_id"]) in allowed]
        vector_store, embedder = self._active_vector()
        report = {
            "chunks": len(rows),
            "existing": 0,
            "embedded": 0,
            "space_id": vector_store.space_id if vector_store else None,
        }
        if vector_store is None or embedder is None or not rows:
            return report
        if full:
            for doc_id in dict.fromkeys(str(row["doc_id"]) for row in rows):
                vector_store.delete_doc(doc_id)
        existing = vector_store.existing_keys()
        missing = [
            row for row in rows
            if chunk_key(row["doc_id"], row["version"], row["seq"]) not in existing
        ]
        report["existing"] = len(rows) - len(missing)
        if not missing:
            return report
        batch_size = max(1, int(getattr(embedder, "batch_size", 1) or 1))
        space_id = vector_store.space_id
        embedded = 0
        gate = self._embedder_enabled
        gate_provider = str(getattr(getattr(vector_store, "space", None), "provider", "") or "unknown")
        gate_model = str(getattr(getattr(vector_store, "space", None), "model", "") or "")
        for start in range(0, len(missing), batch_size):
            if callable(gate):
                try:
                    allowed = bool(gate(gate_provider, gate_model))
                except Exception:  # noqa: BLE001 — 判定失败按不可用（失败关闭）
                    allowed = False
                if not allowed:
                    report["stopped"] = "embedder_unavailable"
                    break
            batch = missing[start:start + batch_size]
            vectors = embedder.embed([row["text"] for row in batch])
            chunks = [
                {
                    "chunk_key": chunk_key(row["doc_id"], row["version"], row["seq"]),
                    "doc_id": row["doc_id"],
                    "version": row["version"],
                    "seq": row["seq"],
                    "text": row["text"],
                    "metadata": _knowledge_metadata(row, space_id=space_id),
                }
                for row in batch
            ]
            embedded += vector_store.upsert(chunks, vectors)
        report["embedded"] = embedded
        return report

    # -------------------------------------------------------------- 检索面

    def _build_pipeline(self, plan: LibraryPlan,
                        library_ids) -> RetrievalPipeline:
        recallers = []
        vector_store, embedder = self._active_vector()
        space_id = vector_store.space_id if vector_store is not None else None
        if plan.retrieval.bm25:
            recallers.append(PgBM25Recaller(
                self._store, plan.retrieval.bm25_k1, plan.retrieval.bm25_b,
                library_ids=library_ids, space_id=space_id,
            ))
        # 向量腿只在当前有效空间与 embedder 都在场时装配（模型停用/无 active 空间 =
        # 不装配，状态面按活状态报告不可用，绝不回退构造期旧 embedder）。
        vector_ready = vector_store is not None and embedder is not None
        if plan.retrieval.vector and vector_ready:
            recallers.append(PgVectorRecaller(
                vector_store, embedder,
                provider=self._vector_store_provider,
                library_ids=library_ids,
            ))
        reranker = None
        if self._base_reranker is not None:
            def _enabled(plan=plan) -> bool:
                if not plan.retrieval.rerank:
                    return False
                if self._rerank_enabled is not None:
                    return bool(self._rerank_enabled())
                return True
            reranker = RerankGate(self._base_reranker, _enabled)
        return RetrievalPipeline(
            recallers, rrf_k=plan.retrieval.rrf_k, reranker=reranker)

    def _effective_k(self, plan: LibraryPlan, k) -> int:
        top_k = max(1, int(plan.retrieval.top_k or 5))
        if k is None:
            return top_k
        try:
            return max(1, min(int(k), top_k))
        except (TypeError, ValueError):
            return top_k

    def retrieve(self, query, k: int | None = None,
                 library_ids=None) -> RetrievalResult:
        ids = _library_set(library_ids)
        plan = self.plan_for(ids)
        pipeline = self._build_pipeline(plan, ids)
        result = pipeline.retrieve(str(query or ""), self._effective_k(plan, k))
        self._last_pipeline = pipeline
        self._last_plan = plan
        result.chain.update(
            library_ids=list(ids) if ids else "all",
            library_plan=plan.library_id,
            top_k=plan.retrieval.top_k,
        )
        return result

    def recall(self, query, k: int | None = None, library_ids=None) -> list[Candidate]:
        ids = _library_set(library_ids)
        plan = self.plan_for(ids)
        pipeline = self._build_pipeline(plan, ids)
        candidates = pipeline.recall(str(query or ""), self._effective_k(plan, k))
        self._last_pipeline = pipeline
        self._last_plan = plan
        return candidates

    def retrieval_status(self) -> dict:
        pipeline = self._last_pipeline or self._default_pipeline
        status = pipeline.status()
        plan = self._last_plan or self.default_plan()
        # 读活状态：按当前有效空间与 embedder 判定（停用后立即不可用，不报旧可用）。
        vector_store, embedder = self._active_vector()
        embedding_available = vector_store is not None and embedder is not None
        status.update(
            plan=plan.library_id,
            top_k=plan.retrieval.top_k,
            bm25=plan.retrieval.bm25,
            vector=plan.retrieval.vector,
            rerank_enabled=plan.retrieval.rerank,
            # 首次安装缺向量模型：BM25 照常可用，向量腿显式标注不可用，
            # 管理面据此显示「知识检索为关键词模式」而不是静默降级。
            embedding_configured=embedding_available,
            vector_search="ready" if embedding_available else "unavailable",
        )
        if not embedding_available:
            status["embedding_reason"] = "向量模型未配置或已停用（知识库检索降级为关键词）"
        return status

    @property
    def last_chain(self) -> dict:
        pipeline = self._last_pipeline or self._default_pipeline
        return pipeline.last_chain

    @property
    def last_timings(self) -> dict:
        pipeline = self._last_pipeline or self._default_pipeline
        return pipeline.last_timings

    def observation(self) -> dict:
        pipeline = self._last_pipeline or self._default_pipeline
        return pipeline.observation()
