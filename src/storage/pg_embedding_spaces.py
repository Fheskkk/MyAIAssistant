"""storage/pg_embedding_spaces.py ——PG 向量空间生命周期、构建作业与检索设置。

生命周期：``building`` → ``ready`` → ``active`` → ``archived``；构建失败落
``failed``。只有 ready/archived 且校验通过的快照才能被切换为 active；失败或
不完整的空间永远不会激活。旧空间只读保留，不自动删除，切回时只补
缺失/变更 chunk（文本不一致 = 变更），复用既有向量。

构建作业持久化在 vector_space_jobs（queued/running/ready/failed），同一空间
同一时刻只允许一个构建/重试；重试从既有向量继续（差集重算）。embedding 文本
只经注入的 embedder 外发；作业错误只记录异常类名，不记录正文/密钥/URL。

本模块不 import knowledge 单元（避免环）：知识 chunk 读面由装配根注入
（``knowledge_store.iter_chunks()``），embedding 协议为 ``embed(texts)`` +
``model``/``dim`` 鸭子面。
"""

from __future__ import annotations

import json
import re
import threading
import uuid

from psycopg.types.json import Jsonb

from src.storage.pg_event_store import apply_migrations
from src.storage.pg_vector_store import (
    PgVectorStore,
    VectorSpace,
    chunk_key,
    load_active_space,
    load_space,
)

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SPACE_KEYS = (
    "space_id", "provider", "model", "dimensions", "metric", "normalization",
    "preprocess_version", "status", "created_at", "archived_at",
)
_JOB_KEYS = (
    "job_id", "space_id", "status", "processed", "total", "batch_size", "error",
    "created_at", "updated_at",
)
REMOTE_EGRESS_NOTICE = (
    "构建或切换向量空间时，知识片段正文会发送到所绑定的远程 embedding 服务商；"
    "请确认文本外发符合你的隐私要求。"
)
_RERANK_KEY = "rerank"


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _space_dict(row) -> dict:
    item = dict(zip(_SPACE_KEYS, row))
    item["dimensions"] = int(item["dimensions"])
    item["created_at"] = _iso(item.get("created_at"))
    item["archived_at"] = _iso(item.get("archived_at"))
    return item


def _job_dict(row) -> dict:
    item = dict(zip(_JOB_KEYS, row))
    for key in ("processed", "total", "batch_size"):
        item[key] = int(item.get(key) or 0)
    item["created_at"] = _iso(item.get("created_at"))
    item["updated_at"] = _iso(item.get("updated_at"))
    return item


