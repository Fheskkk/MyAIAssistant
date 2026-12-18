"""recall/store.py ——对话原文索引的 PostgreSQL 存储（迁移 014）。

消息事件（`events`）是权威原文；本模块只读写派生的 chunk、向量与位点，实现
`types.ConversationStore`。约定：
- 时间线顺序只按 `events.seq`；正文只取权威事件（`message_texts`），chunk 拼接不作权威；
- 向量空间属于独立域 `vector_spaces.domain = 'conversation'`，与知识空间互不可见；
- 每个方法独立短连接；跨进程互斥只靠 `lock()` 的 PG advisory lock（会话级，专用连接）；
- schema 名只在 `_SCHEMA_RE` 校验后拼接，其余值一律参数化。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
from datetime import datetime
from typing import Iterator, Sequence
from zoneinfo import ZoneInfo

from loguru import logger

from src.events import Event
from src.recall.types import (
    CURSOR_NAME,
    DOMAIN,
    SPACE_PREFIX,
    ChunkRow,
    TimelineEntry,
    VectorHit,
)
from src.storage.pg_event_store import _EVENT_COLUMNS, _row_event, apply_migrations
from src.storage.pg_vector_store import DimensionMismatchError, VectorSpace

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CHUNK_COLUMNS = "c.event_id, c.chunk_index, c.seq, c.role, c.ts_text, c.text"
# 全空白 chunk 没有可检索内容，部分 embedding 服务还会拒收空白输入（一条被拒会让
# 整批永远失败），因此不参与向量化，也不计入「缺向量」。
_EMBEDDABLE = r"c.text ~ '\S'"
_MISSING_VECTOR = (
    "NOT EXISTS (SELECT 1 FROM conversation_chunk_vectors v "
    "WHERE v.space_id = %s AND v.event_id = c.event_id AND v.chunk_index = c.chunk_index)"
)
# 被该空间的 embedding 服务确定性拒收的片段不再需要向量（见迁移 014 conversation_vector_rejects）。
_NOT_REJECTED = (
    "NOT EXISTS (SELECT 1 FROM conversation_vector_rejects r "
    "WHERE r.space_id = %s AND r.event_id = c.event_id AND r.chunk_index = c.chunk_index)"
)
# 「还需要向量」= 没向量且未被拒收：占两个 %s，使用处都按 (space_id, space_id) 绑定。
_NEEDS_VECTOR = f"{_MISSING_VECTOR} AND {_NOT_REJECTED}"
_REASON_MAX_CHARS = 120  # reason 只放错误码或类别，截断兜底
_CORPUS_PAGE = 1000
_MAX_CHUNK_INDEX = 2**31 - 1  # INTEGER 上界：作 (seq, chunk_index) 翻页起点时等价于 seq > after_seq
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _vector_literal(vector) -> tuple[str, int]:
    """pgvector 文本字面量与维度；空向量、NaN、Inf 拒绝（写入或查询都不允许）。"""
    values = [float(x) for x in vector]
    if not values or any(math.isnan(x) or math.isinf(x) for x in values):
        raise ValueError("非法 embedding（空或含 NaN/Inf）")
    return json.dumps(values, separators=(",", ":")), len(values)


def _aware(value: datetime) -> datetime:
    """不带时区的时间按北京时间解释（消息时间一律是 Asia/Shanghai）。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=_SHANGHAI)


def _event_id_list(value) -> list[str]:
    """排除参数 → 去重有序的 event_id 列表：None/空 = 不排除，单个字符串按一个 id 处理。"""
    if not value:
        return []
    items = (value,) if isinstance(value, str) else value
    return sorted({str(item) for item in items if item})


def _chunk_row(row) -> ChunkRow:
    return ChunkRow(
        event_id=str(row[0]), chunk_index=int(row[1]), seq=int(row[2]),
        role=str(row[3]), ts_text=str(row[4]), text=str(row[5]),
    )


