"""recall/indexer.py ——按 events.seq 追平对话原文的 chunk 与向量。

`sync` 在持有固定键 advisory lock 的前提下：读位点之后的消息事件 → 摄取范围过滤
（scope）→ 切块（chunking）→ 一个事务写 chunk 并推进位点；之后可选地给当前向量空间补齐
缺失向量。被摄取范围排除的消息同样推进位点，不会被反复读取。

失败语义：embedding 失败只记 warning、结束本次向量阶段，chunk 照常写入（关键词腿仍可用），
下次同步再补；存储错误照常向上抛。每次处理量有上限（批量、时间预算、向量条数），
由时钟心跳反复调用追平。

embedding 失败按性质分两类（判定见 `_rejection_reason`）：
- 确定性拒收：渠道错误里既不暂停也不可重试（如 400 内容审核），或回包没通过校验（真实客户端
  的 `EmbeddingResponseError`：非 JSON、条数、index、空向量；维度不一致；本模块自己检查的
  NaN/Inf）。重试同一输入不会变好，留在队列头会让后面的片段永远拿不到向量。
  所以对这一批二分隔离（递归对半），其余片段照常写向量；单个片段仍失败才记为该空间的
  拒收（store.reject_chunks，只存错误码，不存原文），之后不再请求，也不再计入缺向量。
- 其余（暂停类：鉴权/额度/限流/模型或接口不存在；可重试：网络/超时/5xx；未归类的异常）：
  结束本次向量阶段，不记拒收，下次同步重试。
记拒收之前必须证明服务本身接受请求：当前这一批（顶层批，不含前面批次）内已有请求成功，或
一次无害探针请求成功；否则（服务整体拒收一切，包括服务在两批之间才开始整体拒收）按系统性
故障处理：结束阶段、不记拒收。每个失败的顶层批至多一次探针。
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

from loguru import logger

from src.llm.embedding import EmbeddingDimensionError, EmbeddingResponseError
from src.llm.health import is_channel_error, is_channel_pause_error, is_retryable_failure
from src.recall.chunking import effective_chunk_max_chars, split_message
from src.recall.scope import visible_text
from src.recall.types import ChunkRow, ConversationStore

DEFAULT_EMBED_BATCH = 1  # embedder 没有 batch_size 属性时的单次请求条数（出厂 1）
# 确定性失败后用来确认服务仍接受请求的无害文本：实际内容以中文为主，探针也用一句中性的中文
PROBE_TEXT = "这是一条用于确认向量服务可用的探针文本。"


class _InvalidEmbedding(ValueError):
    """回包没通过校验（条数、维度、空向量、NaN/Inf）：对这批输入是确定性的坏结果。

    code 取错误码登记表里已有的码，作为拒收原因落库。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class _StageStopped(Exception):
    """向量阶段提前结束（已记 warning）：已写入的向量与已确认的拒收保留，其余下次同步再试。"""


@dataclass
class _EmbedStage:
    """一次同步里向量阶段的状态。"""

    embedder: object
    space_id: str
    proven: bool = False  # 当前顶层批内已有 embedding 请求成功：服务确实接受请求（每批重置）
    embedded: int = 0
    rejected: int = 0


