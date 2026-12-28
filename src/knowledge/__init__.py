"""knowledge/ ——知识库独立域。

我是：知识面的全部语义——collection 命名、三层路由、切块与结构化摘要、
pending 注入源、delete/meta 与 file_search 后端；配置面由
`configs/knowledge.yaml`（tracked 出厂默认 + `knowledge.local.yaml` 覆盖层）
驱动，全部键带代码级同值默认。我不是：上传协议面（adapters/web）、工具注册表
（tools 经 storage/extension 槽位协作）。

依赖方向：knowledge → common/storage 合法；禁止
knowledge → memory/tools/adapters/speech。共享数据类型 Chunk 定义在
`common/chunk`，由本包原样导出。

公开导出面：
- KnowledgeBase；Chunk；knowledge_* collection 命名函数与 MODE_* 常量；
- 配置面 KnowledgeConfig / load_knowledge_config / load_library_plans / load_global_plan / 出厂默认常量。
"""

from __future__ import annotations

from src.knowledge.base import KnowledgeBase
from src.knowledge.chunking import structured_summary
from src.knowledge.citations import Citation, attach_citations, build_citations
from src.knowledge.config import (
    CHUNK_HARD_MAX_CHARS,
    CHUNK_TARGET_CHARS,
    FILE_SEARCH_K,
    INGEST_BACKFILL_LIMIT,
    INGEST_PREWARM_MONTHS,
    LARGE_TIER_MIN_CHARS,
    PENDING_LIMIT,
    SMALL_TIER_MAX_CHARS,
    SUMMARY_MAX_CHARS,
    SUMMARY_MAX_SECTIONS,
    TRASH_RETENTION_DAYS,
    IngestConfig,
    KnowledgeConfig,
    TrashConfig,
    load_global_plan,
    load_ingest_config,
    load_knowledge_config,
    load_libraries_config,
    load_library_plans,
    load_trash_config,
)
from src.knowledge.libraries import (
    LibraryReconciler,
    LibraryRegistry,
    build_library_definitions,
)
from src.knowledge.names import (
    MODE_FILE_SEARCH,
    MODE_INDEXED,
    MODE_INJECTED,
    PERMANENT_COLLECTION,
    file_collection,
)
from src.common.chunk import Chunk
from src.knowledge.index import IndexReport, IngestIndexer
from src.knowledge.schedule import IngestScheduler, MODE_BACKFILL, MODE_INCREMENTAL

__all__ = [
    "CHUNK_HARD_MAX_CHARS",
    "CHUNK_TARGET_CHARS",
    "Chunk",
    "Citation",
    "FILE_SEARCH_K",
    "INGEST_BACKFILL_LIMIT",
    "INGEST_PREWARM_MONTHS",
    "IndexReport",
    "IngestConfig",
    "IngestIndexer",
    "IngestScheduler",
    "KnowledgeBase",
    "KnowledgeConfig",
    "LARGE_TIER_MIN_CHARS",
    "LibraryReconciler",
    "LibraryRegistry",
    "attach_citations",
    "build_citations",
    "build_library_definitions",
    "MODE_BACKFILL",
    "MODE_FILE_SEARCH",
    "MODE_INCREMENTAL",
    "MODE_INDEXED",
    "MODE_INJECTED",
    "PENDING_LIMIT",
    "PERMANENT_COLLECTION",
    "SMALL_TIER_MAX_CHARS",
    "SUMMARY_MAX_CHARS",
    "SUMMARY_MAX_SECTIONS",
    "TRASH_RETENTION_DAYS",
    "TrashConfig",
    "file_collection",
    "load_ingest_config",
    "load_knowledge_config",
    "load_libraries_config",
    "load_global_plan",
    "load_library_plans",
    "load_trash_config",
    "structured_summary",
]
