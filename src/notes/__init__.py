"""notes/ ——AI 文档区（AI 的笔记）：只写 Markdown 的文档树，文件系统即唯一权威。

对外只有两件事：``NotesStore``（存储与安全边界，见 store.py）与错误家族
（errors.py，固定中文文案）。工具在 ``src/tools/notes_tools.py``，HTTP 只读面在
``src/adapters/web/routers/notes.py``；本包不建索引、不写 PostgreSQL、不发事件。
"""

from __future__ import annotations

from src.notes.store import NotesStore, Usage

__all__ = ["NotesStore", "Usage"]
