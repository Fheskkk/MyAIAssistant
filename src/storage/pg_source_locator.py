"""storage/pg_source_locator.py —— 敏感来源在 PostgreSQL 里的只读定位器。

给定来源标识（消息事件 id、来源路径、知识文档 id），列出各表里引用它们的行：

- 对话原文库：事件本身（不可变）、历史投影 ``conversation_messages``、``conversation_chunks``，
  以及所有向量空间里的 chunk 向量与拒收记录；
- 不可变事件副本：摄取事件 ``ingested``/``updated`` 里的原文；
- 知识库（含日记库）：文档、版本、chunk，以及所有向量空间里的向量（含已没有文档行的孤儿向量）。

只返回标识与计数，**不查询也不返回任何正文**。连接是只读事务，查询全部参数化，schema 名
只在正则校验后拼接。每个方法返回 ``{"assets": [...], "matched": {...}}``：``assets`` 是资产
条目（``kind``/``id``/``state`` 加计数等标识字段），``matched`` 记录哪些范围键有命中，供上层
算出「没有匹配」的项。
"""

from __future__ import annotations

import re

from src.storage.pg_event_store import apply_migrations

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

LOCATED = "located"
IMMUTABLE = "immutable"


def _found(assets=None, *, source_event_ids=(), source_paths=(), doc_ids=()) -> dict:
    return {
        "assets": list(assets or []),
        "matched": {
            "source_event_ids": set(source_event_ids),
            "source_paths": set(source_paths),
            "doc_ids": set(doc_ids),
        },
    }


