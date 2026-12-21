"""retrieval/core.py ——领域无关的检索内核。

 我是：候选/融合/精排/降级/观测的公共实现。我不是：领域检索器——知识的
`library_id`/文档/引用过滤归知识域，对话原文的时间/角色/排除过滤归 recall 域。

行为冻结：本模块的 RRF 公式、候选归一化与腿降级口径保持不变（普通记忆检索已
退场，口径由知识与对话原文检索的回归测试守护）。
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field

from loguru import logger

from src.common.chunk import Chunk

# 观测环形缓冲（进程内；不持久化 query/命中正文）
OBSERVATION_MAX = 200
DEFAULT_RRF_K = 60

LEG_BM25 = "bm25"
LEG_VECTOR = "vector"
SOURCE_FUSED = "fused"


def _is_vector_label(label: str) -> bool:
    """召回列表标签是否属于向量腿（单空间为 ``vector``，多空间为 ``vector:<space_id>``）。"""
    return label == LEG_VECTOR or label.startswith(LEG_VECTOR + ":")


@dataclass
class Candidate:
    """召回候选（recall 面产物，领域过滤之前）。

    key = 领域主键（知识 chunk_key，缺 id 时退化为 "doc:" + 正文）；
    score = RRF 融合分；source ∈ {bm25, vector, fused}（注入召回器时为其 name）。
    """

    key: str
    chunk: Chunk
    score: float
    source: str
    ranks: dict = field(default_factory=dict)
    scores: dict = field(default_factory=dict)
    normalized: dict = field(default_factory=dict)


class RetrievalResult(list):
    """检索结果（list 子类，元素 Chunk）携档链元信息 `.chain`。"""

    def __init__(self, items=(), chain: dict | None = None) -> None:
        super().__init__(items)
        self.chain: dict = chain if chain is not None else {}


def rrf_fuse(ranked_lists, k: int = DEFAULT_RRF_K) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion（纯函数）：[[key, …], …] → [(key, Σ 1/(k + rank))]。"""
    if isinstance(k, bool) or not isinstance(k, int) or k <= 0:
        raise ValueError(f"rrf k 必须是正整数：{k!r}")
    scores: dict[str, float] = {}
    first_seen: dict[str, int] = {}
    order = 0
    for ranked in ranked_lists:
        seen: set[str] = set()
        for rank, key in enumerate(ranked, start=1):
            if key in seen:
                continue
            seen.add(key)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            if key not in first_seen:
                first_seen[key] = order
                order += 1
    return sorted(scores.items(), key=lambda kv: (-kv[1], first_seen[kv[0]]))


def hit_key(hit: dict) -> str:
    """召回命中 → 候选键（id 优先；缺 id 退化为正文键）。"""
    hit_id = hit.get("id")
    return str(hit_id) if hit_id else "doc:" + str(hit.get("document") or "")


def normalize_score(leg: str, score: float, top: float) -> float:
    """各腿原始分 → [0,1]（向量腿截断，其余按该腿最高分归一）。"""
    if leg == LEG_VECTOR:
        return min(1.0, max(0.0, score))
    return score / top if top > 0 else 0.0


