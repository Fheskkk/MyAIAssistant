"""storage/pg_vector_store.py ——pgvector 向量空间与知识 chunk 向量读写。

一个 vector space 由完整 embedding 身份绑定：provider/model/dimensions/metric/
normalization/preprocess_version。空间 ID 由身份确定性派生（重开已登记的空间时
也可显式指定）；同 ID 身份不一致 = VectorSpaceMismatchError，不同空间互不可见。
维度不在数据库列上固定（vector 无约束），由本模块在 Python 侧逐次校验——
写入/查询维度不等于空间维度即 DimensionMismatchError，杜绝混写混查。

归档空间只读：upsert/delete 拒绝（SpaceReadOnlyError），search 保留可读
（切换空间后旧空间保留、切回不需重建，依赖此语义）。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from src.storage.pg_event_store import apply_migrations

_DEFAULT_DSN = "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_METADATA_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BUILDING = "building"
_READY = "ready"
_ACTIVE = "active"
_ARCHIVED = "archived"
_FAILED = "failed"
_LIFECYCLE = frozenset({_BUILDING, _READY, _ACTIVE, _ARCHIVED, _FAILED})
_WRITABLE = frozenset({_BUILDING, _ACTIVE})


class VectorSpaceError(RuntimeError):
    """向量空间身份/生命周期错误基类。"""


class SpaceInUseError(VectorSpaceError, ValueError):
    """向量空间仍被知识库绑定：归档/清理被拒（稳定码 space_in_use）。"""

    code = "space_in_use"

    def __init__(self, message: str = "space_in_use") -> None:
        super().__init__(message)


class VectorSpaceMismatchError(VectorSpaceError):
    """同一 space_id 的身份字段不一致（不同模型/维度不得共用空间）。"""


class DimensionMismatchError(ValueError):
    """向量维度与空间声明维度不一致。"""


class SpaceReadOnlyError(ValueError):
    """归档空间只读：拒绝写入与删除。"""


def chunk_key(doc_id: str, version: int, seq: int) -> str:
    """知识 chunk 的稳定键：``<doc_id>#<版本>:<序号>``。"""
    return f"{doc_id}#{int(version)}:{int(seq)}"


def _chunk_value(chunk, name: str, default=None):
    if isinstance(chunk, dict):
        return chunk.get(name, default)
    return getattr(chunk, name, default)


@dataclass(frozen=True)
class VectorSpace:
    """embedding 空间身份（完整元组参与 space_id 派生）。"""

    model: str
    dimensions: int
    provider: str = "unknown"
    metric: str = "cosine"
    normalization: str = "none"
    preprocess_version: str = "v1"

    def __post_init__(self) -> None:
        if isinstance(self.dimensions, bool) or not isinstance(self.dimensions, int) \
                or self.dimensions <= 0:
            raise ValueError(f"向量空间维度必须是正整数：{self.dimensions!r}")
        if not str(self.model or "").strip():
            raise ValueError("向量空间必须声明 model")

    def identity(self) -> tuple:
        return (
            str(self.provider or ""),
            str(self.model),
            int(self.dimensions),
            str(self.metric),
            str(self.normalization),
            str(self.preprocess_version),
        )

    @property
    def space_id(self) -> str:
        digest = hashlib.sha256("|".join(map(str, self.identity())).encode("utf-8"))
        return f"vsp_{digest.hexdigest()[:24]}"


