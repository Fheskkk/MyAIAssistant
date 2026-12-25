"""diary/index.py ——日记检索索引同步（PG/pgvector 单后端，Spec 10）。

短文档整篇重切：每次保存按最新完整正文重新生成该篇全部 chunk（少量文字变化也可能
改变切分边界）。稳定 doc_id = diary_YYYY-MM-DD，版本单调递增；单事务内写新版本
文档/版本/chunk 并删除旧版向量、写入新版向量——旧版本即时退出检索，新旧不混用。

切片口径见 diary/chunking.py（章节优先，300/50 近似 token）；chunk metadata 记录
chunk_profile，规则升级后 indexed_sha 判为未索引，夜间对账自动按新口径重建。

知识四表的写入统一经 ``knowledge.writes.KnowledgeWrites``（知识域唯一写入管线），
本模块只准备行（正文/metadata/向量），不直接持有知识表 SQL。

索引失败不阻断原文保存（service 层隔离）；indexed_sha 供夜间对账重试：
当前正文版本 != 已索引 sha 的文档会被重新索引。空正文从索引移除（原文仍保留）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from loguru import logger

from src.diary.chunking import DIARY_CHUNK_PROFILE, chunk_diary
from src.diary.service import DIARY_LIBRARY_ID
from src.knowledge.lifecycle_events import (
    EVENT_DOCUMENT_ADDED,
    EVENT_DOCUMENT_REMOVED,
)
from src.knowledge.writes import ChunkRow, DocumentHeader, KnowledgeWrites, VectorRow
from src.storage.file_parser import parse
from src.storage.pg_event_store import apply_migrations
from src.storage.pg_vector_store import load_active_space, load_space

_DEFAULT_DSN = "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def diary_doc_id(day: str) -> str:
    return f"diary_{day}"


class DiaryIndexer:
    """日记索引器（鸭子注入 embedder：embed(list[str]) -> list[list[float]]）。"""

    def __init__(self, dsn: str, *, schema: str = "public", embedder,
                 space_id: str | None = None, dimensions: int | None = None,
                 writes: KnowledgeWrites | None = None, spaces=None,
                 events=None) -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        if embedder is None:
            raise ValueError("DiaryIndexer 需要 embedder")
        self.dsn = dsn
        self.schema = schema
        self.embedder = embedder
        # 知识四表写入管线（装配根可注入替身；缺省同 dsn/schema）。
        self._writes = writes if writes is not None else KnowledgeWrites(
            dsn, schema=schema)
        # 逐库 embedding：spaces（EmbeddingSpaceService 鸭子面）在场时每次操作都按
        # effective_space('diary') 解析目标空间（绑定变更即时生效）；显式
        # space_id 仍作为测试/固定空间覆盖。
        self._spaces = spaces
        self._events = events
        self._explicit_space_id = str(space_id) if space_id else None
        apply_migrations(dsn, schema)
        if self._explicit_space_id is None and spaces is None:
            active = load_active_space(dsn, schema=schema, domain="knowledge")
            if active is None:
                raise ValueError("无激活的知识向量空间（日记索引缺席）")
            space_id = active["space_id"]
            dimensions = int(active["dimensions"])
        self.space_id = str(space_id) if space_id else ""
        if dimensions is None and self.space_id:
            space = load_space(dsn, schema=schema, space_id=self.space_id)
            if space is None:
                raise ValueError(f"向量空间不存在：{self.space_id}")
            dimensions = int(space["dimensions"])
        self.dimensions = int(dimensions) if dimensions is not None else 0

    def _emit(self, event_type: str, **payload) -> bool:
        """日记资料生命周期事件（尽力：失败只记日志，不反转索引写入）。"""
        if self._events is None:
            return False
        try:
            emitter = getattr(self._events, "emit", self._events)
            if not callable(emitter):
                return False
            return bool(emitter(event_type, **payload))
        except Exception as exc:  # noqa: BLE001 — 事件不拖垮日记索引
            logger.warning("日记生命周期事件发射失败（{}）：{!r}",
                           event_type, exc.__class__.__name__)
            return False

    def _resolve_space(self) -> tuple[str, int, str]:
        """解析目标空间（只需知道写到哪个空间的读面用这里，不碰 embedder）。

        返回 (space_id, dimensions, 空间绑定模型名)。显式 space_id 或未注入
        空间服务时沿用构造期空间。
        """
        if self._spaces is not None and self._explicit_space_id is None:
            info = self._spaces.effective_space(DIARY_LIBRARY_ID)
            if not info or not info.get("space_id"):
                raise ValueError("无激活的知识向量空间（日记索引缺席）")
            sid = str(info["space_id"])
            dims = int(info["dimensions"])
            self.space_id = sid
            self.dimensions = dims
            return sid, dims, str(info.get("model") or "")
        if not self.space_id:
            raise ValueError("无激活的知识向量空间（日记索引缺席）")
        return self.space_id, self.dimensions, ""

    def _resolve_target(self):
        """本次写入的目标空间与 embedder：每次按 effective_space('diary') 解析。

        返回 (space_id, dimensions, embedder)。显式 space_id 或未注入空间服务时
        沿用构造期确定了空间。
        """
        if self._spaces is not None and self._explicit_space_id is None:
            sid, dims, space_model = self._resolve_space()
            if self.embedder is None:
                # embedding 停用/缺席（热载 set_embedder(None)）：不向上游发请求，
                # 保留旧索引等待恢复。
                return sid, dims, None
            resolver = getattr(self._spaces, "embedder_for_space", None)
            if callable(resolver):
                # 有解析器时严格按空间模型解析：返回 None 必须失败关闭（保留待重试），
                # 绝不回落到启动期全局 embedder（可能用错模型写入绑定空间）
                embedder = resolver(sid)
                if embedder is None:
                    raise ValueError(
                        f"向量空间 {sid} 的 embedder 不可用（保留待重试）")
            else:
                # 仅无 resolver 的替身：回落注入 embedder，但必须校验模型与维度
                embedder = self.embedder
                declared = getattr(embedder, "dim", None)
                if declared is None or int(declared) != dims:
                    raise ValueError(
                        f"向量空间 {sid} 的 embedder 不可用（维度未知或不一致）")
                client_model = str(getattr(embedder, "model", "") or "")
                if client_model and space_model and client_model != space_model:
                    raise ValueError(
                        f"向量空间 {sid} 的 embedder 模型不一致（{client_model} != {space_model}）")
            return sid, dims, embedder
        if not self.space_id:
            raise ValueError("无激活的知识向量空间（日记索引缺席）")
        return self.space_id, self.dimensions, self.embedder

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(
            f'SET search_path TO "{self.schema}", public'
            if self.schema != "public" else 'SET search_path TO "public"'
        )
        return conn

    def set_embedder(self, client) -> None:
        """embedding 热载换入/停用：None = 暂停索引（不向上游发请求，保留旧向量等待恢复）。"""
        self.embedder = client

    def _indexed_sha_for_space(self, day: str, space_id: str) -> str | None:
        with self._connect() as conn:
            return self._writes.indexed_sha(
                conn, diary_doc_id(day), space_id, DIARY_CHUNK_PROFILE)

    def indexed_sha(self, day: str) -> str | None:
        """当前正文已具备完整 chunk 与当前空间向量时返回 sha，否则 None。

        只需解析空间（不解析 embedder）：启动扫描/对账不该触发模型装配。"""
        space_id, _dims, _model = self._resolve_space()
        return self._indexed_sha_for_space(day, space_id)

    def indexed_shas(self, days: Iterable[str]) -> dict[str, str | None]:
        """批量对账读面：一次空间解析 + 一个连接查一批日期的已索引 sha。"""
        day_list = [str(day) for day in days]
        out: dict[str, str | None] = {day: None for day in day_list}
        if not day_list:
            return out
        space_id, _dims, _model = self._resolve_space()
        doc_ids = [diary_doc_id(day) for day in day_list]
        batch = getattr(self._writes, "indexed_shas", None)
        with self._connect() as conn:
            if callable(batch):
                found = batch(conn, doc_ids, space_id, DIARY_CHUNK_PROFILE) or {}
                for day, doc_id in zip(day_list, doc_ids):
                    sha = found.get(doc_id)
                    if sha is not None:
                        out[day] = str(sha)
            else:
                # 仅无批量方法的测试替身：同一连接逐篇查询
                for day, doc_id in zip(day_list, doc_ids):
                    sha = self._writes.indexed_sha(
                        conn, doc_id, space_id, DIARY_CHUNK_PROFILE)
                    if sha is not None:
                        out[day] = str(sha)
        return out

    def index(self, day: str, text: str, version: str) -> dict:
        doc_id = diary_doc_id(day)
        space_id, dimensions, embedder = self._resolve_target()
        # 同版本已就绪：重复导入不重算 embedding、不新增文档版本；索引缺失/失败时照常重建。
        if self._indexed_sha_for_space(day, space_id) == version:
            return {"status": "unchanged", "error": None}
        if not str(text or "").strip():
            if self._remove(doc_id):
                self._emit(
                    EVENT_DOCUMENT_REMOVED,
                    library_id=DIARY_LIBRARY_ID, doc_id=doc_id,
                    reason="content_empty",
                )
            return {"status": "empty", "error": None}
        doc = parse(text.encode("utf-8"), f"{day}.md")
        chunks = chunk_diary(doc)
        if not chunks:
            if self._remove(doc_id):
                self._emit(
                    EVENT_DOCUMENT_REMOVED,
                    library_id=DIARY_LIBRARY_ID, doc_id=doc_id,
                    reason="content_empty",
                )
            return {"status": "empty", "error": None}
        if embedder is None:
            # embedding 停用/缺席：不向上游发请求、不动已落库的旧索引；待恢复后重试。
            return {"status": "pending", "error": "embedding_unavailable"}
        embeddings = embedder.embed(chunks)
        if len(embeddings) != len(chunks):
            raise ValueError("embedding 数与 chunk 数不一致")
        for vector in embeddings:
            if len(vector) != dimensions:
                raise ValueError(
                    f"embedding 维度 {len(vector)} 与空间 {space_id} 的 {dimensions} 维不一致")
        new_version = self._write(
            doc_id, day, text, version, chunks, embeddings, space_id)
        self._emit(
            EVENT_DOCUMENT_ADDED,
            library_id=DIARY_LIBRARY_ID, doc_id=doc_id, sha256=str(version),
            modality="text", source="diary", filename=f"{day}.md",
            chunk_count=len(chunks),
        )
        return {"status": "ready", "version": new_version,
                "chunk_count": len(chunks), "error": None}

    def _write(self, doc_id, day, text, version, chunks, embeddings,
               space_id: str | None = None) -> int:
        body = text.encode("utf-8")
        filename = f"{day}.md"
        header = DocumentHeader(
            doc_id=doc_id, filename=filename, size=len(body), sha256=version,
            library_id=DIARY_LIBRARY_ID, content_type="text/markdown", ext="md",
        )
        chunk_rows = [
            ChunkRow(seq=seq, text=chunk, metadata={
                "chunk_index": seq, "filename": filename, "title": day,
                "source": "diary", "library_id": DIARY_LIBRARY_ID, "date": day,
                "chunk_profile": DIARY_CHUNK_PROFILE,
            })
            for seq, chunk in enumerate(chunks)
        ]
        writes = self._writes
        with self._connect() as conn:
            with conn.transaction():
                writes.upsert_indexed_document(conn, header)
                new_version = writes.append_version(conn, doc_id, text, len(chunks))
                writes.write_chunks(conn, doc_id, new_version, chunk_rows)
                # 旧版向量整体退出检索：knowledge_chunk_vectors 没有指向
                # knowledge_documents/knowledge_chunks 的外键，必须物理删除旧版；
                # 不按 space_id 过滤——日记 doc_id 全局唯一，旧向量也可能残留在
                # 已归档的其他知识域空间里，同样会冒充当前内容，必须一并清理。
                writes.delete_vectors(conn, doc_id)
                target_space = str(space_id or self.space_id)
                writes.write_vectors(conn, target_space, doc_id, new_version, [
                    VectorRow(seq=seq, text=chunk, embedding=vector, metadata={
                        "doc_id": doc_id, "version": new_version, "seq": seq,
                        "chunk_index": seq, "library_id": DIARY_LIBRARY_ID,
                        "date": day, "filename": filename, "space_id": target_space,
                        "chunk_profile": DIARY_CHUNK_PROFILE,
                    })
                    for seq, (chunk, vector) in enumerate(zip(chunks, embeddings))
                ])
        return new_version

    def _remove(self, doc_id: str) -> bool:
        """摘除日记索引文档；返回被摘除前文档行是否确实存在（事件据此发送）。"""
        with self._connect() as conn:
            with conn.transaction():
                checker = getattr(self._writes, "document_exists", None)
                existed = bool(checker(conn, doc_id)) if callable(checker) else True
                # 不按 space_id 过滤：删除需要清掉该日记在所有知识域空间（含已
                # 归档空间）的向量，否则空正文移除后仍可能被其他空间冒充检出。
                self._writes.delete_documents(conn, [doc_id])
        return existed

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