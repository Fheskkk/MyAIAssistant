"""notes/config.py —— AI 文档区（笔记）的目录名、命名规则与限额常量。

我是：笔记域的**安全属性**常量（上限写死，不做配置家族），以及路径命名规则的
数据表（禁止字符 / Windows 保留名 / 扩展名）。我不是：可调部署口味——限额是
防越界与防撑爆的硬顶，开放配置等于开放攻击面（见 .agent/docs/notes/design/ai-workspace.md §8.2）。

目录口径（与设计文档一致）：
- ``data/notes/``        AI 文档区本体（唯一权威，用户只读可见）
- ``data/notes_trash/``  回收站（在文档根之外，AI 的树里看不到）
- ``data/notes_tmp/``    原子写临时区（在文档根之外，树扫描不会被半截文件污染）
"""

from __future__ import annotations

# ---------------------------------------------------------------- 目录名

DATA_DIR_NAME = "notes"
TRASH_DIR_NAME = "notes_trash"
TMP_DIR_NAME = "notes_tmp"

# 回收站/清理位点（governance 原子 JSON：<数据根>/state/notes.json）
STATE_NAME = "notes"
# 跨进程写锁文件名（<数据根>/state/notes.lock）
LOCK_NAME = "notes"

# ---------------------------------------------------------------- 限额

MAX_FILE_BYTES = 262_144  # 单文件 256 KiB（读与写两侧都校验）
MAX_WRITE_BYTES = 32_768  # 单次 notes_write 的 content 上限（UTF-8 字节）
MAX_TOTAL_BYTES = 20_971_520  # 文档区总容量 20 MiB
MAX_FILES = 500  # .md 文件数上限
MAX_DIRS = 200  # 目录数上限
MAX_DEPTH = 6  # 相对 notes/ 的最大层级（目录与文件都算）
MAX_SEGMENT_CHARS = 60  # 单段名字长度（Unicode 码位）
MAX_PATH_CHARS = 300  # 相对路径总长度

LIST_MAX_ENTRIES = 200  # notes_list 单次最多列 200 项
READ_MAX_LINES = 200  # notes_read 默认/硬上限行数
READ_MAX_CHARS = 6_000  # notes_read 正文字符硬上限（保证 < 执行边界 8000）
SEARCH_MAX_RESULTS_DEFAULT = 50  # notes_search 缺省最多返回条数
SEARCH_MAX_RESULTS_MAX = 200  # notes_search max_results 硬上限
SEARCH_MAX_CHARS = 6_000  # notes_search 返回文本字符硬上限（保证 < 执行边界 8000）
SEARCH_SNIPPET_CHARS = 120  # notes_search 每条命中内容片段的最大字符数
TRASH_LIST_MAX_ENTRIES = 100  # notes_trash_list 单次最多显示条数
TRASH_LIST_MAX_CHARS = 6_000  # notes_trash_list 返回文本字符硬上限（保证 < 执行边界 8000）
TREE_MAX_ENTRIES = 1_000  # GET /notes/tree 防御性上限（正常配额下达不到）
DELETE_MAX_ENTRIES = 50  # 删目录时子树条目上限（超过要求分批）

TRASH_RETENTION_DAYS = 30  # 回收站保留天数
TRASH_MAX_ENTRIES = 1_000  # 回收站条目数上限
TRASH_MAX_BYTES = 52_428_800  # 回收站 50 MiB 上限
PREWRITE_MAX_VERSIONS = 3  # 同路径覆盖快照保留份数
PREWRITE_MIN_BYTES = 8_192  # 低于此不加快照

WRITE_LOCK_BUDGET_S = 2.0  # 跨进程写锁重试预算（超时即失败，不阻塞）
LOCK_RETRY_INTERVAL_S = 0.1
TMP_MAX_AGE_S = 3_600  # notes_tmp/ 残留清理阈值（1 小时）
PURGE_INTERVAL_S = 3_600  # 回收站机会式清理的最小间隔（1 小时）

# ---------------------------------------------------------------- 命名规则

MARKDOWN_SUFFIX = ".md"

# 跨平台禁止字符（Windows 客户端展示/导出安全）：/ \ : * ? " < > |
FORBIDDEN_CHARS = frozenset('/\\:*?"<>|')

# Windows 保留设备名（忽略大小写与扩展名）
RESERVED_STEMS = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

__all__ = [
    "DATA_DIR_NAME",
    "TRASH_DIR_NAME",
    "TMP_DIR_NAME",
    "STATE_NAME",
    "LOCK_NAME",
    "MAX_FILE_BYTES",
    "MAX_WRITE_BYTES",
    "MAX_TOTAL_BYTES",
    "MAX_FILES",
    "MAX_DIRS",
    "MAX_DEPTH",
    "MAX_SEGMENT_CHARS",
    "MAX_PATH_CHARS",
    "LIST_MAX_ENTRIES",
    "READ_MAX_LINES",
    "READ_MAX_CHARS",
    "SEARCH_MAX_RESULTS_DEFAULT",
    "SEARCH_MAX_RESULTS_MAX",
    "SEARCH_MAX_CHARS",
    "SEARCH_SNIPPET_CHARS",
    "TRASH_LIST_MAX_ENTRIES",
    "TRASH_LIST_MAX_CHARS",
    "TREE_MAX_ENTRIES",
    "DELETE_MAX_ENTRIES",
    "TRASH_RETENTION_DAYS",
    "TRASH_MAX_ENTRIES",
    "TRASH_MAX_BYTES",
    "PREWRITE_MAX_VERSIONS",
    "PREWRITE_MIN_BYTES",
    "WRITE_LOCK_BUDGET_S",
    "LOCK_RETRY_INTERVAL_S",
    "TMP_MAX_AGE_S",
    "PURGE_INTERVAL_S",
    "MARKDOWN_SUFFIX",
    "FORBIDDEN_CHARS",
    "RESERVED_STEMS",
]
