"""knowledge/gallery ——图库子包（A9a）。

- ``store``：条目/相册/标签/最近删除的 PG 读写；
- ``service``：图片入库（caption → 正文 → 切块）、备注/相册/标签、文本检索、
  最近删除与存储占用。

图库是内置知识库 ``gallery``（类型 image），AI 访问默认关闭；契约见
.agent/docs/notes/design/knowledge-gallery.md。
"""

from __future__ import annotations

from src.knowledge.gallery.service import (
    TRASH_RETENTION_DAYS,
    GalleryError,
    GalleryService,
)
from src.knowledge.gallery.store import GalleryStore

__all__ = [
    "TRASH_RETENTION_DAYS",
    "GalleryError",
    "GalleryService",
    "GalleryStore",
]
