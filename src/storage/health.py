"""storage/health.py —— PostgreSQL/pgvector、投影与本地资产目录健康读面。

只发起只读连接/查询和文件 stat/枚举，不修改业务数据。响应不包含 DSN、密钥或
宿主机绝对路径。资产目录是资产的唯一权威。
"""

from __future__ import annotations

import os
from pathlib import Path

from loguru import logger

_DEFAULT_DSN = "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
_DEFAULT_SCHEMA = "public"
# PG-only 运行形态：结构化的唯一权威是 PostgreSQL；资产权威是本地目录。
_AUTHORITY = {"events": "postgres", "vectors": "postgres", "assets": "filesystem"}


def _default_pg_connect(dsn: str, **kwargs):
    import psycopg

    return psycopg.connect(dsn, **kwargs)


def _check_postgres(dsn: str, connect) -> dict:
    try:
        with connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cursor:
                cursor.execute("SELECT version()")
                version = cursor.fetchone()[0]
                cursor.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
                row = cursor.fetchone()
        return {
            "status": "ok",
            "version": version,
            "pgvector": {"installed": row is not None, "version": row[0] if row else None},
        }
    except Exception as exc:  # noqa: BLE001 — 健康检查降级，不影响其他面板
        logger.warning("PostgreSQL 健康检查失败（{}）", exc.__class__.__name__)
        return {"status": "error", "error": "health_check_failed"}


def _check_projection_lag(dsn: str, schema: str, connect) -> dict:
    """消息投影滞后（conversations offset vs 最大 message 事件 seq）。"""
    try:
        with connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cursor:
                cursor.execute(f'SET search_path TO "{schema}"')
                cursor.execute(
                    "SELECT COALESCE(max(seq), 0) FROM events "
                    "WHERE type = 'message' AND session_id IS NOT NULL"
                )
                row = cursor.fetchone()
                max_message = int(row[0]) if row is not None else 0
                cursor.execute("SELECT seq FROM projection_offsets WHERE name = 'conversations'")
                offset_row = cursor.fetchone()
        applied = int(offset_row[0]) if offset_row is not None else 0
        lag = max(0, max_message - applied)
        return {
            "status": "ok" if lag == 0 else "lagging",
            "lag_events": lag,
            "applied_seq": applied,
        }
    except Exception as exc:  # noqa: BLE001 — 只降级该检查项
        logger.warning("投影滞后检查失败（{}）", exc.__class__.__name__)
        return {"status": "error", "error": "health_check_failed"}


def _check_filesystem_assets(data_root) -> dict:
    """盘点正式资产目录；不读取全文，完整摘要校验归低频维护/恢复对账。"""
    from src.storage.assets import AssetStore

    try:
        store = AssetStore(Path(data_root))
        report = store.reconcile()
        abnormal = bool(report["duplicate_asset_ids"] or report["invalid_names"])
        return {
            "status": "missing" if abnormal else "ok",
            "files": report["files"],
            "bytes": report["bytes"],
            "by_category": report["by_category"],
            "stale_incoming": len(report["stale_incoming"]),
            "trash_files": report["trash_files"],
            "duplicate_asset_ids": report["duplicate_asset_ids"][:20],
            "invalid_names": report["invalid_names"][:20],
        }
    except Exception as exc:  # noqa: BLE001 — 只降级该检查项
        logger.warning("本地资产健康检查失败（{}）", exc.__class__.__name__)
        return {"status": "error", "error": "health_check_failed"}


def collect(environ=None, *, pg_connect=None, data_root=None) -> dict:
    """返回当前存储健康与权威后端；连接失败只降级对应服务。"""
    env = os.environ if environ is None else environ
    dsn = str(env.get("ASSISTANT_POSTGRES_DSN") or _DEFAULT_DSN)
    schema = str(env.get("ASSISTANT_POSTGRES_SCHEMA") or _DEFAULT_SCHEMA)
    from src.storage import asset_backend_name

    asset_backend = asset_backend_name(env)
    connect = pg_connect or _default_pg_connect
    authority = dict(_AUTHORITY)
    authority["assets"] = asset_backend
    if data_root is None:
        from src.common import paths

        data_root = paths.data_root(env)
    result = {
        "authority": authority,
        "postgres": _check_postgres(dsn, connect),
        "projection": _check_projection_lag(dsn, schema, connect),
        "assets": _check_filesystem_assets(data_root),
    }
    return result