class RerankGate:
    """精排开关门（每次检索读取外部开关；关闭 = available False，零调用）。

    状态面：关闭时 `status()` 恒报 state=off（明确是「用户关掉的」，不是故障）；
    开启时透传底层重排器的 status（enabled / cooldown / failed_last /
    unconfigured + 原因）。
    """

    def __init__(self, reranker, enabled=None) -> None:
        self._reranker = reranker
        self._enabled = enabled

    @property
    def last_outcome(self):
        return getattr(self._reranker, "last_outcome", None)

    def _allowed(self) -> bool:
        if self._enabled is not None:
            try:
                allowed = bool(self._enabled())
            except Exception:  # noqa: BLE001 — 设置读失败按关闭（安全降级）
                allowed = False
            if not allowed:
                return False
        return True

    @property
    def available(self) -> bool:
        if not self._allowed():
            return False
        if self._reranker is None:
            return False
        return getattr(self._reranker, "available", True) is not False

    @property
    def candidates(self):
        return getattr(self._reranker, "candidates", None)

    @property
    def oversample(self):
        return getattr(self._reranker, "oversample", 1)

    @property
    def model(self):
        return getattr(self._reranker, "model", None)

    @property
    def protocol(self):
        return getattr(self._reranker, "protocol", None)

    def status(self) -> dict:
        """管理面状态：关闭 = off；其余透传底层（未装配 = unconfigured）。"""
        if not self._allowed():
            return {"state": "off", "model": self.model, "protocol": self.protocol,
                    "reason": "disabled", "last_error": None,
                    "cooldown_seconds": 0.0, "retry_at": None}
        status = getattr(self._reranker, "status", None)
        if callable(status):
            try:
                return dict(status())
            except Exception:  # noqa: BLE001 — 状态读失败按未配置（不拖垮检索面）
                pass
        if self._reranker is None:
            return {"state": "unconfigured", "model": None, "protocol": None,
                    "reason": "reranker_absent", "last_error": None,
                    "cooldown_seconds": 0.0, "retry_at": None}
        return {"state": "enabled", "model": self.model, "protocol": self.protocol,
                "reason": None, "last_error": None, "cooldown_seconds": 0.0,
                "retry_at": None}

    def __call__(self, query, candidates):
        return self._reranker(query, candidates)


