"""knowledge/trash/store.py ——统一「最近删除」回收站的 PostgreSQL 读写面。

我是：``knowledge_trash_items`` / ``knowledge_trash_files`` 两张表的唯一 SQL 落点，
以及与回收状态必须同事务的文档状态位（status='deleted'）、删除墓碑、向量摘除、
自建库行归档与永久清理（删库行/文档行）。文档四表的删除与墓碑写入仍经
``knowledge.writes.KnowledgeWrites``（唯一 DML 落点）。

我不是：回收目录文件搬运（``trash.service``）、HTTP 形状（adapters/web）。
"""

from __future__ import annotations

import re
import secrets

from psycopg.types.json import Jsonb

from src.common.library import DEFAULT_LIBRARY_ID
from src.knowledge.writes import KnowledgeWrites

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_ITEM_COLUMNS = (
    "trash_id, item_type, library_id, doc_id, filename, size, asset_id, "
    "trash_path, deleted_at, expires_at, metadata"
)
_ITEM_KEYS = (
    "trash_id", "item_type", "library_id", "doc_id", "filename", "size",
    "asset_id", "trash_path", "deleted_at", "expires_at", "metadata",
)
_FILE_COLUMNS = (
    "file_id, trash_id, doc_id, library_id, asset_id, ext, original_filename, "
    "trash_path, size, storage"
)
_FILE_KEYS = (
    "file_id", "trash_id", "doc_id", "library_id", "asset_id", "ext",
    "original_filename", "trash_path", "size", "storage",
)

_LIST_SELECT = f"""
    SELECT t.{_ITEM_COLUMNS.replace(', ', ', t.')},
           COALESCE(l.name, t.metadata->>'library_name', t.library_id)
    FROM knowledge_trash_items t
    LEFT JOIN knowledge_libraries l ON l.library_id = t.library_id
"""
_BASE_SELECT = f"SELECT {_ITEM_COLUMNS} FROM knowledge_trash_items"


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _item(row, *, library_name=None) -> dict:
    item = dict(zip(_ITEM_KEYS, row[: len(_ITEM_KEYS)]))
    for key in ("deleted_at", "expires_at"):
        item[key] = _iso(item.get(key))
    item["metadata"] = dict(item.get("metadata") or {})
    item["size"] = int(item.get("size") or 0)
    if library_name is None:
        library_name = (
            (row[len(_ITEM_KEYS)] if len(row) > len(_ITEM_KEYS) else None)
            or item["metadata"].get("library_name")
            or item["library_id"]
        )
    item["library_name"] = str(library_name or item["library_id"])
    return item


def _file(row) -> dict:
    item = dict(zip(_FILE_KEYS, row))
    item["size"] = int(item.get("size") or 0)
    item["storage"] = str(item.get("storage") or "moved")
    return item


def new_file_id() -> str:
    return f"trf_{secrets.token_hex(6)}"


