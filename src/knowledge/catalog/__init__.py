"""knowledge/catalog ——知识库实体子包（A9a）。

- ``store``：``knowledge_libraries`` / ``knowledge_index_jobs`` 的 PG 读写；
- ``service``：库 CRUD、保护位、软删除、逐库索引状态与重建编排、库目录并集。

契约见 .agent/docs/notes/design/knowledge-gallery.md。
"""

from __future__ import annotations

from src.knowledge.catalog.service import LIBRARY_TYPES, LibraryError, LibraryService
from src.knowledge.catalog.store import LibraryStore

__all__ = ["LIBRARY_TYPES", "LibraryError", "LibraryService", "LibraryStore"]