def _timeline_entry(row) -> TimelineEntry:
    return TimelineEntry(
        event_id=str(row[0]), seq=int(row[1]), role=str(row[2]),
        ts_text=str(row[3]), chunk_count=int(row[4]), incomplete=bool(row[5]),
    )


class PgConversationStore:
    """对话原文索引的 PostgreSQL 存储（chunk、向量、位点与时间线读面）。"""

    backend = "postgres"

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        # advisory lock 按数据库而不是按 schema 划分：把 schema 编进键里，
        # 同库的不同 schema（测试、彩排）互不阻塞。
        digest = hashlib.sha256(f"conversation_recall:{schema}".encode("utf-8")).digest()
        self._lock_key = int.from_bytes(digest[:8], "big", signed=True)
        apply_migrations(dsn, schema)

    def _connect(self, *, autocommit: bool = False):
        import psycopg

        conn = psycopg.connect(self.dsn, autocommit=autocommit)
        conn.execute(
            f'SET search_path TO "{self.schema}", public'
            if self.schema != "public" else 'SET search_path TO "public"'
        )
        return conn

    # ---------------------------------------------------------------- 并发

    @contextlib.contextmanager
    def lock(self, *, blocking: bool = True):
        """会话级 advisory lock：专用连接持有，退出时解锁并关闭连接。

        给出 True = 拿到锁；blocking=False 且锁被占用时给出 False，不等待。
        进程崩溃或连接断开时 PG 自动释放。
        """
        import psycopg

        conn = psycopg.connect(self.dsn, autocommit=True)
        held = False
        try:
            if blocking:
                conn.execute("SELECT pg_advisory_lock(%s::bigint)", (self._lock_key,))
                held = True
            else:
                row = conn.execute(
                    "SELECT pg_try_advisory_lock(%s::bigint)", (self._lock_key,)
                ).fetchone()
                held = bool(row[0])
            yield held
        finally:
            try:
                if held:
                    conn.execute("SELECT pg_advisory_unlock(%s::bigint)", (self._lock_key,))
            except psycopg.Error as exc:  # 关连接同样会释放会话级锁，解锁失败不掩盖主流程
                logger.warning("对话原文索引解锁失败（{}），关闭连接以释放", type(exc).__name__)
            finally:
                conn.close()

    # ---------------------------------------------------------------- 摄取

    def cursor(self) -> int:
        with self._connect() as conn:
            return self._read_cursor(conn)

    @staticmethod
    def _read_cursor(conn) -> int:
        row = conn.execute(
            "SELECT seq FROM conversation_index_state WHERE name = %s", (CURSOR_NAME,)
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def fetch_messages_after(self, seq: int, limit: int) -> list[tuple[int, Event]]:
        if int(limit) <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT seq, {_EVENT_COLUMNS} FROM events
                WHERE seq > %s AND type = 'message'
                ORDER BY seq LIMIT %s
                """,
                (int(seq), int(limit)),
            ).fetchall()
        return [(int(row[0]), _row_event(row[1:])) for row in rows]

    def write_chunks(self, rows: list[ChunkRow], cursor: int) -> int:
        params = [
            (
                row.event_id, int(row.chunk_index), int(row.seq), row.role,
                datetime.fromisoformat(row.ts_text), row.ts_text, row.text,
            )
            for row in rows
        ]
        inserted = 0
        with self._connect() as conn:
            with conn.transaction():
                if params:
                    with conn.cursor() as cur:
                        cur.executemany(
                            """
                            INSERT INTO conversation_chunks(
                                event_id, chunk_index, seq, role, ts, ts_text, text
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (event_id, chunk_index) DO NOTHING
                            """,
                            params,
                        )
                        inserted = int(cur.rowcount)
                conn.execute(
                    """
                    INSERT INTO conversation_index_state(name, seq) VALUES (%s, %s)
                    ON CONFLICT (name) DO UPDATE SET seq = EXCLUDED.seq, updated_at = now()
                    """,
                    (CURSOR_NAME, int(cursor)),
                )
        return inserted

    def reset(self) -> None:
        # 不能用 TRUNCATE：它不受 MVCC 保护，在线联合备份（REPEATABLE READ 单快照）若在并发重置
        # 提交后才读到 conversation_chunks，会得到空表加旧位点，恢复后旧历史永远不会重新索引。
        # DELETE 与位点归零在同一事务内提交，旧快照读到的仍是整体一致的旧状态。
        with self._connect() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM conversation_vector_rejects")
                conn.execute("DELETE FROM conversation_chunk_vectors")
                conn.execute("DELETE FROM conversation_chunks")
                conn.execute(
                    """
                    INSERT INTO conversation_index_state(name, seq) VALUES (%s, 0)
                    ON CONFLICT (name) DO UPDATE SET seq = 0, updated_at = now()
                    """,
                    (CURSOR_NAME,),
                )

    # ---------------------------------------------------------------- 向量

    def ensure_space(self, embedder) -> str:
        """按 embedder 的 provider/model/维度派生本域空间；已归档的同身份空间重新激活。

        embedder 还没有观测到维度（真实客户端首次调用前）时先用探针文本取一次。
        """
        dim = getattr(embedder, "dim", None)
        if not dim:
            probe = embedder.embed(["dim_probe"])
            dim = len(probe[0]) if probe else 0
        if not dim:
            raise ValueError("对话 embedding 探针返回空向量")
        space = VectorSpace(
            provider=str(getattr(embedder, "provider", "unknown") or "unknown"),
            model=str(getattr(embedder, "model", "") or "unknown"),
            dimensions=int(dim),
        )
        digest = hashlib.sha256("|".join(map(str, space.identity())).encode("utf-8"))
        space_id = f"{SPACE_PREFIX}{digest.hexdigest()[:24]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO vector_spaces(
                    space_id, provider, model, dimensions, metric,
                    normalization, preprocess_version, status, domain
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s)
                ON CONFLICT (space_id) DO UPDATE
                SET status = 'active', archived_at = NULL
                WHERE vector_spaces.status <> 'active'
                """,
                (space_id, space.provider, space.model, space.dimensions,
                 space.metric, space.normalization, space.preprocess_version, DOMAIN),
            )
        return space_id

    def chunks_missing_vectors(self, space_id: str, limit: int) -> list[ChunkRow]:
        if int(limit) <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {_CHUNK_COLUMNS} FROM conversation_chunks c
                WHERE {_EMBEDDABLE} AND {_NEEDS_VECTOR}
                ORDER BY c.seq, c.chunk_index
                LIMIT %s
                """,
                (space_id, space_id, int(limit)),
            ).fetchall()
        return [_chunk_row(row) for row in rows]

    def write_vectors(self, space_id: str,
                      items: list[tuple[str, int, list[float]]]) -> int:
        if not items:
            return 0
        prepared: dict[tuple[str, int], tuple[str, int]] = {}
        for event_id, chunk_index, vector in items:
            prepared[(str(event_id), int(chunk_index))] = _vector_literal(vector)  # 重复项以后者为准
        written = 0
        with self._connect() as conn:
            dimensions = self._space_dimensions(conn, space_id)
            if dimensions is None:
                raise ValueError(f"对话向量空间不存在：{space_id}")
            for _literal, size in prepared.values():
                if size != dimensions:
                    raise DimensionMismatchError(
                        f"向量维度 {size} 与空间 {space_id} 的 {dimensions} 维不一致")
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO conversation_chunk_vectors(
                            space_id, event_id, chunk_index, embedding
                        )
                        SELECT %s::text, c.event_id, c.chunk_index, %s::vector
                        FROM conversation_chunks c
                        WHERE c.event_id = %s AND c.chunk_index = %s
                        ON CONFLICT (space_id, event_id, chunk_index)
                        DO UPDATE SET embedding = EXCLUDED.embedding
                        """,
                        [
                            (space_id, literal, event_id, chunk_index)
                            for (event_id, chunk_index), (literal, _size) in prepared.items()
                        ],
                    )
                    written = int(cur.rowcount)
        return written

    def reject_chunks(self, space_id: str, items: list[tuple[str, int, str]]) -> int:
        """记录该空间确定性拒收的片段（reason 只放错误码或类别）；返回新写入行数。

        对应 chunk 已不存在的项跳过；已有记录的项保持原记录。
        """
        if not items:
            return 0
        prepared: dict[tuple[str, int], str] = {}
        for event_id, chunk_index, reason in items:
            prepared[(str(event_id), int(chunk_index))] = (
                str(reason or "rejected")[:_REASON_MAX_CHARS])
        written = 0
        with self._connect() as conn:
            if self._space_dimensions(conn, space_id) is None:
                raise ValueError(f"对话向量空间不存在：{space_id}")
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO conversation_vector_rejects(
                            space_id, event_id, chunk_index, reason
                        )
                        SELECT %s::text, c.event_id, c.chunk_index, %s::text
                        FROM conversation_chunks c
                        WHERE c.event_id = %s AND c.chunk_index = %s
                        ON CONFLICT (space_id, event_id, chunk_index) DO NOTHING
                        """,
                        [
                            (space_id, reason, event_id, chunk_index)
                            for (event_id, chunk_index), reason in prepared.items()
                        ],
                    )
                    written = int(cur.rowcount)
        return written

    @staticmethod
    def _space_dimensions(conn, space_id: str) -> int | None:
        row = conn.execute(
            "SELECT dimensions FROM vector_spaces WHERE space_id = %s AND domain = %s",
            (space_id, DOMAIN),
        ).fetchone()
        return int(row[0]) if row is not None else None

    def missing_vector_count(self, space_id: str) -> int:
        with self._connect() as conn:
            return self._missing_count(conn, space_id)

    @staticmethod
    def _missing_count(conn, space_id: str) -> int:
        row = conn.execute(
            f"SELECT count(*) FROM conversation_chunks c WHERE {_EMBEDDABLE} AND {_NEEDS_VECTOR}",
            (space_id, space_id),
        ).fetchone()
        return int(row[0])

    def retire_other_spaces(self, space_id: str) -> int:
        with self._connect() as conn:
            with conn.transaction():
                deleted = conn.execute(
                    """
                    DELETE FROM conversation_chunk_vectors v
                    USING vector_spaces s
                    WHERE v.space_id = s.space_id AND s.domain = %s AND s.space_id <> %s
                    """,
                    (DOMAIN, space_id),
                ).rowcount
                conn.execute(
                    """
                    DELETE FROM conversation_vector_rejects r
                    USING vector_spaces s
                    WHERE r.space_id = s.space_id AND s.domain = %s AND s.space_id <> %s
                    """,
                    (DOMAIN, space_id),
                )
                conn.execute(
                    """
                    UPDATE vector_spaces SET status = 'archived', archived_at = now()
                    WHERE domain = %s AND space_id <> %s AND status <> 'archived'
                    """,
                    (DOMAIN, space_id),
                )
        return int(deleted)

    def vector_search(self, space_id: str, vector: list[float], k: int, *,
                      role: str | None = None, since: datetime | None = None,
                      until: datetime | None = None,
                      exclude_event_ids: Sequence[str] | None = None) -> list[VectorHit]:
        """精确余弦检索（similarity = 1 - 余弦距离）；不带时区的 since/until 按北京时间。

        exclude_event_ids 在 SQL 里排除（LIMIT 之前）：被排除消息的 chunk 不占 k，id 作参数绑定。
        查询向量维度与空间声明不符时抛 DimensionMismatchError，调用方应降级为只用关键词腿。
        """
        if int(k) <= 0:
            return []
        literal, size = _vector_literal(vector)
        conditions = ["v.space_id = %s"]
        params: list = [literal, space_id]
        excluded = _event_id_list(exclude_event_ids)
        if excluded:
            conditions.append("NOT (c.event_id = ANY(%s))")
            params.append(excluded)
        if role is not None:
            conditions.append("c.role = %s")
            params.append(role)
        if since is not None:
            conditions.append("c.ts >= %s")
            params.append(_aware(since))
        if until is not None:
            conditions.append("c.ts < %s")
            params.append(_aware(until))
        params.extend([literal, int(k)])
        with self._connect() as conn:
            dimensions = self._space_dimensions(conn, space_id)
            if dimensions is None:
                return []
            if size != dimensions:
                raise DimensionMismatchError(
                    f"查询向量维度 {size} 与空间 {space_id} 的 {dimensions} 维不一致")
            rows = conn.execute(
                f"""
                SELECT v.event_id, v.chunk_index,
                       1.0 - (v.embedding <=> %s::vector) AS similarity
                FROM conversation_chunk_vectors v
                JOIN conversation_chunks c
                  ON c.event_id = v.event_id AND c.chunk_index = v.chunk_index
                WHERE {' AND '.join(conditions)}
                ORDER BY v.embedding <=> %s::vector, c.seq, c.chunk_index
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [
            VectorHit(
                event_id=str(event_id), chunk_index=int(chunk_index),
                similarity=float(similarity) if similarity is not None else 0.0,
            )
            for event_id, chunk_index, similarity in rows
        ]

    # ---------------------------------------------------------------- 关键词语料

    def corpus_fingerprint(self) -> tuple[int, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count(*), COALESCE(max(seq), 0) FROM conversation_chunks"
            ).fetchone()
        return int(row[0]), int(row[1])

    def iter_corpus(self, after_seq: int = 0) -> Iterator[ChunkRow]:
        """seq 大于 after_seq 的 chunk，按 (seq, chunk_index) 升序分页读取。"""
        conn = self._connect(autocommit=True)
        try:
            seq, index = int(after_seq), _MAX_CHUNK_INDEX
            while True:
                rows = conn.execute(
                    f"""
                    SELECT {_CHUNK_COLUMNS} FROM conversation_chunks c
                    WHERE (c.seq, c.chunk_index) > (%s, %s)
                    ORDER BY c.seq, c.chunk_index
                    LIMIT %s
                    """,
                    (seq, index, _CORPUS_PAGE),
                ).fetchall()
                if not rows:
                    return
                for row in rows:
                    yield _chunk_row(row)
                seq, index = int(rows[-1][2]), int(rows[-1][1])
        finally:
            conn.close()

    # ---------------------------------------------------------------- 时间线

    def entry(self, event_id: str) -> TimelineEntry | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT c.event_id, c.seq, c.role, c.ts_text,
                       (SELECT count(*) FROM conversation_chunks x WHERE x.event_id = c.event_id),
                       COALESCE((e.payload->>'incomplete')::boolean, false)
                FROM conversation_chunks c
                JOIN events e ON e.event_id = c.event_id
                WHERE c.event_id = %s AND c.chunk_index = 0
                """,
                (event_id,),
            ).fetchone()
        return _timeline_entry(row) if row is not None else None

    def entries_before(self, seq: int, limit: int) -> list[TimelineEntry]:
        if int(limit) <= 0:
            return []
        return self._timeline("t0.seq < %s", "DESC", seq, limit)

    def entries_after(self, seq: int, limit: int) -> list[TimelineEntry]:
        if int(limit) <= 0:
            return []
        return self._timeline("t0.seq > %s", "ASC", seq, limit)

    def _timeline(self, condition: str, direction: str, seq: int, limit: int) -> list[TimelineEntry]:
        # 先在第 0 段部分索引上取够 limit 条，再给这几条补 chunk_count 与 incomplete。
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT t.event_id, t.seq, t.role, t.ts_text,
                       (SELECT count(*) FROM conversation_chunks x WHERE x.event_id = t.event_id),
                       COALESCE((e.payload->>'incomplete')::boolean, false)
                FROM (
                    SELECT t0.event_id, t0.seq, t0.role, t0.ts_text
                    FROM conversation_chunks t0
                    WHERE t0.chunk_index = 0 AND {condition}
                    ORDER BY t0.seq {direction}
                    LIMIT %s
                ) t
                JOIN events e ON e.event_id = t.event_id
                ORDER BY t.seq
                """,
                (int(seq), int(limit)),
            ).fetchall()
        return [_timeline_entry(row) for row in rows]

    def count_between(self, seq_low: int, seq_high: int) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT count(*) FROM conversation_chunks
                WHERE chunk_index = 0 AND seq > %s AND seq < %s
                """,
                (int(seq_low), int(seq_high)),
            ).fetchone()
        return int(row[0])

    def message_texts(self, event_ids: list[str]) -> dict[str, str]:
        if not event_ids:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_id, payload->>'content' FROM events
                WHERE event_id = ANY(%s) AND type = 'message'
                """,
                ([str(item) for item in event_ids],),
            ).fetchall()
        return {str(event_id): str(content) for event_id, content in rows if content is not None}

    def message_chunks(self, event_id: str) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT text FROM conversation_chunks WHERE event_id = %s ORDER BY chunk_index",
                (event_id,),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def message_roles(self, event_ids: list[str]) -> dict[str, str]:
        """已入索引的可见消息的真实角色（event_id → role）；不在时间线上的 id 不出现在返回值里。

        只读 conversation_chunks 的第 0 段，与 entry()/时间线同一张权威表：被排除的
        消息（如 execution_failed 兜底回复，未来阶段按摄取范围排除的类别）本就不在
        这张表里，因此这里天然把“不可见”等同于“未验证”。供灵魂回看验证工具结果里
        声称的 event_id 是否真的是用户消息，防止消息正文伪造头行冒充引用来源。
        """
        if not event_ids:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_id, role FROM conversation_chunks
                WHERE chunk_index = 0 AND event_id = ANY(%s)
                """,
                ([str(item) for item in event_ids],),
            ).fetchall()
        return {str(event_id): str(role) for event_id, role in rows}

    # ---------------------------------------------------------------- 观测

    def stats(self, space_id: str | None) -> dict:
        """messages（第 0 段行数）、chunks、vectors、missing_vectors、rejected_vectors、cursor、latest_message_seq。

        vectors、missing_vectors 与 rejected_vectors（被该空间的 embedding 服务确定性拒收、
        不再重试的片段数，不计入 missing_vectors）只针对给定空间；space_id 为 None 时按 0 计。
        """
        with self._connect() as conn:
            messages = conn.execute(
                "SELECT count(*) FROM conversation_chunks WHERE chunk_index = 0"
            ).fetchone()[0]
            chunks = conn.execute("SELECT count(*) FROM conversation_chunks").fetchone()[0]
            latest = conn.execute(
                "SELECT COALESCE(max(seq), 0) FROM events WHERE type = 'message'"
            ).fetchone()[0]
            vectors = missing = rejected = 0
            if space_id is not None:
                vectors = conn.execute(
                    "SELECT count(*) FROM conversation_chunk_vectors WHERE space_id = %s",
                    (space_id,),
                ).fetchone()[0]
                missing = self._missing_count(conn, space_id)
                rejected = conn.execute(
                    "SELECT count(*) FROM conversation_vector_rejects WHERE space_id = %s",
                    (space_id,),
                ).fetchone()[0]
            cursor = self._read_cursor(conn)
        return {
            "messages": int(messages),
            "chunks": int(chunks),
            "vectors": int(vectors),
            "missing_vectors": int(missing),
            "rejected_vectors": int(rejected),
            "cursor": int(cursor),
            "latest_message_seq": int(latest),
        }
