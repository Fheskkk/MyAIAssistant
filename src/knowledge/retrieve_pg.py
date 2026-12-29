"""knowledge/retrieve_pg.py ——PostgreSQL 知识 chunk 的混合检索（知识域入口）。

 我是：知识域的检索器——`knowledge_documents`/`knowledge_chunks` 为正文权威，
pgvector 为向量召回；BM25 腿、向量腿、RRF、rerank 复用 `src/retrieval` 公共
内核。我不是：对话原文检索——回忆过去的对话归 `src/recall/`。

逐库方案：`knowledge.libraries.<id>.retrieval` 控制 BM25/向量开关、RRF、精排、
候选与 top-k；单库查询使用该库方案，多库/全库在方案一致时复用，否则使用
全局默认方案。逻辑库共用同一组表，不建每库 collection。
"""

from __future__ import annotations

from loguru import logger

from src.knowledge.config import (
    GenerationPlan,
    LibraryPlan,
    RetrievalPlan,
    load_global_plan,
    load_library_plans,
)
from src.llm.embedding import EmbeddingDimensionError, EmbeddingResponseError
from src.llm.health import is_channel_error, is_channel_pause_error, is_retryable_failure
from src.retrieval import bm25 as _bm25
from src.retrieval import (
    Candidate,
    RetrievalPipeline,
    RetrievalResult,
    RerankGate,
)
from src.storage.pg_vector_store import chunk_key

SOURCE_KNOWLEDGE = "knowledge"
# 多空间检索时每组最多取多少候选（防止「库多 + 模型多」时每组候选爆炸；
# 仍由方案 top_k / rerank_oversample 收紧，上限只封顶）。
SPACE_GROUP_K_CAP = 100
# 已暂停空间的检索跳过告警去重：同一空间进程内只提示一次，避免每次检索刷屏
_PAUSED_SPACE_WARNED: set[str] = set()
# 确定性拒收后用来确认服务本身接受请求的无害探针文本（对话索引器同款）
EMBED_PROBE_TEXT = "这是一条用于确认向量服务可用的探针文本。"


def _embed_rejection_reason(exc: BaseException) -> str | None:
    """确定性拒收（同一片段重试不会变好）→ 原因码；其余失败 → None（中止本空间，下次再试）。"""
    if isinstance(exc, EmbeddingResponseError):
        return exc.code
    if isinstance(exc, EmbeddingDimensionError):
        return "embedding_dimension_mismatch"
    if is_channel_error(exc) and not is_channel_pause_error(exc) \
            and not is_retryable_failure(exc):
        return str(getattr(exc, "error_code", "") or "upstream_http_error")
    return None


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
                 space_id: str | None = None, space_resolver=None) -> None:
        self._store = store
        self._k1 = float(k1)
        self._b = float(b)
        self._library_ids = _library_set(library_ids)
        self._space_id = space_id
        # 多空间检索：每条命中按所属库的有效空间标注 metadata.space_id
        self._space_resolver = space_resolver if callable(space_resolver) else None

    def _space_for(self, library_id: str) -> str | None:
        if self._space_resolver is None:
            return self._space_id
        try:
            info = self._space_resolver(str(library_id or ""))
        except Exception:  # noqa: BLE001 — 标注失败不影响关键词命中
            return None
        if isinstance(info, dict):
            return str(info.get("space_id")) if info.get("space_id") else None
        return str(info) if info else None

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
        space_cache: dict[str, str | None] = {}
        out: list[dict] = []
        for key, score in index.search(query, k):
            row = by_key[key]
            if self._space_resolver is not None:
                library = str(row["library_id"])
                if library not in space_cache:
                    space_cache[library] = self._space_for(library)
                space = space_cache[library]
            else:
                space = self._space_id
            out.append({
                "id": key,
                "document": row["text"],
                "metadata": _knowledge_metadata(row, space_id=space),
                "score": float(score),
            })
        return out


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


