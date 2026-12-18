"""knowledge/pg_collections.py —— KnowledgeBase/IngestIndexer 的 PostgreSQL 集合面。

KnowledgeBase 与 IngestIndexer 经注入的集合面访问三个逻辑 collection
（permanent / session / file）；本适配器（鸭子面）把 collection 语义映射到
共享的 PostgreSQL 知识表：

- ``knowledge_permanent`` → ``knowledge_documents.scope='permanent'``；
- ``knowledge_session_{sid}`` → ``scope='session' AND session_id=sid``；
- ``knowledge_file_{kb_id}`` → ``doc_id=kb_id AND mode='file_search'``
  （大文件专属检索域；同一份 chunk 只存一次，不复制双域数据）。

文档 / 版本 / chunk 使用 ``knowledge_documents`` /
``knowledge_document_versions`` / ``knowledge_chunks``，检索与向量索引
（``PgKnowledgeRetriever`` / ``PgVectorStore``）无需第二套读模型。

集合面方法：add_documents / update_metadatas / delete_documents /
collection_all / collection_names / describe / library_ids_for /
scopes_for / query_collection / delete_collection。``where`` 条件只支持
等值与 ``$and`` / ``$or``，其余 ``$`` 算子抛 ValueError。

本模块不是 HTTP 协议面，也不是检索策略；BM25 查询只服务 ``file_search``
与 ``KnowledgeBase.search``，主检索链走 ``knowledge.retrieve_pg``。
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from pathlib import PurePosixPath

from loguru import logger

from src.common.library import DEFAULT_LIBRARY_ID
from src.knowledge.names import (
    PERMANENT_COLLECTION,
    _FILE_COLLECTION_PREFIX,
    session_collection,
)
from src.retrieval.bm25 import BM25Index
from src.storage.pg_event_store import apply_migrations

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SESSION_PREFIX = "knowledge_session_"
_MODE_FILE_SEARCH = "file_search"


def _ext_of(filename: str) -> str:
    return PurePosixPath(str(filename or "")).suffix.lower().lstrip(".")


def _same(left, right) -> bool:
    if left is None or right is None:
        return left == right
    return str(left) == str(right)


def _matches(metadata: dict, where: dict | None) -> bool:
    """where 条件的只读求值：等值 / ``$and`` / ``$or``（其余 ``$`` 算子不支持）。"""
    if not where:
        return True
    for key, value in where.items():
        if key == "$and":
            if not all(_matches(metadata, item) for item in value or ()):
                return False
        elif key == "$or":
            if not any(_matches(metadata, item) for item in value or ()):
                return False
        elif key.startswith("$"):
            raise ValueError(f"不支持的 where 算子：{key}")
        elif not _same(metadata.get(key), value):
            return False
    return True


def _seq_of(metadata: dict, chunk_id: str, fallback: int) -> int:
    raw = metadata.get("chunk_index")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    match = re.search(r"(?:#|:)(\d+)$", str(chunk_id or ""))
    return int(match.group(1)) if match else fallback


def _doc_id_of(kind: str, target: str | None, metadata: dict, chunk_id: str) -> str:
    kb_id = str(metadata.get("kb_id") or "").strip()
    if kb_id:
        return kb_id
    file_id = str(metadata.get("file_id") or "").strip()
    if file_id:
        return f"ing:{file_id}"
    if kind == "file" and target:
        return str(target)
    cid = str(chunk_id or "")
    if "#" in cid:
        return cid.rsplit("#", 1)[0]
    parts = cid.split(":")
    if len(parts) >= 2 and parts[0] == "ingest":
        return f"ing:{parts[1]}"
    raise ValueError(f"无法推导知识文档身份（chunk_id={cid!r}）")


def build_knowledge_collections(data_root, environ=None):
    """知识集合面工厂：PG-only；未配置 PostgreSQL 时失败关闭。"""
    from src.storage import config as storage_config

    config = storage_config.knowledge_postgres_config(environ)
    if config is None:
        raise RuntimeError(
            "知识集合面需要 PostgreSQL：请设置 ASSISTANT_KNOWLEDGE_STORE=postgres "
            "与 ASSISTANT_POSTGRES_DSN")
    return PgKnowledgeCollections(config[0], schema=config[1])


class PgKnowledgeCollections:
    """知识集合面的 PostgreSQL 实现（鸭子面，供 KnowledgeBase / IngestIndexer 注入）。"""

    backend = "postgres"

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        self._reindex_hook = None
        apply_migrations(dsn, schema)

    # ------------------------------------------------------------- 装配缝

    def set_reindex_hook(self, hook) -> None:
        """上传写入后的增量向量补嵌回调（由装配根在检索器就绪后注入）。"""
        self._reindex_hook = hook if callable(hook) else None

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(f'SET search_path TO "{self.schema}"')
        return conn

    @staticmethod
    def _kind(name: str) -> tuple[str, str | None]:
        text = str(name or "")
        if text == PERMANENT_COLLECTION:
            return "permanent", None
        if text.startswith(_SESSION_PREFIX):
            return "session", text[len(_SESSION_PREFIX):]
        if text.startswith(_FILE_COLLECTION_PREFIX):
            return "file", text[len(_FILE_COLLECTION_PREFIX):]
        raise ValueError(f"未知知识 collection：{name!r}")

    @staticmethod
    def _predicate(kind: str, target: str | None) -> tuple[str, list]:
        if kind == "permanent":
            return "d.scope = 'permanent'", []
        if kind == "session":
            return "d.scope = 'session' AND d.session_id = %s", [target or ""]
        return "d.doc_id = %s AND d.mode = 'file_search'", [target or ""]

    # ------------------------------------------------------------- 写入

    def add_documents(self, name: str, ids, documents, metadatas) -> None:
        """按 collection 语义 upsert 文档与 chunk（同一文档只存一份）。"""
        kind, target = self._kind(name)
        chunk_ids = [str(item) for item in ids]
        texts = [str(item) for item in documents]
        rows = [dict(item or {}) for item in (metadatas or [])]
        if not (len(chunk_ids) == len(texts) == len(rows)):
            raise ValueError("add_documents 的 ids/documents/metadatas 长度不一致")
        if not chunk_ids:
            return

        groups: dict[str, list[tuple[str, str, dict, int]]] = {}
        for index, (chunk_id, text, metadata) in enumerate(zip(chunk_ids, texts, rows)):
            doc_id = _doc_id_of(kind, target, metadata, chunk_id)
            seq = _seq_of(metadata, chunk_id, index)
            groups.setdefault(doc_id, []).append((chunk_id, text, metadata, seq))

        force_scope = kind in ("permanent", "session")
        with self._connect() as conn:
            with conn.transaction():
                for doc_id, items in groups.items():
                    items.sort(key=lambda item: item[3])
                    self._persist_document(
                        conn, kind, target, doc_id, items,
                        force_scope=force_scope)
        self._trigger_reindex(rows)

    def _persist_document(self, conn, kind: str, target: str | None, doc_id: str,
                          items: list[tuple[str, str, dict, int]], *,
                          force_scope: bool) -> None:
        from psycopg.types.json import Jsonb

        first_meta = items[0][2]
        library_id = str(first_meta.get("library_id") or "").strip() \
            or DEFAULT_LIBRARY_ID
        filename = str(first_meta.get("filename") or first_meta.get("title") or doc_id)
        ext = _ext_of(filename)
        joined = "\n".join(text for _cid, text, _meta, _seq in items)
        digest = hashlib.sha256(
            (doc_id + "\x00" + joined).encode("utf-8")).hexdigest()
        source = str(first_meta.get("source") or "")
        mode = _MODE_FILE_SEARCH if kind == "file" else (
            "ingested" if source == "ingest" else "indexed")
        if kind == "permanent":
            scope, session_id = "permanent", None
        elif kind == "session":
            scope, session_id = "session", str(target or "")
        else:
            scope, session_id = None, None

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
            (
                doc_id, filename,
                mimetypes.guess_type(filename)[0], ext,
                len(joined.encode("utf-8")), digest, library_id,
                scope if scope is not None else "permanent",
                session_id,
                mode,
                force_scope, force_scope,
            ),
        )
        # 文件域第二次写入只补装 mode；scope/session 保持第一次 scope 集合的值。
        conn.execute(
            """
            INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count)
            VALUES (%s, 1, %s, %s)
            ON CONFLICT (doc_id, version) DO UPDATE SET
                text = EXCLUDED.text,
                chunk_count = EXCLUDED.chunk_count
            """,
            (doc_id, joined, len(items)),
        )
        for chunk_id, text, metadata, seq in items:
            conn.execute(
                """
                INSERT INTO knowledge_chunks(
                    doc_id, version, seq, text, metadata, chunk_id
                ) VALUES (%s, 1, %s, %s, %s, %s)
                ON CONFLICT (doc_id, version, seq) DO UPDATE SET
                    text = EXCLUDED.text,
                    metadata = EXCLUDED.metadata,
                    chunk_id = EXCLUDED.chunk_id
                """,
                (doc_id, seq, text, Jsonb(dict(metadata)), chunk_id),
            )
        # 同版本重写导致 chunk 变少时，upsert 不会删掉旧 seq：显式清掉多出来的
        # chunk 及其在所有向量空间的向量，否则它们会冒充当前版本的内容残留。
        max_seq = max((seq for _cid, _text, _meta, seq in items), default=-1)
        conn.execute(
            "DELETE FROM knowledge_chunk_vectors WHERE doc_id = %s AND version = 1 "
            "AND seq > %s",
            (doc_id, max_seq),
        )
        conn.execute(
            "DELETE FROM knowledge_chunks WHERE doc_id = %s AND version = 1 AND seq > %s",
            (doc_id, max_seq),
        )

    def _trigger_reindex(self, rows: list[dict]) -> None:
        """非 ingest 写入后增量补嵌（失败只告警，不阻断上传）。"""
        if self._reindex_hook is None:
            return
        if all(str(row.get("source") or "") == "ingest" for row in rows):
            return
        try:
            self._reindex_hook()
        except Exception as exc:  # noqa: BLE001 — 向量补嵌降级，BM25 继续可用
            logger.warning("知识写入后向量补嵌失败（BM25 继续可用）：{!r}", exc)

    def update_metadatas(self, name: str, ids, metadatas) -> None:
        """chunk 元数据原位更新（换库/移动；零重嵌入）。"""
        from psycopg.types.json import Jsonb

        kind, target = self._kind(name)
        predicate, params = self._predicate(kind, target)
        pairs = list(zip([str(item) for item in ids], [dict(m or {}) for m in metadatas]))
        with self._connect() as conn:
            with conn.transaction():
                for chunk_id, updates in pairs:
                    row = conn.execute(
                        f"""
                        SELECT c.doc_id, c.version, c.seq, c.metadata,
                               d.library_id, d.filename
                        FROM knowledge_chunks c
                        JOIN knowledge_documents d ON d.doc_id = c.doc_id
                        WHERE c.chunk_id = %s AND {predicate}
                        """,
                        (chunk_id, *params),
                    ).fetchone()
                    if row is None:
                        continue
                    doc_id, version, seq, old_meta, library_id, filename = row
                    merged = {**dict(old_meta or {}), **updates}
                    conn.execute(
                        "UPDATE knowledge_chunks SET metadata = %s "
                        "WHERE doc_id = %s AND version = %s AND seq = %s",
                        (Jsonb(merged), doc_id, version, seq),
                    )
                    # library_id 显式传空串 = 清空旧归属（换到无库区域），
                    # 不能按“缺键”回退旧值。
                    if "library_id" in updates:
                        new_library = str(updates.get("library_id") or "").strip()
                    else:
                        new_library = str(library_id or "")
                    if "filename" in updates:
                        new_filename = str(updates.get("filename") or "").strip() or filename
                    else:
                        new_filename = filename
                    conn.execute(
                        "UPDATE knowledge_documents SET library_id = %s, filename = %s "
                        "WHERE doc_id = %s",
                        (new_library or DEFAULT_LIBRARY_ID, new_filename, doc_id),
                    )
                    vector_meta = {
                        **merged,
                        "doc_id": doc_id,
                        "version": int(version),
                        "seq": int(seq),
                        "chunk_index": int(seq),
                        "library_id": new_library or DEFAULT_LIBRARY_ID,
                        "filename": new_filename,
                    }
                    conn.execute(
                        "UPDATE knowledge_chunk_vectors SET metadata = %s "
                        "WHERE doc_id = %s AND version = %s AND seq = %s",
                        (Jsonb(vector_meta), doc_id, version, seq),
                    )

    @staticmethod
    def _delete_docs(conn, doc_ids: list[str]) -> None:
        if not doc_ids:
            return
        conn.execute(
            "DELETE FROM knowledge_chunk_vectors WHERE doc_id = ANY(%s)", (doc_ids,))
        conn.execute(
            "DELETE FROM knowledge_documents WHERE doc_id = ANY(%s)", (doc_ids,))

    def delete_documents(self, name: str, where: dict) -> None:
        """按 metadata 条件摘除 collection 内命中的文档（含 chunk/向量）。"""
        kind, target = self._kind(name)
        predicate, params = self._predicate(kind, target)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT c.doc_id, c.metadata, d.library_id, d.filename,
                       d.scope, d.session_id
                FROM knowledge_chunks c
                JOIN knowledge_documents d ON d.doc_id = c.doc_id
                WHERE d.status = 'ready' AND {predicate}
                """,
                tuple(params),
            ).fetchall()
            matched = set()
            for doc_id, metadata, _library_id, filename, scope, session_id in rows:
                # 只按 chunk 自身的 metadata 匹配：无库区域的摄取切片没有
                # library_id 键，必须保持“缺键”，不能被文档行的默认值误命中。
                merged = dict(metadata or {})
                merged.setdefault("filename", filename or "")
                merged.setdefault(
                    "scope",
                    "permanent" if scope == "permanent" else f"session:{session_id or ''}",
                )
                if _matches(merged, where):
                    matched.add(str(doc_id))
            if matched:
                with conn.transaction():
                    self._delete_docs(conn, sorted(matched))

    # ------------------------------------------------------------- 读面

    def collection_all(self, name: str) -> list[dict]:
        """collection 内全部 ready 文档的当前版本 chunk（确定性排序）。"""
        kind, target = self._kind(name)
        predicate, params = self._predicate(kind, target)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT c.doc_id, c.version, c.seq, c.text, c.metadata,
                       c.chunk_id, d.filename, d.library_id,
                       d.scope, d.session_id, d.mode
                FROM knowledge_chunks c
                JOIN knowledge_documents d ON d.doc_id = c.doc_id
                JOIN LATERAL (
                    SELECT max(version) AS version
                    FROM knowledge_document_versions v
                    WHERE v.doc_id = c.doc_id
                ) latest ON latest.version = c.version
                WHERE d.status = 'ready' AND {predicate}
                ORDER BY c.doc_id, c.version, c.seq
                """,
                tuple(params),
            ).fetchall()
        out = []
        for (doc_id, version, seq, text, metadata, chunk_id, filename,
             _library_id, scope, session_id, mode) in rows:
            meta = dict(metadata or {})
            meta.setdefault("source", "knowledge")
            meta.setdefault(
                "scope",
                "permanent" if scope == "permanent" else f"session:{session_id or ''}",
            )
            meta.setdefault("filename", filename or "")
            meta.setdefault("chunk_index", int(seq))
            # 不注入 doc.library_id：无库区域的摄取切片依赖“缺键”判定，
            # 补默认值会让库退役/换库对账误判为已归属。
            if scope == "session" and session_id:
                meta.setdefault("session_id", session_id)
            out.append({
                "id": str(chunk_id or f"{doc_id}#{seq}"),
                "document": str(text),
                "metadata": meta,
                "doc_id": str(doc_id),
                "version": int(version),
                "seq": int(seq),
                "mode": str(mode or ""),
            })
        return out

    def collection_names(self) -> list[str]:
        """当前存在的逻辑 collection 名（会话/大文件域；file_search 枚举用）。"""
        names: set[str] = set()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT scope, session_id, doc_id, mode
                FROM knowledge_documents
                WHERE status = 'ready'
                """
            ).fetchall()
        permanent = False
        for scope, session_id, doc_id, mode in rows:
            if scope == "permanent":
                permanent = True
            elif scope == "session" and session_id:
                names.add(session_collection(session_id))
            if mode == _MODE_FILE_SEARCH:
                names.add(f"{_FILE_COLLECTION_PREFIX}{doc_id}")
        if permanent:
            names.add(PERMANENT_COLLECTION)
        return sorted(names)

    def describe(self, kb_id: str) -> dict | None:
        """资料元信息（进程重启后仍可经 PG 恢复 /files/{kb_id} 身份）。"""
        key = str(kb_id or "")
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT d.doc_id, d.filename, d.scope, d.session_id, d.mode,
                       COALESCE(v.chunk_count, 0), COALESCE(length(v.text), 0)
                FROM knowledge_documents d
                LEFT JOIN LATERAL (
                    SELECT chunk_count, text FROM knowledge_document_versions
                    WHERE doc_id = d.doc_id ORDER BY version DESC LIMIT 1
                ) v ON true
                WHERE d.doc_id = %s AND d.status = 'ready'
                  AND d.mode <> 'document'
                """,
                (key,),
            ).fetchone()
            if row is None:
                return None
            title_row = conn.execute(
                "SELECT metadata->>'title' FROM knowledge_chunks "
                "WHERE doc_id = %s ORDER BY version DESC, seq LIMIT 1",
                (key,),
            ).fetchone()
        doc_id, filename, scope, session_id, mode, chunks, chars = row
        scope_key = "permanent" if scope == "permanent" else f"session:{session_id or ''}"
        file_mode = mode == _MODE_FILE_SEARCH
        return {
            "kb_id": str(doc_id),
            "title": str((title_row[0] if title_row else "") or filename or doc_id),
            "filename": str(filename or ""),
            "scope": scope_key,
            "mode": "indexed+file_search" if file_mode else "indexed",
            "chars": int(chars or 0),
            "chunks": int(chunks or 0),
            "collection": (
                f"{_FILE_COLLECTION_PREFIX}{doc_id}" if file_mode
                else ("knowledge_permanent" if scope == "permanent"
                      else session_collection(str(session_id or "")))
            ),
            "scope_collection": (
                "knowledge_permanent" if scope == "permanent"
                else session_collection(str(session_id or ""))),
        }

    def library_ids_for(self, doc_ids) -> dict[str, str]:
        """``{doc_id: library_id}``（file_search 授权过滤读面）。

        直接查 ``knowledge_documents`` 表，不经 ``collection_all``——避免为了
        拿 library_id 而把它注入 chunk metadata（无库区域的摄取切片依赖
        "缺键"判定，metadata 补默认值会让库退役/换库对账误判为已归属，见
        ``collection_all`` 同一约束）。未知 doc_id 不出现在返回值里（调用方
        按"不在返回值里"与"未授权"同等对待，二者都导致该文档不可检索）。
        """
        keys = [str(item) for item in (doc_ids or ()) if str(item or "").strip()]
        if not keys:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id, library_id FROM knowledge_documents WHERE doc_id = ANY(%s)",
                (keys,),
            ).fetchall()
        return {str(doc_id): str(library_id or DEFAULT_LIBRARY_ID) for doc_id, library_id in rows}

    def scopes_for(self, doc_ids) -> dict[str, str]:
        """``{doc_id: scope}``（``permanent`` / ``session``；``library_ids_for`` 的同级读面）。

        file_search 的授权过滤据此区分会话附件与长期资料：会话大文件的文档行同样
        落在 default 库（library_id='default'），但它是用户自己刚上传的附件，不是
        库内容，不受库授权开关约束。未知 doc_id 不出现在返回值里（调用方按"缺行"
        处理，等同不可检索）。
        """
        keys = [str(item) for item in (doc_ids or ()) if str(item or "").strip()]
        if not keys:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id, scope FROM knowledge_documents WHERE doc_id = ANY(%s)",
                (keys,),
            ).fetchall()
        return {str(doc_id): str(scope or "") for doc_id, scope in rows}

    def query_collection(self, name: str, query_text: str, k: int = 5,
                         where: dict | None = None) -> list[dict]:
        """collection 内 BM25 查询（file_search / KnowledgeBase.search）。"""
        text = str(query_text or "").strip()
        if not text:
            return []
        entries = [
            entry for entry in self.collection_all(name)
            if _matches(entry["metadata"], where)
        ]
        if not entries:
            return []
        index = BM25Index(((entry["id"], entry["document"]) for entry in entries))
        hits = index.search(text, max(1, int(k)))
        by_id = {entry["id"]: entry for entry in entries}
        out = []
        for key, score in hits:
            entry = by_id[key]
            out.append({
                "id": key,
                "document": entry["document"],
                "metadata": dict(entry["metadata"]),
                "similarity": float(score),
                "score": float(score),
            })
        return out

    # ------------------------------------------------------------- 集合手术

    def delete_collection(self, name: str) -> None:
        """删除会话域（含大文件域）或摘除大文件专属检索域。幂等。"""
        kind, target = self._kind(name)
        if kind == "permanent":
            raise ValueError("knowledge_permanent 不支持整体删除")
        with self._connect() as conn:
            if kind == "file":
                conn.execute(
                    "UPDATE knowledge_documents SET mode = 'indexed' "
                    "WHERE doc_id = %s AND mode = 'file_search'",
                    (target or "",),
                )
                return
            rows = conn.execute(
                "SELECT doc_id FROM knowledge_documents "
                "WHERE scope = 'session' AND session_id = %s",
                (target or "",),
            ).fetchall()
            with conn.transaction():
                self._delete_docs(conn, [str(row[0]) for row in rows])
