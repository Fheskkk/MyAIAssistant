"""knowledge/catalog/store.py ——知识库实体表的 PostgreSQL 读写面（A9a）。

我是：``knowledge_libraries`` 与 ``knowledge_index_jobs`` 两张新表的唯一 SQL 落点。
我不是：库的业务判决（保护位、revision 冲突、软删除语义在 ``catalog.service``）；
也不是文档/切片/向量（那属于 ``knowledge.documents`` / ``knowledge.writes``）。

事务边界：写方法自己开连接并提交（库元信息是单表单行写，不需要跨表事务）；
需要与文档写入同事务的调用方不要用本模块。
"""

from __future__ import annotations

import re

from psycopg.types.json import Jsonb

from src.common.library import (
    DIARY_LIBRARY_ID,
    GALLERY_LIBRARY_ID,
)
from src.knowledge.writes import KnowledgeWrites

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_COLUMNS = (
    "library_id, name, description, type, builtin, source_kind, embedding_space_id, "
    "status, settings, revision, archived_at, created_at, updated_at"
)
_KEYS = (
    "library_id", "name", "description", "type", "builtin", "source_kind",
    "embedding_space_id", "status", "settings", "revision", "archived_at",
    "created_at", "updated_at",
)

# 内置库种子（迁移 015 已插一遍；启动时再补一次，保证老库升级后也有行）。
# default 已退役（迁移 024）：不再播种，也不再允许它回到库目录。
_BUILTINS = (
    (DIARY_LIBRARY_ID, "日记", "日记原文与索引，只能从日记页操作", "text", "diary", "diary"),
    (GALLERY_LIBRARY_ID, "图库", "收藏、相册导入与上传的图片", "image", "gallery", "gallery"),
)


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _row(row) -> dict:
    item = dict(zip(_KEYS, row))
    for key in ("archived_at", "created_at", "updated_at"):
        item[key] = _iso(item.get(key))
    item["settings"] = dict(item.get("settings") or {})
    return item


