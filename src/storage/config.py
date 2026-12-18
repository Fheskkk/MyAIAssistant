"""storage/config.py ——运行时存储形态解析：PostgreSQL 单一结构化权威。

存储形态：
- 事件、知识、检索统一使用 PostgreSQL/pgvector；
- 资产统一使用本地文件系统；
- 未知或非法存储值启动时明确拒绝，不允许运行时读写或故障回退到其他存储。

启动入口（``src.main`` 的 serve / ``--ingest-now`` / ``--refine-now`` /
``--reindex-conversations``）在读取 ``.env`` 后调用
:func:`apply_storage_defaults`：校验显式配置、把缺省值写回进程环境，供下游库级
分支（reader/state_store 等）统一读到 PG 配置。

库级读取（未经过启动装配的测试、独立维护脚本）在未设置开关时返回 None；显式
非法值始终拒绝，未知存储不得回退。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

DEFAULT_DSN = "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
DEFAULT_SCHEMA = "public"

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class StorageConfig:
    """解析后的存储形态（DSN 不进入 repr，避免日志泄漏）。"""

    event: str
    knowledge: str
    retrieval: str
    asset: str
    dsn: str = field(repr=False)
    schema: str


def read_backend(environ, key: str) -> str | None:
    """读取单个结构化存储开关：未设置 → None；非 postgres 值 → ValueError。"""
    env = os.environ if environ is None else environ
    raw = env.get(key)
    value = str(raw if raw is not None else "").strip().lower()
    if not value:
        return None
    if value != "postgres":
        raise ValueError(f"{key} 仅支持 postgres；当前为 {value!r}")
    return value


def _backend(env, key: str, *, default: str) -> str:
    return read_backend(env, key) or default


def _dsn(env) -> str:
    value = str(env.get("ASSISTANT_POSTGRES_DSN") or DEFAULT_DSN).strip()
    if not value:
        raise ValueError("ASSISTANT_POSTGRES_DSN 不能为空")
    return value


def _schema(env) -> str:
    value = str(env.get("ASSISTANT_POSTGRES_SCHEMA") or DEFAULT_SCHEMA).strip()
    if not _SCHEMA_RE.fullmatch(value):
        raise ValueError(f"非法 PostgreSQL schema 名: {value!r}")
    return value


def resolve_storage_config(environ=None) -> StorageConfig:
    """解析并校验运行时存储形态；任何非法值都直接 ValueError。"""
    env = os.environ if environ is None else environ
    from src.storage import asset_backend_name

    return StorageConfig(
        event=_backend(env, "ASSISTANT_EVENT_STORE", default="postgres"),
        knowledge=_backend(env, "ASSISTANT_KNOWLEDGE_STORE", default="postgres"),
        retrieval=_backend(env, "ASSISTANT_RETRIEVAL_STORE", default="postgres"),
        asset=asset_backend_name(env),
        dsn=_dsn(env),
        schema=_schema(env),
    )


def apply_storage_defaults(environ=None) -> StorageConfig:
    """启动早期调用：校验配置并把缺省值写回进程环境。

    写回是必要的：下游库级分支（``storage.reader`` / ``storage.state_store``）
    按环境变量判定后端；启动后必须让它们看到与装配一致的 PostgreSQL。
    """
    env = os.environ if environ is None else environ
    config = resolve_storage_config(env)
    defaults = {
        "ASSISTANT_EVENT_STORE": config.event,
        "ASSISTANT_KNOWLEDGE_STORE": config.knowledge,
        "ASSISTANT_RETRIEVAL_STORE": config.retrieval,
    }
    for key, value in defaults.items():
        if not str(env.get(key) or "").strip():
            env[key] = value
    return config


def redact_dsn(text: str) -> str:
    """日志/错误文本脱敏：移除 postgres DSN 的用户与口令段。"""
    return re.sub(r"postgres(?:ql)?://[^\s'\"]+", "postgresql://***", str(text))


def event_postgres_config(environ=None) -> tuple[str, str] | None:
    """事件开关 → (dsn, schema)；未设置返回 None，非法值拒绝。"""
    env = os.environ if environ is None else environ
    if read_backend(env, "ASSISTANT_EVENT_STORE") is None:
        return None
    return _dsn(env), _schema(env)


def knowledge_postgres_config(environ=None) -> tuple[str, str] | None:
    """知识开关 → (dsn, schema)；未设置返回 None，非法值拒绝。"""
    env = os.environ if environ is None else environ
    if read_backend(env, "ASSISTANT_KNOWLEDGE_STORE") is None:
        return None
    return _dsn(env), _schema(env)


def build_event_store(root, environ=None, *, message_view=None):
    """构造运行时唯一事件 writer（PG）；配置缺席视为装配错误，不回退其他存储。

    ``message_view`` 为会话读模型映射端口，由装配根（main）注入投影层实现；
    本函数只做透传，storage 不导入 projections。
    """
    from src.storage.pg_event_store import PgEventStore

    config = resolve_storage_config(environ)
    return PgEventStore(
        config.dsn, root=root, schema=config.schema, message_view=message_view)