def read_rerank_enabled(dsn: str, schema: str = "public") -> bool:
    """重排开关（retrieval_settings.rerank.enabled；缺席/读失败 = 出厂开启）。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            conn.execute(
                f'SET search_path TO "{schema}", public'
                if schema != "public" else 'SET search_path TO "public"'
            )
            row = conn.execute(
                "SELECT value FROM retrieval_settings WHERE key = %s",
                (_RERANK_KEY,),
            ).fetchone()
    except Exception:  # noqa: BLE001 — 设置读失败按出厂默认（检索不连坐）
        return True
    if row is None or not isinstance(row[0], dict):
        return True
    return bool(row[0].get("enabled", True))


class EmbeddingSpaceService:
    """向量空间管理面（构建/切换/作业/精排设置）；线程内单作业、进程内锁。"""

    def __init__(self, dsn: str, *, schema: str = "public", knowledge_store,
                 embedder=None, embedder_factory=None, batch_size: int = 64,
                 background: bool = True, rerank_status_fn=None) -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError(f"batch_size 必须是正整数：{batch_size!r}")
        self.dsn = dsn
        self.schema = schema
        self.knowledge_store = knowledge_store
        self.embedder = embedder
        self.embedder_factory = embedder_factory
        self.batch_size = int(batch_size)
        self.background = bool(background)
        self.rerank_status_fn = rerank_status_fn
        self._stores: dict[str, PgVectorStore] = {}
        self._stores_guard = threading.Lock()
        self._space_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        apply_migrations(dsn, schema)

    # ------------------------------------------------------------------ 连接

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(
            f'SET search_path TO "{self.schema}", public'
            if self.schema != "public" else 'SET search_path TO "public"'
        )
        return conn

    def _space_lock(self, space_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._space_locks.setdefault(space_id, threading.Lock())

    def _space_domain(self, space_id: str) -> str | None:
        """空间所属的域（knowledge / conversation）；空间不存在为 None。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT domain FROM vector_spaces WHERE space_id = %s", (space_id,),
            ).fetchone()
        return str(row[0]) if row is not None else None

    # ------------------------------------------------------------------ 读面

    def active_space(self) -> dict | None:
        return load_active_space(self.dsn, schema=self.schema)

    def rerank_enabled(self) -> bool:
        return read_rerank_enabled(self.dsn, self.schema)

    def list_spaces(self) -> dict:
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {', '.join(_SPACE_KEYS)}
                FROM vector_spaces
                WHERE domain = 'knowledge'
                ORDER BY created_at, space_id
                """
            ).fetchall()
            counts = dict(conn.execute(
                "SELECT space_id, count(*) FROM knowledge_chunk_vectors GROUP BY space_id"
            ).fetchall())
            jobs = conn.execute(
                f"""
                SELECT DISTINCT ON (space_id) {', '.join(_JOB_KEYS)}
                FROM vector_space_jobs
                ORDER BY space_id, created_at DESC, job_id DESC
                """
            ).fetchall()
        by_space = {_job_dict(row)["space_id"]: _job_dict(row) for row in jobs}
        spaces = []
        for row in rows:
            item = _space_dict(row)
            item["chunks"] = int(counts.get(item["space_id"], 0))
            item["job"] = by_space.get(item["space_id"])
            spaces.append(item)
        active = next(
            (item for item in spaces if item["status"] == "active"), None,
        )
        return {
            "active_space_id": active["space_id"] if active is not None else None,
            "spaces": spaces,
            "rerank": self.get_rerank(),
            "remote_egress": {"enabled": True, "notice": REMOTE_EGRESS_NOTICE},
        }

    def job(self, job_id: str) -> dict:
        item = self._load_job(str(job_id))
        if item is None:
            raise KeyError(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=item["space_id"])
        return item

    def _load_job(self, job_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_JOB_KEYS)} FROM vector_space_jobs WHERE job_id = %s",
                (job_id,),
            ).fetchone()
        return _job_dict(row) if row is not None else None

    def _running_job(self, space_id: str, *, exclude: str | None = None) -> str | None:
        sql = (
            "SELECT job_id FROM vector_space_jobs "
            "WHERE space_id = %s AND status IN ('queued', 'running')"
        )
        params: list = [space_id]
        if exclude is not None:
            sql += " AND job_id <> %s"
            params.append(exclude)
        sql += " LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return str(row[0]) if row is not None else None

    def _vector_map(self, space_id: str) -> dict[str, dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT chunk_key, text, vector_dims(embedding)
                FROM knowledge_chunk_vectors WHERE space_id = %s
                """,
                (space_id,),
            ).fetchall()
        return {
            str(key): {
                "text": str(text),
                "dims": int(dims) if dims is not None else None,
            }
            for key, text, dims in rows
        }

    def vector_store(self, space_id: str, *, embedder=None) -> PgVectorStore:
        """按 space_id 取（并缓存）PgVectorStore；缺 embedder 时按模型解析。"""
        with self._stores_guard:
            cached = self._stores.get(space_id)
            if cached is not None:
                return cached
        info = load_space(self.dsn, schema=self.schema, space_id=space_id)
        if info is None:
            raise KeyError(space_id)
        client = embedder if embedder is not None else self._resolve_embedder(info)
        if client is None:
            raise ValueError("embedder_unavailable")
        space = VectorSpace(
            provider=str(info.get("provider") or "unknown"),
            model=str(info["model"]),
            dimensions=int(info["dimensions"]),
            metric=str(info.get("metric") or "cosine"),
            normalization=str(info.get("normalization") or "none"),
            preprocess_version=str(info.get("preprocess_version") or "v1"),
        )
        store = PgVectorStore(
            self.dsn, schema=self.schema, space=space, embedder=client,
            space_id=space_id,
        )
        with self._stores_guard:
            return self._stores.setdefault(space_id, store)

    def recall_store(self) -> PgVectorStore | None:
        """查询期动态 active 空间（无 active / embedder 缺席 = None → 向量腿缺席）。"""
        active = self.active_space()
        if active is None:
            return None
        try:
            return self.vector_store(active["space_id"])
        except Exception:  # noqa: BLE001 — 动态装配失败降级 BM25（不拖垮检索）
            return None

    def _make_embedder(self, provider: str, model: str,
                       dimensions: int | None = None):
        """按 provider/model 装配 embedder；工厂缺席 = 唯一注入实例（角色绑定）。"""
        if self.embedder_factory is not None:
            return self.embedder_factory(provider, model, dimensions)
        return self.embedder

    @staticmethod
    def _probe_dimensions(client) -> int:
        """模型维度探测：客户端自述优先，缺席时以探针文本请求一次观测维度。

        维度由模型固定（本应用不做维度剪裁），故构建面不再要求用户手填。
        """
        declared = getattr(client, "dim", None)
        if declared is not None:
            return int(declared)
        vectors = client.embed(["dimension_probe"])
        if not vectors or not vectors[0]:
            raise RuntimeError("embedding_dimension_unavailable")
        return len(vectors[0])

    def _resolve_embedder(self, space: dict):
        dims = int(space["dimensions"])
        model = str(space.get("model") or "")
        client = self._make_embedder(
            str(space.get("provider") or "unknown"), model, dims,
        )
        if client is None:
            return None
        declared = getattr(client, "dim", None)
        if declared is not None and int(declared) != dims:
            return None
        client_model = str(getattr(client, "model", "") or "")
        if client_model and model and client_model != model:
            return None
        return client

    # ------------------------------------------------------------------ 构建

    def start_build(self, payload: dict | None) -> dict:
        payload = dict(payload or {})
        model = str(payload.get("model") or "").strip()
        if not model:
            raise ValueError("invalid_model")
        provider = str(payload.get("provider") or "").strip()
        if not provider:
            provider = str(getattr(self.embedder, "provider", "") or "unknown")
        dimensions = payload.get("dimensions")
        if dimensions is None:
            # 维度随模型固定：构建面自动探测，不再由用户选择/传入。
            client = self._make_embedder(provider, model)
            if client is None:
                raise ValueError("embedder_unavailable")
            try:
                dimensions = self._probe_dimensions(client)
            except Exception as exc:  # noqa: BLE001 — 探测失败 = 维度未知，拒绝构建
                raise ValueError("dimensions_unavailable") from exc
        if isinstance(dimensions, bool) or not isinstance(dimensions, int) or dimensions <= 0:
            raise ValueError("invalid_dimensions")
        batch_size = payload.get("batch_size", self.batch_size)
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("invalid_batch_size")
        space = VectorSpace(
            provider=provider,
            model=model,
            dimensions=dimensions,
            metric=str(payload.get("metric") or "cosine"),
            normalization=str(payload.get("normalization") or "none"),
            preprocess_version=str(payload.get("preprocess_version") or "v1"),
        )
        space_id = space.space_id
        existing = load_space(self.dsn, schema=self.schema, space_id=space_id)
        if existing is not None and existing["status"] == "archived":
            raise ValueError("space_archived")
        if self._resolve_embedder({**space.__dict__, "space_id": space_id}) is None:
            raise ValueError("embedder_unavailable")
        running = self._running_job(space_id)
        if running is not None:
            raise ValueError("job_running")

        self._ensure_space_row(space, existing)
        job_id = "vsj_" + uuid.uuid4().hex
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO vector_space_jobs(
                    job_id, space_id, status, processed, total, batch_size
                ) VALUES (%s, %s, 'queued', 0, 0, %s)
                """,
                (job_id, space_id, int(batch_size)),
            )
        self._spawn(job_id)
        item = self.job(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return item

    def _ensure_space_row(self, space: VectorSpace, existing: dict | None) -> None:
        if existing is None:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO vector_spaces(
                        space_id, provider, model, dimensions, metric,
                        normalization, preprocess_version, status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'building')
                    ON CONFLICT (space_id) DO NOTHING
                    """,
                    (space.space_id, space.provider, space.model, space.dimensions,
                     space.metric, space.normalization, space.preprocess_version),
                )
            return
        actual = (
            str(existing.get("provider") or ""), str(existing["model"]),
            int(existing["dimensions"]), str(existing.get("metric") or ""),
            str(existing.get("normalization") or ""),
            str(existing.get("preprocess_version") or ""),
        )
        if actual != space.identity():
            raise ValueError("space_identity_mismatch")
        if existing["status"] != "active":
            self._set_status(space.space_id, "building")

    def _set_status(self, space_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE vector_spaces
                SET status = %s,
                    archived_at = CASE WHEN %s = 'archived' THEN now() ELSE NULL END
                WHERE space_id = %s
                """,
                (status, status, space_id),
            )

    def _spawn(self, job_id: str) -> None:
        if not self.background:
            return
        threading.Thread(
            target=self._run_job_safely, args=(job_id,), daemon=True,
        ).start()

    def _run_job_safely(self, job_id: str) -> None:
        try:
            self.run_job(job_id)
        except Exception:  # noqa: BLE001 — 后台线程不得外抛（作业表已记 failed）
            pass

    def run_job(self, job_id: str) -> dict:
        """同步执行构建/重试作业；失败落 failed 并返回（不向上抛业务失败）。"""
        job = self._load_job(str(job_id))
        if job is None:
            raise KeyError(job_id)
        if job["status"] == "ready":
            return self.job(job_id)
        space_id = job["space_id"]
        with self._space_lock(space_id):
            job = self._load_job(str(job_id))
            if job is None:
                raise KeyError(job_id)
            if job["status"] == "ready":
                return self.job(job_id)
            self._update_job(job_id, status="running", error=None)
            space = load_space(self.dsn, schema=self.schema, space_id=space_id)
            if space is None:
                return self._fail_job(job_id, space_id, "space_missing")
            if space["status"] == "archived":
                return self._fail_job(job_id, space_id, "space_archived")
            if space["status"] != "active":
                self._set_status(space_id, "building")
            try:
                return self._run_build(job_id, space)
            except Exception as exc:  # noqa: BLE001 — 作业失败可重试（不激活）
                return self._fail_job(
                    job_id, space_id, exc.__class__.__name__,
                    keep_active=space["status"] == "active",
                )

    def _run_build(self, job_id: str, space: dict) -> dict:
        space_id = space["space_id"]
        dims = int(space["dimensions"])
        embedder = self._resolve_embedder(space)
        if embedder is None:
            return self._fail_job(job_id, space_id, "embedder_unavailable")

        # 先读已有向量，再取 chunk 快照：清理（existing - expected）只会碰「取快照
        # 之前就在库」的向量。快照之后才写入的向量（上传钩子的 reindex、仍绑定本
        # 空间的日记索引器）永远不在 existing 里，不会被误当残留清掉；代价至多是
        # 窗口内写入的键被冗余补嵌一次（upsert 幂等）。顺序反过来会让两次读取之间
        # 落库的有效向量落进 existing - expected。
        existing = self._vector_map(space_id)
        rows = list(self.knowledge_store.iter_chunks())
        expected = {
            chunk_key(row["doc_id"], row["version"], row["seq"]): row for row in rows
        }
        missing = [
            (key, row) for key, row in expected.items()
            if key not in existing
            or existing[key]["text"] != str(row["text"])
            or existing[key]["dims"] != dims
        ]
        total = len(expected)
        processed = total - len(missing)
        self._update_job(job_id, total=total, processed=processed)

        if missing:
            store = self.vector_store(space_id, embedder=embedder)
            batch_size = max(1, int(self._load_job(job_id)["batch_size"]))
            for start in range(0, len(missing), batch_size):
                batch = missing[start:start + batch_size]
                vectors = embedder.embed([str(row["text"]) for _key, row in batch])
                if len(vectors) != len(batch):
                    raise RuntimeError("embedding_count_mismatch")
                chunks = [
                    self._chunk_payload(key, row, space_id) for key, row in batch
                ]
                store.upsert(chunks, vectors)
                processed += len(batch)
                self._update_job(job_id, processed=processed)

        if not self._validate_space(space_id, dims, expected):
            return self._fail_job(job_id, space_id, "validation_failed")

        latest = load_space(self.dsn, schema=self.schema, space_id=space_id) or space
        if latest["status"] == "active":
            # 作业在空间已激活期间运行（重试/补建）：与 switch() 对称，立即清掉
            # 不再对应当前 chunk 的残留向量，不能指望还有下一次切换来做这件事——
            # 这个空间此刻已经在被实时检索使用。
            stale_keys = sorted(set(existing) - set(expected))
            if stale_keys:
                with self._connect() as conn:
                    conn.execute(
                        "DELETE FROM knowledge_chunk_vectors "
                        "WHERE space_id = %s AND chunk_key = ANY(%s)",
                        (space_id, stale_keys),
                    )
        self._update_job(job_id, status="ready", processed=total, total=total, error=None)
        if latest["status"] != "active":
            self._set_status(space_id, "ready")
        item = self.job(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return item

    @staticmethod
    def _chunk_payload(key: str, row: dict, space_id: str) -> dict:
        metadata = dict(row.get("metadata") or {})
        metadata.update({
            "doc_id": str(row["doc_id"]),
            "version": int(row["version"]),
            "seq": int(row["seq"]),
            "chunk_index": int(row["seq"]),
            "filename": str(row.get("filename") or ""),
            "source": "knowledge",
            "space_id": space_id,
        })
        return {
            "chunk_key": key,
            "doc_id": str(row["doc_id"]),
            "version": int(row["version"]),
            "seq": int(row["seq"]),
            "text": str(row["text"]),
            "metadata": metadata,
        }

    def _validate_space(self, space_id: str, dims: int, expected: dict) -> bool:
        existing = self._vector_map(space_id)
        for key, row in expected.items():
            item = existing.get(key)
            if item is None:
                return False
            if item["text"] != str(row["text"]) or item["dims"] != dims:
                return False
        return True

    def _update_job(self, job_id: str, **fields) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{key} = %s" for key in fields)
        params = list(fields.values()) + [job_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE vector_space_jobs SET {assignments}, updated_at = now() "
                "WHERE job_id = %s",
                params,
            )

    def _fail_job(self, job_id: str, space_id: str, error: str, *,
                  keep_active: bool = False) -> dict:
        """失败落 failed；building 空间同步置 failed（active 保持原状态）。"""
        self._update_job(job_id, status="failed", error=str(error))
        if not keep_active:
            info = load_space(self.dsn, schema=self.schema, space_id=space_id)
            if info is not None and info["status"] != "archived":
                self._set_status(space_id, "failed")
        item = self.job(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return item

    def retry(self, job_id: str) -> dict:
        job = self._load_job(str(job_id))
        if job is None:
            raise KeyError(job_id)
        if job["status"] != "failed":
            raise ValueError("not_retryable")
        other = self._running_job(job["space_id"], exclude=str(job_id))
        if other is not None:
            raise ValueError("job_running")
        info = load_space(self.dsn, schema=self.schema, space_id=job["space_id"])
        if info is not None and info["status"] == "archived":
            raise ValueError("space_archived")
        with self._connect() as conn:
            conn.execute(
                "UPDATE vector_space_jobs SET status = 'queued', error = NULL, "
                "updated_at = now() WHERE job_id = %s",
                (job_id,),
            )
        self._spawn(str(job_id))
        return self.job(job_id)

    # ------------------------------------------------------------------ 切换

    def switch(self, space_id: str) -> dict:
        """切换 active 空间：先补齐差集并校验，成功后才激活；旧 active 归档。"""
        space_id = str(space_id)
        target = load_space(self.dsn, schema=self.schema, space_id=space_id)
        # 对话域等其他域的空间不归知识库切换管：与不存在的空间同样处理（KeyError → 404），
        # 否则会归档知识域当前的 active 空间，并把知识 chunk 嵌进别的域的空间。
        if target is None or self._space_domain(space_id) != "knowledge":
            raise KeyError(space_id)
        if target["status"] == "active":
            return {"active_space_id": space_id, "space": target, "embedded": 0}
        if target["status"] in ("building", "failed"):
            raise ValueError("space_not_ready")

        # 读取顺序同 _run_build：先已有向量、后 chunk 快照，快照之后写入目标空间的
        # 向量（仍绑定它的日记索引器等）不会进入下面的残留集合。
        dims = int(target["dimensions"])
        existing = self._vector_map(space_id)
        rows = list(self.knowledge_store.iter_chunks())
        expected = {
            chunk_key(row["doc_id"], row["version"], row["seq"]): row for row in rows
        }
        missing = [
            (key, row) for key, row in expected.items()
            if key not in existing
            or existing[key]["text"] != str(row["text"])
            or existing[key]["dims"] != dims
        ]
        embedded = 0
        previous_status = target["status"]
        if missing:
            embedder = self._resolve_embedder(target)
            if embedder is None:
                raise ValueError("embedder_unavailable")
            self._set_status(space_id, "building")
            try:
                store = self.vector_store(space_id, embedder=embedder)
                for start in range(0, len(missing), self.batch_size):
                    batch = missing[start:start + self.batch_size]
                    vectors = embedder.embed(
                        [str(row["text"]) for _key, row in batch]
                    )
                    if len(vectors) != len(batch):
                        raise RuntimeError("embedding_count_mismatch")
                    store.upsert(
                        [self._chunk_payload(key, row, space_id) for key, row in batch],
                        vectors,
                    )
                    embedded += len(batch)
                if not self._validate_space(space_id, dims, expected):
                    raise RuntimeError("validation_failed")
            except Exception as exc:  # noqa: BLE001 — 失败还原状态，绝不激活
                self._set_status(space_id, previous_status)
                raise RuntimeError("switch_failed") from exc

        # 目标空间可能是在上次归档之后，才有文档被删除或在同版本下收缩 chunk 数：
        # 这些向量仍留在目标空间里（归档空间只读，不会被日常删除面触达），必须在
        # 激活前清掉，否则重新激活的空间会把已删/已替换的内容当作当前内容返回。
        # 仍匹配当前 chunk 的向量不受影响（归档空间“保留以便快速切回”的语义不变）。
        stale_keys = sorted(set(existing) - set(expected))

        with self._connect() as conn:
            with conn.transaction():
                if stale_keys:
                    conn.execute(
                        "DELETE FROM knowledge_chunk_vectors "
                        "WHERE space_id = %s AND chunk_key = ANY(%s)",
                        (space_id, stale_keys),
                    )
                # 只归档知识域的旧空间：其他域（如对话域）的 active 空间由各自模块管理
                conn.execute(
                    "UPDATE vector_spaces SET status = 'archived', archived_at = now() "
                    "WHERE status = 'active' AND space_id <> %s AND domain = 'knowledge'",
                    (space_id,),
                )
                conn.execute(
                    "UPDATE vector_spaces SET status = 'active', archived_at = NULL "
                    "WHERE space_id = %s AND domain = 'knowledge'",
                    (space_id,),
                )
        item = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return {"active_space_id": space_id, "space": item, "embedded": embedded}

    # ------------------------------------------------------------------ 重排设置

    def get_rerank(self) -> dict:
        """重排设置 + 运行状态（GET /config/rerank）。

        `enabled` = 设置页开关（PG retrieval_settings）；`state` = 重排器真实状态
        （enabled / cooldown / failed_last / unconfigured / off），`reason` 说明
        为什么没在重排（如未绑定重排模型、协议未配置、模型类别不符），`error` 是
        最近一次失败的错误码与原因，`retry_at`/`cooldown_seconds` 是恢复时间——
        错误不只落日志，管理面可读。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM retrieval_settings WHERE key = %s",
                (_RERANK_KEY,),
            ).fetchone()
        enabled = True
        if row is not None and isinstance(row[0], dict):
            enabled = bool(row[0].get("enabled", True))
        out: dict = {"enabled": enabled, "source": "database", "model": None,
                     "protocol": None, "state": None, "reason": None,
                     "error": None, "retry_at": None, "cooldown_seconds": 0.0,
                     "available": False}
        if self.rerank_status_fn is not None:
            try:
                status = self.rerank_status_fn() or {}
                state = status.get("rerank")
                out.update(
                    model=status.get("rerank_model"),
                    protocol=status.get("rerank_protocol"),
                    state=state,
                    reason=status.get("rerank_reason"),
                    error=status.get("rerank_error"),
                    retry_at=status.get("rerank_retry_at"),
                    available=(state == "enabled" and enabled),
                )
            except Exception:  # noqa: BLE001 — 观测失败不拖垮设置面
                out["error"] = {"code": "status_unreadable",
                                "message": "重排状态读取失败", "at": None}
        return out

    def set_rerank(self, payload: dict | None) -> dict:
        payload = dict(payload or {})
        if "enabled" in payload:
            value = payload["enabled"]
        elif "rerank" in payload:
            value = payload["rerank"]
        else:
            raise ValueError("invalid_rerank")
        if not isinstance(value, bool):
            raise ValueError("invalid_rerank")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO retrieval_settings(key, value, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value, updated_at = now()
                """,
                (_RERANK_KEY, Jsonb({"enabled": value})),
            )
        return self.get_rerank()
