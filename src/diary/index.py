"""diary/index.py ——日记检索索引同步（PG/pgvector 单后端，Spec 10）。

短文档整篇重切：每次保存按最新完整正文重新生成该篇全部 chunk（少量文字变化也可能
改变切分边界）。稳定 doc_id = diary_YYYY-MM-DD，版本单调递增；单事务内写新版本
文档/版本/chunk 并删除旧版向量、写入新版向量——旧版本即时退出检索，新旧不混用。

切片口径见 diary/chunking.py（章节优先，300/50 近似 token）；chunk metadata 记录
chunk_profile，规则升级后 indexed_sha 判为未索引，夜间对账自动按新口径重建。

索引失败不阻断原文保存（service 层隔离）；indexed_sha 供夜间对账重试：
当前正文版本 != 已索引 sha 的文档会被重新索引。空正文从索引移除（原文仍保留）。
"""

from __future__ import annotations

import json
import math
import re

from loguru import logger
from psycopg.types.json import Jsonb

from src.diary.chunking import DIARY_CHUNK_PROFILE, chunk_diary
from src.diary.service import DIARY_LIBRARY_ID
from src.storage.file_parser import parse
from src.storage.pg_event_store import apply_migrations
from src.storage.pg_vector_store import chunk_key, load_active_space, load_space

_DEFAULT_DSN = "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def diary_doc_id(day: str) -> str:
    return f"diary_{day}"


def _vector_literal(vector) -> str:
    values = [float(x) for x in vector]
    if not values or any(math.isnan(x) or math.isinf(x) for x in values):
        raise ValueError("非法 embedding（空或含 NaN/Inf）")
    return json.dumps(values)


