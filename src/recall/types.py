"""recall/types.py ——对话原文记忆的共享数据结构、存储接口与资源上限。

store（PG 实现）、indexer、search、reader、service 都只依赖本模块约定的形状；
单元测试可以用内存替身实现 `ConversationStore`。时间一律沿用消息事件的
`ts_text`（Asia/Shanghai，带 +08:00），不另造时间字段。
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Iterator, Protocol, Sequence

if TYPE_CHECKING:  # 只用于注解，运行期不引入事件模块的依赖
    from src.events import Event

ROLES = ("user", "assistant")
DOMAIN = "conversation"  # vector_spaces.domain
SPACE_PREFIX = "vspc_"
CURSOR_NAME = "cursor"  # conversation_index_state.name

CHUNK_MAX_CHARS = 800
SEARCH_DEFAULT_K = 5
SEARCH_MAX_K = 10
READ_DEFAULT_COUNT = 6
READ_MAX_COUNT = 20
MESSAGE_DISPLAY_CHARS = 2000  # 单条消息在一次输出中的显示上限
OUTPUT_MAX_CHARS = 6000  # 单次工具输出总上限（registry 另有 8000 硬截断）
INDEX_SEPARATOR = "----"  # 输出中索引摘要与正文的分隔行（历史折叠只保留其前部分）
READ_DIRECTIONS = ("before", "after", "around", "message")


@dataclass(frozen=True)
class ChunkRow:
    """一条消息的一个原文片段（chunk_index 从 0 起，短消息恒为 0）。"""

    event_id: str
    chunk_index: int
    seq: int
    role: str
    ts_text: str
    text: str


@dataclass(frozen=True)
class TimelineEntry:
    """可见消息时间线上的一条消息（不含正文；正文按需读权威事件）。

    incomplete：该消息是否为「未完成回复」——
    读时从 events.payload.incomplete 补齐（conversation_chunks 本身不存这一列，
    见 ConversationStore.entry()/entries_before()/entries_after()）；False 表示
    完整或该事实不可得。"""

    event_id: str
    seq: int
    role: str
    ts_text: str
    chunk_count: int
    incomplete: bool = False


@dataclass(frozen=True)
class VectorHit:
    event_id: str
    chunk_index: int
    similarity: float


class ConversationStore(Protocol):
    """对话原文索引的存储面。实现必须保证：时间线顺序只按 seq；正文只取权威事件。"""

    # ---------------------------------------------------------------- 并发
    def lock(self, *, blocking: bool = True) -> AbstractContextManager[bool]:
        """进程间互斥（PG advisory lock）。进入时给出 True = 拿到锁；
        blocking=False 且锁被占用时给出 False（调用方应跳过本次工作）。"""
        ...

    # ---------------------------------------------------------------- 摄取
    def cursor(self) -> int:
        """已切块的最后一条消息的 seq；从未同步时为 0。"""
        ...

    def fetch_messages_after(self, seq: int, limit: int) -> list[tuple[int, "Event"]]:
        """按 seq 升序返回 seq 之后的 type='message' 事件（最多 limit 条）。"""
        ...

    def write_chunks(self, rows: list[ChunkRow], cursor: int) -> int:
        """同一事务内插入 rows（主键已存在则跳过）并把位点设为 cursor；返回新插入行数。"""
        ...

    def reset(self) -> None:
        """同一事务内清空拒收记录、向量和 chunk，位点归零；向量空间行保留。

        必须用 DELETE：TRUNCATE 不受 MVCC 保护，与在线联合备份的单快照并发时，
        备份会得到“chunk 为空、位点仍是旧值”的不一致数据。"""
        ...

    # ---------------------------------------------------------------- 向量
    def ensure_space(self, embedder) -> str:
        """按 embedder 的 provider/model/维度派生本域空间（不存在则建，status=active）。"""
        ...

    def chunks_missing_vectors(self, space_id: str, limit: int) -> list[ChunkRow]:
        """当前空间缺向量、且未被该空间记为拒收的 chunk，按 (seq, chunk_index) 升序。"""
        ...

    def write_vectors(self, space_id: str,
                      items: list[tuple[str, int, list[float]]]) -> int:
        """写入 (event_id, chunk_index, embedding)；对应 chunk 已不存在的项跳过。返回写入数。"""
        ...

    def reject_chunks(self, space_id: str, items: list[tuple[str, int, str]]) -> int:
        """记录该空间确定性拒收的 (event_id, chunk_index, reason)：之后不再列入缺向量，也不再请求。

        reason 只放错误码或类别，不放原文。对应 chunk 已不存在的项跳过，已记录的项保持原记录；
        返回新写入行数。"""
        ...

    def missing_vector_count(self, space_id: str) -> int:
        """缺向量、且未被该空间记为拒收的 chunk 数。"""
        ...

    def retire_other_spaces(self, space_id: str) -> int:
        """删除本域其他空间的向量和拒收记录并标记 archived；返回删除的向量行数。"""
        ...

    def vector_search(self, space_id: str, vector: list[float], k: int, *,
                      role: str | None = None, since: datetime | None = None,
                      until: datetime | None = None,
                      exclude_event_ids: Sequence[str] | None = None) -> list[VectorHit]:
        """当前空间精确余弦检索，只返回仍存在的 chunk；since 含、until 不含。

        exclude_event_ids 里的消息（可给单个字符串；空值忽略）的 chunk 在取前 k 个之前就排除，
        不占 k：排除发生在检索之后会让被排除的消息把结果占满。"""
        ...

    # ---------------------------------------------------------------- 关键词语料
    def corpus_fingerprint(self) -> tuple[int, int]:
        """(chunk 总数, 最大 seq)；任何增删都会改变它。"""
        ...

    def iter_corpus(self, after_seq: int = 0) -> Iterator[ChunkRow]:
        """seq 大于 after_seq 的 chunk，按 (seq, chunk_index) 升序（0 = 全部）。

        chunk 只追加（重建除外），检索侧据此增量扩充关键词索引。"""
        ...

    # ---------------------------------------------------------------- 时间线
    def entry(self, event_id: str) -> TimelineEntry | None:
        """已入库的可见消息；不在索引范围内（未入库或被排除）时返回 None。"""
        ...

    def entries_before(self, seq: int, limit: int) -> list[TimelineEntry]:
        """紧邻 seq 之前的 limit 条可见消息，按 seq 升序返回。"""
        ...

    def entries_after(self, seq: int, limit: int) -> list[TimelineEntry]:
        """紧邻 seq 之后的 limit 条可见消息，按 seq 升序返回。"""
        ...

    def count_between(self, seq_low: int, seq_high: int) -> int:
        """seq 严格介于两者之间的可见消息条数。"""
        ...

    def message_texts(self, event_ids: list[str]) -> dict[str, str]:
        """权威正文：events.payload.content（不是 chunk 拼接）。"""
        ...

    def message_chunks(self, event_id: str) -> list[str]:
        """该消息的 chunk 文本，按 chunk_index 升序。"""
        ...

    # ---------------------------------------------------------------- 观测
    def stats(self, space_id: str | None) -> dict:
        """messages、chunks、vectors、missing_vectors、rejected_vectors、cursor、latest_message_seq。"""
        ...
