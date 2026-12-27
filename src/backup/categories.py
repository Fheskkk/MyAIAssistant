"""备份数据类别与存储映射（单一真值源）。

七个可勾选类别（粗粒度、用户可理解）：
- account      账号与资料：用户名、助手名、聊天头像；
- avatar       虚拟形象：Live2D 形象目录、默认形象状态与当前形象/开关；
- conversation 对话与记忆：事件流、任务/安排、对话附件与对话检索索引；
- knowledge    用户知识库：日记、图库、上传资料/自建库及其知识域向量；
- notes        AI 的笔记：独立 Markdown 与回收站（不进数据库/向量/RAG）；
- soul         灵魂：人格/价值观/关系正文、历史与提炼账本；
- accounting   账本：独立 SQLite 账本。

另有始终包含的“系统基础”（服务端身份、受保护删除控制记录、包元数据）和
明确排除的运行时/派生数据。所有持久化入口都必须在这里登记；生成备份时发现
未登记入口会失败，防止漏备。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CategorySpec:
    key: str
    name: str
    description: str


CATEGORY_SPECS: tuple[CategorySpec, ...] = (
    CategorySpec(
        "account", "账号与资料",
        "用户名、助手名、AI 与用户的聊天头像",
    ),
    CategorySpec(
        "avatar", "虚拟形象",
        "桌面 Live2D 形象模型、默认形象、当前形象与开关",
    ),
    CategorySpec(
        "conversation", "对话与记忆",
        "聊天记录、任务、安排/提醒、对话附件与对话检索记忆",
    ),
    CategorySpec(
        "knowledge", "用户知识库",
        "日记、图库、上传资料、自建/默认知识库与最近删除",
    ),
    CategorySpec(
        "notes", "AI 的笔记",
        "AI 整理维护的 Markdown 笔记与回收站（不做 RAG）",
    ),
    CategorySpec(
        "soul", "灵魂",
        "人格、价值观、关系记录、历史版本与提炼账本",
    ),
    CategorySpec(
        "accounting", "账本",
        "收支记录与分类",
    ),
)

CATEGORY_KEYS: tuple[str, ...] = tuple(spec.key for spec in CATEGORY_SPECS)
CATEGORY_BY_KEY = {spec.key: spec for spec in CATEGORY_SPECS}

# 业务表全集（与 migrations 及 src/storage/joint_backup.py 的 _TABLES 同口径；
# 新增持久表必须同时登记到某个类别或明确排除）。
ALL_BUSINESS_TABLES: tuple[str, ...] = (
    "events",
    "event_outbox",
    "projection_offsets",
    "conversations",
    "conversation_messages",
    "vector_spaces",
    "knowledge_libraries",
    "knowledge_document_tombstones",
    "knowledge_library_tombstones",
    "knowledge_documents",
    "knowledge_document_versions",
    "knowledge_chunks",
    "knowledge_chunk_vectors",
    "knowledge_index_jobs",
    "knowledge_gallery_albums",
    "knowledge_gallery_tags",
    "knowledge_gallery_items",
    "knowledge_gallery_item_tags",
    "knowledge_trash_items",
    "knowledge_trash_files",
    "vector_space_jobs",
    "vector_space_pauses",
    "retrieval_settings",
    "agent_runs",
    "background_tasks",
    "conversation_chunks",
    "conversation_chunk_vectors",
    "conversation_vector_rejects",
    "conversation_index_state",
)

# 每个类别拥有（整表替换/导出）的表；共享向量表单独按域过滤。
CATEGORY_TABLES: dict[str, tuple[str, ...]] = {
    "conversation": (
        "events",
        "event_outbox",
        "projection_offsets",
        "conversations",
        "conversation_messages",
        "agent_runs",
        "background_tasks",
        "conversation_chunks",
        "conversation_chunk_vectors",
        "conversation_vector_rejects",
        "conversation_index_state",
    ),
    "knowledge": (
        "knowledge_libraries",
        "knowledge_documents",
        "knowledge_document_versions",
        "knowledge_chunks",
        "knowledge_chunk_vectors",
        "knowledge_index_jobs",
        "knowledge_gallery_albums",
        "knowledge_gallery_tags",
        "knowledge_gallery_items",
        "knowledge_gallery_item_tags",
        "knowledge_document_tombstones",
        "knowledge_library_tombstones",
        "knowledge_trash_items",
        "knowledge_trash_files",
        "retrieval_settings",
    ),
    "account": (),
    "avatar": (),
    "notes": (),
    "soul": (),
    "accounting": (),
}

SHARED_VECTOR_TABLES: tuple[str, ...] = (
    "vector_spaces",
    "vector_space_jobs",
    "vector_space_pauses",
)

# 含向量空间的类别：它们的 domain 与类别同名（conversation / knowledge）。
VECTOR_DOMAIN_BY_CATEGORY = {
    "conversation": "conversation",
    "knowledge": "knowledge",
}

# 目录型数据（相对数据根）。恢复时这些目录由该类别拥有：整目录替换；快照中
# 缺席时目标目录也会被移除，确保真正回到快照状态。
CATEGORY_DIRS: dict[str, tuple[str, ...]] = {
    "account": ("brand",),
    "avatar": ("avatars",),
    "conversation": ("spool",),
    "knowledge": ("diary", "diary_versions", "knowledge_trash"),
    "notes": ("notes", "notes_trash"),
    "soul": ("soul", "soul_versions"),
    "accounting": (),
}

# 文件型状态（相对数据根，精确文件；按类别拥有）。
CATEGORY_STATE_FILES: dict[str, tuple[str, ...]] = {
    "account": ("state/identity_names.json",),
    "avatar": ("state/default_avatar.json",),
    "conversation": (),
    "knowledge": ("state/diary_versions.json", "state/library_access.json"),
    "notes": ("state/notes.json",),
    "soul": (
        "state/soul_versions.json",
        "state/soul_consumption.json",
        "state/soul_cursor.json",
    ),
    "accounting": (),
}

# 派生/临时位置：恢复对应类别后清理，由启动对账重建（相对数据根）。
CATEGORY_DERIVED_CLEANUP: dict[str, tuple[str, ...]] = {
    "conversation": (
        "intention.json", "scheduled_tasks.json", "data/state/session_snapshot.json",
    ),
    "knowledge": ("knowledge", "thumbnails"),
    "notes": ("notes_tmp",),
    "soul": (),
    "account": (),
    "avatar": (),
    "accounting": (),
}

# 不属于数据类别、但必须随每份备份保存的系统基础文件（相对数据根）。
CORE_FILES: tuple[tuple[str, str], ...] = (
    ("server_identity.json", "identity/server_identity.json"),
    # 删除控制记录单独保护；恢复策略见 restore.py。
    ("state/deletion_control.json", "protected/deletion_control.json"),
)

# 数据根顶层允许存在的持久入口（其余非隐藏入口视为未登记 → 备份失败）。
DATA_ROOT_ALLOWED_ENTRIES = frozenset({
    # 用户数据目录
    "assets", "avatars", "brand", "diary", "diary_versions", "knowledge",
    "knowledge_trash", "notes", "notes_trash", "soul", "soul_versions",
    "spool", "state", "configs",
    # 派生/临时/日志/运行时
    "knowledge_tmp", "notes_tmp", "thumbnails", "logs", "data",
    # 单文件
    "intention.json", "scheduled_tasks.json", "accounting.db", "accounting.db-journal",
    "accounting.db-wal", "accounting.db-shm",
    "server_identity.json", "server_identity.lock",
    "restore-complete.json",
    # 运行标记/锁
    ".assistant-profile", ".assistant.lock",
})

# 恢复时由 restore 逻辑显式处理的派生清理入口。
DERIVED_TOP_LEVEL = frozenset({"knowledge", "thumbnails", "notes_tmp", "data"})

# 个人配置中虚拟形象相关的安全键（只提取这些，不复制整份配置/密钥）。
AVATAR_CONFIG_KEYS = ("enabled", "active_skin", "default_avatar")

# 默认时间：03:17，避开 03:33 的夜间摄取/灵魂演化。
DEFAULT_SCHEDULE_TIME = "03:17"
DEFAULT_RETENTION_KEEP = 30


def all_categories() -> list[CategorySpec]:
    return list(CATEGORY_SPECS)


def category_options() -> list[dict]:
    return [
        {"key": spec.key, "name": spec.name, "description": spec.description}
        for spec in CATEGORY_SPECS
    ]