class DiaryIndexer:
    """日记索引器（鸭子注入 embedder：embed(list[str]) -> list[list[float]]）。"""

    def __init__(self, dsn: str, *, schema: str = "public", embedder,
                 space_id: str | None = None, dimensions: int | None = None) -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        if embedder is None:
            raise ValueError("DiaryIndexer 需要 embedder")
        self.dsn = dsn
        self.schema = schema
        self.embedder = embedder
        apply_migrations(dsn, schema)
        if space_id is None:
            active = load_active_space(dsn, schema=schema, domain="knowledge")
            if active is None:
                raise ValueError("无激活的知识向量空间（日记索引缺席）")
            space_id = active["space_id"]
            dimensions = int(active["dimensions"])
        self.space_id = str(space_id)
        if dimensions is None:
            space = load_space(dsn, schema=schema, space_id=self.space_id)
            if space is None:
                raise ValueError(f"向量空间不存在：{self.space_id}")
            dimensions = int(space["dimensions"])
        self.dimensions = int(dimensions)

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(
            f'SET search_path TO "{self.schema}", public'
            if self.schema != "public" else 'SET search_path TO "public"'
        )
        return conn

    def indexed_sha(self, day: str) -> str | None:
        """当前正文已具备完整 chunk 与当前空间向量时返回 sha，否则 None。"""
        doc_id = diary_doc_id(day)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT d.sha256
                FROM knowledge_documents d
                JOIN LATERAL (
                    SELECT c.version, count(*) AS chunk_count
                    FROM knowledge_chunks c
                    WHERE c.doc_id = d.doc_id
                      AND c.metadata->>'chunk_profile' = %s
                    GROUP BY c.version
                    ORDER BY c.version DESC
                    LIMIT 1
                ) c ON true
                JOIN LATERAL (
                    SELECT count(*) AS vector_count
                    FROM knowledge_chunk_vectors v
                    WHERE v.space_id = %s AND v.doc_id = d.doc_id
                      AND v.version = c.version
                ) v ON true
                WHERE d.doc_id = %s AND d.status = 'ready'
                  AND c.chunk_count > 0 AND v.vector_count = c.chunk_count
                """,
                (DIARY_CHUNK_PROFILE, self.space_id, doc_id),
            ).fetchone()
        return str(row[0]) if row else None

    def index(self, day: str, text: str, version: str) -> dict:
        doc_id = diary_doc_id(day)
        # 同版本已就绪：重复导入不重算 embedding、不新增文档版本；索引缺失/失败时照常重建。
        if self.indexed_sha(day) == version:
            return {"status": "unchanged", "error": None}
        if not str(text or "").strip():
            self._remove(doc_id)
            return {"status": "empty", "error": None}
        doc = parse(text.encode("utf-8"), f"{day}.md")
        chunks = chunk_diary(doc)
        if not chunks:
            self._remove(doc_id)
            return {"status": "empty", "error": None}
        embeddings = self.embedder.embed(chunks)
        if len(embeddings) != len(chunks):
            raise ValueError("embedding 数与 chunk 数不一致")
        for vector in embeddings:
            if len(vector) != self.dimensions:
                raise ValueError(
                    f"embedding 维度 {len(vector)} 与空间 {self.space_id} 的 {self.dimensions} 维不一致")
        new_version = self._write(doc_id, day, text, version, chunks, embeddings)
        return {"status": "ready", "version": new_version,
                "chunk_count": len(chunks), "error": None}

    def _write(self, doc_id, day, text, version, chunks, embeddings) -> int:
        body = text.encode("utf-8")
        filename = f"{day}.md"
        with self._connect() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO knowledge_documents(
                        doc_id, filename, content_type, ext, size, sha256, asset_id,
                        status, error, library_id
                    ) VALUES (%s, %s, 'text/markdown', 'md', %s, %s, NULL, 'ready', NULL, %s)
                    ON CONFLICT (doc_id) DO UPDATE SET
                        filename = EXCLUDED.filename,
                        size = EXCLUDED.size,
                        sha256 = EXCLUDED.sha256,
                        status = 'ready',
                        error = NULL
                    """,
                    (doc_id, filename, len(body), version, DIARY_LIBRARY_ID),
                )
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM knowledge_document_versions "
                    "WHERE doc_id = %s",
                    (doc_id,),
                ).fetchone()
                new_version = int(row[0])
                conn.execute(
                    "INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count) "
                    "VALUES (%s, %s, %s, %s)",
                    (doc_id, new_version, text, len(chunks)),
                )
                for seq, chunk in enumerate(chunks):
                    metadata = {
                        "chunk_index": seq, "filename": filename, "title": day,
                        "source": "diary", "library_id": DIARY_LIBRARY_ID, "date": day,
                        "chunk_profile": DIARY_CHUNK_PROFILE,
                    }
                    conn.execute(
                        "INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (doc_id, new_version, seq, chunk, Jsonb(metadata)),
                    )
                # 旧版向量整体退出检索：knowledge_chunk_vectors 没有指向
                # knowledge_documents/knowledge_chunks 的外键，必须物理删除旧版；
                # 不按 space_id 过滤——日记 doc_id 全局唯一，旧向量也可能残留在
                # 已归档的其他知识域空间里，同样会冒充当前内容，必须一并清理。
                conn.execute(
                    "DELETE FROM knowledge_chunk_vectors WHERE doc_id = %s",
                    (doc_id,),
                )
                for seq, (chunk, vector) in enumerate(zip(chunks, embeddings)):
                    metadata = {
                        "doc_id": doc_id, "version": new_version, "seq": seq,
                        "chunk_index": seq, "library_id": DIARY_LIBRARY_ID,
                        "date": day, "filename": filename, "space_id": self.space_id,
                        "chunk_profile": DIARY_CHUNK_PROFILE,
                    }
                    conn.execute(
                        """
                        INSERT INTO knowledge_chunk_vectors(
                            space_id, doc_id, version, seq, chunk_key, text, metadata, embedding
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
                        """,
                        (self.space_id, doc_id, new_version, seq,
                         chunk_key(doc_id, new_version, seq), chunk,
                         Jsonb(metadata), _vector_literal(vector)),
                    )
        return new_version

    def _remove(self, doc_id: str) -> None:
        with self._connect() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM knowledge_documents WHERE doc_id = %s", (doc_id,))
                # 不按 space_id 过滤：删除需要清掉该日记在所有知识域空间（含已
                # 归档空间）的向量，否则空正文移除后仍可能被其他空间冒充检出。
                conn.execute(
                    "DELETE FROM knowledge_chunk_vectors WHERE doc_id = %s",
                    (doc_id,),
                )

    def reconcile(self, entries, read_text) -> dict:
        """夜间对账：当前版本 != 已索引 sha 的文档重新索引（失败重试兜底）。

        entries = [{date, version}]；read_text(date) -> markdown。返回处理计数。
        """
        done, failed = 0, 0
        for item in entries:
            day = item["date"]
            try:
                if self.indexed_sha(day) == item["version"]:
                    continue
                self.index(day, read_text(day), item["version"])
                done += 1
            except Exception as exc:  # noqa: BLE001 — 单篇失败不连坐其余
                failed += 1
                logger.warning("日记索引对账失败（{}，下轮重试）：{}", day, exc.__class__.__name__)
        return {"reindexed": done, "failed": failed}