class PgSourceLocator:
    """敏感来源的只读定位器（只给标识与计数）。"""

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        apply_migrations(dsn, schema)

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        try:
            conn.read_only = True  # 必须在事务开始前设置：定位器不写任何表
            conn.execute(
                f'SET search_path TO "{self.schema}", public'
                if self.schema != "public" else 'SET search_path TO "public"'
            )
        except Exception:
            conn.close()
            raise
        return conn

    # ------------------------------------------------------------- 对话原文库

    def conversation(self, event_ids) -> dict:
        """消息事件及其在对话原文库、历史投影里的派生副本（所有向量空间）。"""
        ids = sorted(set(event_ids))
        if not ids:
            return _found()
        with self._connect() as conn:
            events = conn.execute(
                "SELECT event_id, type FROM events WHERE event_id = ANY(%s) ORDER BY event_id",
                (ids,),
            ).fetchall()
            messages = conn.execute(
                "SELECT event_id FROM conversation_messages "
                "WHERE event_id = ANY(%s) ORDER BY event_id", (ids,),
            ).fetchall()
            chunks = conn.execute(
                "SELECT event_id, count(*) FROM conversation_chunks "
                "WHERE event_id = ANY(%s) GROUP BY event_id ORDER BY event_id", (ids,),
            ).fetchall()
            vectors = conn.execute(
                "SELECT event_id, space_id, count(*) FROM conversation_chunk_vectors "
                "WHERE event_id = ANY(%s) GROUP BY event_id, space_id "
                "ORDER BY event_id, space_id", (ids,),
            ).fetchall()
            rejects = conn.execute(
                "SELECT event_id, space_id, count(*) FROM conversation_vector_rejects "
                "WHERE event_id = ANY(%s) GROUP BY event_id, space_id "
                "ORDER BY event_id, space_id", (ids,),
            ).fetchall()
        assets: list[dict] = []
        matched: set[str] = set()
        for event_id, event_type in events:
            assets.append({"kind": "event", "id": event_id, "state": IMMUTABLE,
                           "event_type": event_type})
            matched.add(event_id)
        for (event_id,) in messages:
            assets.append({"kind": "conversation_message", "id": event_id,
                           "state": LOCATED, "count": 1})
            matched.add(event_id)
        for event_id, count in chunks:
            assets.append({"kind": "conversation_chunk", "id": event_id,
                           "state": LOCATED, "count": int(count)})
            matched.add(event_id)
        for kind, rows in (("conversation_vector", vectors), ("conversation_reject", rejects)):
            for event_id, space_id, count in rows:
                assets.append({"kind": kind, "id": event_id, "space_id": space_id,
                               "state": LOCATED, "count": int(count)})
                matched.add(event_id)
        return _found(assets, source_event_ids=matched)

    # ------------------------------------------------------------- 不可变事件副本

    def event_copies(self, event_ids, paths) -> dict:
        """T0 里带原文副本的事件：摄取事件按路径。"""
        wanted_paths = sorted(set(paths))
        if not wanted_paths:
            return _found()
        assets: list[dict] = []
        matched_paths: set[str] = set()
        with self._connect() as conn:
            for path, count in conn.execute(
                "SELECT payload->>'path', count(*) FROM events "
                "WHERE type IN ('ingested', 'updated') AND payload->>'path' = ANY(%s) "
                "GROUP BY 1 ORDER BY 1", (wanted_paths,),
            ).fetchall():
                assets.append({"kind": "ingest_event", "id": path, "state": IMMUTABLE,
                               "count": int(count)})
                matched_paths.add(path)
        return _found(assets, source_paths=matched_paths)

    # ------------------------------------------------------------- 知识库（含日记库）

    def documents(self, paths, doc_ids) -> dict:
        """知识文档、版本、chunk 与所有向量空间里的向量。

        路径经 chunk/向量元数据里的 ``path`` 解析成文档 id；``doc_ids`` 直接定位。
        向量表与文档表之间没有外键，文档被删后可能留下孤儿向量，照样列出并标记。
        """
        wanted_paths = sorted(set(paths))
        explicit = set(doc_ids)
        path_docs: dict[str, set[str]] = {}
        with self._connect() as conn:
            if wanted_paths:
                for table in ("knowledge_chunks", "knowledge_chunk_vectors"):
                    for doc_id, path in conn.execute(
                        f"SELECT DISTINCT doc_id, metadata->>'path' FROM {table} "
                        "WHERE metadata->>'path' = ANY(%s)", (wanted_paths,),
                    ).fetchall():
                        path_docs.setdefault(doc_id, set()).add(path)
            all_docs = sorted(explicit | set(path_docs))
            if not all_docs:
                return _found()
            documents = {
                row[0]: row for row in conn.execute(
                    "SELECT doc_id, library_id, asset_id, status, scope, mode "
                    "FROM knowledge_documents WHERE doc_id = ANY(%s)", (all_docs,),
                ).fetchall()
            }
            versions = dict(conn.execute(
                "SELECT doc_id, count(*) FROM knowledge_document_versions "
                "WHERE doc_id = ANY(%s) GROUP BY doc_id", (all_docs,),
            ).fetchall())
            chunks = dict(conn.execute(
                "SELECT doc_id, count(*) FROM knowledge_chunks "
                "WHERE doc_id = ANY(%s) GROUP BY doc_id", (all_docs,),
            ).fetchall())
            vectors = conn.execute(
                "SELECT doc_id, space_id, count(*) FROM knowledge_chunk_vectors "
                "WHERE doc_id = ANY(%s) GROUP BY doc_id, space_id ORDER BY doc_id, space_id",
                (all_docs,),
            ).fetchall()
        assets: list[dict] = []
        matched_docs: set[str] = set()
        matched_paths: set[str] = set()
        for doc_id in all_docs:
            row = documents.get(doc_id)
            if row is not None:
                asset = {"kind": "knowledge_document", "id": doc_id, "state": LOCATED,
                         "library_id": row[1], "doc_status": row[3], "scope": row[4],
                         "mode": row[5]}
                if row[2]:
                    asset["asset_id"] = row[2]
                if path_docs.get(doc_id):
                    asset["source_paths"] = sorted(path_docs[doc_id])
                assets.append(asset)
                matched_docs.add(doc_id)
            if versions.get(doc_id):
                assets.append({"kind": "knowledge_version", "id": doc_id, "state": LOCATED,
                               "count": int(versions[doc_id])})
                matched_docs.add(doc_id)
            if chunks.get(doc_id):
                assets.append({"kind": "knowledge_chunk", "id": doc_id, "state": LOCATED,
                               "count": int(chunks[doc_id])})
                matched_docs.add(doc_id)
        for doc_id, space_id, count in vectors:
            asset = {"kind": "knowledge_vector", "id": doc_id, "space_id": space_id,
                     "state": LOCATED, "count": int(count)}
            if doc_id not in documents:
                asset["orphan"] = True
            assets.append(asset)
            matched_docs.add(doc_id)
        for doc_id in matched_docs:
            matched_paths.update(path_docs.get(doc_id, ()))
        return _found(assets, source_paths=matched_paths, doc_ids=matched_docs)
