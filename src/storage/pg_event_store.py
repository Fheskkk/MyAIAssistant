"""storage/pg_event_store.py ——PostgreSQL 事件事实源、事务 outbox 与会话投影。

PG-only 运行时的事件权威。append 在同一事务内串行续哈希链、写事件/按需 outbox、
更新会话读模型；进程内信箱在 put 后销账，启动只补投未销账项。
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg import errors
from psycopg.types.json import Jsonb

from src.events import (
    TIMELINE_EVENT_TYPES,
    Event,
    compute_content_hash,
    validate_payload,
)
from src.storage.errors import DuplicateEventError

_DEFAULT_DSN = "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_OUTBOX_TYPES = frozenset({"interactive_action", "command", "reminder"})
# 数据型（幂等）迁移：旧备份在空表上 apply_migrations 时已记入 schema_migrations，
# 但 COPY 回灌的是迁移前数据；恢复后需按备份版本决定重放一次把旧数据归一。
_DATA_MIGRATIONS = (
    "021_knowledge_session_scope_merge.sql",
    "023_gallery_note_body.sql",
    "024_remove_default_library.sql",
)


def postgres_config(environ=None) -> tuple[str, str] | None:
    """返回显式配置的 PG 地址；启动装配会写入当前默认值，非法值明确拒绝。"""
    from src.storage import config as storage_config

    return storage_config.event_postgres_config(environ)


def _row_event(row) -> Event:
    return Event(
        event_id=row[0],
        ts=row[1],
        version=row[2],
        type=row[3],
        session_id=row[4],
        payload=row[5],
        content_hash=row[6],
        prev_hash=row[7],
    )


def apply_migrations(dsn: str, schema: str = "public") -> None:
    """应用 migrations/*.sql（幂等）；所有表共用同一个 schema_migrations 版本表。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    with psycopg.connect(dsn) as conn:
        if schema != "public":
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        for path in sorted(_MIGRATIONS_DIR.glob("*.sql")):
            applied = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = %s", (path.name,)
            ).fetchone() if conn.execute(
                "SELECT to_regclass('schema_migrations')"
            ).fetchone()[0] else None
            if applied:
                continue
            # pgvector 扩展类型位于 public；仅该迁移文件临时扩展 search_path，
            # 其余语句（含 schema_migrations 定位）保持 schema-only，避免串到
            # public 下的同名迁移表。
            if path.name in ("005_pgvector.sql", "014_conversation_recall.sql") \
                    and schema != "public":
                conn.execute(f'SET search_path TO "{schema}", public')
            # 建表失败时异常原样上抛，连接随之回滚并关闭；不能放进 finally 再执行语句：
            # 失败事务会抛出 InFailedSqlTransaction，盖掉原始错误。
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute(f'SET search_path TO "{schema}"')
            conn.execute("INSERT INTO schema_migrations(version) VALUES (%s)", (path.name,))


def replay_data_migrations(conn, *, applied_versions) -> list[str]:
    """按备份记录的 schema 版本重放数据型幂等迁移，返回实际重放的文件名。"""
    applied = set(applied_versions or ())
    replayed: list[str] = []
    for name in _DATA_MIGRATIONS:
        if name in applied:
            continue
        path = _MIGRATIONS_DIR / name
        if not path.is_file():
            continue
        conn.execute(path.read_text(encoding="utf-8"))
        replayed.append(name)
    return replayed


_EVENT_COLUMNS = "event_id, ts_text, version, type, session_id, payload, content_hash, prev_hash"
# 对话时间线事件类型集合（常量来自 src.events，无外部输入，可安全内联）
_TIMELINE_TYPES_SQL = "(" + ", ".join(f"'{t}'" for t in TIMELINE_EVENT_TYPES) + ")"
_EVENT_COLUMNS_QUALIFIED = (
    "events.event_id, events.ts_text, events.version, events.type, events.session_id, "
    "events.payload, events.content_hash, events.prev_hash"
)


class PgEventStore:
    backend = "postgres"

    def __init__(self, dsn: str, *, root: Path, schema: str = "public",
                 message_view=None) -> None:
        """事件存储。

        ``message_view`` 为会话读模型映射端口（``Event -> dict``）：由装配根注入
        ``projections.conversations.message_view``，storage 不反向依赖投影层。
        端口缺席时 message 事件写入会显式失败（不做静默降级：读模型是
        /history 的事实面，缺投影写出的日志无法回放成会话）。
        """
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        self.root = Path(root)
        self._message_view = message_view if callable(message_view) else None
        apply_migrations(dsn, schema)

    def _connect(self):
        conn = psycopg.connect(self.dsn)
        conn.execute(f'SET search_path TO "{self.schema}"')
        return conn

    async def append(self, event: Event) -> None:
        event.content_hash = compute_content_hash(event)
        validate_payload(event.type, event.payload)
        try:
            with self._connect() as conn:
                with conn.transaction():
                    conn.execute("LOCK TABLE events IN SHARE ROW EXCLUSIVE MODE")
                    previous = conn.execute(
                        "SELECT content_hash FROM events ORDER BY seq DESC LIMIT 1"
                    ).fetchone()
                    event.prev_hash = previous[0] if previous else None
                    conn.execute(
                        """
                        INSERT INTO events(
                            event_id, ts, ts_text, day, version, type, session_id,
                            payload, content_hash, prev_hash
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            event.event_id,
                            datetime.fromisoformat(event.ts),
                            event.ts,
                            datetime.fromisoformat(event.ts).date(),
                            event.version,
                            event.type,
                            event.session_id,
                            Jsonb(event.payload),
                            event.content_hash,
                            event.prev_hash,
                        ),
                    )
                    if _needs_outbox(event):
                        conn.execute(
                            "INSERT INTO event_outbox(event_id, seq) VALUES (%s, %s)",
                            (event.event_id, _event_seq(conn, event.event_id)),
                        )
                    self._project_event(conn, event)
        except errors.UniqueViolation as exc:
            raise DuplicateEventError(f"PostgreSQL 已存在同事件或 content_hash: {event.event_id}") from exc

    async def append_many(self, events) -> None:
        """同一事务内批量追加多条事件（单次表锁、按序续哈希链）。

        供生命周期事件的批量落账使用（删库/清空最近删除等）：把 N 次独立事务
        的锁表与提交合并为一次；任一条不合法或重复则整批回滚并抛出。
        """
        items = list(events)
        if not items:
            return
        for event in items:
            event.content_hash = compute_content_hash(event)
            validate_payload(event.type, event.payload)
        try:
            with self._connect() as conn:
                with conn.transaction():
                    conn.execute("LOCK TABLE events IN SHARE ROW EXCLUSIVE MODE")
                    previous = conn.execute(
                        "SELECT content_hash FROM events ORDER BY seq DESC LIMIT 1"
                    ).fetchone()
                    prev_hash = previous[0] if previous else None
                    for event in items:
                        event.prev_hash = prev_hash
                        conn.execute(
                            """
                            INSERT INTO events(
                                event_id, ts, ts_text, day, version, type, session_id,
                                payload, content_hash, prev_hash
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                event.event_id,
                                datetime.fromisoformat(event.ts),
                                event.ts,
                                datetime.fromisoformat(event.ts).date(),
                                event.version,
                                event.type,
                                event.session_id,
                                Jsonb(event.payload),
                                event.content_hash,
                                event.prev_hash,
                            ),
                        )
                        if _needs_outbox(event):
                            conn.execute(
                                "INSERT INTO event_outbox(event_id, seq) VALUES (%s, %s)",
                                (event.event_id, _event_seq(conn, event.event_id)),
                            )
                        self._project_event(conn, event)
                        prev_hash = event.content_hash
        except errors.UniqueViolation as exc:
            raise DuplicateEventError(
                f"PostgreSQL 已存在同事件或 content_hash：{items[0].event_id}") from exc

    def _project_event(self, conn, event: Event) -> None:
        if event.type != "message" or event.session_id is None:
            return
        view_fn = self._message_view
        if view_fn is None:
            raise RuntimeError(
                "会话读模型投影端口未装配：PgEventStore 需要注入 message_view"
            )
        seq = _event_seq(conn, event.event_id)
        conn.execute(
            """
            INSERT INTO conversation_messages(seq, event_id, session_id, ts, message)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (event_id) DO NOTHING
            """,
            (seq, event.event_id, event.session_id, event.ts, Jsonb(view_fn(event))),
        )
        conn.execute(
            """
            INSERT INTO conversations(session_id, last_ts, last_seq) VALUES (%s, %s, %s)
            ON CONFLICT(session_id) DO UPDATE SET last_ts = EXCLUDED.last_ts, last_seq = EXCLUDED.last_seq
            WHERE conversations.last_seq < EXCLUDED.last_seq
            """,
            (event.session_id, event.ts, seq),
        )
        conn.execute(
            """
            INSERT INTO projection_offsets(name, seq) VALUES ('conversations', %s)
            ON CONFLICT(name) DO UPDATE SET seq = GREATEST(projection_offsets.seq, EXCLUDED.seq)
            """,
            (seq,),
        )

    def find_user_message_by_client_id(self, client_message_id: str) -> Event | None:
        """按客户端幂等键定向查询（POST /chat 重试去重；全局作用域）。

        单时间线：同一个 client_message_id 在整个服务端只对应一条用户消息
        （跨设备/重复提交同一事实）。
        """
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT {_EVENT_COLUMNS_QUALIFIED} FROM events
                WHERE events.type = 'message'
                  AND events.payload->>'client_message_id' = %s
                ORDER BY events.seq LIMIT 1
                """,
                (client_message_id,),
            ).fetchone()
        return _row_event(row) if row is not None else None

    def timeline_messages(self, *, limit: int,
                          before: tuple[str, str] | None = None,
                          anchor: str | None = None) -> dict:
        """全局时间线 keyset 分页（GET /history 的存储层查询）。

        只读时间线事件（message + 安排通知卡片来源事件 intention_created /
        intention_cancelled），(ts_text, event_id) 降序；索引 019
        (type, ts_text, event_id) 支持严格更旧游标与锚点页。返回
        ``{events, total, has_more, has_newer, anchor_found}``；语义与内存
        分页逐条一致（limit 可为 0；anchor 不在时间线 → anchor_found=False）。
        """
        size = max(0, int(limit))
        columns = (
            "event_id, ts_text, version, type, session_id, payload, "
            "content_hash, prev_hash"
        )
        with self._connect() as conn:
            total = int(conn.execute(
                f"SELECT count(*) FROM events WHERE type IN {_TIMELINE_TYPES_SQL}"
            ).fetchone()[0])
            if anchor:
                row = conn.execute(
                    "SELECT ts_text, event_id FROM events "
                    f"WHERE type IN {_TIMELINE_TYPES_SQL} AND event_id = %s",
                    (anchor,),
                ).fetchone()
                if row is None:
                    return {"events": [], "total": total, "has_more": False,
                            "has_newer": False, "anchor_found": False}
                anchor_ts, anchor_id = row[0], row[1]
                rows = conn.execute(
                    f"SELECT {columns} FROM events "
                    f"WHERE type IN {_TIMELINE_TYPES_SQL} "
                    "AND (ts_text, event_id) <= (%s, %s) "
                    "ORDER BY ts_text DESC, event_id DESC LIMIT %s",
                    (anchor_ts, anchor_id, size),
                ).fetchall()
                newer = int(conn.execute(
                    f"SELECT count(*) FROM events WHERE type IN {_TIMELINE_TYPES_SQL} "
                    "AND (ts_text, event_id) > (%s, %s)",
                    (anchor_ts, anchor_id),
                ).fetchone()[0])
                return {
                    "events": [_row_event(row) for row in rows],
                    "total": total,
                    "has_more": total > newer + size,
                    "has_newer": newer > 0,
                    "anchor_found": True,
                }
            if before is not None:
                cursor_ts, cursor_id = before
                rows = conn.execute(
                    f"SELECT {columns} FROM events "
                    f"WHERE type IN {_TIMELINE_TYPES_SQL} "
                    "AND (ts_text, event_id) < (%s, %s) "
                    "ORDER BY ts_text DESC, event_id DESC LIMIT %s",
                    (cursor_ts, cursor_id, size),
                ).fetchall()
                remaining = int(conn.execute(
                    f"SELECT count(*) FROM events WHERE type IN {_TIMELINE_TYPES_SQL} "
                    "AND (ts_text, event_id) < (%s, %s)",
                    (cursor_ts, cursor_id),
                ).fetchone()[0])
                return {
                    "events": [_row_event(row) for row in rows],
                    "total": total,
                    "has_more": remaining > size,
                    "has_newer": True,
                    "anchor_found": True,
                }
            rows = conn.execute(
                f"SELECT {columns} FROM events WHERE type IN {_TIMELINE_TYPES_SQL} "
                "ORDER BY ts_text DESC, event_id DESC LIMIT %s",
                (size,),
            ).fetchall()
            return {
                "events": [_row_event(row) for row in rows],
                "total": total,
                "has_more": total > size,
                "has_newer": False,
                "anchor_found": True,
            }

    def intention_events(self) -> list[Event]:
        """按写入顺序返回 intention 事件族（读侧回溯旧取消记录的名称/时间尺度）。"""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events "
                "WHERE type IN ('intention_created', 'intention_updated', "
                "'intention_cancelled') ORDER BY seq"
            ).fetchall()
        return [_row_event(row) for row in rows]

    def rebuild_projections(self) -> None:
        with self._connect() as conn:
            with conn.transaction():
                conn.execute("TRUNCATE conversation_messages, conversations, projection_offsets")
                rows = conn.execute(
                    f"""
                    SELECT {_EVENT_COLUMNS_QUALIFIED}
                    FROM events WHERE events.type = 'message' ORDER BY events.seq
                    """
                ).fetchall()
                for row in rows:
                    self._project_event(conn, _row_event(row))

    def mark_delivered(self, event_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE event_outbox SET delivered_at = now() WHERE event_id = %s AND delivered_at IS NULL",
                (event_id,),
            )

    async def redeliver_pending(self, queue: asyncio.Queue) -> None:
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {_EVENT_COLUMNS_QUALIFIED} FROM events
                JOIN event_outbox ON event_outbox.event_id = events.event_id
                WHERE event_outbox.delivered_at IS NULL ORDER BY events.seq
                """
            ).fetchall()
        for row in rows:
            await queue.put(_row_event(row))


class OutboxQueue(asyncio.Queue):
    """在事件真正进入现有进程内信箱后销账；未销账项由启动恢复补投。"""

    def __init__(self, store: PgEventStore) -> None:
        super().__init__()
        self._store = store

    def put_nowait(self, item):
        super().put_nowait(item)
        self._store.mark_delivered(item.event_id)

    async def put(self, item):
        await super().put(item)
        await asyncio.to_thread(self._store.mark_delivered, item.event_id)


def _needs_outbox(event: Event) -> bool:
    return event.type in _OUTBOX_TYPES or (
        event.type == "message" and event.payload.get("role") == "user"
    )


def _event_seq(conn, event_id: str) -> int:
    return conn.execute("SELECT seq FROM events WHERE event_id = %s", (event_id,)).fetchone()[0]


def eventstream_stats(dsn: str, *, schema: str = "public", days: int = 30) -> dict:
    """监测面事件聚合：总量/按天/类型/体积。

    ``total_bytes`` 口径 = ``pg_column_size(payload)`` 之和（数据库内 payload
    存储体积）。``day_count`` = 有事件的统计日数；``days`` = 其中最近 ``days``
    个统计日（旧→新），每项 ``{date, count, bytes, by_type}``。
    """
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        rows = conn.execute(
            """
            SELECT day, type, count(*), COALESCE(sum(pg_column_size(payload)), 0)
            FROM events GROUP BY day, type ORDER BY day
            """
        ).fetchall()
        last = conn.execute(
            "SELECT ts_text FROM events ORDER BY seq DESC LIMIT 1"
        ).fetchone()

    by_day: dict[str, dict] = {}
    by_type: dict[str, int] = {}
    for day, kind, count, size in rows:
        key = day.isoformat()
        bucket = by_day.setdefault(
            key, {"date": key, "count": 0, "bytes": 0, "by_type": {}})
        bucket["count"] += int(count)
        bucket["bytes"] += int(size)
        bucket["by_type"][kind] = bucket["by_type"].get(kind, 0) + int(count)
        by_type[kind] = by_type.get(kind, 0) + int(count)

    ordered = [by_day[key] for key in sorted(by_day)]
    selected = ordered[-days:] if days > 0 else []
    for bucket in selected:
        bucket["by_type"] = dict(sorted(bucket["by_type"].items()))
    return {
        "total": sum(by_type.values()),
        "total_bytes": sum(bucket["bytes"] for bucket in ordered),
        "day_count": len(ordered),
        "first_day": ordered[0]["date"] if ordered else None,
        "last_day": ordered[-1]["date"] if ordered else None,
        "last_event_ts": last[0] if last is not None else None,
        "by_type": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
        "days": selected,
    }


def iter_session_events(dsn: str, session_id: str, *, schema: str = "public"):
    """按会话读取事件，供图片授权等只读场景；不扫描其他会话。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        rows = conn.execute(
            f"SELECT {_EVENT_COLUMNS} FROM events WHERE session_id = %s ORDER BY seq",
            (session_id,),
        ).fetchall()
    for row in rows:
        yield _row_event(row)


def iter_event_positions(dsn: str, *, schema: str = "public", since=None):
    """供 storage.reader 使用；位置 = (事件日, 全局 seq)。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        # 服务端游标逐行流式读：整批 fetchall 会把全部事件 payload 同时留在
        # 内存里（提炼每段都全量扫事件，峰值可达数百 MB）。itersize 控制每次
        # 网络往返批量，内存只保留当前窗口。
        with conn.cursor(name='events_stream') as cursor:
            cursor.itersize = 500
            if since is None:
                cursor.execute(
                    f"SELECT day, seq, {_EVENT_COLUMNS} FROM events ORDER BY seq"
                )
            else:
                cursor.execute(
                    f"""
                    SELECT day, seq, {_EVENT_COLUMNS} FROM events
                    WHERE day > %s OR (day = %s AND seq > %s) ORDER BY seq
                    """,
                    (since[0], since[0], since[1]),
                )
            for row in cursor:
                yield row[0], row[1], _row_event(row[2:])
