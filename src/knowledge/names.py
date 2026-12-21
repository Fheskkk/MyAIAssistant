"""knowledge/names.py ——知识面名面冻结（collection 命名与三档 mode 常量）。

名面是对外可观测的冻结面（collection 名与 mode 值不得改动）：
- knowledge_permanent          长期知识库（全部资料的归宿）
- knowledge_file_{kb_id}       大文件专属 collection（file_search 只检它）

会话临时资料作用域（session: / knowledge_session_*）已随单时间线下线；
历史行由迁移 020 归为普通 permanent 资料。

MODE_* 三值同样是公开可观测面（POST /files 响应 mode）。
"""

from __future__ import annotations

PERMANENT_COLLECTION = "knowledge_permanent"
_FILE_COLLECTION_PREFIX = "knowledge_file_"


def file_collection(kb_id: str) -> str:
    """大文件专属 collection 名（file_search 的检索域）。"""
    return f"{_FILE_COLLECTION_PREFIX}{kb_id}"


MODE_INJECTED = "injected"                  # 小档：全文注入不进库
MODE_INDEXED = "indexed"                    # 中档：摘要注入 + 全文入库
MODE_FILE_SEARCH = "indexed+file_search"    # 大档：中档 + 专属 collection + 工具
