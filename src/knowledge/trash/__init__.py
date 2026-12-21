"""knowledge/trash ——统一「最近删除」回收站（资料 / 图库 / 自建知识库）。

- ``store``：``knowledge_trash_items`` / ``knowledge_trash_files`` 的 PG 读写面，
  以及与回收状态同事务的文档状态位、墓碑、向量摘除与永久清理；
- ``service``：回收目录（``data/knowledge_trash/<library_id>/``）原件搬运、
  共享资产保护、恢复/清空/到期清理与分页查询。

设计约束见 migrations/018_knowledge_trash.sql 与 docs/features.md。
"""

from __future__ import annotations

from src.knowledge.trash.service import (
    DEFAULT_RETENTION_DAYS,
    TrashError,
    TrashService,
    trash_root_for,
)
from src.knowledge.trash.store import TrashStore

__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "TrashError",
    "TrashService",
    "TrashStore",
    "trash_root_for",
]