class TrashStore:
    """回收站两表 + 回收态变更的 PG 读写（无业务判决、无文件搬运）。"""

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

    # ------------------------------------------------------------- 文档/库读面

    def document(self, doc_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT d.doc_id, d.filename, d.library_id, d.asset_id, d.sha256,
                       d.scope, d.mode, d.status, d.ext, d.size, d.modality,
                       EXISTS(SELECT 1 FROM knowledge_gallery_items g
                              WHERE g.doc_id = d.doc_id) AS is_gallery
                FROM knowledge_documents d WHERE d.doc_id = %s
                """,
                (str(doc_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "doc_id": str(row[0]),
            "filename": str(row[1] or ""),
            "library_id": str(row[2] or DEFAULT_LIBRARY_ID),
            "asset_id": row[3],
            "sha256": row[4],
            "scope": row[5],
            "mode": str(row[6] or "document"),
            "status": str(row[7] or "ready"),
            "ext": str(row[8] or ""),
            "size": int(row[9] or 0),
            "modality": str(row[10] or "text"),
            "is_gallery": bool(row[11]),
        }

    def library(self, library_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT library_id, name, description, type, builtin, source_kind,
                       embedding_space_id, status, revision
                FROM knowledge_libraries WHERE library_id = %s
                """,
                (str(library_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "library_id": str(row[0]),
            "name": str(row[1] or row[0]),
            "description": str(row[2] or ""),
            "type": str(row[3] or "text"),
            "builtin": row[4],
            "source_kind": str(row[5] or "upload"),
            "embedding_space_id": row[6],
            "status": str(row[7] or "active"),
            "revision": int(row[8] or 0),
        }

    def library_docs(self, library_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT d.doc_id, d.filename, d.library_id, d.asset_id, d.sha256,
                       d.scope, d.mode, d.status, d.ext, d.size, d.modality,
                       EXISTS(SELECT 1 FROM knowledge_gallery_items g
                              WHERE g.doc_id = d.doc_id) AS is_gallery
                FROM knowledge_documents d
                WHERE d.library_id = %s ORDER BY d.doc_id
                """,
                (str(library_id),),
            ).fetchall()
        return [
            {
                "doc_id": str(row[0]),
                "filename": str(row[1] or ""),
                "library_id": str(row[2] or DEFAULT_LIBRARY_ID),
                "asset_id": row[3],
                "sha256": row[4],
                "scope": row[5],
                "mode": str(row[6] or "document"),
                "status": str(row[7] or "ready"),
                "ext": str(row[8] or ""),
                "size": int(row[9] or 0),
                "modality": str(row[10] or "text"),
                "is_gallery": bool(row[11]),
            }
            for row in rows
        ]

    def active_library_name_conflict(
        self, name: str, *, exclude_library_id: str = ""
    ) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT library_id FROM knowledge_libraries
                WHERE name = %s AND library_id <> %s
                  AND status <> 'archived' AND builtin IS NULL
                LIMIT 1
                """,
                (str(name), str(exclude_library_id)),
            ).fetchone()
        return str(row[0]) if row is not None else None

    # ------------------------------------------------------------- 回收站读面

    def trash_item(self, trash_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"{_BASE_SELECT} WHERE trash_id = %s", (str(trash_id),)
            ).fetchone()
        return _item(row) if row is not None else None

    def trash_item_for_doc(self, doc_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"{_BASE_SELECT} WHERE doc_id = %s "
                "AND item_type IN ('document', 'gallery')",
                (str(doc_id),),
            ).fetchone()
        return _item(row) if row is not None else None

    def library_trash_item(self, library_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"{_BASE_SELECT} WHERE library_id = %s AND item_type = 'library'",
                (str(library_id),),
            ).fetchone()
        return _item(row) if row is not None else None

    def doc_trash_items_for_library(self, library_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                f"{_BASE_SELECT} WHERE library_id = %s "
                "AND item_type IN ('document', 'gallery') "
                "ORDER BY deleted_at DESC, trash_id DESC",
                (str(library_id),),
            ).fetchall()
        return [_item(row) for row in rows]

    def trash_files(self, trash_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_FILE_COLUMNS} FROM knowledge_trash_files "
                "WHERE trash_id = %s ORDER BY file_id",
                (str(trash_id),),
            ).fetchall()
        return [_file(row) for row in rows]

    def _files_with_conn(self, conn, trash_id: str) -> list[dict]:
        rows = conn.execute(
            f"SELECT {_FILE_COLUMNS} FROM knowledge_trash_files "
            "WHERE trash_id = %s ORDER BY file_id",
            (str(trash_id),),
        ).fetchall()
        return [_file(row) for row in rows]

    def _files_for_trash_ids(self, conn, trash_ids: list[str]) -> list[dict]:
        if not trash_ids:
            return []
        rows = conn.execute(
            f"SELECT {_FILE_COLUMNS} FROM knowledge_trash_files "
            "WHERE trash_id = ANY(%s) ORDER BY trash_id, file_id",
            (list(trash_ids),),
        ).fetchall()
        return [_file(row) for row in rows]

    def list_items(self, *, library_id: str | None = None, limit: int = 50,
                   before=None, item_types=None) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if library_id:
            clauses.append("t.library_id = %s")
            params.append(str(library_id))
        types = [str(item) for item in (item_types or ()) if str(item).strip()]
        if types:
            clauses.append("t.item_type = ANY(%s)")
            params.append(types)
        if before:
            clauses.append("(t.deleted_at, t.trash_id) < (%s::timestamptz, %s)")
            params.extend([str(before[0]), str(before[1])])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        with self._connect() as conn:
            rows = conn.execute(
                f"{_LIST_SELECT}{where} "
                "ORDER BY t.deleted_at DESC, t.trash_id DESC LIMIT %s",
                tuple(params),
            ).fetchall()
        return [
            _item(row[: len(_ITEM_KEYS)], library_name=row[len(_ITEM_KEYS)])
            for row in rows
        ]

    def all_items(self, library_id: str | None = None,
                  item_types=None) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if library_id:
            clauses.append("t.library_id = %s")
            params.append(str(library_id))
        types = [str(item) for item in (item_types or ()) if str(item).strip()]
        if types:
            clauses.append("t.item_type = ANY(%s)")
            params.append(types)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"{_LIST_SELECT}{where} "
                "ORDER BY t.deleted_at DESC, t.trash_id DESC",
                tuple(params),
            ).fetchall()
        return [
            _item(row[: len(_ITEM_KEYS)], library_name=row[len(_ITEM_KEYS)])
            for row in rows
        ]

    def expired_items(self, now, *, library_id: str | None = None) -> list[dict]:
        clauses = ["t.expires_at <= %s"]
        params: list = [now]
        if library_id:
            clauses.append("t.library_id = %s")
            params.append(str(library_id))
        with self._connect() as conn:
            rows = conn.execute(
                f"{_LIST_SELECT} WHERE " + " AND ".join(clauses)
                + " ORDER BY t.deleted_at DESC, t.trash_id DESC",
                tuple(params),
            ).fetchall()
        return [
            _item(row[: len(_ITEM_KEYS)], library_name=row[len(_ITEM_KEYS)])
            for row in rows
        ]

    # ------------------------------------------------------------- 原件引用计数

    def asset_referenced_excluding(self, asset_id: str,
                                   exclude_doc_ids=()) -> bool:
        """原件是否仍被引用：在用文档、对话事件、或回收站里其他条目/原件。

        回收站里的单据条目与 legacy 迁移条目（无 files 行、原件仍在 assets）都算
        引用，避免别的库误删/搬走它们待恢复/待预览的原件。
        """
        exclude = [str(item) for item in (exclude_doc_ids or ())]
        with self._connect() as conn:
            if exclude:
                row = conn.execute(
                    "SELECT 1 FROM knowledge_documents "
                    "WHERE asset_id = %s AND status <> 'deleted' "
                    "AND NOT (doc_id = ANY(%s)) LIMIT 1",
                    (str(asset_id), exclude),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM knowledge_documents "
                    "WHERE asset_id = %s AND status <> 'deleted' LIMIT 1",
                    (str(asset_id),),
                ).fetchone()
            if row is not None:
                return True
            # 回收站里的条目/文件行也算引用；exclude 非空时同一排除条件必须一致
            # 应用到两段查询（否则会把本次要排除的自身回收条目计入引用，导致共享
            # 资产/旧迁移预删文档被重复复制）。doc_id 为 NULL 的条目（整库条目）
            # 没有单文档身份，始终算引用。
            if exclude:
                extra = "AND (doc_id IS NULL OR NOT (doc_id = ANY(%s)))"
                trash_params = (str(asset_id), exclude)
            else:
                extra = ""
                trash_params = (str(asset_id),)
            item = conn.execute(
                "SELECT 1 FROM knowledge_trash_items "
                f"WHERE asset_id = %s {extra} LIMIT 1",
                trash_params,
            ).fetchone()
            if item is not None:
                return True
            file_row = conn.execute(
                "SELECT 1 FROM knowledge_trash_files "
                f"WHERE asset_id = %s {extra} LIMIT 1",
                trash_params,
            ).fetchone()
            if file_row is not None:
                return True
            event = conn.execute(
                "SELECT 1 FROM events WHERE payload->'assets' ? %s LIMIT 1",
                (str(asset_id),),
            ).fetchone()
        return event is not None

    # ------------------------------------------------------------- 写入（事务内）

    def _insert_item(self, conn, *, trash_id: str, item_type: str,
                     library_id: str, doc_id, filename: str, size: int,
                     asset_id, trash_path, deleted_at, expires_at,
                     metadata: dict) -> None:
        conn.execute(
            f"""
            INSERT INTO knowledge_trash_items({_ITEM_COLUMNS})
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                str(trash_id), str(item_type), str(library_id), doc_id,
                str(filename or ""), int(size or 0), asset_id, trash_path,
                deleted_at, expires_at, Jsonb(dict(metadata or {})),
            ),
        )

    def _insert_files(self, conn, trash_id: str, library_id: str,
                      files) -> None:
        for row in files or ():
            conn.execute(
                f"""
                INSERT INTO knowledge_trash_files({_FILE_COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    new_file_id(), str(trash_id), row.get("doc_id"),
                    str(row.get("library_id") or library_id),
                    row.get("asset_id"), str(row.get("ext") or ""),
                    str(row.get("original_filename") or ""),
                    str(row.get("trash_path") or ""), int(row.get("size") or 0),
                    str(row.get("storage") or "moved"),
                ),
            )

    def trash_document(self, doc_id: str, *, item_type: str, trash_id: str,
                       filename: str, library_id: str, size: int, asset_id,
                       trash_path, deleted_at, expires_at, metadata: dict,
                       files=(), reason: str = "document_trashed") -> bool:
        """同事务：文档标 deleted、写墓碑、摘向量、写回收条目与原件清单。

        先锁所属库行再锁文档行（与 `trash_library` 的加锁顺序一致），把单文档
        删除与整库回收串行化：整库事务提交后这里的文档已是 deleted，返回 False。
        """
        with self._connect() as conn:
            with conn.transaction():
                scope_row = conn.execute(
                    "SELECT library_id FROM knowledge_documents WHERE doc_id = %s",
                    (str(doc_id),),
                ).fetchone()
                if scope_row is None:
                    return False
                doc_library = str(scope_row[0] or DEFAULT_LIBRARY_ID)
                lib = conn.execute(
                    "SELECT status FROM knowledge_libraries "
                    "WHERE library_id = %s FOR UPDATE",
                    (doc_library,),
                ).fetchone()
                if lib is not None and str(lib[0] or "") == "archived":
                    return False
                row = conn.execute(
                    "SELECT doc_id, library_id, status, sha256, scope "
                    "FROM knowledge_documents WHERE doc_id = %s FOR UPDATE",
                    (str(doc_id),),
                ).fetchone()
                if row is None or str(row[2] or "") == "deleted":
                    return False
                if conn.execute(
                    "SELECT 1 FROM knowledge_trash_items WHERE doc_id = %s",
                    (str(doc_id),),
                ).fetchone() is not None:
                    return False
                conn.execute(
                    "UPDATE knowledge_documents SET status = 'deleted' "
                    "WHERE doc_id = %s",
                    (str(doc_id),),
                )
                self._writes.insert_document_tombstones(
                    conn,
                    [{
                        "doc_id": str(doc_id),
                        "library_id": str(row[1] or DEFAULT_LIBRARY_ID),
                        "sha256": row[3],
                        "scope": row[4],
                        "reason": reason,
                    }],
                )
                self._writes.delete_vectors(conn, str(doc_id))
                self._insert_item(
                    conn, trash_id=trash_id, item_type=item_type,
                    library_id=library_id, doc_id=str(doc_id),
                    filename=filename, size=size, asset_id=asset_id,
                    trash_path=trash_path, deleted_at=deleted_at,
                    expires_at=expires_at, metadata=metadata,
                )
                self._insert_files(conn, trash_id, library_id, files)
        return True

    def restore_document(self, doc_id: str) -> dict | None:
        """同事务：恢复文档状态、清墓碑、删回收条目（原件清单一并返回）。"""
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    f"{_BASE_SELECT} WHERE doc_id = %s "
                    "AND item_type IN ('document', 'gallery') FOR UPDATE",
                    (str(doc_id),),
                ).fetchone()
                if row is None:
                    return None
                item = _item(row)
                files = self._files_with_conn(conn, item["trash_id"])
                previous = str(item["metadata"].get("previous_status") or "ready")
                if previous == "deleted":
                    previous = "ready"
                conn.execute(
                    "UPDATE knowledge_documents SET status = %s WHERE doc_id = %s",
                    (previous, str(doc_id)),
                )
                conn.execute(
                    "DELETE FROM knowledge_document_tombstones WHERE doc_id = %s",
                    (str(doc_id),),
                )
                conn.execute(
                    "DELETE FROM knowledge_trash_items WHERE trash_id = %s",
                    (item["trash_id"],),
                )
        return {"item": item, "files": files}

    def trash_library(self, library_id: str, *, trash_id: str, filename: str,
                      size: int, deleted_at, expires_at, metadata: dict,
                      files=()) -> bool:
        """同事务：库行归档、全部文档标 deleted + 写墓碑、摘向量、写库回收条目。

        库里原先已单独在回收站的文档/图库条目在同一事务里（锁库行与条目行后）
        吸收进库条目：把事务内查到的旧原件清单与调用方新准备的清单合并去重，
        并按旧条目的 ``previous_status`` 合并 ``doc_statuses``；不依赖调用方在
        事务外拍的快照，避免并发单文档删除产生孤儿文件或恢复缺原件。
        """
        key = str(library_id)
        with self._connect() as conn:
            with conn.transaction():
                lib = conn.execute(
                    "SELECT library_id, name, status FROM knowledge_libraries "
                    "WHERE library_id = %s FOR UPDATE",
                    (key,),
                ).fetchone()
                if lib is None or str(lib[2] or "") == "archived":
                    return False
                if conn.execute(
                    "SELECT 1 FROM knowledge_trash_items "
                    "WHERE library_id = %s AND item_type = 'library'",
                    (key,),
                ).fetchone() is not None:
                    return False
                existing_rows = conn.execute(
                    f"{_BASE_SELECT} WHERE library_id = %s "
                    "AND item_type IN ('document', 'gallery') FOR UPDATE",
                    (key,),
                ).fetchall()
                existing_items = [_item(row) for row in existing_rows]
                existing_ids = [item["trash_id"] for item in existing_items]
                existing_files = self._files_for_trash_ids(conn, existing_ids)
                docs = conn.execute(
                    "SELECT doc_id, library_id, sha256, scope, size, status "
                    "FROM knowledge_documents WHERE library_id = %s",
                    (key,),
                ).fetchall()
                merged_metadata = dict(metadata or {})
                doc_statuses = dict(merged_metadata.get("doc_statuses") or {})
                by_doc = {str(item["doc_id"]): item for item in existing_items
                          if item.get("doc_id")}
                for doc_id, item in by_doc.items():
                    previous = str(
                        item["metadata"].get("previous_status") or "ready")
                    doc_statuses[doc_id] = (
                        previous if previous != "deleted" else "ready")
                for doc in docs:
                    doc_id = str(doc[0])
                    if doc_id not in doc_statuses:
                        status = str(doc[5] or "ready")
                        doc_statuses[doc_id] = (
                            status if status != "deleted" else "ready")
                merged_metadata["doc_statuses"] = doc_statuses
                merged_metadata["document_count"] = len(docs)
                merged_files: list[dict] = []
                seen_files: set[tuple] = set()
                for row in existing_files:
                    marker = (str(row.get("doc_id") or ""),
                              str(row.get("trash_path") or ""))
                    if marker in seen_files:
                        continue
                    seen_files.add(marker)
                    merged_files.append({
                        "doc_id": row.get("doc_id"),
                        "library_id": row.get("library_id") or key,
                        "asset_id": row.get("asset_id"),
                        "ext": row.get("ext"),
                        "original_filename": row.get("original_filename"),
                        "trash_path": row.get("trash_path"),
                        "size": row.get("size"),
                        "storage": row.get("storage"),
                    })
                for row in files or ():
                    marker = (str(row.get("doc_id") or ""),
                              str(row.get("trash_path") or ""))
                    if marker in seen_files:
                        continue
                    seen_files.add(marker)
                    merged_files.append(row)
                total_size = sum(int(doc[4] or 0) for doc in docs)
                conn.execute(
                    """
                    INSERT INTO knowledge_library_tombstones(
                        library_id, name, reason, deleted_at
                    ) VALUES (%s, %s, 'library_trashed', now())
                    ON CONFLICT (library_id) DO UPDATE SET
                        name = EXCLUDED.name,
                        reason = EXCLUDED.reason,
                        deleted_at = now()
                    """,
                    (key, str(filename or key)),
                )
                self._writes.insert_document_tombstones(
                    conn,
                    [{
                        "doc_id": str(item[0]),
                        "library_id": key,
                        "sha256": item[2],
                        "scope": item[3],
                        "reason": "library_trashed",
                    } for item in docs],
                )
                for item in docs:
                    self._writes.delete_vectors(conn, str(item[0]))
                conn.execute(
                    "UPDATE knowledge_documents SET status = 'deleted' "
                    "WHERE library_id = %s AND status <> 'deleted'",
                    (key,),
                )
                conn.execute(
                    """
                    UPDATE knowledge_libraries
                    SET status = 'archived', archived_at = now(),
                        revision = revision + 1, updated_at = now()
                    WHERE library_id = %s
                    """,
                    (key,),
                )
                if existing_ids:
                    conn.execute(
                        "DELETE FROM knowledge_trash_items "
                        "WHERE trash_id = ANY(%s)",
                        (existing_ids,),
                    )
                self._insert_item(
                    conn, trash_id=trash_id, item_type="library",
                    library_id=key, doc_id=None, filename=filename,
                    size=total_size, asset_id=None, trash_path=None,
                    deleted_at=deleted_at, expires_at=expires_at,
                    metadata=merged_metadata,
                )
                self._insert_files(conn, trash_id, key, merged_files)
        return True

    def restore_library(self, trash_id: str, *, doc_statuses=None) -> dict | None:
        """同事务：库行恢复 active、文档状态复原、清库/文档墓碑、删回收条目。"""
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    f"{_BASE_SELECT} WHERE trash_id = %s AND item_type = 'library' "
                    "FOR UPDATE",
                    (str(trash_id),),
                ).fetchone()
                if row is None:
                    return None
                item = _item(row)
                key = item["library_id"]
                files = self._files_with_conn(conn, str(trash_id))
                updated = conn.execute(
                    """
                    UPDATE knowledge_libraries
                    SET status = 'active', archived_at = NULL,
                        revision = revision + 1, updated_at = now()
                    WHERE library_id = %s
                    RETURNING library_id
                    """,
                    (key,),
                ).fetchone()
                if updated is None:
                    return None
                docs = conn.execute(
                    "SELECT doc_id FROM knowledge_documents WHERE library_id = %s",
                    (key,),
                ).fetchall()
                statuses = doc_statuses if isinstance(doc_statuses, dict) else {}
                for (doc_id,) in docs:
                    status = str(statuses.get(str(doc_id)) or "ready")
                    if status == "deleted":
                        status = "ready"
                    conn.execute(
                        "UPDATE knowledge_documents SET status = %s WHERE doc_id = %s",
                        (status, str(doc_id)),
                    )
                doc_ids = [str(row[0]) for row in docs]
                if doc_ids:
                    conn.execute(
                        "DELETE FROM knowledge_document_tombstones "
                        "WHERE doc_id = ANY(%s)",
                        (doc_ids,),
                    )
                conn.execute(
                    "DELETE FROM knowledge_library_tombstones WHERE library_id = %s",
                    (key,),
                )
                conn.execute(
                    "DELETE FROM knowledge_trash_items WHERE trash_id = %s",
                    (str(trash_id),),
                )
        return {"item": item, "files": files}

    def purge_document(self, trash_id: str) -> dict | None:
        """永久清理单个文档/图库条目：删文档行/向量，保留墓碑，删回收条目。"""
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    f"{_BASE_SELECT} WHERE trash_id = %s "
                    "AND item_type IN ('document', 'gallery') FOR UPDATE",
                    (str(trash_id),),
                ).fetchone()
                if row is None:
                    return None
                item = _item(row)
                files = self._files_with_conn(conn, str(trash_id))
                doc_id = item.get("doc_id")
                removed = 0
                if doc_id:
                    reason = (
                        "gallery_trashed" if item["item_type"] == "gallery"
                        else "document_trashed"
                    )
                    doc = conn.execute(
                        "SELECT doc_id, library_id, sha256, scope "
                        "FROM knowledge_documents WHERE doc_id = %s FOR UPDATE",
                        (str(doc_id),),
                    ).fetchone()
                    if doc is not None:
                        conn.execute(
                            """
                            INSERT INTO knowledge_document_tombstones(
                                doc_id, library_id, sha256, scope, reason, deleted_at
                            ) VALUES (%s, %s, %s, %s, %s, now())
                            ON CONFLICT (doc_id) DO NOTHING
                            """,
                            (
                                str(doc_id),
                                str(doc[1] or item["library_id"]),
                                doc[2], doc[3], reason,
                            ),
                        )
                        self._writes.delete_documents(conn, [str(doc_id)])
                        removed = 1
                    else:
                        conn.execute(
                            """
                            INSERT INTO knowledge_document_tombstones(
                                doc_id, library_id, sha256, scope, reason, deleted_at
                            ) VALUES (%s, %s, NULL, NULL, %s, now())
                            ON CONFLICT (doc_id) DO NOTHING
                            """,
                            (str(doc_id), item["library_id"], reason),
                        )
                conn.execute(
                    "DELETE FROM knowledge_trash_items WHERE trash_id = %s",
                    (str(trash_id),),
                )
        return {
            "item": item, "files": files,
            "documents_removed": removed, "libraries_removed": 0,
        }

    def purge_library(self, trash_id: str) -> dict | None:
        """永久清理整库条目：删库行、全部文档/切片/向量，保留墓碑，删回收条目。"""
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    f"{_BASE_SELECT} WHERE trash_id = %s AND item_type = 'library' "
                    "FOR UPDATE",
                    (str(trash_id),),
                ).fetchone()
                if row is None:
                    return None
                item = _item(row)
                files = self._files_with_conn(conn, str(trash_id))
                key = item["library_id"]
                conn.execute(
                    """
                    INSERT INTO knowledge_library_tombstones(
                        library_id, name, reason, deleted_at
                    ) VALUES (%s, %s, 'library_trashed', now())
                    ON CONFLICT (library_id) DO NOTHING
                    """,
                    (key, str(item.get("filename") or key)),
                )
                docs = conn.execute(
                    "SELECT doc_id, library_id, sha256, scope "
                    "FROM knowledge_documents WHERE library_id = %s "
                    "ORDER BY doc_id",
                    (key,),
                ).fetchall()
                doc_ids = [str(row[0]) for row in docs]
                for doc in docs:
                    conn.execute(
                        """
                        INSERT INTO knowledge_document_tombstones(
                            doc_id, library_id, sha256, scope, reason, deleted_at
                        ) VALUES (%s, %s, %s, %s, 'library_trashed', now())
                        ON CONFLICT (doc_id) DO NOTHING
                        """,
                        (str(doc[0]), str(doc[1] or key), doc[2], doc[3]),
                    )
                if doc_ids:
                    self._writes.delete_documents(conn, doc_ids)
                deleted = conn.execute(
                    "DELETE FROM knowledge_libraries WHERE library_id = %s "
                    "RETURNING library_id",
                    (key,),
                ).fetchone()
                conn.execute(
                    "DELETE FROM knowledge_trash_items WHERE trash_id = %s",
                    (str(trash_id),),
                )
        return {
            "item": item, "files": files,
            "doc_ids": doc_ids,
            "documents_removed": len(doc_ids),
            "libraries_removed": 1 if deleted is not None else 0,
        }


__all__ = ["TrashStore", "new_file_id"]
