"""recall/search.py ——对话原文检索：BM25 关键词腿 + 向量腿，RRF 融合。

我是：把查询变成按相关度降序的命中 chunk（event_id, chunk_index, 融合分）。我不是：
命中组装者（还原整条消息与上下文归 reader）、LLM 调用方（不改写查询、不精排）、
索引维护者（切块与向量写入归 indexer）。

关键词腿：BM25 doc id = f"{event_id}#{chunk_index}"，并缓存每个 chunk 的
(seq, role, ts)。以 store.corpus_fingerprint() 判断语料是否变化：条数增加且最大
seq 增大视为追加，只经 iter_corpus(after_seq=已索引的最大 seq) 增量加入；其他
变化（重建、删除、非追加插入）一律全量重建。时间与角色过滤、排除都在打分后按缓存元数据
做，有这些条件时取回全部正分命中再截取，不会因为前排被过滤或排除而凑不够结果。

向量腿：indexer 同时有 embedder 与 space_id 才启用；embed 查询后交 store 在当前
空间精确检索（过滤与排除都在 store 内、取前 k 个之前完成）。embed 或检索异常只降级本腿
（logger.warning），不影响关键词腿。

融合：src.retrieval.core.rrf_fuse（只用这个纯函数，不经 RetrievalPipeline 管线）。
since/until 只接受 aware datetime，字符串解析归 service。

排除：exclude 里的 event_id 在两条腿内部就被跳过（关键词腿在截取召回池之前，向量腿由
store 在 SQL 里排除），融合后仍有一道兜底丢弃，再按 k 截取。典型用法是排除触发本轮检索的
用户提问：它在检索前已落账，不排除就会占掉一个 k 名额；它还可能是一大段粘贴文本，chunk
多过一条腿的召回池，若只在融合后丢弃，召回池被它占满，更早的相关消息就一条也到不了融合。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime

from loguru import logger

from src.common.timeutil import as_aware
from src.recall.types import ROLES
from src.retrieval.bm25 import BM25Index
from src.retrieval.core import DEFAULT_RRF_K, rrf_fuse

POOL_MIN = 20  # 每条腿的最小召回数
POOL_FACTOR = 4  # 每条腿召回 max(POOL_MIN, k * POOL_FACTOR) 个 chunk


@dataclass(frozen=True)
class _ChunkMeta:
    """关键词腿为每个 chunk 缓存的过滤元数据（权威仍在 store）。"""

    event_id: str
    chunk_index: int
    seq: int
    role: str
    ts: datetime | None  # ts_text 解析失败为 None（有时间过滤时视为不满足）


def _parse_ts(ts_text: str) -> datetime | None:
    try:
        return as_aware(datetime.fromisoformat(str(ts_text)))
    except (TypeError, ValueError):
        return None


def _chunk_key(event_id: str, chunk_index: int) -> str:
    return f"{event_id}#{chunk_index}"


class _KeywordCorpus:
    """关键词腿缓存：BM25 索引 + doc id → chunk 元数据 + 已索引的最大 seq。"""

    def __init__(self) -> None:
        self.index = BM25Index([])
        self.meta: dict[str, _ChunkMeta] = {}
        self.max_seq = 0

    def __len__(self) -> int:
        return len(self.index)

    def extend(self, rows) -> None:
        """追加 ChunkRow（已收录的 doc id 跳过）；索引与元数据同步增长。"""

        def docs():
            for row in rows:
                doc_id = _chunk_key(row.event_id, row.chunk_index)
                if doc_id in self.meta:
                    continue
                self.meta[doc_id] = _ChunkMeta(
                    event_id=row.event_id,
                    chunk_index=row.chunk_index,
                    seq=row.seq,
                    role=row.role,
                    ts=_parse_ts(row.ts_text),
                )
                self.max_seq = max(self.max_seq, row.seq)
                yield doc_id, row.text

        self.index.add(docs())


def _passes(meta: _ChunkMeta, role: str | None, since: datetime | None,
            until: datetime | None) -> bool:
    """过滤判定：since 含、until 不含（与 store.vector_search 同口径）。"""
    if role is not None and meta.role != role:
        return False
    if since is not None or until is not None:
        if meta.ts is None:
            return False  # 时间不明不能证明落在范围内：失败关闭
        if since is not None and meta.ts < since:
            return False
        if until is not None and meta.ts >= until:
            return False
    return True


def _event_id_set(value) -> frozenset[str]:
    """排除参数 → event_id 集合：None/空 = 不排除，单个字符串按一个 id 处理。"""
    if not value:
        return frozenset()
    items = (value,) if isinstance(value, str) else value
    return frozenset(str(item) for item in items if item)


def _require_aware(name: str, value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} 必须是带时区的 datetime：{value!r}")
    return value


class ConversationRetriever:
    """对话原文检索器（关键词 + 向量 → RRF）。不调用 LLM。

    `store` 只用 ConversationStore 的 corpus_fingerprint / iter_corpus / vector_search；
    `indexer` 只读鸭子面 embedder、space_id（均可为 None，None 即向量腿关闭）。
    线程安全：关键词腿的缓存刷新与打分在同一把锁内串行，向量腿在锁外执行。
    """

    def __init__(self, store, indexer, *, rrf_k: int = DEFAULT_RRF_K) -> None:
        if isinstance(rrf_k, bool) or not isinstance(rrf_k, int) or rrf_k <= 0:
            raise ValueError(f"rrf_k 必须是正整数：{rrf_k!r}")
        self._store = store
        self._indexer = indexer
        self._rrf_k = rrf_k
        self._lock = threading.Lock()
        self._corpus: _KeywordCorpus | None = None

    # ------------------------------------------------------------------ 入口

    def search(self, query: str, k: int, *, since: datetime | None = None,
               until: datetime | None = None, role: str | None = None,
               exclude=None) -> list[tuple[str, int, float]]:
        """返回 [(event_id, chunk_index, 融合分)]，按分降序。

        覆盖至多 k 条不同消息：同一消息的多个命中 chunk 都保留（reader 据此定位
        长消息的命中段），不占用 k。查询为空白或 k <= 0 返回空。
        since（含）/until（不含）必须是 aware datetime；role 只能是 user/assistant。
        exclude：不返回其 chunk 的 event_id 集合（可给单个字符串），在各条腿的召回池形成之前
        就跳过，不占召回池也不占 k 名额；被排除的消息不是从语料里删除，仍可被续读，也可作为
        相邻消息出现。
        """
        excluded = _event_id_set(exclude)
        since = _require_aware("since", since)
        until = _require_aware("until", until)
        role = role or None
        if role is not None and role not in ROLES:
            raise ValueError(f"role 只能是 {'/'.join(ROLES)}：{role!r}")
        text = str(query or "").strip()
        limit = int(k)
        if not text or limit <= 0:
            return []
        pool = max(POOL_MIN, limit * POOL_FACTOR)

        keyword = self._keyword_leg(text, pool, role, since, until, excluded)
        vector = self._vector_leg(text, pool, role, since, until, excluded)
        pairs: dict[str, tuple[str, int]] = {}
        legs: list[list[str]] = []
        for leg in (keyword, vector):
            keys: list[str] = []
            for event_id, chunk_index in leg:
                key = _chunk_key(event_id, chunk_index)
                pairs[key] = (event_id, chunk_index)
                keys.append(key)
            legs.append(keys)

        out: list[tuple[str, int, float]] = []
        events: set[str] = set()
        for key, score in rrf_fuse(legs, k=self._rrf_k):
            event_id, chunk_index = pairs[key]
            if event_id in excluded:
                continue  # 兜底：两条腿已经跳过它们；存储实现漏排时也不让它进结果、占 k
            if event_id not in events:
                if len(events) >= limit:
                    continue
                events.add(event_id)
            out.append((event_id, chunk_index, score))
        return out

    # -------------------------------------------------------------- 关键词腿

    def _keyword_leg(self, query: str, pool: int, role: str | None,
                     since: datetime | None, until: datetime | None,
                     excluded: frozenset[str]) -> list[tuple[str, int]]:
        # 过滤和排除都发生在截取召回池之前，所以要看完整排名：否则前排被滤掉或被排除的
        # chunk（例如一大段粘贴的提问）会占满池子，后面符合条件的命中进不来。
        filtering = role is not None or since is not None or until is not None
        narrowing = filtering or bool(excluded)
        with self._lock:
            corpus = self._synced_corpus()
            ranked = corpus.index.search(query, len(corpus) if narrowing else pool)
            out: list[tuple[str, int]] = []
            for doc_id, _score in ranked:
                meta = corpus.meta[doc_id]
                if meta.event_id in excluded:
                    continue
                if filtering and not _passes(meta, role, since, until):
                    continue
                out.append((meta.event_id, meta.chunk_index))
                if len(out) >= pool:
                    break
        return out

    def _synced_corpus(self) -> _KeywordCorpus:
        """让缓存追平 store（调用方持锁）：纯追加走增量，其余变化全量重建。"""
        count, max_seq = self._store.corpus_fingerprint()
        count, max_seq = int(count or 0), int(max_seq or 0)
        corpus = self._corpus
        if corpus is not None and (len(corpus), corpus.max_seq) == (count, max_seq):
            return corpus
        if corpus is not None and count > len(corpus) and max_seq > corpus.max_seq:
            try:
                corpus.extend(self._store.iter_corpus(after_seq=corpus.max_seq))
            except Exception:
                self._corpus = None  # 增量写到一半：丢弃缓存，下次全量重建
                raise
            if len(corpus) == count or (len(corpus) > count and self._matches_store(corpus)):
                # 条数对上即纯追加；多出来的只可能是读指纹之后又写入的新 chunk，复查指纹确认
                return corpus
            logger.info("对话原文语料不是纯追加（索引 {} 段，库中 {} 段），改为全量重建",
                        len(corpus), count)
        fresh = _KeywordCorpus()
        fresh.extend(self._store.iter_corpus(after_seq=0))
        self._corpus = fresh
        return fresh

    def _matches_store(self, corpus: _KeywordCorpus) -> bool:
        count, max_seq = self._store.corpus_fingerprint()
        return (int(count or 0), int(max_seq or 0)) == (len(corpus), corpus.max_seq)

    # ---------------------------------------------------------------- 向量腿

    def _vector_leg(self, query: str, pool: int, role: str | None,
                    since: datetime | None, until: datetime | None,
                    excluded: frozenset[str]) -> list[tuple[str, int]]:
        indexer = self._indexer
        try:
            embedder = getattr(indexer, "embedder", None)
            space_id = getattr(indexer, "space_id", None)
            if embedder is None or not space_id:
                return []
            vectors = embedder.embed([query])
            if not vectors:
                return []
            hits = self._store.vector_search(
                space_id, [float(x) for x in vectors[0]], pool,
                role=role, since=since, until=until,
                exclude_event_ids=tuple(sorted(excluded)))
            return [(hit.event_id, hit.chunk_index) for hit in hits]
        except Exception as exc:  # noqa: BLE001 — 向量腿失败只降级本腿（关键词腿照常）
            logger.warning("对话原文向量腿失败，降级为仅关键词检索：{!r}", exc)
            return []