class RetrievalPipeline:
    """召回腿 → RRF → 可选精排 → 候选全集（领域过滤与截断归调用方）。

    `recallers` = 具备 `name` 与 `recall(query, k) -> list[dict]` 的 provider。
    单腿异常只降级该腿；全部异常返回空候选并留日志（对话不中断）。
    """

    def __init__(self, recallers, *, rrf_k: int = DEFAULT_RRF_K,
                 reranker=None) -> None:
        self._legs: dict[str, object | None] = {}
        self._leg_state: dict[str, str] = {}
        for recaller in recallers or ():
            name = str(getattr(recaller, "name", "") or "")
            if not name:
                continue
            self._legs[name] = recaller
            self._leg_state[name] = "ok"
        self._rrf_k = int(rrf_k)
        self._reranker = reranker
        self.last_chain: dict = {}
        self.last_timings: dict = {}
        self._last_phase_timings: dict = {"legs": {}, "fusion": 0.0, "rerank": 0.0}
        self._observations: deque = deque(maxlen=OBSERVATION_MAX)

    @property
    def legs(self) -> dict:
        return {name: rec for name, rec in self._legs.items() if rec is not None}

    def _recall(self, query: str, k: int) -> tuple[list[Candidate], dict]:
        legs: dict[str, str] = {}
        legs_ms: dict[str, float] = {}
        ranked: list[tuple[str, list[dict]]] = []
        reranker = self._reranker
        rerank_on = reranker is not None and getattr(reranker, "available", True) is not False
        leg_k = k * max(1, int(getattr(reranker, "oversample", 1) or 1)) if rerank_on else k
        for name, recaller in self._legs.items():
            if recaller is None:
                legs[name] = self._leg_state[name]
                continue
            started = time.perf_counter()
            ranked_lists = getattr(recaller, "ranked_lists", None)
            if callable(ranked_lists):
                # 多空间向量腿：一个召回器产出多个按空间分组的排名列表，各组
                # 分别进入 RRF（按排名融合，不比较跨模型原始分数）。
                try:
                    sublists = list(ranked_lists(query, leg_k) or [])
                except Exception as exc:  # noqa: BLE001 — 单腿失败降级
                    legs_ms[name] = round((time.perf_counter() - started) * 1000, 2)
                    logger.warning("检索召回腿 {} 失败，降级（余腿继续）：{}", name, exc)
                    legs[name] = "error"
                    continue
                legs_ms[name] = round((time.perf_counter() - started) * 1000, 2)
                state = str(getattr(recaller, "last_state", "ok") or "ok")
                legs[name] = state if state in ("ok", "partial", "error") else "ok"
                for label, hits in sublists:
                    ranked.append((str(label), list(hits)))
                continue
            try:
                hits = list(recaller.recall(query, leg_k))
            except Exception as exc:  # noqa: BLE001 — 单腿失败降级（全链路降级）
                legs_ms[name] = round((time.perf_counter() - started) * 1000, 2)
                logger.warning("检索召回腿 {} 失败，降级（余腿继续）：{}", name, exc)
                legs[name] = "error"
                continue
            legs_ms[name] = round((time.perf_counter() - started) * 1000, 2)
            legs[name] = "ok"
            ranked.append((name, hits))
        if ranked == [] and "error" in legs.values():
            logger.warning("检索召回腿全部失败，返回空结果（对话不中断）")
        fusion_started = time.perf_counter()
        fused = rrf_fuse([[hit_key(hit) for hit in hits] for _name, hits in ranked],
                         k=self._rrf_k)
        by_key: dict[str, Candidate] = {}
        for leg_label, hits in ranked:
            top = max((float(hit.get("score", 0.0) or 0.0) for hit in hits), default=0.0)
            seen: set[str] = set()
            base_name = LEG_VECTOR if _is_vector_label(leg_label) else leg_label
            for rank, hit in enumerate(hits, start=1):
                key = hit_key(hit)
                if key in seen:
                    continue
                seen.add(key)
                score = float(hit.get("score", 0.0) or 0.0)
                metadata = dict(hit.get("metadata") or {})
                candidate = by_key.get(key)
                if candidate is None:
                    candidate = by_key[key] = Candidate(
                        key=key,
                        chunk=Chunk(content=str(hit.get("document") or ""),
                                    metadata=metadata),
                        score=0.0, source=base_name,
                    )
                elif candidate.source != base_name:
                    candidate.source = SOURCE_FUSED
                    if base_name == LEG_VECTOR:
                        candidate.chunk = Chunk(
                            content=str(hit.get("document") or ""),
                            metadata={**metadata, **candidate.chunk.metadata},
                        )
                candidate.ranks[leg_label] = rank
                candidate.scores[leg_label] = score
                candidate.normalized[leg_label] = normalize_score(
                    base_name, score, top)
        fusion_ms = round((time.perf_counter() - fusion_started) * 1000, 2)
        candidates: list[Candidate] = []
        for key, score in fused:
            by_key[key].score = score
            candidates.append(by_key[key])
        ok = [name for name in self._legs if legs.get(name) == "ok"]
        fused_lists = len(ranked) > 1
        chain_parts = list(ok) + (["rrf"] if fused_lists else [])
        rerank = "absent"
        reranked_n = 0
        rerank_ms = 0.0
        if rerank_on and candidates:
            limit = getattr(reranker, "candidates", None)
            head = list(candidates) if limit is None else list(candidates[: max(int(limit), 0)])
            tail = list(candidates[len(head):])
            started = time.perf_counter()
            try:
                candidates = list(reranker(query, head)) + tail
                rerank_ms = round((time.perf_counter() - started) * 1000, 2)
                rerank = "ok"
                reranked_n = len(head)
                chain_parts.append("rerank")
            except Exception as exc:  # noqa: BLE001 — 重排失败 = 融合序直出
                rerank_ms = round((time.perf_counter() - started) * 1000, 2)
                code = str(getattr(exc, "code", "") or "rerank_failed")
                rerank = "cooldown" if code == "cooldown" else "error"
                logger.warning("检索重排未生效（{}），融合序直出：{}", code, exc)
        chain = {
            "chain": "+".join(chain_parts) if ok else "none",
            "legs": legs,
            "fusion": {"method": "rrf", "k": self._rrf_k} if fused_lists else None,
            "rerank": rerank,
            "candidates": len(candidates),
        }
        if rerank_on:
            chain.update(recall_k=leg_k, reranked=reranked_n)
            status = getattr(reranker, "status", None)
            if callable(status):
                try:
                    chain["rerank_state"] = str(status().get("state") or "")
                except Exception:  # noqa: BLE001 — 观测面失败不拖垮检索
                    pass
        self._last_phase_timings = {"legs": legs_ms, "fusion": fusion_ms, "rerank": rerank_ms}
        return candidates, chain

    def recall(self, query: str, k: int = 5) -> list[Candidate]:
        cap = int(k) if k is not None else 5
        candidates, chain = self._recall(str(query or ""), cap)
        self.last_chain = chain
        return candidates[: max(cap, 0)]

    def retrieve(self, query: str, k: int = 5) -> RetrievalResult:
        cap = int(k) if k is not None else 5
        started = time.perf_counter()
        candidates, chain = self._recall(str(query or ""), cap)
        recall_ms = round((time.perf_counter() - started) * 1000, 2)
        kept = candidates[: max(cap, 0)]
        out = [candidate.chunk for candidate in kept]
        chain.update(returned=len(out))
        total_ms = round((time.perf_counter() - started) * 1000, 2)
        timings = {**self._last_phase_timings.get("legs", {}),
                   "fusion": self._last_phase_timings.get("fusion", 0.0),
                   "rerank": self._last_phase_timings.get("rerank", 0.0),
                   "recall": recall_ms, "total": total_ms}
        self.last_timings = timings
        ok = (all(state == "ok" for state in chain.get("legs", {}).values())
              and chain.get("rerank") not in ("error", "cooldown"))
        self._observations.append({"ts": time.time(), "timings": timings, "ok": ok,
                                   "candidates": chain.get("candidates", len(out))})
        self.last_chain = chain
        return RetrievalResult(out, chain)

    def status(self) -> dict:
        """检索面状态：腿状态 + 精排状态（off / unconfigured / enabled /
        cooldown / failed_last + 原因与错误码——管理面据此外显，不只落日志）。"""
        reranker = self._reranker
        detail = None
        status_fn = getattr(reranker, "status", None)
        if callable(status_fn):
            try:
                detail = dict(status_fn())
            except Exception:  # noqa: BLE001 — 状态读失败按未配置
                detail = None
        if detail is None:
            available = (reranker is not None
                         and getattr(reranker, "available", True) is not False)
            detail = {"state": "enabled" if available else "unconfigured",
                      "model": getattr(reranker, "model", None) if available else None,
                      "protocol": None, "reason": None, "last_error": None,
                      "cooldown_seconds": 0.0, "retry_at": None}
        return {
            "legs": dict(self._leg_state),
            "rerank": detail.get("state") or "unconfigured",
            "rerank_model": detail.get("model"),
            "rerank_protocol": detail.get("protocol"),
            "rerank_reason": detail.get("reason"),
            "rerank_error": detail.get("last_error"),
            "rerank_retry_at": detail.get("retry_at"),
            "fusion_k": self._rrf_k,
            "last": self.last_chain.get("chain") if self.last_chain else None,
            "observation": self.observation(),
        }

    def observation(self) -> dict:
        samples = list(self._observations)
        if not samples:
            return {"samples": 0, "window": None, "phases": {},
                    "groups": {"ok": 0, "degraded": 0}}

        def _pct(values: list[float], p: float):
            ordered = sorted(values)
            index = min(len(ordered) - 1, max(0, math.ceil(p / 100 * len(ordered)) - 1))
            return round(ordered[index], 2)

        phases: dict[str, dict] = {}
        for phase in ("recall", "bm25", "vector", "fusion", "rerank", "total"):
            values = [s["timings"][phase] for s in samples if s["timings"].get(phase) is not None]
            if values:
                phases[phase] = {"p50": _pct(values, 50), "p95": _pct(values, 95),
                                 "count": len(values)}
        return {
            "samples": len(samples),
            "window": {"first": samples[0]["ts"], "last": samples[-1]["ts"]},
            "phases": phases,
            "groups": {"ok": sum(1 for s in samples if s["ok"]),
                       "degraded": sum(1 for s in samples if not s["ok"])},
        }