class ConversationIndexer:
    """对话原文索引器：store 提供存储面，embedder 可缺席（只建关键词语料）。"""

    def __init__(self, store: ConversationStore, embedder=None, *,
                 max_messages: int = 500, max_embed: int = 256,
                 time_budget_s: float = 20.0) -> None:
        for name, value in (("max_messages", max_messages), ("max_embed", max_embed)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} 必须是正整数：{value!r}")
        if isinstance(time_budget_s, bool) or not isinstance(time_budget_s, (int, float)) \
                or time_budget_s < 0:
            raise ValueError(f"time_budget_s 必须是非负数：{time_budget_s!r}")
        self._store = store
        self._embedder = embedder
        self._space_id: str | None = None
        self._max_messages = max_messages
        self._max_embed = max_embed
        self._time_budget_s = float(time_budget_s)
        self._run_lock = threading.Lock()    # 进程内互斥：同一时刻只有一个同步在跑
        self._state_lock = threading.Lock()  # 保护 embedder 与 space_id 缓存
        self._last_cursor = 0                # 本进程最近一次观察到的位点（跳过时回报）

    # ---------------------------------------------------------------- embedder 与空间

    @property
    def store(self) -> ConversationStore:
        return self._store

    @property
    def embedder(self):
        with self._state_lock:
            return self._embedder

    def set_embedder(self, client) -> None:
        """热换 embedding 客户端：向量空间随模型变化，缓存的 space_id 同时清空。"""
        with self._state_lock:
            self._embedder = client
            self._space_id = None

    @property
    def space_id(self) -> str | None:
        """当前向量空间；没有 embedder 或空间准备失败（记 warning）时为 None。"""
        with self._state_lock:
            embedder = self._embedder
        if embedder is None:
            return None
        return self._resolve_space(embedder)

    def _resolve_space(self, embedder) -> str | None:
        """为指定 embedder 惰性建立空间；热换发生在计算期间时不写回过期缓存。"""
        with self._state_lock:
            if self._embedder is embedder and self._space_id is not None:
                return self._space_id
        try:
            space_id = self._store.ensure_space(embedder)
        except Exception as exc:  # noqa: BLE001 — embedding 服务不可用不能拖垮索引
            logger.warning("对话原文向量空间准备失败（{}），本次不处理向量", type(exc).__name__)
            return None
        with self._state_lock:
            if self._embedder is embedder:
                self._space_id = space_id
        return space_id

    # ---------------------------------------------------------------- 同步

    def sync(self, *, embed: bool = True, blocking: bool = True) -> dict:
        """追平一轮：切块写入新消息，并（embed=True 且有 embedder 时）补齐缺失向量。

        blocking=False 时进程内锁与进程间锁都只尝试一次，拿不到即返回
        `{"skipped": "busy", ...}`，不读不写。返回的统计键：processed_messages（读取并处理的
        消息事件数，含被摄取范围排除的）、written_chunks（新写入的 chunk 数）、embedded
        （写入的向量数）、rejected（本次新记为拒收的片段数）、retired_vectors（空间切换后清理的
        旧向量数）、cursor（同步后位点；跳过时是本进程最近一次观察到的值），有向量空间时另含 space_id。
        """
        if not self._run_lock.acquire(blocking=blocking):
            return self._skipped()
        try:
            with self._store.lock(blocking=blocking) as acquired:
                if not acquired:
                    return self._skipped()
                result = self._run(embed=embed, budget_s=self._time_budget_s)
        finally:
            self._run_lock.release()
        if result["processed_messages"] or result["embedded"] or result["rejected"]:
            logger.info(
                "对话原文索引同步：处理 {} 条消息，写入 {} 段，向量 {} 条，拒收 {} 段，位点 {}",
                result["processed_messages"], result["written_chunks"],
                result["embedded"], result["rejected"], result["cursor"],
            )
        return result

    def rebuild(self) -> dict:
        """持锁清空 chunk、向量与位点，再从头追平（不受 time_budget_s 限制）；返回累计统计。

        向量空间行保留，拒收记录随索引一起清空（重建会重新尝试被拒收的片段）。embedding 失败时
        向量只补到失败处，其余留给后续同步。
        """
        with self._run_lock:
            with self._store.lock(blocking=True):
                self._store.reset()
                self._last_cursor = 0
                total = self._empty_result()
                while True:
                    step = self._run(embed=True, budget_s=None)
                    for key in ("processed_messages", "written_chunks", "embedded",
                                "rejected", "retired_vectors"):
                        total[key] += step[key]
                    total["cursor"] = step["cursor"]
                    if "space_id" in step:
                        total["space_id"] = step["space_id"]
                    if (step["processed_messages"] == 0 and step["embedded"] == 0
                            and step["rejected"] == 0):
                        break
        logger.info(
            "对话原文索引重建完成：处理 {} 条消息，写入 {} 段，向量 {} 条，位点 {}",
            total["processed_messages"], total["written_chunks"],
            total["embedded"], total["cursor"],
        )
        return total

    def _empty_result(self) -> dict:
        return {
            "processed_messages": 0, "written_chunks": 0, "embedded": 0,
            "rejected": 0, "retired_vectors": 0, "cursor": self._last_cursor,
        }

    def _skipped(self) -> dict:
        return {**self._empty_result(), "skipped": "busy"}

    def _run(self, *, embed: bool, budget_s: float | None) -> dict:
        """调用方已持有进程内锁与进程间锁。"""
        result = self._empty_result()
        deadline = None if budget_s is None else time.monotonic() + budget_s
        self._index_messages(result, deadline, effective_chunk_max_chars())
        if embed:
            self._embed_missing(result)
        self._last_cursor = result["cursor"]
        return result

    def _index_messages(self, result: dict, deadline: float | None,
                        max_chars: int) -> None:
        cursor = self._store.cursor()
        result["cursor"] = cursor
        while True:
            batch = self._store.fetch_messages_after(cursor, self._max_messages)
            if not batch:
                return
            rows: list[ChunkRow] = []
            for seq, event in batch:
                text = visible_text(event)
                if text is None:
                    continue  # 被排除的消息不入库，但位点照常越过它
                role = event.payload["role"]
                for index, part in enumerate(split_message(text, max_chars)):
                    rows.append(ChunkRow(
                        event_id=event.event_id, chunk_index=index, seq=seq,
                        role=role, ts_text=event.ts, text=part,
                    ))
            cursor = batch[-1][0]
            result["written_chunks"] += self._store.write_chunks(rows, cursor)
            result["processed_messages"] += len(batch)
            result["cursor"] = cursor
            if deadline is not None and time.monotonic() >= deadline:
                return

    def _embed_missing(self, result: dict) -> None:
        with self._state_lock:
            embedder = self._embedder
        if embedder is None:
            return
        space_id = self._resolve_space(embedder)
        if space_id is None:
            return
        result["space_id"] = space_id
        pending = self._store.chunks_missing_vectors(space_id, self._max_embed)
        batch_size = max(1, int(getattr(embedder, "batch_size", DEFAULT_EMBED_BATCH)
                                or DEFAULT_EMBED_BATCH))
        stage = _EmbedStage(embedder=embedder, space_id=space_id)
        stopped = False
        try:
            for start in range(0, len(pending), batch_size):
                stage.proven = False  # 前面批次的成功不能证明现在：服务可能在两批之间才开始整体拒收
                self._embed_rows(stage, pending[start:start + batch_size])
        except _StageStopped:
            stopped = True  # 已记 warning；已写入的向量与已确认的拒收保留
        finally:
            result["embedded"] += stage.embedded
            result["rejected"] += stage.rejected
        if not stopped and self._store.missing_vector_count(space_id) == 0:
            result["retired_vectors"] += self._store.retire_other_spaces(space_id)

    def _embed_rows(self, stage: _EmbedStage, rows: list[ChunkRow]) -> None:
        """给 rows 取向量并写库：确定性失败交 `_isolate` 二分，其余失败结束整个阶段。"""
        try:
            vectors = _checked_vectors(
                stage.embedder.embed([row.text for row in rows]), len(rows),
                getattr(stage.embedder, "dim", None),
            )
        except Exception as exc:  # noqa: BLE001 — embedding 失败只降级，chunk 已写入
            reason = _rejection_reason(exc)
            if reason is None:
                logger.warning(
                    "对话原文 embedding 失败（{}），本次向量阶段结束，下次同步重试",
                    type(exc).__name__,
                )
                raise _StageStopped from exc
            self._isolate(stage, rows, reason)
            return
        stage.proven = True
        stage.embedded += self._store.write_vectors(
            stage.space_id,
            [(row.event_id, row.chunk_index, vector) for row, vector in zip(rows, vectors)],
        )

    def _isolate(self, stage: _EmbedStage, rows: list[ChunkRow], reason: str) -> None:
        """确定性失败：先确认服务本身接受请求，再对半拆开重试；单个片段仍失败才记拒收。

        工作量只限于当前这一顶层批：最坏情况每个坏片段多花 2·log2(批大小) 次请求，
        外加这一批至多一次探针（批内任何成功请求，包括探针，都是对嵌套各半的证明）。
        """
        if not stage.proven:
            self._prove_service(stage, reason)
        if len(rows) > 1:
            middle = len(rows) // 2
            self._embed_rows(stage, rows[:middle])
            self._embed_rows(stage, rows[middle:])
            return
        row = rows[0]
        stage.rejected += self._store.reject_chunks(
            stage.space_id, [(row.event_id, row.chunk_index, reason)])
        logger.warning(
            "对话原文片段被 embedding 服务确定性拒收，不再重试：event_id={} chunk_index={} 原因={}",
            row.event_id, row.chunk_index, reason,
        )

    def _prove_service(self, stage: _EmbedStage, reason: str) -> None:
        """当前顶层批内还没有成功请求时发一次无害探针：成功才允许记拒收，失败按系统性故障结束阶段。

        没有这一步，「只剩一个坏片段」（最常见的情形）永远没有成功请求作证，也就永远记不了拒收。
        证明按顶层批各算各的：前一批成功之后服务才开始整体拒收一切时，下一批的探针会失败，
        于是只结束阶段，不会把剩下的片段全部永久记为拒收。
        """
        try:
            _checked_vectors(
                stage.embedder.embed([PROBE_TEXT]), 1, getattr(stage.embedder, "dim", None))
        except Exception as exc:  # noqa: BLE001 — 探针失败 = 无法证明服务可用，一律不记拒收
            logger.warning(
                "对话原文 embedding 被确定性拒收（{}），探针请求也失败（{}）：按系统性故障处理，"
                "本次不记拒收，下次同步重试",
                reason, type(exc).__name__,
            )
            raise _StageStopped from exc
        stage.proven = True

    # ---------------------------------------------------------------- 观测

    def _observed_space_id(self) -> str | None:
        """状态面用的 space_id：只用缓存，或 embedder 已观测到维度时现算，绝不为探测维度发 embedding 请求。

        真实客户端首次调用前还不知道维度，此时返回 None；`/recall/status` 不该因为 embedding
        服务慢或不可达而卡住（最长等一个 embedding 超时）。首个同步或检索建立空间后即可读到。
        """
        with self._state_lock:
            embedder, cached = self._embedder, self._space_id
        if embedder is None:
            return None
        if cached is not None:
            return cached
        if not getattr(embedder, "dim", None):
            return None
        return self._resolve_space(embedder)

    def status(self) -> dict:
        """`store.stats(space_id)` 加上 space_id、embedding_model 与 pending_messages。

        pending_messages 为 True 表示事件流里最新的消息事件 seq 大于位点，即还有消息事件
        没被处理。它是「可能有新增」的判断而不是条数：这些消息里可能有会被摄取范围
        排除的，处理后位点照样越过它们。

        没有 embedder，或 embedder 还没观测到维度（首次同步前）时 space_id 为 None，
        vectors / missing_vectors / rejected_vectors 按 0 计；状态查询从不发 embedding 请求。
        """
        space_id = self._observed_space_id()
        stats = dict(self._store.stats(space_id))
        embedder = self.embedder
        stats["space_id"] = space_id
        stats["embedding_model"] = getattr(embedder, "model", None) if embedder is not None else None
        # 首次安装可能没有向量模型：关键词腿照常可用，向量腿显式标注不可用，
        # 客户端据此显示「记忆检索为关键词模式」而不是把空结果当成没有记忆。
        stats["embedding_configured"] = embedder is not None
        stats["vector_search"] = (
            "ready" if (embedder is not None and space_id)
            else ("unavailable" if embedder is None else "initializing")
        )
        if embedder is None:
            stats["embedding_reason"] = "向量模型未配置或已停用（记忆检索降级为关键词）"
        stats["pending_messages"] = int(stats.get("latest_message_seq", 0)) > int(
            stats.get("cursor", 0))
        return stats