def vector_literal(vector) -> str:
    """向量 → pgvector 文本字面量（空/NaN/Inf 直接拒绝）；跨模块共用同一实现。"""
    values = [float(x) for x in vector]
    if not values:
        raise DimensionMismatchError("空向量不能写入/查询")
    if any(math.isnan(x) or math.isinf(x) for x in values):
        raise ValueError("向量包含 NaN/Inf")
    return json.dumps(values)


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def load_space(dsn: str, *, schema: str = "public", space_id: str) -> dict | None:
    """读取空间记录（不注册、不写库）；缺席 = None。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        row = conn.execute(
            """
            SELECT space_id, provider, model, dimensions, metric, normalization,
                   preprocess_version, status, created_at, archived_at, is_default
            FROM vector_spaces WHERE space_id = %s
            """,
            (space_id,),
        ).fetchone()
    return _space_row(row) if row is not None else None


def load_active_space(dsn: str, *, schema: str = "public",
                      domain: str = "knowledge") -> dict | None:
    """域的当前（默认）向量空间：优先 is_default 标记，读不到回退最新 active。

    逐库 embedding 后知识域可以有多个 active 空间（被库绑定的空间保持 active）；
    ``is_default=true`` 且 ``status='active'`` 的空间是未显式绑定库的继承目标。
    旧数据/旧备份没有默认标记时仍取最新创建的 active（兼容旧行为）。
    `domain` 区分知识与对话原文：两域可绑定不同 embedding 空间，互不混写。
    """
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public'
                     if schema != "public" else 'SET search_path TO "public"')
        row = conn.execute(
            """
            SELECT space_id, provider, model, dimensions, metric, normalization,
                   preprocess_version, status, created_at, archived_at, is_default
            FROM vector_spaces WHERE status = %s AND domain = %s
            ORDER BY is_default DESC, created_at DESC, space_id DESC LIMIT 1
            """,
            (_ACTIVE, domain),
        ).fetchone()
    return _space_row(row) if row is not None else None


def ensure_default_knowledge_space(dsn: str, *, schema: str = "public") -> str | None:
    """自愈：知识域没有默认空间时，把最新 active 空间标为默认（幂等）。

    旧备份包没有 is_default 列，恢复后该列全为 false；启动/恢复后调用本函数
    补回默认标记，否则所有未绑定库会失去继承目标。已有默认空间时不做任何改动。
    返回当前默认空间 id（没有 active 知识空间时为 None）。
    """
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(
            f'SET search_path TO "{schema}", public'
            if schema != "public" else 'SET search_path TO "public"'
        )
        try:
            with conn.transaction():
                conn.execute(
                    """
                    UPDATE vector_spaces SET is_default = true
                    WHERE space_id = (
                        SELECT space_id FROM vector_spaces
                        WHERE domain = 'knowledge' AND status = 'active'
                        ORDER BY created_at DESC, space_id DESC LIMIT 1
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM vector_spaces
                        WHERE domain = 'knowledge' AND is_default
                    )
                    """
                )
        except Exception as exc:  # noqa: BLE001 — 并发自愈撞唯一索引 = 别人已补默认
            if exc.__class__.__name__ not in ("UniqueViolation", "UniqueViolationError") \
                    and getattr(exc, "sqlstate", None) != "23505":
                raise
        row = conn.execute(
            "SELECT space_id FROM vector_spaces "
            "WHERE domain = 'knowledge' AND is_default "
            "ORDER BY created_at DESC, space_id DESC LIMIT 1"
        ).fetchone()
    return str(row[0]) if row is not None else None


def _space_row(row) -> dict:
    keys = (
        "space_id", "provider", "model", "dimensions", "metric", "normalization",
        "preprocess_version", "status", "created_at", "archived_at", "is_default",
    )
    item = dict(zip(keys, row))
    item["dimensions"] = int(item["dimensions"])
    item["created_at"] = _iso(item.get("created_at"))
    item["archived_at"] = _iso(item.get("archived_at"))
    item["is_default"] = bool(item.get("is_default"))
    return item


class PgVectorStore:
    backend = "postgres"

    def __init__(self, dsn: str, schema: str = "public", space: VectorSpace | None = None,
                 embedder=None, *, space_id: str | None = None,
                 domain: str = "knowledge") -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        if space is None:
            raise ValueError("PgVectorStore 需要 VectorSpace 身份")
        self.dsn = dsn
        self.schema = schema
        self.space = space
        self.embedder = embedder
        self.domain = str(domain or "knowledge")
        self.space_id = str(space_id or space.space_id)
        declared = getattr(embedder, "dim", None)
        if declared is not None and int(declared) != int(space.dimensions):
            raise DimensionMismatchError(
                f"embedder 维度 {declared} 与空间 {self.space_id} 的 "
                f"{space.dimensions} 维不一致（禁止混写混查）"
            )
        apply_migrations(dsn, schema)
        self._register_or_validate()

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(
            f'SET search_path TO "{self.schema}", public'
            if self.schema != "public" else 'SET search_path TO "public"'
        )
        return conn

    def _register_or_validate(self) -> None:
        with self._connect() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO vector_spaces(
                        space_id, provider, model, dimensions, metric,
                        normalization, preprocess_version, status, domain
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (space_id) DO NOTHING
                    """,
                    (self.space_id, self.space.provider, self.space.model,
                     self.space.dimensions, self.space.metric,
                     self.space.normalization, self.space.preprocess_version,
                     _ACTIVE, self.domain),
                )
                row = conn.execute(
                    """
                    SELECT space_id, provider, model, dimensions, metric,
                           normalization, preprocess_version, status, created_at,
                           archived_at, is_default
                    FROM vector_spaces WHERE space_id = %s
                    """,
                    (self.space_id,),
                ).fetchone()
        existing = _space_row(row)
        actual = (
            str(existing.get("provider") or ""),
            str(existing.get("model") or ""),
            int(existing["dimensions"]),
            str(existing.get("metric") or ""),
            str(existing.get("normalization") or ""),
            str(existing.get("preprocess_version") or ""),
        )
        if actual != self.space.identity():
            raise VectorSpaceMismatchError(
                f"向量空间 {self.space_id} 身份不一致：已登记 {actual}，"
                f"请求 {self.space.identity()}"
            )

    # ------------------------------------------------------------ 空间生命周期

    def space_info(self) -> dict:
        info = load_space(self.dsn, schema=self.schema, space_id=self.space_id)
        assert info is not None
        return info

    def get_space(self, space_id: str | None = None) -> dict | None:
        """空间记录读取（缺省 = 本实例空间；任意 ID 可查，缺席 None）。"""
        if space_id is None or space_id == self.space_id:
            return self.space_info()
        return load_space(self.dsn, schema=self.schema, space_id=str(space_id))

    def archive_space(self) -> dict:
        """归档 = 只读保留（不删向量；切回后续任务可复用）。"""
        return self.set_status(_ARCHIVED)

    def set_status(self, status: str) -> dict:
        """生命周期迁移（building/ready/active/archived/failed）。

        归档时记录 archived_at；离开归档状态清空时间戳。写入合法性由
        `_assert_writable` 单独把关（building/active 可写，ready/archived/failed
        只读）。知识域空间仍被知识库绑定时拒绝归档（SpaceInUseError /
        space_in_use），避免绑定库被写成只读。
        """
        if status not in _LIFECYCLE:
            raise ValueError(f"非法向量空间状态：{status!r}")
        with self._connect() as conn:
            if status == _ARCHIVED:
                bound = conn.execute(
                    "SELECT 1 FROM knowledge_libraries "
                    "WHERE embedding_space_id = %s LIMIT 1",
                    (self.space_id,),
                ).fetchone()
                if bound is not None:
                    raise SpaceInUseError()
                default = conn.execute(
                    "SELECT 1 FROM vector_spaces WHERE space_id = %s "
                    "AND domain = 'knowledge' AND is_default LIMIT 1",
                    (self.space_id,),
                ).fetchone()
                if default is not None:
                    raise SpaceInUseError()
            conn.execute(
                """
                UPDATE vector_spaces
                SET status = %s,
                    archived_at = CASE WHEN %s = %s THEN now() ELSE NULL END,
                    is_default = CASE WHEN %s = %s AND domain = 'knowledge'
                                      THEN false ELSE is_default END
                WHERE space_id = %s
                """,
                (status, status, _ARCHIVED, status, _ARCHIVED, self.space_id),
            )
        return self.space_info()

    def _assert_writable(self) -> None:
        status = self.space_info()["status"]
        if status not in _WRITABLE:
            raise SpaceReadOnlyError(
                f"向量空间 {self.space_id} 当前状态 {status!r}，只读拒绝写入"
            )

    def _assert_dim(self, vector) -> None:
        if len(vector) != self.space.dimensions:
            raise DimensionMismatchError(
                f"向量维度 {len(vector)} 与空间 {self.space_id} 的 "
                f"{self.space.dimensions} 维不一致"
            )

    # ------------------------------------------------------------ 写面

    def upsert(self, chunks, embeddings) -> int:
        """批量 upsert（PG 知识 chunk 文本为权威正文）。返回处理条数。"""
        self._assert_writable()
        rows = list(chunks)
        vectors = list(embeddings)
        if len(rows) != len(vectors):
            raise ValueError(f"chunk 数 {len(rows)} 与向量数 {len(vectors)} 不一致")
        prepared = []
        for chunk, vector in zip(rows, vectors):
            self._assert_dim(vector)
            metadata = dict(_chunk_value(chunk, "metadata", {}) or {})
            doc_id = str(_chunk_value(chunk, "doc_id", metadata.get("doc_id")) or "").strip()
            if not doc_id:
                raise ValueError("chunk 缺 doc_id")
            version = int(_chunk_value(chunk, "version", metadata.get("version", 1)))
            seq = int(_chunk_value(chunk, "seq", metadata.get("seq", metadata.get("chunk_index", 0))))
            text = str(_chunk_value(chunk, "text", _chunk_value(chunk, "content", "")) or "")
            if not text.strip():
                raise ValueError(f"chunk {doc_id}#{version}:{seq} 正文为空")
            metadata.setdefault("doc_id", doc_id)
            metadata.setdefault("version", version)
            metadata.setdefault("seq", seq)
            metadata.setdefault("chunk_index", seq)
            metadata["space_id"] = self.space_id
            prepared.append((
                self.space_id, doc_id, version, seq,
                str(_chunk_value(chunk, "chunk_key") or chunk_key(doc_id, version, seq)),
                text, Jsonb(metadata), vector_literal(vector),
            ))
        if not prepared:
            return 0
        with self._connect() as conn:
            with conn.transaction():
                for row in prepared:
                    conn.execute(
                        """
                        INSERT INTO knowledge_chunk_vectors(
                            space_id, doc_id, version, seq, chunk_key, text,
                            metadata, embedding
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
                        ON CONFLICT (space_id, chunk_key) DO UPDATE SET
                            doc_id = EXCLUDED.doc_id,
                            version = EXCLUDED.version,
                            seq = EXCLUDED.seq,
                            text = EXCLUDED.text,
                            metadata = EXCLUDED.metadata,
                            embedding = EXCLUDED.embedding
                        """,
                        row,
                    )
        return len(prepared)

    def delete_doc(self, doc_id: str) -> int:
        """删除某文档在**所有**向量空间（含已归档空间）的全部向量。

        这是物理文档删除后的向量清理面：文档一旦删除，它在任何空间里的向量都
        不该再冒充当前内容，因此不按 space_id 过滤。调用方仍须持有一个可写
        （building/active）空间的 store 实例发起调用——只读校验只保证“本实例
        这次删除没有被归档状态拦住”，不改变删除范围本身跨空间的事实。返回总共
        删除的行数（跨所有空间）。
        """
        self._assert_writable()
        with self._connect() as conn:
            result = conn.execute(
                "DELETE FROM knowledge_chunk_vectors WHERE doc_id = %s",
                (str(doc_id),),
            )
            return int(result.rowcount or 0)

    def delete_doc_in_space(self, doc_id: str) -> int:
        """只删除某文档在**本空间**的向量（逐库重建的 full 模式用）。

        与 ``delete_doc``（跨所有空间，物理文档删除用）不同：换模型后旧空间
        里其他库的向量不能被误删，本空间重嵌也只应清自己的空间。
        """
        self._assert_writable()
        with self._connect() as conn:
            result = conn.execute(
                "DELETE FROM knowledge_chunk_vectors "
                "WHERE space_id = %s AND doc_id = %s",
                (self.space_id, str(doc_id)),
            )
            return int(result.rowcount or 0)

    def delete_docs_in_space(self, doc_ids) -> int:
        """批量删除这些文档在**本空间**的向量（先校验空间可写）。"""
        keys = [str(item) for item in dict.fromkeys(doc_ids or []) if str(item)]
        self._assert_writable()
        if not keys:
            return 0
        with self._connect() as conn:
            result = conn.execute(
                "DELETE FROM knowledge_chunk_vectors "
                "WHERE space_id = %s AND doc_id = ANY(%s)",
                (self.space_id, keys),
            )
            return int(result.rowcount or 0)

    def existing_map(self) -> dict[str, dict]:
        """本空间已有向量摘要 ``{chunk_key: {text, dims}}``（判断缺失/变更用）。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT chunk_key, text, vector_dims(embedding)
                FROM knowledge_chunk_vectors WHERE space_id = %s
                """,
                (self.space_id,),
            ).fetchall()
        return {
            str(key): {
                "text": str(text),
                "dims": int(dims) if dims is not None else None,
            }
            for key, text, dims in rows
        }

    # ------------------------------------------------------------ 读面

    def count(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count(*) FROM knowledge_chunk_vectors WHERE space_id = %s",
                (self.space_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def existing_keys(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT chunk_key FROM knowledge_chunk_vectors WHERE space_id = %s",
                (self.space_id,),
            ).fetchall()
        return {str(row[0]) for row in rows}

    def search(self, query_embedding, k: int = 5, filters: dict | None = None) -> list[dict]:
        """向量检索：仅返回文档当前版本、且对应 chunk 仍存在的向量。

        这是“派生索引不得冒充当前内容”的查询期结构性保证，不依赖每个写面
        都记得跨空间删除：即使某次写入/删除遗漏了向量清理，search 仍只返回
        (doc_id, version, seq) 命中 knowledge_document_versions 当前最大版本号
        且 knowledge_chunks 行仍存在的向量（与 PGKnowledgeStore.iter_chunks 同
        一套“当前版本”判定）。文档必须 ready；filters 支持 doc_id/version/seq/
        chunk_key 直列，以及任意 metadata 键的等值过滤（键名白名单校验，值参数化）。
        """
        self._assert_dim(query_embedding)
        if k is None or int(k) <= 0:
            return []
        vector = vector_literal(query_embedding)
        clauses = ["v.space_id = %s"]
        filter_params: list = [self.space_id]
        direct = {"doc_id", "version", "seq", "chunk_key"}
        for key, value in dict(filters or {}).items():
            if key == "library_id":
                clauses.append("d.library_id = %s")
                filter_params.append(str(value))
            elif key == "library_ids":
                ids = [str(item) for item in (value or [])]
                if not ids:
                    return []  # 空集合不得退化为全库查询
                clauses.append("d.library_id = ANY(%s)")
                filter_params.append(ids)
            elif key in direct:
                clauses.append(f"v.{key} = %s")
                filter_params.append(value)
            elif _METADATA_KEY_RE.fullmatch(str(key)):
                clauses.append("v.metadata ->> %s = %s")
                filter_params.extend([str(key), str(value)])
            else:
                raise ValueError(f"非法 metadata 过滤键：{key!r}")
        sql = f"""
            SELECT v.chunk_key, v.text, v.metadata, d.library_id,
                   1.0 - (v.embedding <=> %s::vector) AS similarity
            FROM knowledge_chunk_vectors v
            JOIN knowledge_documents d
              ON d.doc_id = v.doc_id AND d.status = 'ready'
            JOIN LATERAL (
                SELECT max(version) AS version
                FROM knowledge_document_versions dv
                WHERE dv.doc_id = v.doc_id
            ) latest ON latest.version = v.version
            JOIN knowledge_chunks c
              ON c.doc_id = v.doc_id AND c.version = v.version AND c.seq = v.seq
            WHERE {' AND '.join(clauses)}
            ORDER BY v.embedding <=> %s::vector
            LIMIT %s
        """
        query_params = [vector, *filter_params, vector, int(k)]
        with self._connect() as conn:
            rows = conn.execute(sql, query_params).fetchall()
        return [
            {
                "id": str(row[0]),
                "document": str(row[1]),
                "metadata": {
                    **dict(row[2] or {}),
                    "library_id": str(row[3] or "default"),
                },
                "similarity": float(row[4]) if row[4] is not None else 0.0,
            }
            for row in rows
        ]

    def search_text(self, text: str, k: int = 5, filters: dict | None = None) -> list[dict]:
        """便捷面：文本 → embedding → 检索（embedder 缺席 = RuntimeError）。"""
        if self.embedder is None:
            raise RuntimeError("文本检索需要 embedder")
        vector = self.embedder.embed([str(text)])[0]
        return self.search(vector, k, filters)