class PgSpaceVectorRecaller:
    """多空间向量腿（逐库 embedding）：按有效空间分组、各组独立召回并按排名融合。

    每组用该空间自己的 embedder 各嵌一次 query（同一次请求内按 space_id 缓存
    query 向量，避免重复请求上游），SQL 恒带 ``v.space_id = ?`` 且按该组的
    库集合过滤——不同维度/不同模型的向量绝不混查。各组返回独立的排名列表
    （``ranked_lists``），由 :class:`RetrievalPipeline` 与 BM25 一起做 RRF。
    单组失败不伪装成功：部分组失败时 ``last_state='partial'``，全部失败为
    ``'error'``（其余腿照常降级返回）。
    """

    name = "vector"

    def __init__(self, group_builder, *, library_ids=None) -> None:
        self._group_builder = group_builder
        self._library_ids = _library_set(library_ids)
        # 同一次请求内按 (space_id, query) 缓存查询向量：空间不同必须各嵌一次，
        # 同一空间换了 query 也不能复用旧向量
        self._query_vectors: dict[tuple[str, str], list[float]] = {}
        self.last_state = "ok"

    @staticmethod
    def _filters(library_ids):
        if library_ids is None:
            return None
        ids = tuple(library_ids)
        if not ids:
            return {"library_ids": []}
        if len(ids) == 1:
            return {"library_id": ids[0]}
        return {"library_ids": list(ids)}

    def recall(self, query, k: int) -> list[dict]:
        """兼容直调：把各组命中按原始分合并（检索管线走 ranked_lists）。"""
        lists = self.ranked_lists(query, k)
        hits = [hit for _label, group in lists for hit in group]
        hits.sort(key=lambda item: float(item.get("score", 0.0) or 0.0), reverse=True)
        return hits

    def ranked_lists(self, query, k: int) -> list[tuple[str, list[dict]]]:
        self.last_state = "ok"
        groups = [group for group in (self._group_builder() or []) if group]
        if not groups:
            return []
        attempts = 0
        failed = 0
        out: list[tuple[str, list[dict]]] = []
        single = len(groups) == 1
        for group in groups:
            store = group.get("store")
            embedder = group.get("embedder")
            space_id = str(group.get("space_id") or "")
            if store is None or embedder is None:
                continue  # 空间/模型不可用 = 该组向量腿缺席（同旧 provider=None 口径）
            attempts += 1
            if group.get("paused") is not None:
                # 该空间处于「已暂停」：不向上游发查询 embedding 请求，按失败组记
                failed += 1
                if space_id not in _PAUSED_SPACE_WARNED:
                    _PAUSED_SPACE_WARNED.add(space_id)
                    logger.warning("向量空间 {} 已暂停，跳过该组向量检索", space_id)
                else:
                    logger.debug("向量空间 {} 已暂停，跳过该组向量检索", space_id)
                continue
            try:
                query_text = str(query or "")
                cache_key = (space_id, query_text)
                vector = self._query_vectors.get(cache_key)
                if vector is None:
                    vectors = embedder.embed([query_text])
                    if not vectors:
                        continue
                    vector = vectors[0]
                    self._query_vectors[cache_key] = vector
                if group.get("library_ids") is not None:
                    libs = tuple(group.get("library_ids") or ())
                else:
                    libs = self._library_ids
                filters = self._filters(libs)
                if filters is not None and "library_ids" in filters \
                        and not filters["library_ids"]:
                    continue  # 空库集合不得退化为全库查询
                group_k = max(1, min(int(k or 5), SPACE_GROUP_K_CAP))
                hits = store.search(vector, group_k, filters=filters)
            except Exception as exc:  # noqa: BLE001 — 单组失败其余组继续
                failed += 1
                logger.warning("向量空间 {} 检索失败（其余空间继续）：{}", space_id, exc)
                continue
            items: list[dict] = []
            resolved_space = str(getattr(store, "space_id", None) or space_id)
            for hit in hits:
                metadata = _knowledge_metadata(
                    {
                        "doc_id": hit["metadata"].get("doc_id"),
                        "version": hit["metadata"].get("version", 1),
                        "seq": hit["metadata"].get(
                            "seq", hit["metadata"].get("chunk_index", 0)),
                        "filename": hit["metadata"].get("filename"),
                        "library_id": hit["metadata"]["library_id"],
                        "metadata": hit["metadata"],
                    },
                    space_id=resolved_space,
                )
                items.append({
                    **hit,
                    "metadata": metadata,
                    "score": float(hit.get("similarity", 0.0) or 0.0),
                })
            if items:
                label = "vector" if single else f"vector:{space_id}"
                out.append((label, items))
        if failed:
            self.last_state = "partial" if attempts > failed else "error"
            if self.last_state == "error":
                raise RuntimeError("vector_search_failed")
        return out


