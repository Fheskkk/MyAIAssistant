"""tools/families.py ——工具家族的单一来源（A6）。

知识工具只有一套名字：主对话白名单与定时任务执行体白名单都从这里取，不再各写
一份。本模块零运行时依赖（不 import 注册表/执行器），kernel 侧的冻结常量可以安全
引用它。

- `KNOWLEDGE_TOOL_NAMES`：知识目录、检索与续读的正式工具名（`@tool` 在 builtin
  注册；目录与检索本体都在后端按库授权过滤，只列/只搜 `ai_access=true` 的库）。

旧 `file_search` 工具名已下线：大文件检索合并为
`knowledge_search(scope="files")`，不再提供第二个工具名或按需注册面。

纪律：新增知识工具只改这里；不要再在执行体白名单里手写工具名。
"""

from __future__ import annotations

KNOWLEDGE_TOOL_NAMES = frozenset({
    "knowledge_libraries", "knowledge_search", "knowledge_read",
})

# AI 文档区（笔记）工具：主对话可写，任务体/定时环只读（见 .agent/docs/notes/design/ai-workspace.md §3.4）。
# 写类工具集 = NOTES_TOOL_NAMES - NOTES_READ_TOOL_NAMES，权限矩阵从这里取，不在
# 执行体白名单里手写名字。
NOTES_TOOL_NAMES = frozenset({
    "notes_list", "notes_read", "notes_search", "notes_write", "notes_mkdir",
    "notes_move", "notes_delete", "notes_restore",
    "notes_trash_list", "notes_trash_empty",
})
NOTES_READ_TOOL_NAMES = frozenset({
    "notes_list", "notes_read", "notes_search", "notes_trash_list",
})

__all__ = ["KNOWLEDGE_TOOL_NAMES", "NOTES_TOOL_NAMES", "NOTES_READ_TOOL_NAMES"]
