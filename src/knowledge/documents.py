"""knowledge/documents.py ——知识资料原件、提取文本与确定性 chunk 的 PostgreSQL 权威面。

`/knowledge/files` 资料与大文件域由 `knowledge.pg_collections` 写入同一组表，
单时间线下所有资料都是普通长期资料（`scope='permanent'`，历史 `scope='session'`
行由迁移 021 并入）；本模块负责 /knowledge/files 的文档上传、版本与读面。三份权威各有唯一落点：
- 原件字节：本地目录 AssetStore（source="knowledge"）；
- 提取文本：knowledge_document_versions.text；
- 确定性 chunk：knowledge_chunks（由 knowledge.chunking 生成）。

四张知识表的写入统一经 `knowledge.writes.KnowledgeWrites`（唯一 DML 落点）；
本模块只负责上传语义（去重、失败登记、原件补偿）与读面。

重复上传按 sha256 去重：同一内容只保留一份文档/版本/chunk。解析失败、空文本、
不支持格式与存储/数据库故障返回结构化失败并尽可能登记 failed 行，绝不留下
status=ready 的半成品；原件已上传但 PG 写入失败时补偿删除对象。
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from pathlib import PurePosixPath

from loguru import logger

from src.common.cursor import decode_cursor, encode_cursor
from src.common.library import (
    DEFAULT_LIBRARY_ID,
    DIARY_LIBRARY_ID,
    IMAGE_ONLY_LIBRARY_IDS,
    READONLY_LIBRARY_IDS,
    valid_library_id,
)
from src.common.media import UNSUPPORTED_MEDIA_MESSAGE, is_media_upload
from src.knowledge.chunking import chunk_doc, structured_summary
from src.knowledge.lifecycle_events import (
    EVENT_DOCUMENT_ADDED,
    EVENT_DOCUMENT_REMOVED,
)
from src.knowledge.writes import ChunkRow, DocumentHeader, KnowledgeWrites
from src.storage.file_parser import ParsedDoc, parse
from src.storage.pg_event_store import apply_migrations

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SUPPORTED_EXTS = frozenset({"txt", "md", "markdown", "pdf"})


def document_id(digest: str, library_id: str) -> str:
    """文档 ID：按内容摘要与库命名空间派生。

    图库条目（``knowledge.gallery``）与资料上传共用同一派生规则——同库同内容
    得到同一个 ``doc_id``，两个入口不会给同一份内容造出两个身份。
    """
    namespace = hashlib.sha256(
        f"{library_id}|{digest}".encode("utf-8")
    ).hexdigest()
    return f"kdoc_{namespace[:32]}"


class ReadOnlyLibraryError(RuntimeError):
    """内置只读库（日记）的文档不能经资料面上传或删除；路由层映射 403。"""

_DOC_COLUMNS = (
    "doc_id, filename, content_type, ext, size, sha256, asset_id, status, error, "
    "created_at, library_id, modality"
)
_DOC_KEYS = (
    "doc_id", "filename", "content_type", "ext", "size", "sha256", "asset_id",
    "status", "error", "created_at", "library_id", "modality",
)


def knowledge_store_from_env(asset_store=None, environ=None) -> "PGKnowledgeStore | None":
    """知识开关 → PG 实例；未设置返回 None（未经启动装配的库级使用），非法值拒绝。

    启动装配已把缺省写回为 postgres，生产路径必然返回实例；构造失败向上抛，
    由装配根执行启动失败关闭（不回退到其他存储）。
    """
    from src.storage import config as storage_config

    config = storage_config.knowledge_postgres_config(environ)
    if config is None:
        return None
    dsn, schema = config
    return PGKnowledgeStore(dsn, schema=schema, asset_store=asset_store)


def _ext_of(filename: str) -> str:
    return PurePosixPath(str(filename or "")).suffix.lower().lstrip(".")


def _stem(filename: str) -> str:
    name = PurePosixPath(str(filename or "")).name
    return name[: -len(_ext_of(name)) - 1] if _ext_of(name) else (name or "未命名资料")


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _doc_row(row) -> dict:
    item = dict(zip(_DOC_KEYS, row))
    item["created_at"] = _iso(item.get("created_at"))
    return item


def _summary(text: str, filename: str, ext: str) -> str:
    """提取文本 → 结构化摘要（MD 保留标题层级，其余单节首句；不调 LLM）。"""
    if ext in {"md", "markdown"}:
        try:
            return structured_summary(parse(text.encode("utf-8"), filename))
        except Exception:  # noqa: BLE001 — 摘要失败不阻断读取
            pass
    title = _stem(filename)
    doc = ParsedDoc(text=text, title=title, sections=[(title, text)] if text.strip() else [])
    return structured_summary(doc)


class PGKnowledgeStore:
    backend = "postgres"

    def __init__(self, dsn: str, *, schema: str = "public", asset_store=None,
                 writes: KnowledgeWrites | None = None, events=None) -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        self.asset_store = asset_store
        # 四表写入的唯一管线（装配根可注入替身；缺省同 dsn/schema）。
        self._writes = writes if writes is not None else KnowledgeWrites(
            dsn, schema=schema)
        self._events = events
        apply_migrations(dsn, schema)

    def set_events(self, events) -> None:
        """装配缝：attach 生命周期事件发射器（WebAdapter/装配根注入）。"""
        self._events = events

    def _emit(self, event_type: str, **payload) -> bool:
        """生命周期事件落账（尽力：失败只记日志，不反转已提交的资料操作）。"""
        events = getattr(self, "_events", None)
        if events is None:
            return False
        try:
            emitter = getattr(events, "emit", events)
            if not callable(emitter):
                return False
            return bool(emitter(event_type, **payload))
        except Exception as exc:  # noqa: BLE001 — 事件不拖垮业务
            logger.warning("资料生命周期事件发射失败（{}）：{!r}",
                           event_type, exc.__class__.__name__)
            return False

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(f'SET search_path TO "{self.schema}"')
        return conn

    # ------------------------------------------------------------------ 上传

    def ingest(self, filename: str, data: bytes, content_type: str | None = None, *,
               source: str = "upload", library_id: str | None = None) -> dict:
        """上传入库；返回结构化结果（ready / failed），不向上抛业务失败。

        `library_id` 必填且必须是真实存在的库（不得为空、不得为已退役的
        ``default``）；非法标识只返回结构化失败，不写库。
        内置只读库（日记）返回 ``library_readonly`` 结构化失败：日记条目只能由
        日记页写原文后经索引器落库（见 .agent/docs/notes/design/knowledge-api.md）。
        """
        name = str(filename or "").strip() or "未命名资料"
        raw = bytes(data or b"")
        digest = hashlib.sha256(raw).hexdigest()
        ext = _ext_of(name)
        content_type = content_type or mimetypes.guess_type(name)[0]
        library = str(library_id or "").strip()
        if not library:
            return self._invalid(
                name, digest, "请先选择要上传到的知识库",
                kind="invalid_library", library_id=library,
            )
        if library == DEFAULT_LIBRARY_ID:
            return self._invalid(
                name, digest, "默认知识库已取消，请先选择要上传到的知识库",
                kind="invalid_library", library_id=library,
            )
        if not valid_library_id(library):
            return self._invalid(
                name, digest, "知识库标识非法（不得为空/含路径分隔符/..）",
                kind="invalid_library", library_id=library,
            )
        if library in READONLY_LIBRARY_IDS:
            return self._invalid(
                name, digest,
                f"内置库 {library} 在资料面只读（日记条目由日记页管理）",
                kind="library_readonly", library_id=library,
            )
        # 库类型闸：图库只收图片条目（POST /knowledge/libraries/gallery/images
        # 或 .../items），文本资料不能落进去；与「图库条目不能当普通资料上传」
        # 互为反面，两侧都由库类型决定（见 .agent/docs/notes/design/knowledge-gallery.md）。
        if library in IMAGE_ONLY_LIBRARY_IDS:
            return self._invalid(
                name, digest,
                f"内置库 {library} 只接受图片条目（请用图库条目接口上传图片）",
                kind="library_type_mismatch", library_id=library,
            )
        # 音视频闸：解析前判定，绝不给 file_parser 把容器降级成乱码入库的机会。
        if is_media_upload(name, raw):
            return self._fail(
                name, raw, digest, ext, content_type, "unsupported_media",
                UNSUPPORTED_MEDIA_MESSAGE, library_id=library,
            )
        if self._library_tombstoned(library):
            return self._invalid(
                name, digest, f"知识库已删除，不能继续写入：{library}",
                kind="library_not_found", library_id=library,
            )

        existing = self._existing_for_ingest(digest, library)
        if existing is not None and existing.get("error_kind"):
            return existing
        if existing is not None and str(existing.get("status") or "") == "deleted":
            # 同内容资料在最近删除里：显式重新上传 = 新的用户动作，先恢复它再按
            # 重复上传返回（墓碑由恢复流程清除，避免“已删内容被自动复活”）。
            restored = self._restore_trashed_document(existing["doc_id"])
            if restored is not None:
                existing = self._existing_by_sha(digest, library)
            elif self._has_trash_item(existing["doc_id"]):
                # 恢复失败不得改写回收站里文档的状态（不登记 failed 行）。
                return self._invalid(
                    name, digest,
                    "这份资料在最近删除里，恢复原件失败；请稍后重试",
                    kind="storage_failed", library_id=library,
                )
        if existing is not None and existing["status"] == "ready":
            detail = self.get(existing["doc_id"]) or {}
            return {
                "status": "ready",
                "duplicate": True,
                "doc_id": existing["doc_id"],
                "filename": existing["filename"],
                "chunk_count": int(detail.get("chunk_count") or 0),
                "sha256": digest,
                "asset_id": existing.get("asset_id"),
                "library_id": library,
            }
        if existing is not None:
            try:
                self._delete_row(existing["doc_id"])
            except Exception as exc:  # noqa: BLE001 — 旧失败行清理失败按 PG 故障
                return self._fail(
                    name, raw, digest, ext, content_type, "pg_failed",
                    f"文档元数据读取失败：{exc.__class__.__name__}",
                    library_id=library,
                )

        if ext not in _SUPPORTED_EXTS:
            return self._fail(
                name, raw, digest, ext, content_type, "unsupported",
                f"不支持的文件格式：.{ext or '未知'}（仅支持 txt/md/markdown/pdf）",
                library_id=library,
            )

        try:
            doc = parse(raw, name)
        except Exception as exc:  # noqa: BLE001 — 解析失败登记可见错误
            return self._fail(
                name, raw, digest, ext, content_type, "parse_failed",
                f"解析失败：{exc.__class__.__name__}",
                library_id=library,
            )
        text = str(doc.text or "")
        if not text.strip():
            return self._fail(
                name, raw, digest, ext, content_type, "empty_text",
                "空文本（无可用正文）",
                library_id=library,
            )
        try:
            chunks = chunk_doc(doc)
        except Exception as exc:  # noqa: BLE001 — 切块失败同样不伪装成功
            return self._fail(
                name, raw, digest, ext, content_type, "parse_failed",
                f"切块失败：{exc.__class__.__name__}",
                library_id=library,
            )
        if not chunks:
            return self._fail(
                name, raw, digest, ext, content_type, "empty_text",
                "空文本（无可检索片段）",
                library_id=library,
            )
        if self.asset_store is None:
            return self._fail(
                name, raw, digest, ext, content_type, "asset_store_missing",
                "原件存储未装配（需要本地资产目录）",
                library_id=library,
            )

        try:
            asset_id = self.asset_store.save(raw, ext, source=source)
        except Exception as exc:  # noqa: BLE001 — 本地文件失败登记可见错误
            return self._fail(
                name, raw, digest, ext, content_type, "storage_failed",
                f"原件存储失败：{exc.__class__.__name__}",
                library_id=library,
            )

        doc_id = self._doc_id(digest, library)
        try:
            inserted = self._persist_ready(
                doc_id, name, content_type, ext, len(raw), digest, asset_id,
                text, chunks, doc.title, source, library,
            )
        except Exception as exc:  # noqa: BLE001 — PG 失败补偿原件，且不落 ready
            try:
                if not self._asset_referenced(asset_id):
                    self.asset_store.delete(asset_id)
            except Exception as cleanup:  # noqa: BLE001 — 补偿失败只留日志
                logger.warning(
                    "知识原件补偿删除失败（{}）：{}",
                    cleanup.__class__.__name__, asset_id,
                )
            return self._fail(
                name, raw, digest, ext, content_type, "pg_failed",
                f"文档元数据写入失败：{exc.__class__.__name__}",
                library_id=library,
            )

        if not inserted:
            existing = self._existing_by_sha(digest, library)
            if existing is not None:
                detail = self.get(existing["doc_id"]) or {}
                return {
                    "status": "ready",
                    "duplicate": True,
                    "doc_id": existing["doc_id"],
                    "filename": existing["filename"],
                    "chunk_count": int(detail.get("chunk_count") or 0),
                    "sha256": digest,
                    "asset_id": existing.get("asset_id"),
                    "library_id": library,
                }
            return self._fail(
                name, raw, digest, ext, content_type, "pg_failed",
                "文档元数据写入未返回记录",
                library_id=library,
            )

        self._emit(
            EVENT_DOCUMENT_ADDED,
            library_id=library, doc_id=doc_id, sha256=digest,
            modality="text", source=str(source or "upload"),
            filename=PurePosixPath(str(name).replace("\\", "/")).name or name,
            chunk_count=len(chunks), asset_id=asset_id,
        )
        return {
            "status": "ready",
            "duplicate": False,
            "doc_id": doc_id,
            "filename": name,
            "chunk_count": len(chunks),
            "sha256": digest,
            "asset_id": asset_id,
            "library_id": library,
        }

    def _persist_ready(self, doc_id: str, filename: str, content_type, ext: str,
                       size: int, digest: str, asset_id: str, text: str,
                       chunks: list[str], title: str, source: str,
                       library_id: str) -> bool:
        """单事务写入文档 + 版本 + 全部 chunk；库内 sha 冲突返回 False。"""
        writes = self._writes
        header = DocumentHeader(
            doc_id=doc_id, filename=filename, size=size, sha256=digest,
            library_id=library_id, content_type=content_type, ext=ext,
            asset_id=asset_id,
        )
        with self._connect() as conn:
            with conn.transaction():
                if not writes.insert_upload_document(conn, header):
                    return False
                writes.insert_version(conn, doc_id, 1, text, len(chunks))
                writes.write_chunks(conn, doc_id, 1, [
                    ChunkRow(seq=seq, text=chunk, metadata={
                        "chunk_index": seq,
                        "filename": filename,
                        "title": title,
                        "source": source,
                        "library_id": library_id,
                    })
                    for seq, chunk in enumerate(chunks)
                ])
        return True

    def _invalid(self, filename: str, digest: str, message: str, *,
                 kind: str = "invalid_library",
                 library_id: str | None = None) -> dict:
        """非法库标识等入参失败：不写任何行，只返回结构化失败。"""
        return {
            "status": "failed",
            "duplicate": False,
            "error_kind": kind,
            "error": message,
            "doc_id": "",
            "filename": filename,
            "chunk_count": 0,
            "sha256": digest,
            "asset_id": None,
            "library_id": str(library_id or ""),
        }

    def _fail(self, filename: str, data: bytes, digest: str, ext: str,
              content_type, kind: str, message: str,
              *, library_id: str) -> dict:
        """登记 failed 行（不覆盖同库已 ready 的同 sha 文档）；PG 不可用则仅返回。"""
        doc_id = self._doc_id(digest, library_id)
        try:
            header = DocumentHeader(
                doc_id=doc_id, filename=filename, size=len(data), sha256=digest,
                library_id=library_id, content_type=content_type, ext=ext,
            )
            with self._connect() as conn:
                self._writes.register_failed_document(conn, header, message)
        except Exception as exc:  # noqa: BLE001 — PG 故障时保持结构化失败即可
            logger.warning("知识失败记录落库失败（{}）：{}", exc.__class__.__name__, filename)
        return {
            "status": "failed",
            "duplicate": False,
            "error_kind": kind,
            "error": message,
            "doc_id": doc_id,
            "filename": filename,
            "chunk_count": 0,
            "sha256": digest,
            "asset_id": None,
            "library_id": library_id,
        }

    def _doc_id(self, digest: str, library_id: str) -> str:
        """文档 ID（与图库条目共用 ``document_id`` 同一派生规则）。"""
        return document_id(digest, library_id)

    def _delete_row(self, doc_id: str) -> None:
        with self._connect() as conn:
            self._writes.delete_document_row(conn, doc_id)

    def _has_trash_item(self, doc_id: str) -> bool:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM knowledge_trash_items WHERE doc_id = %s "
                    "AND item_type IN ('document', 'gallery')",
                    (str(doc_id),),
                ).fetchone()
        except Exception:  # noqa: BLE001 — 旧库/测试库没有回收站表按无回收项处理
            return False
        return row is not None

    def _restore_trashed_document(self, doc_id: str) -> dict | None:
        """重新上传撞上最近删除里的同内容资料：把它从回收站恢复出来。

        只服务显式上传路径（自动同步/重建仍受墓碑拦截）。恢复失败返回 None，
        由调用方按结构化失败登记。
        """
        if not self._has_trash_item(doc_id):
            return None
        try:
            from src.knowledge.trash import TrashService, TrashStore
            from src.knowledge.trash.service import trash_root_for

            root = trash_root_for(asset_store=self.asset_store)
            service = TrashService(
                TrashStore(self.dsn, schema=self.schema),
                asset_store=self.asset_store, data_root=root.parent,
                events=getattr(self, "_events", None))
            return service.restore_document(doc_id)
        except Exception as exc:  # noqa: BLE001 — 恢复失败按结构化失败返回
            logger.warning("重新上传时恢复最近删除资料失败（{}）：{!r}", doc_id, exc)
            return None

    def _existing_for_ingest(self, digest: str,
                             library_id: str) -> dict | None:
        """库内查重；PG 不可用时返回结构化失败哨兵（不抛到路由层）。"""
        try:
            return self._existing_by_sha(digest, library_id)
        except Exception as exc:  # noqa: BLE001 — 数据库不可用 = 可见失败
            return {
                "status": "failed",
                "duplicate": False,
                "error_kind": "pg_failed",
                "error": f"文档元数据读取失败：{exc.__class__.__name__}",
                "doc_id": self._doc_id(digest, library_id),
                "filename": "",
                "chunk_count": 0,
                "sha256": digest,
                "asset_id": None,
                "library_id": library_id,
            }

    def _existing_by_sha(self, digest: str,
                         library_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_DOC_COLUMNS} FROM knowledge_documents "
                "WHERE sha256 = %s AND library_id = %s",
                (digest, library_id),
            ).fetchone()
        return _doc_row(row) if row is not None else None

    # ------------------------------------------------------------------ 读面

    def list_documents(self, library_id: str | None = None, *,
                       include_diary: bool = False) -> list[dict]:
        """资料列表（只含 ``mode='document'`` 的上传/设置页文档）。

        ``library_id`` 在场 = 精确过滤该库；缺省 = 全部可展示库。
        内置日记库默认**不列出**（日记只在日记页操作，见
        .agent/docs/notes/design/knowledge-api.md）；``include_diary=True`` 只服务恢复对账
        （计数口径与 A1 前一致）。软删除（``status='deleted'``）的图库条目不出现。
        """
        return self._list_rows(
            library_id=library_id, include_diary=include_diary)

    def page_documents(self, library_id: str | None = None, *,
                       status: str | None = None, query: str | None = None,
                       limit: int = 50, cursor: str | None = None,
                       include_diary: bool = False) -> dict:
        """资料分页：``{items, next_cursor, total, total_bytes, limit}``。

        排序与 ``list_documents`` 一致（``created_at DESC, doc_id``），游标是
        ``(created_at, doc_id)`` 的不透明编码；键集翻页下新增/删除不会造成重复或
        跳项（游标定位的是「上一页最后一条」，不是偏移量）。非法/被手改的游标按
        「从第一页开始」降级（``common.cursor`` 的约定），不抛 5xx。
        ``total`` 与 ``total_bytes`` 都是**过滤后全量口径**，与 `cursor`/`limit`
        无关——搜索、计数与字节合计因此覆盖整个库，而不是只覆盖已加载的页；
        ``total_bytes`` 是同一批文档 ``size`` 之和（空库 0），供客户端显示
        「知识资料占用」而无需拉全量列表。``limit`` 收口到 1..200。
        """
        size = max(1, min(50 if limit is None else int(limit), 200))
        before = decode_cursor(cursor)
        rows = self._list_rows(
            library_id=library_id, include_diary=include_diary, status=status,
            query=query, limit=size + 1, before=before,
        )
        items = rows[:size]
        next_cursor = None
        if len(rows) > size and items:
            last = items[-1]
            next_cursor = encode_cursor(last["created_at"], last["doc_id"])
        total, total_bytes = self._aggregate_rows(
            library_id=library_id, include_diary=include_diary,
            status=status, query=query)
        return {
            "items": items, "next_cursor": next_cursor,
            "total": total, "total_bytes": total_bytes, "limit": size,
        }

    def _filters(self, *, library_id: str | None, include_diary: bool,
                 status: str | None = None,
                 query: str | None = None) -> tuple[list[str], list]:
        """列表与计数共用的过滤条件（单一口径，避免两套 WHERE 漂移）。

        缺省（不传 ``library_id``）只列「普通资料」：内置日记库与图库都不出现。
        显式传 ``library_id`` 才按库查——这是「各自独立、统一归入知识库体系」的
        入口语义；日记仍只读、图库仍以图库条目接口写入。
        墓碑身份（已删除 doc_id）在读面也排除：坏数据/旧备份恢复后的兜底。
        """
        clauses = ["d.mode = 'document'", "d.status <> 'deleted'",
                   "d.library_id <> 'default'",
                   "NOT EXISTS (SELECT 1 FROM knowledge_document_tombstones t "
                   "WHERE t.doc_id = d.doc_id)"]
        params: list = []
        if library_id:
            clauses.append("d.library_id = %s")
            params.append(str(library_id))
        else:
            if not include_diary:
                clauses.append("d.library_id <> %s")
                params.append(DIARY_LIBRARY_ID)
            # 图库条目（modality='image'）不进普通资料列表：图库有自己的条目端点，
            # 与日记「只在日记页操作」同一规则（显式 ?library_id=gallery 才能列出）。
            clauses.append("d.library_id <> 'gallery'")
        if status:
            clauses.append("d.status = %s")
            params.append(str(status))
        text = str(query or "").strip()
        if text:
            clauses.append("(d.filename ILIKE %s OR d.error ILIKE %s)")
            like = f"%{text}%"
            params.extend([like, like])
        return clauses, params

    def _aggregate_rows(self, *, library_id: str | None, include_diary: bool,
                        status: str | None = None,
                        query: str | None = None) -> tuple[int, int]:
        """过滤后的全量条数与原件字节合计（不受游标/limit 影响）。

        ``size`` 在 ``knowledge_documents`` 是 NOT NULL，所以字节合计恒为该批文档
        的真实总和（空库 0），与客户端「对全量列表累加 size」的旧口径一致。
        """
        clauses, params = self._filters(
            library_id=library_id, include_diary=include_diary,
            status=status, query=query)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count(*), COALESCE(SUM(d.size), 0) "
                "FROM knowledge_documents d WHERE " + " AND ".join(clauses),
                tuple(params),
            ).fetchone()
        if not row:
            return 0, 0
        return int(row[0]), int(row[1])

    def _list_rows(self, *, library_id: str | None, include_diary: bool,
                   status: str | None = None, query: str | None = None,
                   limit: int | None = None, before=None) -> list[dict]:
        """列表查询的唯一 SQL 形状（列表与分页共用，避免两套过滤）。"""
        clauses, params = self._filters(
            library_id=library_id, include_diary=include_diary,
            status=status, query=query)
        if before is not None and limit:
            clauses.append("(d.created_at, d.doc_id) < (%s, %s)")
            params.extend([before[0], before[1]])
        where = " AND ".join(clauses)
        tail = " ORDER BY d.created_at DESC, d.doc_id"
        if limit:
            tail += " LIMIT %s"
            params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT d.doc_id, d.filename, d.content_type, d.ext, d.size, d.sha256,
                       d.asset_id, d.status, d.error, d.created_at, d.library_id,
                       d.modality,
                       COALESCE(v.version, 0), COALESCE(v.chunk_count, 0),
                       COALESCE(v.created_at, d.created_at)
                FROM knowledge_documents d
                LEFT JOIN LATERAL (
                    SELECT version, chunk_count, created_at
                    FROM knowledge_document_versions
                    WHERE doc_id = d.doc_id ORDER BY version DESC LIMIT 1
                ) v ON true
                WHERE {where}{tail}
                """,
                tuple(params),
            ).fetchall()
        documents = []
        for row in rows:
            item = _doc_row(row[: len(_DOC_KEYS)])
            item["version"] = int(row[len(_DOC_KEYS)])
            item["chunk_count"] = int(row[len(_DOC_KEYS) + 1])
            # 更新时间 = 最近一次入库版本的时间（版本 1 即上传时间）；只增键。
            item["updated_at"] = _iso(row[len(_DOC_KEYS) + 2])
            documents.append(item)
        return documents

    def _library_tombstoned(self, library_id: str) -> bool:
        """库是否有删除墓碑（删库进回收站后任何自动/显式写入都不得复活）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM knowledge_library_tombstones WHERE library_id = %s",
                (str(library_id),),
            ).fetchone()
        return row is not None

    def get(self, doc_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT d.doc_id, d.filename, d.content_type, d.ext, d.size, d.sha256,
                       d.asset_id, d.status, d.error, d.created_at, d.library_id,
                       d.modality,
                       v.version, v.text, v.chunk_count
                FROM knowledge_documents d
                LEFT JOIN LATERAL (
                    SELECT version, text, chunk_count FROM knowledge_document_versions
                    WHERE doc_id = d.doc_id ORDER BY version DESC LIMIT 1
                ) v ON true
                WHERE d.doc_id = %s
                  AND d.status <> 'deleted'
                  AND d.library_id <> 'default'
                  AND NOT EXISTS (SELECT 1 FROM knowledge_document_tombstones t
                                  WHERE t.doc_id = d.doc_id)
                """,
                (doc_id,),
            ).fetchone()
            if row is None:
                return None
            version = row[len(_DOC_KEYS)]
            text = row[len(_DOC_KEYS) + 1]
            chunk_count = row[len(_DOC_KEYS) + 2]
            chunks = conn.execute(
                "SELECT seq, text, metadata FROM knowledge_chunks "
                "WHERE doc_id = %s AND version = %s ORDER BY seq",
                (doc_id, version or 0),
            ).fetchall() if version else []
        item = _doc_row(row[: len(_DOC_KEYS)])
        item.update(
            version=int(version or 0),
            chunk_count=int(chunk_count or 0),
            summary=_summary(str(text or ""), item["filename"], item["ext"])
            if text else "",
            preview=str(text or "")[:800],
            chunks=[
                {"seq": int(seq), "text": chunk, "metadata": dict(metadata or {})}
                for seq, chunk, metadata in chunks
            ],
        )
        return item

    def iter_chunks(self) -> list[dict]:
        """全部 ready 文档的当前版本 chunk（检索/向量索引的权威读面）。

        只返回 status=ready 的文档与最新版本的 chunk；已删除文档因行删除自然
        缺席。按 doc_id/version/seq 确定性排序。
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT c.doc_id, c.version, c.seq, c.text, c.metadata, d.filename,
                       d.library_id, d.scope
                FROM knowledge_chunks c
                JOIN knowledge_documents d ON d.doc_id = c.doc_id
                JOIN LATERAL (
                    SELECT max(version) AS version
                    FROM knowledge_document_versions v
                    WHERE v.doc_id = c.doc_id
                ) latest ON latest.version = c.version
                WHERE d.status = 'ready' AND d.scope = 'permanent'
                  AND NOT EXISTS (SELECT 1 FROM knowledge_document_tombstones t
                                  WHERE t.doc_id = d.doc_id)
                ORDER BY c.doc_id, c.version, c.seq
                """
            ).fetchall()
        return [
            {
                "doc_id": str(doc_id),
                "version": int(version),
                "seq": int(seq),
                "text": str(text),
                "metadata": {
                    **dict(metadata or {}),
                    "scope": "permanent",
                    "library_id": str(library_id or ""),
                },
                "filename": str(filename or ""),
                "library_id": str(library_id or ""),
            }
            for doc_id, version, seq, text, metadata, filename, library_id, _scope in rows
        ]

    # ------------------------------------------------------------------ 知识库授权读面

    def permanent_library_ids(self) -> list[str]:
        """ready 且 scope='permanent' 的文档出现过的 library_id（库目录并集来源之一）。

        与 ``iter_chunks`` 同一过滤条件（status='ready' AND scope='permanent'）；
        单时间线下历史会话临时资料已由迁移 021 并入普通长期资料。
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT library_id FROM knowledge_documents "
                "WHERE status = 'ready' AND scope = 'permanent' "
                "AND library_id <> 'default' AND btrim(library_id) <> '' "
                "AND NOT EXISTS (SELECT 1 FROM knowledge_document_tombstones t "
                "                WHERE t.doc_id = knowledge_documents.doc_id)"
            ).fetchall()
        out: set[str] = set()
        for row in rows:
            key = str(row[0] or "").strip()
            if key and key != DEFAULT_LIBRARY_ID:
                out.add(key)
        return sorted(out)

    def read_window(self, doc_id: str, seq: int, *, direction: str = "around",
                    count: int = 3) -> dict | None:
        """``knowledge_read`` 后端：当前版本里以 seq 为锚点的相邻 chunk 窗口。

        只读 ``scope='permanent'`` 且 ``status='ready'`` 的文档；不存在、非法
        direction/count 或锚点 seq 不在当前版本范围内 → None（调用方按"没有找到
        这份资料"降级，不编造窗口）。当前版本 = ``knowledge_document_versions``
        的 max(version)（与 ``iter_chunks`` 同一口径）。

        返回 ``{doc_id, filename, library_id, scope, status, version,
        chunk_count, chunks: [{seq, text}], has_more_before, has_more_after}``；
        ``chunks`` 按 seq 升序，窗口范围由 direction 决定：
        - ``before``：锚点之前至多 count 条（不含锚点）；
        - ``after``：锚点之后至多 count 条（不含锚点）；
        - ``around``：以锚点为中心，前后各取一半（含锚点），共至多 count 条。
        """
        if direction not in ("before", "after", "around"):
            return None
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            return None
        with self._connect() as conn:
            doc_row = conn.execute(
                "SELECT doc_id, filename, library_id, scope, status "
                "FROM knowledge_documents "
                "WHERE doc_id = %s AND status = 'ready' AND scope = 'permanent' "
                "AND library_id <> 'default' "
                "AND NOT EXISTS (SELECT 1 FROM knowledge_document_tombstones t "
                "                WHERE t.doc_id = knowledge_documents.doc_id)",
                (doc_id,),
            ).fetchone()
            if doc_row is None:
                return None
            version_row = conn.execute(
                "SELECT max(version) FROM knowledge_document_versions WHERE doc_id = %s",
                (doc_id,),
            ).fetchone()
            version = version_row[0] if version_row else None
            if not version:
                return None
            chunk_count_row = conn.execute(
                "SELECT count(*) FROM knowledge_chunks WHERE doc_id = %s AND version = %s",
                (doc_id, version),
            ).fetchone()
            chunk_count = int(chunk_count_row[0]) if chunk_count_row else 0
            anchor_row = conn.execute(
                "SELECT 1 FROM knowledge_chunks WHERE doc_id = %s AND version = %s AND seq = %s",
                (doc_id, version, seq),
            ).fetchone()
            if anchor_row is None:
                return None
            if direction == "before":
                lo, hi = max(0, seq - count), seq - 1
            elif direction == "after":
                lo, hi = seq + 1, seq + count
            else:
                half = count // 2
                lo, hi = seq - half, seq + (count - 1 - half)
            lo = max(0, lo)
            rows = conn.execute(
                "SELECT seq, text FROM knowledge_chunks "
                "WHERE doc_id = %s AND version = %s AND seq BETWEEN %s AND %s "
                "ORDER BY seq",
                (doc_id, version, lo, hi),
            ).fetchall()
        chunks = [{"seq": int(row_seq), "text": str(text)} for row_seq, text in rows]
        return {
            "doc_id": str(doc_row[0]),
            "filename": str(doc_row[1] or ""),
            "library_id": str(doc_row[2] or ""),
            "scope": str(doc_row[3] or "permanent"),
            "status": str(doc_row[4] or "ready"),
            "version": int(version),
            "chunk_count": chunk_count,
            "chunks": chunks,
            "has_more_before": bool(chunks) and chunks[0]["seq"] > 0,
            "has_more_after": bool(chunks) and chunks[-1]["seq"] < chunk_count - 1,
        }

    # ------------------------------------------------------------------ 删除

    def tombstone_stats(self) -> dict:
        """删除墓碑统计（备份/恢复对账用）：文档墓碑、库墓碑、复活嫌疑数。

        ``resurrected`` = 同时存在删除墓碑、文档行状态却不是 ``deleted`` 的 doc_id 数
        （在回收站里的文档状态为 deleted，是合法的）；正常应为 0，大于 0 说明读面
        之外有旧路径/旧备份把已删内容写回来了，恢复对账应失败。
        """
        with self._connect() as conn:
            documents = conn.execute(
                "SELECT count(*) FROM knowledge_document_tombstones").fetchone()[0]
            libraries = conn.execute(
                "SELECT count(*) FROM knowledge_library_tombstones").fetchone()[0]
            # 回收站里的文档（status='deleted' + 墓碑 + 回收条目）是合法的；
            # 复活嫌疑 = 有墓碑却以非 deleted 状态出现在文档表里。
            resurrected = conn.execute(
                "SELECT count(*) FROM knowledge_documents d "
                "JOIN knowledge_document_tombstones t ON t.doc_id = d.doc_id "
                "WHERE d.status <> 'deleted'"
            ).fetchone()[0]
        return {
            "documents": int(documents or 0),
            "libraries": int(libraries or 0),
            "resurrected": int(resurrected or 0),
        }

    def legacy_scope_residue(self) -> dict:
        """备份恢复对账：残留的非 permanent 作用域行数（文档/chunk/向量）。

        单时间线迁移 021 后三者都应为 0；旧备份恢复若漏跑数据迁移，这里能发现
        ``scope='session'`` 残留（列表可见但检索/读不可用的半迁移状态）。
        """
        with self._connect() as conn:
            documents = conn.execute(
                "SELECT count(*) FROM knowledge_documents "
                "WHERE scope IS DISTINCT FROM 'permanent'").fetchone()[0]
            chunks = conn.execute(
                "SELECT count(*) FROM knowledge_chunks "
                "WHERE metadata->>'scope' IS NOT NULL "
                "AND metadata->>'scope' <> 'permanent'").fetchone()[0]
            vectors = conn.execute(
                "SELECT count(*) FROM knowledge_chunk_vectors "
                "WHERE metadata->>'scope' IS NOT NULL "
                "AND metadata->>'scope' <> 'permanent'").fetchone()[0]
        return {
            "documents": int(documents or 0),
            "chunks": int(chunks or 0),
            "vectors": int(vectors or 0),
        }

    def delete(self, doc_id: str) -> bool:
        """底层永久删除文档：写墓碑 + 级联版本/chunk/向量 + 原件物理清理。

        用户可见的删除（`DELETE /knowledge/files/{doc_id}`）走统一最近删除
        ``knowledge.trash.TrashService.trash_document``（可恢复，到期/清空才调用
        永久清理）；本方法只作为内部/测试用的不可恢复硬删除原语保留。

        墓碑与行删除同一事务提交，之后自动重建/同步/旧备份恢复对账都不得再把该
        ``doc_id`` 当作 ready 文档；原件按引用计数处理：仍被其他文档/会话事件引用
        则保留，否则调用 ``AssetStore.purge`` 物理删除（活动文件与 trash 副本）。
        内置只读库（日记）仍拒绝删除：日记索引的权威是原文，删索引会被对账重建。
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT asset_id, library_id, sha256, scope FROM knowledge_documents "
                "WHERE doc_id = %s",
                (doc_id,),
            ).fetchone()
            if row is None:
                return False
            if str(row[1] or "") in READONLY_LIBRARY_IDS:
                raise ReadOnlyLibraryError(
                    f"内置库 {row[1]} 在资料面只读（日记条目由日记页管理）：{doc_id}"
                )
            with conn.transaction():
                self._writes.insert_document_tombstones(conn, [{
                    "doc_id": doc_id,
                    "library_id": str(row[1] or ""),
                    "sha256": row[2],
                    "scope": row[3],
                    "reason": "document_deleted",
                }])
                self._writes.delete_documents(conn, [doc_id])
        asset_id = row[0]
        disposition = self._purge_asset(asset_id)
        self._emit(
            EVENT_DOCUMENT_REMOVED,
            library_id=str(row[1] or ""),
            doc_id=doc_id, reason="document_deleted",
            asset_disposition=disposition,
        )
        return True

    def _asset_still_exists(self, asset_id: str) -> bool:
        """资产清理返回 False 后判断原件是否还在（判断不了按仍在处理，不谎称已删）。"""
        finder = getattr(self.asset_store, "find", None)
        if not callable(finder):
            return True
        try:
            return finder(asset_id) is not None
        except Exception:  # noqa: BLE001 — 查询失败按未确认删除处理
            return True

    def _purge_asset(self, asset_id: str | None) -> str:
        """删除不再被引用的原件（物理删除；失败只留日志，不反转已提交的删除）。

        返回处置结果（事件 ``asset_disposition``）：purged / trashed / kept /
        failed / none。以 AssetStore.purge/delete 的实际返回值判定：返回 False 时
        再确认原件是否仍存在——不存在记 ``none``（无需删除），仍存在记 ``failed``。
        """
        if not asset_id or self.asset_store is None:
            return "none"
        try:
            # 同一原件可被多个逻辑库的同内容文档/会话事件共享：仍被引用则保留。
            if self._asset_referenced(asset_id):
                logger.info("知识原件仍被其他文档或事件引用，保留：{}", asset_id)
                return "kept"
            purge = getattr(self.asset_store, "purge", None)
            if callable(purge):
                removed = bool(purge(asset_id))
                if removed:
                    return "purged"
                return "failed" if self._asset_still_exists(asset_id) else "none"
            # 旧资产存储只有 delete（移入 trash），保持兼容
            removed = bool(self.asset_store.delete(asset_id))
            if removed:
                return "trashed"
            return "failed" if self._asset_still_exists(asset_id) else "none"
        except Exception as exc:  # noqa: BLE001 — DB 已失效语料，原件清理留日志
            logger.warning("知识原件删除失败（{}）：{}", exc.__class__.__name__, asset_id)
            return "failed"

    def asset_referenced(self, asset_id: str) -> bool:
        """原件是否仍被知识文档或对话事件引用（图库清空/回收前判定）。"""
        return self._asset_referenced(asset_id)

    def _asset_referenced(self, asset_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM knowledge_documents WHERE asset_id = %s LIMIT 1",
                (asset_id,),
            ).fetchone()
            if row is not None:
                return True
            # 聊天/工具事件也可能引用同一 ast_ ID。不能仅凭知识文档已删除就
            # 把原件移入 trash；payload JSONB 的资产数组做最小存在性检查。
            event = conn.execute(
                "SELECT 1 FROM events WHERE payload->'assets' ? %s LIMIT 1",
                (asset_id,),
            ).fetchone()
        return event is not None