def _rejection_reason(exc: BaseException) -> str | None:
    """确定性拒收 → 原因码（只含错误码，不含文本）；其余失败 → None。

    原因码都取自错误码登记表：渠道错误用它自己的
    error_code（如 request_invalid、context_length_exceeded），回包校验失败用
    embedding_* / invalid_upstream_response（真实客户端的 `EmbeddingResponseError` 自带 code）。
    其余失败 = 暂停类（鉴权/额度/限流/模型或接口不存在）、可重试（网络/超时/5xx）和未归类的
    异常（`is_retryable_failure` 对非渠道异常按“可重试”处理），一律只结束阶段、下次再试。
    """
    if isinstance(exc, (_InvalidEmbedding, EmbeddingResponseError)):
        return exc.code
    if isinstance(exc, EmbeddingDimensionError):
        return "embedding_dimension_mismatch"
    if is_channel_error(exc) and not is_channel_pause_error(exc) \
            and not is_retryable_failure(exc):
        return str(getattr(exc, "error_code", "") or "upstream_http_error")
    return None


def _checked_vectors(vectors, expected: int, dim) -> list[list[float]]:
    """embedding 回包必须条数对齐、非空、同维度（已知维度时还要等于它）、全是有限数。"""
    try:
        vectors = [[float(x) for x in vector] for vector in vectors]
    except (TypeError, ValueError):
        raise _InvalidEmbedding("embedding 回包不是数值向量列表",
                                code="invalid_upstream_response") from None
    if len(vectors) != expected:
        raise _InvalidEmbedding(f"embedding 回包条数 {len(vectors)} 与请求 {expected} 不符",
                                code="embedding_count_mismatch")
    sizes = {len(vector) for vector in vectors}
    if 0 in sizes:
        raise _InvalidEmbedding("embedding 回包含空向量", code="embedding_vector_empty")
    if len(sizes) != 1:
        raise _InvalidEmbedding("embedding 回包同批向量维度不一致",
                                code="embedding_dimension_mismatch")
    if isinstance(dim, int) and not isinstance(dim, bool) and dim > 0 and sizes != {dim}:
        raise _InvalidEmbedding(f"embedding 回包维度 {sizes.pop()} 与声明维度 {dim} 不一致",
                                code="embedding_dimension_mismatch")
    if not all(math.isfinite(x) for vector in vectors for x in vector):
        raise _InvalidEmbedding("embedding 回包含 NaN 或 Inf", code="invalid_upstream_response")
    return vectors
