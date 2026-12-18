"""tools/families.py ——工具家族的单一来源（A6）。

知识工具只有一套名字：主对话白名单与定时任务执行体白名单都从这里取，不再各写
一份。本模块零运行时依赖（不 import 注册表/执行器），kernel 侧的冻结常量可以安全
引用它。

- `KNOWLEDGE_TOOL_NAMES`：知识检索与续读的正式工具名（`@tool` 在 builtin 注册；
  检索本体在后端按库授权过滤，未授权库检索不到）。
- `KNOWLEDGE_COMPAT_ALIAS_NAMES`：已合并的兼容别名——`file_search` 等价于
  `knowledge_search(scope="files")`；工具名与按需注册时机（大文件入库触发）不变。
- `KNOWLEDGE_FAMILY_NAMES`：知识家族全集（正式名 + 兼容别名）。

纪律：新增知识工具只改这里；不要再在执行体白名单里手写工具名。
"""

from __future__ import annotations

KNOWLEDGE_TOOL_NAMES = frozenset({"knowledge_search", "knowledge_read"})

KNOWLEDGE_COMPAT_ALIAS_NAMES = frozenset({"file_search"})

KNOWLEDGE_FAMILY_NAMES = KNOWLEDGE_TOOL_NAMES | KNOWLEDGE_COMPAT_ALIAS_NAMES

__all__ = [
    "KNOWLEDGE_TOOL_NAMES",
    "KNOWLEDGE_COMPAT_ALIAS_NAMES",
    "KNOWLEDGE_FAMILY_NAMES",
]
