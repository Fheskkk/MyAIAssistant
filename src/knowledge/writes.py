"""knowledge/writes.py ——知识文档四表的唯一写入管线。

我是什么：``knowledge_documents`` / ``knowledge_document_versions`` /
``knowledge_chunks`` / ``knowledge_chunk_vectors`` 四张表的**唯一 DML 落点**。
上传（``knowledge.documents``）、集合投影（``knowledge.pg_collections``）与
日记索引（``diary.index``）都经本管线写同一组表，不再各写一份 SQL。

我不是什么：不是检索、不是切块、不是集合语义。方法只做「把调用方准备好的
行按既定事务语义写进表」；文档身份、切块口径、metadata 形状由调用方决定。
向量空间管理（建/归档空间、按空间检索）仍归 ``storage.pg_vector_store``；
本管线只在需要与文档替换同事务写入时提供 ``write_vectors``。

事务边界：本模块不自行开启事务。调用方保持自己的连接与
``conn.transaction()``，用本模块的方法组合多次写入（文档 + 版本 + 切片 + 向量
必须原子）。SQL 语义与 A1 前逐条保持一致（含冲突目标、部分索引、剪枝顺序）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from psycopg.types.json import Jsonb

from src.common.library import DEFAULT_LIBRARY_ID
from src.storage.pg_vector_store import chunk_key, vector_literal

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class DocumentHeader:
    """文档行写入值（content_type/ext 允许空：日记只有 markdown）。"""

    doc_id: str
    filename: str
    size: int
    sha256: str
    library_id: str = DEFAULT_LIBRARY_ID
    content_type: str | None = None
    ext: str = ""
    asset_id: str | None = None


@dataclass(frozen=True)
class ChunkRow:
    """切片行（seq 决定顺序；chunk_id 仅集合路径的 upsert 使用）。"""

    seq: int
    text: str
    metadata: dict = field(default_factory=dict)
    chunk_id: str | None = None


@dataclass(frozen=True)
class VectorRow:
    """向量行（text/metadata 与切片同源；embedding 为原始浮点序列）。"""

    seq: int
    text: str
    metadata: dict
    embedding: Iterable[float]


class KnowledgeWrites:
    """四表 DML 的唯一实现（连接与事务由调用方持有）。"""

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema

    # ------------------------------------------------------------- 文档行

    def insert_upload_document(self, conn, header: DocumentHeader) -> bool:
        """上传入库：同库同 sha 已存在则不写（部分唯一索引，diary 域除外）。

        返回 True = 已写入新文档行；False = 命中去重（调用方回落既有文档）。
        显式上传是新的用户动作：先插入，再清掉同一 ``doc_id`` 的删除墓碑，允许
        用户主动重新上传已删除的内容；自动重建/同步不走本方法，仍受墓碑拦截。
        """
        row = conn.execute(
            """
            INSERT INTO knowledge_documents(
                doc_id, filename, content_type, ext, size, sha256, asset_id,
                status, error, library_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'ready', NULL, %s)
            ON CONFLICT (library_id, sha256) WHERE library_id <> 'diary' DO NOTHING
            RETURNING doc_id
            """,
            (header.doc_id, header.filename, header.content_type, header.ext,
             header.size, header.sha256, header.asset_id, header.library_id),
        ).fetchone()
        if row is None:
            # 未写入新行（同库已有同 sha 的文档，可能在最近删除里）：不得清它的墓碑，
            # 否则已删内容会被这次重复上传悄悄复活。
            return False
        conn.execute(
            "DELETE FROM knowledge_document_tombstones WHERE doc_id = %s",
            (header.doc_id,),
        )
        return True

    def register_failed_document(self, conn, header: DocumentHeader, message: str) -> None:
        """失败登记：不覆盖同库已 ready 的同 sha 文档；只更新非 ready 行。"""
        conn.execute(
            """
            INSERT INTO knowledge_documents(
                doc_id, filename, content_type, ext, size, sha256, asset_id,
                status, error, library_id
            ) VALUES (%s, %s, %s, %s, %s, %s, NULL, 'failed', %s, %s)
            ON CONFLICT (library_id, sha256) WHERE library_id <> 'diary' DO UPDATE SET
                filename = EXCLUDED.filename,
                content_type = EXCLUDED.content_type,
                ext = EXCLUDED.ext,
                size = EXCLUDED.size,
                status = 'failed',
                error = EXCLUDED.error
            WHERE knowledge_documents.status <> 'ready'
            """,
            (header.doc_id, header.filename, header.content_type, header.ext,
             header.size, header.sha256, message, header.library_id),
        )

    def upsert_scoped_document(self, conn, header: DocumentHeader, *,
                              scope: str, session_id: str | None, mode: str,
                              force_scope: bool) -> None:
        """集合路径文档行 upsert（scope/session 只在 force_scope 时改）。

        文件域第二次写入只补装 mode；``file_search`` 一旦置上不被普通写入改回。
        """
        conn.execute(
            """
            INSERT INTO knowledge_documents(
                doc_id, filename, content_type, ext, size, sha256, asset_id,
                status, error, library_id, scope, session_id, mode
            ) VALUES (%s, %s, %s, %s, %s, %s, NULL, 'ready', NULL, %s, %s, %s, %s)
            ON CONFLICT (doc_id) DO UPDATE SET
                filename = EXCLUDED.filename,
                content_type = EXCLUDED.content_type,
                ext = EXCLUDED.ext,
                size = EXCLUDED.size,
                sha256 = EXCLUDED.sha256,
                status = 'ready',
                error = NULL,
                library_id = EXCLUDED.library_id,
                scope = CASE WHEN %s THEN EXCLUDED.scope
                             ELSE knowledge_documents.scope END,
                session_id = CASE WHEN %s THEN EXCLUDED.session_id
                                  ELSE knowledge_documents.session_id END,
                mode = CASE WHEN knowledge_documents.mode = 'file_search'
                                  OR EXCLUDED.mode = 'file_search'
                            THEN 'file_search' ELSE EXCLUDED.mode END
            """,
            (header.doc_id, header.filename, header.content_type, header.ext,
             header.size, header.sha256, header.library_id, scope, session_id,
             mode, force_scope, force_scope),
        )

    def upsert_indexed_document(self, conn, header: DocumentHeader) -> None:
        """日记路径文档行 upsert：内容变化只改正文相关列，保留既有归属。"""
        conn.execute(
            """
            INSERT INTO knowledge_documents(
                doc_id, filename, content_type, ext, size, sha256, asset_id,
                status, error, library_id
            ) VALUES (%s, %s, %s, %s, %s, %s, NULL, 'ready', NULL, %s)
            ON CONFLICT (doc_id) DO UPDATE SET
                filename = EXCLUDED.filename,
                size = EXCLUDED.size,
                sha256 = EXCLUDED.sha256,
                status = 'ready',
                error = NULL
            """,
            (header.doc_id, header.filename, header.content_type, header.ext,
             header.size, header.sha256, header.library_id),
        )

    def set_modality(self, conn, doc_id: str, modality: str) -> None:
        """条目模态（``text``/``image``）：上传写文档行后补标，默认 ``text``。

        独立成一条更新语句（而不是塞进 ``insert_upload_document``）是为了让既有
        INSERT 的列与参数顺序保持不变——四表写入的语义漂移面越小越好。
        """
        conn.execute(
            "UPDATE knowledge_documents SET modality = %s WHERE doc_id = %s",
            (str(modality), doc_id),
        )

    # ------------------------------------------------------------- 版本

    def append_version(self, conn, doc_id: str, text: str, chunk_count: int) -> int:
        """追加新版本（版本号 = 该文档当前最大值 + 1），返回新版本号。"""
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM knowledge_document_versions "
            "WHERE doc_id = %s",
            (doc_id,),
        ).fetchone()
        version = int(row[0])
        conn.execute(
            "INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count) "
            "VALUES (%s, %s, %s, %s)",
            (doc_id, version, text, chunk_count),
        )
        return version

    def insert_version(self, conn, doc_id: str, version: int, text: str,
                       chunk_count: int) -> None:
        """写入指定版本（新文档的 1 版；已存在则报错，由调用方的事务回滚）。"""
        conn.execute(
            """
            INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count)
            VALUES (%s, %s, %s, %s)
            """,
            (doc_id, version, text, chunk_count),
        )

    def upsert_version(self, conn, doc_id: str, version: int, text: str,
                       chunk_count: int) -> None:
        """写入/覆盖指定版本（集合路径同版本重写）。"""
        conn.execute(
            """
            INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (doc_id, version) DO UPDATE SET
                text = EXCLUDED.text,
                chunk_count = EXCLUDED.chunk_count
            """,
            (doc_id, version, text, chunk_count),
        )

    # ------------------------------------------------------------- 切片

    def write_chunks(self, conn, doc_id: str, version: int, rows: list[ChunkRow], *,
                     upsert: bool = False) -> None:
        """写切片；``upsert`` = 集合路径（带 chunk_id 且冲突即覆盖）。

        非 upsert 为纯插入（新版本新文档），与上传/日记路径同语义。
        """
        for row in rows:
            if upsert:
                conn.execute(
                    """
                    INSERT INTO knowledge_chunks(
                        doc_id, version, seq, text, metadata, chunk_id
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (doc_id, version, seq) DO UPDATE SET
                        text = EXCLUDED.text,
                        metadata = EXCLUDED.metadata,
                        chunk_id = EXCLUDED.chunk_id
                    """,
                    (doc_id, version, row.seq, row.text, Jsonb(dict(row.metadata)),
                     row.chunk_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (doc_id, version, row.seq, row.text, Jsonb(dict(row.metadata))),
                )

    def prune_chunks(self, conn, doc_id: str, version: int, max_seq: int) -> None:
        """同版本重写后清掉多余 seq 的切片与其全部向量（先向量后切片）。"""
        conn.execute(
            "DELETE FROM knowledge_chunk_vectors WHERE doc_id = %s AND version = %s "
            "AND seq > %s",
            (doc_id, version, max_seq),
        )
        conn.execute(
            "DELETE FROM knowledge_chunks WHERE doc_id = %s AND version = %s AND seq > %s",
            (doc_id, version, max_seq),
        )

    def update_chunk_metadata(self, conn, *, doc_id: str, version: int, seq: int,
                              metadata: dict, library_id: str,
                              filename: str) -> None:
        """切片 metadata 原位更新，并同步文档归属/文件名与该切片向量 metadata。"""
        new_library = str(library_id or "") or DEFAULT_LIBRARY_ID
        conn.execute(
            "UPDATE knowledge_chunks SET metadata = %s "
            "WHERE doc_id = %s AND version = %s AND seq = %s",
            (Jsonb(dict(metadata)), doc_id, version, seq),
        )
        conn.execute(
            "UPDATE knowledge_documents SET library_id = %s, filename = %s "
            "WHERE doc_id = %s",
            (new_library, filename, doc_id),
        )
        vector_meta = {
            **dict(metadata),
            "doc_id": doc_id,
            "version": int(version),
            "seq": int(seq),
            "chunk_index": int(seq),
            "library_id": new_library,
            "filename": filename,
        }
        conn.execute(
            "UPDATE knowledge_chunk_vectors SET metadata = %s "
            "WHERE doc_id = %s AND version = %s AND seq = %s",
            (Jsonb(vector_meta), doc_id, version, seq),
        )

    # ------------------------------------------------------------- 向量

    def write_vectors(self, conn, space_id: str, doc_id: str, version: int,
                      rows: list[VectorRow]) -> None:
        """写该版本全部切片向量（与文档替换同事务；列与写入顺序不变）。"""
        for row in rows:
            conn.execute(
                """
                INSERT INTO knowledge_chunk_vectors(
                    space_id, doc_id, version, seq, chunk_key, text, metadata, embedding
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
                """,
                (space_id, doc_id, version, row.seq,
                 chunk_key(doc_id, version, row.seq), row.text,
                 Jsonb(dict(row.metadata)), vector_literal(row.embedding)),
            )

    def delete_vectors(self, conn, doc_id: str, *, version: int | None = None) -> None:
        """删除该文档向量；``version`` 缺省 = 所有空间的所有版本。"""
        if version is None:
            conn.execute(
                "DELETE FROM knowledge_chunk_vectors WHERE doc_id = %s", (doc_id,))
        else:
            conn.execute(
                "DELETE FROM knowledge_chunk_vectors WHERE doc_id = %s AND version = %s",
                (doc_id, int(version)),
            )

    # ------------------------------------------------------------- 删除

    def delete_documents(self, conn, doc_ids: Iterable[str]) -> None:
        """按 doc_id 摘除文档与其全部向量（先向量，后文档行）。"""
        keys = [str(item) for item in doc_ids]
        if not keys:
            return
        conn.execute(
            "DELETE FROM knowledge_chunk_vectors WHERE doc_id = ANY(%s)", (keys,))
        conn.execute(
            "DELETE FROM knowledge_documents WHERE doc_id = ANY(%s)", (keys,))

    # ------------------------------------------------------------- 删除墓碑

    def is_tombstoned(self, conn, doc_id: str) -> bool:
        """该 doc_id 是否有删除墓碑（自动写入前检查，防止删了又回来）。"""
        row = conn.execute(
            "SELECT 1 FROM knowledge_document_tombstones WHERE doc_id = %s",
            (str(doc_id),),
        ).fetchone()
        return row is not None

    def insert_document_tombstones(self, conn, rows: Iterable[dict]) -> int:
        """写文档删除墓碑（同 doc_id 幂等更新删除时刻与原因）。

        ``rows`` 每项：``doc_id``（必填）、``library_id``、``sha256``、``scope``、
        ``reason``。返回写入（含覆盖）的行数。
        """
        count = 0
        for row in rows:
            doc_id = str((row or {}).get("doc_id") or "")
            if not doc_id:
                continue
            conn.execute(
                """
                INSERT INTO knowledge_document_tombstones(
                    doc_id, library_id, sha256, scope, reason, deleted_at
                ) VALUES (%s, %s, %s, %s, %s, now())
                ON CONFLICT (doc_id) DO UPDATE SET
                    library_id = EXCLUDED.library_id,
                    sha256 = EXCLUDED.sha256,
                    scope = EXCLUDED.scope,
                    reason = EXCLUDED.reason,
                    deleted_at = now()
                """,
                (
                    doc_id,
                    str(row.get("library_id") or DEFAULT_LIBRARY_ID),
                    row.get("sha256"),
                    row.get("scope"),
                    str(row.get("reason") or "deleted"),
                ),
            )
            count += 1
        return count

    def insert_library_tombstone(self, conn, library_id: str, *,
                                 name: str | None = None,
                                 reason: str = "deleted") -> None:
        """写知识库删除墓碑（库删除进回收站/永久清理；用于审计、自动路径拒绝与防复活）。"""
        conn.execute(
            """
            INSERT INTO knowledge_library_tombstones(
                library_id, name, reason, deleted_at
            ) VALUES (%s, %s, %s, now())
            ON CONFLICT (library_id) DO UPDATE SET
                name = EXCLUDED.name,
                reason = EXCLUDED.reason,
                deleted_at = now()
            """,
            (str(library_id), name, str(reason or "deleted")),
        )

    def library_tombstoned(self, conn, library_id: str) -> bool:
        """该库是否有删除墓碑（自动写入与显式上传都拒绝复活）。"""
        row = conn.execute(
            "SELECT 1 FROM knowledge_library_tombstones WHERE library_id = %s",
            (str(library_id),),
        ).fetchone()
        return row is not None

    def clear_document_tombstone(self, conn, doc_id: str) -> None:
        """用户显式重新上传时清除墓碑（仅上传路径调用）。"""
        conn.execute(
            "DELETE FROM knowledge_document_tombstones WHERE doc_id = %s",
            (str(doc_id),),
        )

    def document_exists(self, conn, doc_id: str) -> bool:
        """文档行是否存在（日记空正文移除前判断是否真的删了索引行）。"""
        row = conn.execute(
            "SELECT 1 FROM knowledge_documents WHERE doc_id = %s",
            (str(doc_id),),
        ).fetchone()
        return row is not None

    def delete_document_row(self, conn, doc_id: str) -> None:
        """只删文档行（失败行重登记前的清理；不动向量）。"""
        conn.execute("DELETE FROM knowledge_documents WHERE doc_id = %s", (doc_id,))

    def clear_file_mode(self, conn, doc_id: str) -> None:
        """撤销大文件专属检索域标记（file_search → indexed）。"""
        conn.execute(
            "UPDATE knowledge_documents SET mode = 'indexed' "
            "WHERE doc_id = %s AND mode = 'file_search'",
            (doc_id,),
        )

    # ------------------------------------------------------------- 读（对账）

    def indexed_sha(self, conn, doc_id: str, space_id: str,
                    chunk_profile: str) -> str | None:
        """日记对账读面：当前正文已具备该口径全部切片与该空间向量时返回 sha。"""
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
            (chunk_profile, space_id, doc_id),
        ).fetchone()
        return str(row[0]) if row else None

    def indexed_shas(self, conn, doc_ids, space_id: str,
                     chunk_profile: str) -> dict[str, str]:
        """批量对账读面：返回 doc_id → sha（仅当前正文已具备该口径全部切片与
        该空间向量的文档；缺失/未就绪/向量不全的 doc_id 不出现在结果里）。"""
        ids = [str(doc_id) for doc_id in doc_ids if doc_id]
        if not ids:
            return {}
        rows = conn.execute(
            """
            SELECT d.doc_id, d.sha256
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
            WHERE d.doc_id = ANY(%s) AND d.status = 'ready'
              AND c.chunk_count > 0 AND v.vector_count = c.chunk_count
            """,
            (chunk_profile, space_id, ids),
        ).fetchall()
        return {
            str(doc_id): str(sha)
            for doc_id, sha in rows
            if doc_id and sha is not None
        }


__all__ = ["ChunkRow", "DocumentHeader", "KnowledgeWrites", "VectorRow"]