class LibraryStore:
    """库实体与逐库索引作业的 PG 读写（无业务判决）。"""

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        self._writes = KnowledgeWrites(dsn, schema=schema)

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(f'SET search_path TO "{self.schema}"')
        return conn

    # ------------------------------------------------------------- 种子/回填

    def ensure_builtins(self) -> int:
        """内置库两行（日记、图库；幂等；已存在的一字不改）。返回新增行数。"""
        inserted = 0
        with self._connect() as conn:
            for row in _BUILTINS:
                result = conn.execute(
                    """
                    INSERT INTO knowledge_libraries(
                        library_id, name, description, type, builtin, source_kind
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (library_id) DO NOTHING
                    RETURNING library_id
                    """,
                    row,
                ).fetchone()
                if result is not None:
                    inserted += 1
        return inserted

    def backfill_from_documents(self) -> int:
        """既有文档里出现过、库表里没有的 ``library_id`` 补行（幂等）。

        只补「有资料事实」的库，不补配置里的目录库（那是只读并集来源，不需要
        行）；名称暂取库标识——用户改名后以库行为准。
        ``'default'`` 已退役（迁移 024），永不回填。
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                INSERT INTO knowledge_libraries(
                    library_id, name, description, type, builtin, source_kind
                )
                SELECT DISTINCT d.library_id, d.library_id,
                       '由既有资料自动登记', 'text', NULL, 'upload'
                FROM knowledge_documents d
                WHERE d.library_id NOT IN ('default', 'diary', 'gallery')
                  AND d.status <> 'deleted'
                ON CONFLICT (library_id) DO NOTHING
                RETURNING library_id
                """
            ).fetchall()
        return len(rows)

    def delete_empty_default_library(self) -> int:
        """删掉残留的空 default 库行（default 已退役；库下无任何文档行才删）。

        与迁移 024 的条件 DELETE 同义；供分类备份恢复（不重放数据迁移）与启动
        对齐兜底。有残留文档时保留库行（由代码层屏蔽），返回实际删除行数。
        """
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM knowledge_libraries
                WHERE library_id = 'default'
                  AND NOT EXISTS (
                      SELECT 1 FROM knowledge_documents
                      WHERE library_id = 'default'
                  )
                """
            )
            return int(cursor.rowcount or 0)

    # ------------------------------------------------------------- 读

    def rows(self, *, include_archived: bool = False) -> list[dict]:
        clause = "" if include_archived else " WHERE status <> 'archived'"
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM knowledge_libraries{clause} "
                "ORDER BY library_id"
            ).fetchall()
        return [_row(item) for item in rows]

    def get(self, library_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM knowledge_libraries WHERE library_id = %s",
                (str(library_id),),
            ).fetchone()
        return _row(row) if row is not None else None

    def revision_of(self, library_id: str) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT revision FROM knowledge_libraries WHERE library_id = %s",
                (str(library_id),),
            ).fetchone()
        return int(row[0]) if row is not None else None

    # ------------------------------------------------------------- 写

    def insert(self, library_id: str, name: str, description: str, type_: str,
               *, source_kind: str = "upload",
               embedding_space_id: str | None = None) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                f"""
                INSERT INTO knowledge_libraries(
                    library_id, name, description, type, source_kind,
                    embedding_space_id
                ) VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING {_COLUMNS}
                """,
                (library_id, name, description, type_, source_kind,
                 embedding_space_id),
            ).fetchone()
        return _row(row)

    def update(self, library_id: str, fields: dict, *, expected_revision: int) -> dict | None:
        """按 revision 乐观锁更新；返回新行（``None`` = 行不存在或 revision 已变）。"""
        payload = dict(fields)
        settings = payload.pop("settings", None)
        assignments = [f"{key} = %s" for key in payload]
        params: list = list(payload.values())
        if settings is not None:
            assignments.append("settings = %s")
            params.append(Jsonb(dict(settings)))
        assignments.append("revision = revision + 1")
        assignments.append("updated_at = now()")
        params.extend([str(library_id), int(expected_revision)])
        with self._connect() as conn:
            row = conn.execute(
                f"""
                UPDATE knowledge_libraries SET {", ".join(assignments)}
                WHERE library_id = %s AND revision = %s
                RETURNING {_COLUMNS}
                """,
                tuple(params),
            ).fetchone()
        return _row(row) if row is not None else None

    def archive(self, library_id: str, *, expected_revision: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"""
                UPDATE knowledge_libraries
                SET status = 'archived', archived_at = now(),
                    revision = revision + 1, updated_at = now()
                WHERE library_id = %s AND revision = %s
                RETURNING {_COLUMNS}
                """,
                (str(library_id), int(expected_revision)),
            ).fetchone()
        return _row(row) if row is not None else None

    def delete_library(self, library_id: str) -> dict | None:
        """底层永久删除库：同事务写库/文档墓碑，删文档与向量，最后删库行。

        用户可见的删库走 `LibraryService.delete_library` → 统一最近删除（整库可恢复）；
        本方法只保留为不可恢复的永久清理原语。

        返回 ``None`` = 库不存在；否则返回 ``{library, doc_ids, documents,
        assets}`` 供上层物理清理原件。图库侧表/索引作业靠既有外键级联删除。
        """
        key = str(library_id)
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    f"SELECT {_COLUMNS} FROM knowledge_libraries WHERE library_id = %s",
                    (key,),
                ).fetchone()
                if row is None:
                    return None
                library = _row(row)
                docs = conn.execute(
                    "SELECT doc_id, asset_id, sha256, scope, library_id "
                    "FROM knowledge_documents WHERE library_id = %s",
                    (key,),
                ).fetchall()
                doc_rows = [
                    {
                        "doc_id": str(item[0]),
                        "asset_id": item[1],
                        "sha256": item[2],
                        "scope": item[3],
                        "library_id": str(item[4] or key),
                    }
                    for item in docs
                ]
                self._writes.insert_library_tombstone(
                    conn, key, name=str(library.get("name") or ""),
                    reason="library_deleted",
                )
                self._writes.insert_document_tombstones(
                    conn,
                    [
                        {**item, "reason": "library_deleted"}
                        for item in doc_rows
                    ],
                )
                self._writes.delete_documents(
                    conn, [item["doc_id"] for item in doc_rows])
                conn.execute(
                    "DELETE FROM knowledge_libraries WHERE library_id = %s", (key,))
        return {
            "library": library,
            "doc_ids": [item["doc_id"] for item in doc_rows],
            "documents": len(doc_rows),
            "assets": [item["asset_id"] for item in doc_rows if item["asset_id"]],
        }

    # ------------------------------------------------------------- 索引作业

    def insert_job(self, job_id: str, library_id: str, space_id: str, mode: str,
                   total: int = 0) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO knowledge_index_jobs(
                    job_id, library_id, space_id, mode, status, total
                ) VALUES (%s, %s, %s, %s, 'queued', %s)
                RETURNING job_id, library_id, space_id, mode, status, processed,
                          total, error, created_at, updated_at
                """,
                (job_id, library_id, space_id, mode, int(total)),
            ).fetchone()
        return _job(row)

    def set_job(self, job_id: str, *, status: str, processed: int | None = None,
                total: int | None = None, error: str | None = None) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                UPDATE knowledge_index_jobs
                SET status = %s,
                    processed = COALESCE(%s, processed),
                    total = COALESCE(%s, total),
                    error = %s,
                    updated_at = now()
                WHERE job_id = %s
                RETURNING job_id, library_id, space_id, mode, status, processed,
                          total, error, created_at, updated_at
                """,
                (status, processed, total, error, job_id),
            ).fetchone()
        return _job(row) if row is not None else None

    def get_job(self, job_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT job_id, library_id, space_id, mode, status, processed,
                       total, error, created_at, updated_at
                FROM knowledge_index_jobs WHERE job_id = %s
                """,
                (job_id,),
            ).fetchone()
        return _job(row) if row is not None else None

    def running_job(self, library_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT job_id, library_id, space_id, mode, status, processed,
                       total, error, created_at, updated_at
                FROM knowledge_index_jobs
                WHERE library_id = %s AND status IN ('queued', 'running')
                ORDER BY created_at DESC LIMIT 1
                """,
                (str(library_id),),
            ).fetchone()
        return _job(row) if row is not None else None

    def last_job(self, library_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT job_id, library_id, space_id, mode, status, processed,
                       total, error, created_at, updated_at
                FROM knowledge_index_jobs
                WHERE library_id = %s ORDER BY created_at DESC LIMIT 1
                """,
                (str(library_id),),
            ).fetchone()
        return _job(row) if row is not None else None

    # ------------------------------------------------------------- 逐库索引聚合

    def index_counts(self, library_id: str, space_id: str | None) -> dict:
        """逐库索引聚合（一次查询；不新增状态机）。

        ``documents`` = ready 文档数；``chunks`` = 当前版本切片数；
        ``vectors`` = 这些文档在 ``space_id`` 空间的向量数（无空间 = 0）。
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE((
                        SELECT count(*) FROM knowledge_documents d
                        WHERE d.library_id = %(lib)s AND d.status = 'ready'
                    ), 0) AS documents,
                    COALESCE((
                        SELECT sum(v.chunk_count)
                        FROM knowledge_documents d
                        JOIN LATERAL (
                            SELECT chunk_count FROM knowledge_document_versions
                            WHERE doc_id = d.doc_id ORDER BY version DESC LIMIT 1
                        ) v ON true
                        WHERE d.library_id = %(lib)s AND d.status = 'ready'
                    ), 0) AS chunks,
                    COALESCE((
                        SELECT count(*) FROM knowledge_chunk_vectors v
                        WHERE v.space_id = %(space)s
                          AND v.doc_id IN (
                              SELECT doc_id FROM knowledge_documents
                              WHERE library_id = %(lib)s AND status = 'ready'
                          )
                    ), 0) AS vectors,
                    (
                        SELECT count(*) FROM knowledge_documents d
                        WHERE d.library_id = %(lib)s AND d.status = 'failed'
                    ) AS failed
                """,
                {"lib": str(library_id), "space": space_id},
            ).fetchone()
        documents, chunks, vectors, failed = (
            int(row[0] or 0), int(row[1] or 0), int(row[2] or 0), int(row[3] or 0))
        return {
            "documents": documents,
            "failed_documents": failed,
            "chunks": chunks,
            "vectors": vectors,
            "missing_vectors": max(0, chunks - vectors),
        }

    def doc_ids(self, library_id: str) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id FROM knowledge_documents WHERE library_id = %s",
                (str(library_id),),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def count_documents(self, library_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count(*) FROM knowledge_documents WHERE library_id = %s",
                (str(library_id),),
            ).fetchone()
        return int(row[0] or 0) if row is not None else 0


def _job(row) -> dict:
    item = dict(zip(
        ("job_id", "library_id", "space_id", "mode", "status", "processed",
         "total", "error", "created_at", "updated_at"), row))
    for key in ("created_at", "updated_at"):
        item[key] = _iso(item.get(key))
    item["state"] = item.pop("status")
    item["processed"] = int(item.get("processed") or 0)
    item["total"] = int(item.get("total") or 0)
    return item


__all__ = ["LibraryStore"]