class PgKnowledgeRetriever:
    """知识库检索器：按逐库方案执行 BM25/向量 → RRF → 可选精排。

    `retrieve(query, k=None, library_ids=None)`；`k` 缺省取方案 `top_k`，
    显式 `k` 作为上限收紧。
    """

    name = "pg_knowledge"

    def __init__(self, knowledge_store, vector_store=None, embedder=None, *,
                 plans: dict[str, LibraryPlan] | None = None,
                 plan_provider=None, global_plan_provider=None,
                 reranker=None, vector_store_provider=None,
                 rerank_enabled=None, embedding_pause_gate=None,
                 space_resolver=None, vector_store_for_space=None,
                 space_pause_gate=None, embedder_enabled=None) -> None:
        self._store = knowledge_store
        self._vector_store = vector_store
        self._embedder = embedder
        self._vector_store_provider = vector_store_provider
        self._plans = dict(plans or {})
        self._plan_provider = plan_provider
        # 全局默认检索/生成方案（() -> LibraryPlan；default 库已退役，不再有库实体
        # 承载全局参数，由这里提供「不限定库」时的默认方案）。
        self._global_plan_provider = global_plan_provider
        self._base_reranker = reranker
        self._rerank_enabled = rerank_enabled
        # 向量空间暂停闸（() -> 暂停描述 | None；装配根注入）：暂停期间上传钩子、
        # 启动补嵌与逐库重建一律不向上游发请求，返回 paused 报告由调用方落作业状态。
        self._embedding_pause_gate = embedding_pause_gate
        # 启停闸（(provider, model) -> bool；装配根注入）：补嵌批次间复查，
        # 模型在途被停用即停手，不再向上游发请求。
        self._embedder_enabled = embedder_enabled
        # 逐库 embedding（装配根注入）：space_resolver(library_id) -> 有效空间 dict |
        # None；vector_store_for_space(space_id) -> PgVectorStore | None（带缓存）。
        self._space_resolver = space_resolver if callable(space_resolver) else None
        self._vector_store_for_space = (
            vector_store_for_space if callable(vector_store_for_space) else None)
        self._space_pause_gate = space_pause_gate if callable(space_pause_gate) else None
        self._multi_space = bool(
            self._space_resolver is not None and self._vector_store_for_space is not None)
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
        provider = self._global_plan_provider or load_global_plan
        try:
            plan = provider()
        except Exception:  # noqa: BLE001 — 全局方案装载失败回落出厂默认
            plan = None
        if isinstance(plan, LibraryPlan):
            return plan
        return LibraryPlan(
            library_id="", name="",
            retrieval=RetrievalPlan(), generation=GenerationPlan(),
        )

    def generation_plan(self, library_id: str | None) -> GenerationPlan:
        plans = self.plans()
        key = str(library_id or "").strip()
        plan = plans.get(key) if key and key != "default" else None
        return plan.generation if plan is not None else self.default_plan().generation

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

    def _embedder_allowed(self, provider, model) -> bool:
        """当前启停闸是否允许该 provider/model 调用 embedding（失败关闭）。"""
        gate = self._embedder_enabled
        if gate is None:
            return True
        try:
            return bool(gate(str(provider or ""), str(model or "")))
        except Exception:  # noqa: BLE001 — 判定失败按不可用（不发请求）
            return False

    @staticmethod
    def _space_identity(store) -> tuple[str, str]:
        space = getattr(store, "space", None)
        return (
            str(getattr(space, "provider", "") or ""),
            str(getattr(space, "model", "") or ""),
        )

    def _active_vector(self):
        """当前有效 (vector_store, embedder)：provider 在场时每次动态取（模型停用/
        空间不可用 = (None, None)，绝不回退到构造期旧 store/embedder）；逐库装配
        无 provider 时取全局默认向量空间的 store；否则沿用构造注入的固定组合。"""
        if self._vector_store_provider is not None:
            try:
                store = self._vector_store_provider()
            except Exception:  # noqa: BLE001 — 空间装配失败 = 不可用（降级关键词）
                store = None
            embedder = getattr(store, "embedder", None) if store is not None else None
            return store, embedder
        if self._multi_space:
            try:
                info = self._space_resolver("")
            except Exception:  # noqa: BLE001 — 解析失败按不可用
                info = None
            sid = str(info["space_id"]) if isinstance(info, dict) and info.get("space_id") else None
            if sid:
                try:
                    store = self._vector_store_for_space(sid)
                except Exception:  # noqa: BLE001
                    store = None
                if store is not None:
                    provider, model = self._space_identity(store)
                    if self._embedder_allowed(provider, model):
                        return store, getattr(store, "embedder", None)
            return None, None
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

    def _library_space_id(self, library_id: str) -> str | None:
        if self._space_resolver is None:
            return None
        try:
            info = self._space_resolver(str(library_id or ""))
        except Exception as exc:  # noqa: BLE001 — 单库解析失败按无空间（跳过该库）
            logger.warning("有效向量空间解析失败（{}）：{}", library_id, exc)
            return None
        if isinstance(info, dict):
            return str(info["space_id"]) if info.get("space_id") else None
        return str(info) if info else None

    def _all_library_ids(self) -> list[str]:
        getter = getattr(self._store, "permanent_library_ids", None)
        if callable(getter):
            try:
                return [str(item) for item in (getter() or []) if str(item)]
            except Exception as exc:  # noqa: BLE001 — 回退扫描 chunk 的库标识
                logger.warning("全库清单读取失败（回退扫描切片）：{}", exc)
        try:
            rows = self._store.iter_chunks()
        except Exception:
            return []
        return sorted({
            str(row.get("library_id") or "").strip()
            for row in rows
            if str(row.get("library_id") or "").strip()
        })

    def _group_builder(self, ids):
        """构造多空间向量腿的分组器（惰性解析，异常交给检索管线降级）。"""
        def build():
            library_ids = list(ids) if ids is not None else self._all_library_ids()
            by_space: dict[str, list[str]] = {}
            for library_id in library_ids:
                sid = self._library_space_id(library_id)
                if not sid:
                    continue  # 库没有可用有效空间：该库不做向量腿（BM25 照常）
                by_space.setdefault(sid, []).append(library_id)
            groups = []
            for sid, libs in by_space.items():
                store = self._vector_store_for_space(sid)
                if store is None:
                    continue
                embedder = getattr(store, "embedder", None)
                if embedder is None:
                    continue
                provider_name, model_name = self._space_identity(store)
                if not self._embedder_allowed(provider_name, model_name):
                    continue  # 该空间模型已停用：不装配该组（不发上游请求）
                groups.append({
                    "space_id": sid, "store": store, "embedder": embedder,
                    "library_ids": list(libs),
                    "paused": self._pause_for_space(sid),
                })
            return groups
        return build

    def _pause_for_space(self, space_id: str):
        if self._space_pause_gate is not None:
            try:
                return self._space_pause_gate(space_id)
            except Exception:  # noqa: BLE001 — 暂停读失败不冒充已暂停
                return None
        if self._embedding_pause_gate is not None:
            try:
                return self._embedding_pause_gate()
            except Exception:  # noqa: BLE001
                return None
        return None

    @staticmethod
    def _delete_docs_in_space(store, doc_ids) -> None:
        bulk = getattr(store, "delete_docs_in_space", None)
        if callable(bulk):
            bulk(list(doc_ids))
            return
        single = getattr(store, "delete_doc_in_space", None)
        if callable(single):
            for doc_id in doc_ids:
                single(doc_id)
            return
        # 仅旧测试替身会走到这里（真实 PgVectorStore 有空间限定删除面）
        for doc_id in doc_ids:
            store.delete_doc(doc_id)

    @staticmethod
    def _missing_rows(store, rows) -> tuple[list[dict], int]:
        """目标空间缺失/文本变化/维度不符的 chunk 行 + 已存在数。"""
        dims = None
        try:
            dims = int(getattr(getattr(store, "space", None), "dimensions", 0) or 0) or None
        except Exception:
            dims = None
        info_fn = getattr(store, "existing_map", None)
        if callable(info_fn):
            try:
                existing_map = info_fn()
            except Exception:
                existing_map = None
            if isinstance(existing_map, dict):
                missing = []
                for row in rows:
                    key = chunk_key(row["doc_id"], row["version"], row["seq"])
                    item = existing_map.get(key)
                    if item is None or item.get("text") != str(row["text"]) or (
                            dims is not None and item.get("dims") is not None
                            and int(item.get("dims")) != dims):
                        missing.append(row)
                return missing, len(rows) - len(missing)
        existing = store.existing_keys()
        missing = [
            row for row in rows
            if chunk_key(row["doc_id"], row["version"], row["seq"]) not in existing
        ]
        return missing, len(rows) - len(missing)

    def reindex(self, *, library_ids=None, full: bool = False,
                space_id: str | None = None) -> dict:
        """ready chunk → 各库的有效向量空间（逐库 embedding，增量/全量）。

        ``library_ids`` 在场 = 只处理这些库；``space_id`` 在场 = 只写该空间（逐库
        重建作业传入目标空间，会校验与有效空间一致）；缺省 = 全量，按库的有效
        空间分组写入（未绑定库进默认空间）。
        ``full=True`` = **只**删除这些文档在目标空间的向量后重嵌（空间限定，
        绝不跨空间误删其他模型/库的向量）。

        目标空间处于「已暂停」时跳过该空间且不发 embedding 请求（全部目标空间
        都暂停时返回 ``{"paused": True, "pause": {...}}``，不写库不删向量）。
        """
        if self._multi_space:
            return self._reindex_multi(
                library_ids=library_ids, full=full, space_id=space_id)
        # 旧单空间装配（未注入逐库解析器）：行为与改造前一致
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
        target_space = str(space_id).strip() if space_id not in (None, "") else None
        if target_space is not None and (
                vector_store is None or str(vector_store.space_id) != target_space):
            # 旧单空间装配：space_id 不能指向别的空间（不忽略调用方约束）
            raise ValueError("embedding_space_incompatible")
        report = {
            "chunks": len(rows),
            "existing": 0,
            "embedded": 0,
            "space_id": vector_store.space_id if vector_store else None,
        }
        if vector_store is None or embedder is None or not rows:
            return report
        if full:
            self._delete_docs_in_space(
                vector_store, list(dict.fromkeys(str(row["doc_id"]) for row in rows)))
            missing = list(rows)
            existing_count = 0
        else:
            missing, existing_count = self._missing_rows(vector_store, rows)
        report["existing"] = existing_count
        if not missing:
            return report
        batch_size = max(1, int(getattr(embedder, "batch_size", 1) or 1))
        embedded = 0
        skipped = 0
        gate_provider = str(getattr(getattr(vector_store, "space", None), "provider", "") or "unknown")
        gate_model = str(getattr(getattr(vector_store, "space", None), "model", "") or "")
        for start in range(0, len(missing), batch_size):
            if not self._embedder_allowed(gate_provider, gate_model):
                report["stopped"] = "embedder_unavailable"
                break
            batch = missing[start:start + batch_size]
            state = {"proven": False, "skipped": 0}
            embedded += self._embed_batch_isolated(vector_store, embedder, batch, state)
            skipped += state["skipped"]
        report["embedded"] = embedded
        if skipped:
            report["skipped_chunks"] = skipped
        return report

    def _embed_rows(self, store, embedder, rows: list[dict]) -> int:
        """一批 chunk 取向量并写入目标空间。"""
        vectors = embedder.embed([row["text"] for row in rows])
        if len(vectors) != len(rows):
            raise ValueError("embedding_count_mismatch")
        chunks = [
            {
                "chunk_key": chunk_key(row["doc_id"], row["version"], row["seq"]),
                "doc_id": row["doc_id"],
                "version": row["version"],
                "seq": row["seq"],
                "text": row["text"],
                "metadata": _knowledge_metadata(row, space_id=store.space_id),
            }
            for row in rows
        ]
        return store.upsert(chunks, vectors)

    def _probe_embed_service(self, embedder, reason: str) -> None:
        """确认服务本身接受请求：探针失败按系统性故障中止本空间，不把片段当坏片段跳过。"""
        try:
            vectors = embedder.embed([EMBED_PROBE_TEXT])
        except Exception as exc:  # noqa: BLE001 — 探针失败 = 无法证明服务可用
            logger.warning(
                "知识片段补嵌被确定性拒收（{}），探针请求也失败（{}）：按服务整体不可用处理，下次重试",
                reason, type(exc).__name__)
            raise
        if not vectors or not vectors[0]:
            raise RuntimeError("embedding_probe_empty")

    def _embed_batch_isolated(self, store, embedder, rows: list[dict],
                              state: dict) -> int:
        """给一批 chunk 取向量：确定性拒收先验证服务可用，再二分隔离坏片段并跳过；其余照常写入。"""
        try:
            written = self._embed_rows(store, embedder, rows)
        except Exception as exc:  # noqa: BLE001 — 分类决定跳过还是中止本空间
            reason = _embed_rejection_reason(exc)
            if reason is None:
                raise
            if not state["proven"]:
                self._probe_embed_service(embedder, reason)
                state["proven"] = True
            if len(rows) > 1:
                middle = len(rows) // 2
                return (self._embed_batch_isolated(store, embedder, rows[:middle], state)
                        + self._embed_batch_isolated(store, embedder, rows[middle:], state))
            row = rows[0]
            state["skipped"] += 1
            logger.warning(
                "知识片段被 embedding 服务拒收，已跳过（不中止本空间）：doc_id={} version={} seq={} 原因={} 长度={}",
                row.get("doc_id"), row.get("version"), row.get("seq"), reason,
                len(str(row.get("text") or "")))
            return 0
        state["proven"] = True
        return written

    def _reindex_multi(self, *, library_ids=None, full: bool = False,
                       space_id: str | None = None) -> dict:
        ids = _library_set(library_ids)
        if space_id not in (None, "") and ids is None:
            # 指定目标空间时必须明确库范围：否则无法按有效空间校验，可能把其他
            # 空间的库写进目标空间
            raise ValueError("library_ids_required_for_space_id")
        rows = self._store.iter_chunks()
        if ids is not None:
            allowed = set(ids)
            rows = [row for row in rows if str(row["library_id"]) in allowed]
        strict = ids is not None or space_id is not None
        groups: dict[str, list[dict]] = {}
        if space_id is not None and str(space_id).strip():
            target_sid = str(space_id).strip()
            if ids is not None:
                for library_id in ids:
                    effective = self._library_space_id(library_id)
                    if not effective or effective != target_sid:
                        raise ValueError("embedding_space_incompatible")
            if rows:
                groups[target_sid] = list(rows)
        else:
            space_cache: dict[str, str | None] = {}
            for row in rows:
                library = str(row.get("library_id") or "").strip()
                if not library:
                    continue
                if library not in space_cache:
                    space_cache[library] = self._library_space_id(library)
                sid = space_cache[library]
                if not sid:
                    continue
                groups.setdefault(sid, []).append(row)
        explicit_target = str(space_id).strip() if space_id not in (None, "") else None
        report = {
            "chunks": len(rows),
            "existing": 0,
            "embedded": 0,
            "space_id": explicit_target or (
                next(iter(groups)) if len(groups) == 1 else None),
            "spaces": {},
        }
        if not groups:
            return report
        paused: list[dict] = []
        total_existing = 0
        total_embedded = 0
        total_skipped = 0
        errors: dict[str, str] = {}
        for sid, group_rows in groups.items():
            pause = self._pause_for_space(sid)
            if pause is not None:
                paused.append({"space_id": sid, "pause": dict(pause)})
                continue
            try:
                store = self._vector_store_for_space(sid)
                if store is None:
                    raise RuntimeError("embedder_unavailable")
                embedder = getattr(store, "embedder", None)
                if embedder is None:
                    raise RuntimeError("embedder_unavailable")
                if full:
                    doc_ids = list(dict.fromkeys(
                        str(row["doc_id"]) for row in group_rows))
                    self._delete_docs_in_space(store, doc_ids)
                    missing = list(group_rows)
                    existing_count = 0
                else:
                    missing, existing_count = self._missing_rows(store, group_rows)
                embedded_count = 0
                skipped_count = 0
                gate_provider, gate_model = self._space_identity(store)
                if missing:
                    batch_size = max(1, int(getattr(embedder, "batch_size", 1) or 1))
                    for start in range(0, len(missing), batch_size):
                        if not self._embedder_allowed(gate_provider, gate_model):
                            if strict:
                                raise RuntimeError("embedder_unavailable")
                            report["stopped"] = "embedder_unavailable"
                            break
                        batch = missing[start:start + batch_size]
                        state = {"proven": False, "skipped": 0}
                        embedded_count += self._embed_batch_isolated(
                            store, embedder, batch, state)
                        skipped_count += state["skipped"]
            except Exception as exc:  # noqa: BLE001 — 明确区分严格/全局路径
                if strict:
                    raise
                logger.warning("向量空间 {} 补嵌失败（其余空间继续）：{}", sid, exc)
                errors[sid] = f"{exc.__class__.__name__}: {exc}"
                continue
            space_report = {
                "chunks": len(group_rows),
                "existing": existing_count,
                "embedded": embedded_count,
            }
            if skipped_count:
                space_report["skipped_chunks"] = skipped_count
            report["spaces"][sid] = space_report
            total_existing += existing_count
            total_embedded += embedded_count
            total_skipped += skipped_count
        report["embedded"] = total_embedded
        report["existing"] = total_existing
        if total_skipped:
            report["skipped_chunks"] = total_skipped
        if errors:
            report["errors"] = errors
        if paused:
            report["paused"] = True
            report["pause"] = dict(paused[0]["pause"])
            report["paused_spaces"] = paused
        if errors and not report["spaces"] and not paused:
            raise RuntimeError("reindex_failed")
        return report

    # -------------------------------------------------------------- 检索面

    def _build_pipeline(self, plan: LibraryPlan,
                        library_ids) -> RetrievalPipeline:
        recallers = []
        if self._multi_space:
            space_id = None
            vector_store, embedder = None, None
        else:
            vector_store, embedder = self._active_vector()
            space_id = vector_store.space_id if vector_store is not None else None
        if plan.retrieval.bm25:
            recallers.append(PgBM25Recaller(
                self._store, plan.retrieval.bm25_k1, plan.retrieval.bm25_b,
                library_ids=library_ids, space_id=space_id,
                space_resolver=(self._library_space_id if self._multi_space else None),
            ))
        if self._multi_space:
            # 逐库 embedding：每组在召回时按空间解析 store/embedder 并过启停闸；
            # 全部停用/不可用时分组为空，向量腿返回空（BM25 照常）。
            if plan.retrieval.vector:
                recallers.append(PgSpaceVectorRecaller(
                    self._group_builder(library_ids), library_ids=library_ids))
        else:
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
        # _active_vector 已按当前启停闸筛过（store 非空即已允许），不再重复判定。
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
