"""knowledge/ports.py ——KnowledgeBase 构造面的可注入端口。

两缝（提取器注册表/清洗策略不在此列）：
- 切块策略 `Chunker`：`chunk(doc) -> list[str]`；默认 `DefaultChunker` 按
  装箱/硬切口径切块（target/hard_max 来自生效配置）。
- 检索器 `Searcher`：`search(query, k, session_id) -> list[Chunk]`；默认
  `CollectionSearchPort` 合并 permanent 与会话 collection 的命中，按相似度
  降序并截断到 k（只读，不凭空建 collection）。
知识 chunk 的向量由检索层补嵌（`PgKnowledgeCollections` 的
reindex 钩子 → `PgKnowledgeRetriever.reindex`），本域零嵌入调用。

端口只描述装配面；注入面均为关键字-only 构造参数。
"""

from __future__ import annotations

from src.knowledge.chunking import chunk_doc
from src.knowledge.config import KnowledgeConfig
from src.knowledge.names import PERMANENT_COLLECTION, session_collection
from src.common.chunk import Chunk
from src.storage import file_parser as _file_parser


class DefaultChunker:
    """切块策略默认实现（参数来自生效配置）。"""

    def __init__(self, config: KnowledgeConfig | None = None) -> None:
        config = config if config is not None else KnowledgeConfig()
        self._target = int(config.chunk_target_chars)
        self._hard_max = int(config.chunk_hard_max_chars)

    def chunk(self, doc: _file_parser.ParsedDoc) -> list[str]:
        return chunk_doc(doc, self._target, self._hard_max)


class CollectionSearchPort:
    """检索器默认实现：经知识集合面查询 permanent 与会话 collection。"""

    def __init__(self, collections) -> None:
        self._collections = collections

    def search(self, query: str, k: int, session_id: str | None = None,
               filters: dict | None = None) -> list[Chunk]:
        which = str(session_id or "").strip() or None
        q = str(query or "")
        kk = max(1, int(k))
        # 按 metadata 过滤（如 library_id）只作用于检索查询面；
        # 缺省 None = 全库（模型工具面不暴露该参数）。
        where = dict(filters) if filters else None
        hits = self._collections.query_collection(
            PERMANENT_COLLECTION, q, kk, where=where
        )
        if which:
            hits += self._collections.query_collection(
                session_collection(which), q, kk, where=where
            )
        hits.sort(key=lambda h: float(h.get("similarity") or 0.0), reverse=True)
        return [
            Chunk(content=hit["document"], metadata=dict(hit.get("metadata") or {}))
            for hit in hits[:kk]
        ]
