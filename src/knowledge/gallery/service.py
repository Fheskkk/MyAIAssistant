"""knowledge/gallery/service.py ——图库条目的业务面（A9a）。

我是：图片进图库（caption 作为正文 → 切块 → 文档 + 侧表）、备注/相册/标签编辑、
文本检索、存储占用、相册与标签 CRUD；最近删除（删除/列表/恢复/清空）委托给
统一回收站 ``knowledge.trash.TrashService``（与普通资料、自建库共用一套机制）。
我不是：caption 生成（vision 在 adapters）、库类型与删除保护（`catalog.service`）、
检索器（`knowledge.retrieve_pg`）。

产品默认：
- 一张图**只属于一个相册**，标签多对多；删相册只把图放回「未整理」；
- 删除照片进统一「最近删除」，原件挪进 ``data/knowledge_trash/gallery/``，
  保留期由 ``knowledge.trash.retention_days`` 配置；到期或清空才真正删文档、
  向量与原件并释放空间。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from loguru import logger

from src.common.cursor import decode_cursor, encode_cursor
from src.common.library import DIARY_LIBRARY_ID
from src.knowledge.chunking import chunk_doc
from src.knowledge.config import TRASH_RETENTION_DAYS
from src.knowledge.documents import document_id
from src.knowledge.gallery.store import (
    MATCH_RANK_BY_FIELD,
    NO_CAPTION_PLACEHOLDER,
    GalleryStore,
    new_id,
    normalize_names,
)
from src.knowledge.gallery.thumbnails import (
    THUMBNAIL_MAX_EDGE,
    ThumbnailCache,
    ThumbnailRenderer,
)
from src.knowledge.lifecycle_events import (
    EVENT_DOCUMENT_ADDED,
    EVENT_DOCUMENT_REMOVED,
)
from src.knowledge.trash import TrashError
from src.knowledge.writes import ChunkRow, DocumentHeader, KnowledgeWrites
from src.storage.file_parser import ParsedDoc

_IMAGE_LIBRARY_TYPES = ("image", "mixed")


class GalleryError(Exception):
    """图库业务错误：``code`` 稳定，``status`` 是 HTTP 状态码。"""

    def __init__(self, code: str, status: int = 400, detail: str = "", **extra) -> None:
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail
        self.extra = extra


def _parse_iso(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


class GalleryService:
    """图库业务面（鸭子面注入：库服务、文档写面、资产存储、重建钩子、回收站）。"""

    def __init__(self, store: GalleryStore, library_service, *, writes=None,
                 asset_store=None, reindex=None, trash_service=None,
                 asset_referenced=None,
                 retention_days: int = TRASH_RETENTION_DAYS, events=None,
                 thumbnail_cache: ThumbnailCache | None = None,
                 thumbnail_max_edge: int = THUMBNAIL_MAX_EDGE) -> None:
        self._store = store
        self._libraries = library_service
        self._writes = writes if writes is not None else KnowledgeWrites(
            store.dsn, schema=store.schema)
        self._asset_store = asset_store
        self._reindex = reindex
        self._trash = trash_service
        self._asset_referenced = asset_referenced
        self._retention_days = int(retention_days)
        self._events = events
        if thumbnail_cache is None and asset_store is not None:
            data_root = getattr(asset_store, "root", None)
            if data_root is not None:
                thumbnail_cache = ThumbnailCache(
                    Path(data_root) / "thumbnails", max_edge=thumbnail_max_edge)
        self._thumbnails = ThumbnailRenderer(
            thumbnail_cache, max_edge=thumbnail_max_edge)

    def _emit(self, event_type: str, **payload) -> bool:
        """生命周期事件落账（尽力：失败只记日志，不反转已提交的图库操作）。"""
        if self._events is None:
            return False
        try:
            emitter = getattr(self._events, "emit", self._events)
            if not callable(emitter):
                return False
            return bool(emitter(event_type, **payload))
        except Exception as exc:  # noqa: BLE001 — 事件不拖垮业务
            logger.warning("图库生命周期事件发射失败（{}）：{!r}",
                           event_type, exc.__class__.__name__)
            return False

    def _emit_batch(self, items: list[tuple[str, dict]]) -> bool:
        if not items or self._events is None:
            return False
        try:
            batch = getattr(self._events, "emit_batch", None)
            if callable(batch):
                return bool(batch(items))
            emitter = getattr(self._events, "emit", self._events)
            if not callable(emitter):
                return False
            ok = True
            for event_type, payload in items:
                ok = bool(emitter(event_type, **payload)) and ok
            return ok
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库生命周期事件批量发射失败：{!r}", exc.__class__.__name__)
            return False

    # ------------------------------------------------------------- 库判定

    def _row(self, library_id: str) -> dict:
        row = self._libraries.require_library(library_id)
        key = str(row.get("library_id") or "")
        if key == DIARY_LIBRARY_ID:
            raise GalleryError("library_readonly", 403, "内置日记库只由日记页管理")
        if str(row.get("type") or "text") not in _IMAGE_LIBRARY_TYPES:
            raise GalleryError(
                "library_type_mismatch", 400,
                f"知识库 {key} 是文本库，不接受图片条目（请用文本资料接口）")
        return row

    # ------------------------------------------------------------- 入库

    def restore_trashed_image(self, library_id: str, data: bytes) -> dict | None:
        """上传转写前的重传恢复：同库同 sha 在最近删除里时先恢复，返回已恢复的图库条目。"""
        row = self._row(library_id)
        key = str(row["library_id"])
        payload = bytes(data or b"")
        if not payload:
            return None
        return self._restore_trashed_by_sha(key, hashlib.sha256(payload).hexdigest())

    def _restore_trashed_by_sha(self, key: str, digest: str) -> dict | None:
        """把最近删除里的同库同内容文档恢复出来（与文本资料重传同一流程）。

        无对应记录 / 状态正常 / 已过期被物理清理：返回 None，交正常入库继续。
        恢复后带图库条目行：返回该条目（保留原标题/备注/相册/标签，不重写正文）。
        恢复后仍是普通文档行（原非图库条目）：返回 None，交后续只补图库侧表。
        """
        finder = getattr(self._store, "find_doc_by_sha", None)
        if not callable(finder):
            return None
        doc = finder(key, digest)
        if not doc or str(doc.get("status") or "") != "deleted":
            return None
        doc_id = str(doc["doc_id"])
        trash = self._require_trash()
        try:
            trash.restore_document(doc_id, expected_library_id=key)
        except Exception as exc:  # noqa: BLE001 — 区分到期已清理与真恢复失败
            if finder(key, digest) is None:
                logger.info(
                    "图库重传命中的最近删除条目已到期清理（{}，库 {}），按新文件继续入库",
                    doc_id, key)
                return None
            logger.warning(
                "图库重传恢复最近删除条目失败（{}，库 {}）：{!r}", doc_id, key, exc)
            raise GalleryError(
                "storage_failed", 503,
                "这份图片在最近删除里，恢复原件失败；请稍后重试") from exc
        try:
            return self.get_item(key, doc_id)
        except GalleryError:
            return None

    def ingest_image(self, library_id: str, filename: str, data: bytes, ext: str,
                     caption: str, *, title: str | None = None, note: str = "",
                     album_id: str | None = None, tags=None,
                     width: int | None = None, height: int | None = None,
                     source: str = "upload") -> dict:
        """上传图片入图库：原件落资产目录（不复制字节到 PG），caption 当正文（可空后补）。

        同库同内容在最近删除里时先自动恢复（返回原条目 + ``duplicate=True``）；
        当前已在图库才报 409 ``item_exists``。
        """
        row = self._row(library_id)
        key = str(row["library_id"])
        payload = bytes(data or b"")
        if not payload:
            raise GalleryError("empty_file", 400, "图片内容为空")
        if self._asset_store is None:
            raise GalleryError("asset_store_missing", 503, "资产存储未装配")
        restored = self._restore_trashed_by_sha(
            key, hashlib.sha256(payload).hexdigest())
        if restored is not None:
            return {**restored, "duplicate": True}
        try:
            asset_id = self._asset_store.save(payload, ext, source="gallery")
        except Exception as exc:  # noqa: BLE001 — 本地文件失败带说明
            raise GalleryError(
                "storage_failed", 503, f"原件存储失败：{exc.__class__.__name__}") from exc
        item = self._persist_image(
            key, filename, payload, ext, caption, asset_id=asset_id,
            title=title, note=note, album_id=album_id, tags=tags,
            width=width, height=height, source=source,
        )
        return {**item, "duplicate": False}

    def reference_asset(self, library_id: str, asset_id: str, data: bytes, ext: str,
                        caption: str, *, title: str | None = None, note: str = "",
                        album_id: str | None = None, tags=None,
                        width: int | None = None, height: int | None = None,
                        source: str = "chat_favorite") -> dict:
        """引用已有资产（对话「收藏到图库」）：只建引用，不复制字节；重传恢复同上传。"""
        row = self._row(library_id)
        key = str(row["library_id"])
        asset = str(asset_id or "").strip()
        if not asset:
            raise GalleryError("invalid_asset", 400, "asset_id 不能为空")
        if self._asset_store is None:
            raise GalleryError("asset_store_missing", 503, "资产存储未装配")
        if self._asset_store.find(asset) is None:
            raise GalleryError("asset_not_found", 404, f"资产不存在：{asset}")
        payload = bytes(data or b"")
        restored = (
            self._restore_trashed_by_sha(key, hashlib.sha256(payload).hexdigest())
            if payload else None
        )
        if restored is not None:
            return {**restored, "duplicate": True}
        filename = str(title or "").strip() or f"{asset}.{ext}"
        item = self._persist_image(
            key, filename, payload, ext, caption, asset_id=asset,
            title=title, note=note, album_id=album_id, tags=tags,
            width=width, height=height, source=source,
        )
        return {**item, "duplicate": False}

    def _persist_image(self, library_id: str, filename: str, data: bytes, ext: str,
                       caption: str, *, asset_id: str, title: str | None, note: str,
                       album_id: str | None, tags, width: int | None,
                       height: int | None, source: str) -> dict:
        # 解耦口径：原件与条目先落库；没有画面描述时用占位正文保结构完整，
        # 由读面映射为 caption_preview="" + caption_pending=True，事后可补生成。
        text = str(caption or "").strip() or NO_CAPTION_PLACEHOLDER
        if album_id:
            if self._store.get_album(library_id, album_id) is None:
                raise GalleryError("invalid_album", 400, f"相册不存在：{album_id}")
        tag_rows = self._store.resolve_tags(library_id, normalize_names(tags))
        tag_ids = [row["tag_id"] for row in tag_rows]

        digest = hashlib.sha256(data).hexdigest()
        doc_id = document_id(digest, library_id)
        name = str(filename or "").strip() or "未命名图片"
        stem = str(title or "").strip() or name.rsplit(".", 1)[0] or "未命名图片"
        parsed = ParsedDoc(text=text, title=stem, sections=[(stem, text)])
        chunks = chunk_doc(parsed) or [text]

        header = DocumentHeader(
            doc_id=doc_id, filename=name, size=len(data), sha256=digest,
            library_id=library_id, content_type=None, ext=ext, asset_id=asset_id,
        )
        try:
            with self._store._connect() as conn:  # noqa: SLF001 — 同包内的连接面
                with conn.transaction():
                    inserted = self._writes.insert_upload_document(conn, header)
                    if not inserted:
                        existing = self._store.get_item(library_id, doc_id)
                        if existing is not None:
                            raise GalleryError(
                                "item_exists", 409,
                                "这张图已在图库里（同库相同文件只收一次）",
                                doc_id=doc_id)
                        # 同内容文档已在该库但不是图库条目（早期上传/直接建的行）：
                        # 复用正文与切片，只补图库侧表，不重写版本（避免主键冲突）。
                    self._writes.set_modality(conn, doc_id, "image")
                    if inserted:
                        self._writes.insert_version(conn, doc_id, 1, text, len(chunks))
                        self._writes.write_chunks(conn, doc_id, 1, [
                            ChunkRow(seq=seq, text=chunk, metadata={
                                "chunk_index": seq,
                                "filename": name,
                                "title": stem,
                                "source": "gallery",
                                "modality": "image",
                                "library_id": library_id,
                                "asset_id": asset_id,
                            })
                            for seq, chunk in enumerate(chunks)
                        ])
                    self._store.insert_item(
                        conn, doc_id=doc_id, library_id=library_id,
                        asset_id=asset_id, title=stem, note=str(note or ""),
                        width=width, height=height, source=source,
                        album_id=album_id,
                    )
                    self._store.set_item_tags(conn, doc_id, tag_ids)
        except GalleryError:
            raise
        except Exception as exc:  # noqa: BLE001 — 唯一冲突 = 409，其余 = 503
            if exc.__class__.__name__ in ("UniqueViolation", "UniqueViolationError"):
                raise GalleryError(
                    "item_exists", 409,
                    "这张图已在图库里（同库相同文件只收一次）", doc_id=doc_id) from exc
            logger.warning("图库条目入库失败（{}）：{!r}", library_id, exc)
            raise GalleryError(
                "pg_failed", 503, f"图库条目写入失败：{exc.__class__.__name__}") from exc
        self._emit(
            EVENT_DOCUMENT_ADDED,
            library_id=library_id, doc_id=doc_id, sha256=digest,
            modality="image", source="gallery",
            filename=PurePosixPath(str(name).replace("\\", "/")).name or name,
            chunk_count=len(chunks), asset_id=asset_id,
        )
        self._trigger_reindex(library_id)
        logger.info("图库条目已入库：{}（库 {}，{} 片）", doc_id, library_id, len(chunks))
        return self.get_item(library_id, doc_id)

    def _trigger_reindex(self, library_id: str) -> None:
        """入库后补嵌（尽力；失败只告警，索引状态会显示 partial 并可重建）。"""
        if self._reindex is None:
            return
        try:
            self._reindex(library_id)
        except Exception as exc:  # noqa: BLE001 — 补嵌失败不影响入库
            logger.warning("图库条目补嵌失败（{}）：{!r}", library_id, exc)

    # ------------------------------------------------------------- 读面

    def list_items(self, library_id: str, *, album_id: str | None = None,
                   unfiled: bool = False, tag: str | None = None,
                   query: str | None = None, limit: int = 50,
                   cursor: str | None = None) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        album = _album_filter(album_id, unfiled)
        size = max(1, min(int(limit or 50), 200))
        items = self._store.list_items(
            key, album_id=album, unfiled=bool(unfiled), tag=tag, query=query,
            limit=size + 1, before=decode_cursor(cursor),
        )
        page = items[:size]
        next_cursor = None
        if len(items) > size and page:
            next_cursor = encode_cursor(page[-1]["created_at"], page[-1]["doc_id"])
        return {"items": page, "next_cursor": next_cursor, "count": len(page)}

    def get_item(self, library_id: str, doc_id: str) -> dict:
        row = self._row(library_id)
        item = self._store.get_item(str(row["library_id"]), doc_id)
        if item is None:
            raise GalleryError("item_not_found", 404, f"图库条目不存在：{doc_id}")
        return item

    def thumbnail_image(self, library_id: str, doc_id: str) -> tuple[bytes, str]:
        """条目缩略图字节 ``(图片字节, media_type)``；损坏/不支持格式回退原图字节。"""
        item = self.get_item(library_id, doc_id)
        asset_id = str(item.get("asset_id") or "")
        if not asset_id:
            raise GalleryError("item_not_found", 404, f"条目没有关联原件：{doc_id}")
        if self._asset_store is None:
            raise GalleryError("asset_store_missing", 503, "资产存储未装配")
        loaded = self._asset_store.load(asset_id)
        if loaded is None:
            raise GalleryError("asset_not_found", 404, f"资产不存在：{asset_id}")
        data, ext = loaded
        return self._thumbnails.render(data, ext)

    def search(self, library_id: str, query: str, *, limit: int = 20,
               cursor: str | None = None, album_id: str | None = None,
               tag: str | None = None, unfiled: bool = False) -> dict:
        """文本检索（按相关度排序、游标分页）：备注 / 标题 / 文件名 / 标签 / 画面描述。"""
        text = str(query or "").strip()
        if not text:
            raise GalleryError("invalid_query", 400, "搜索关键词不能为空")
        row = self._row(library_id)
        key = str(row["library_id"])
        album = _album_filter(album_id, unfiled)
        size = max(1, min(int(limit or 20), 100))
        items, total = self._store.search_items(
            key, text, album_id=album, unfiled=bool(unfiled), tag=tag,
            limit=size + 1, before=_decode_search_cursor(cursor),
        )
        page = items[:size]
        next_cursor = None
        if len(items) > size and page:
            last = page[-1]
            rank = MATCH_RANK_BY_FIELD.get(str(last.get("match") or ""), 5)
            next_cursor = _encode_search_cursor(
                rank, last.get("created_at"), str(last.get("doc_id") or ""))
        return {
            "query": text,
            "items": page,
            "count": len(page),
            "total": total,
            "next_cursor": next_cursor,
        }

    def storage(self, library_id: str) -> dict:
        row = self._row(library_id)
        return self._store.storage(str(row["library_id"]))

    # ------------------------------------------------------------- 编辑

    def update_item(self, library_id: str, doc_id: str, payload: dict) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        current = self._store.get_item(key, doc_id)
        if current is None:
            raise GalleryError("item_not_found", 404, f"图库条目不存在：{doc_id}")
        fields: dict = {}
        if "title" in payload:
            title = str(payload.get("title") or "").strip()
            fields["title"] = title[:200]
        if "note" in payload:
            note = str(payload.get("note") or "").strip()
            if len(note) > 2000:
                raise GalleryError("invalid_note", 400, "备注最多 2000 个字符")
            fields["note"] = note
        if "album_id" in payload:
            album = payload.get("album_id")
            album = str(album).strip() if album not in (None, "") else None
            if album is not None and self._store.get_album(key, album) is None:
                raise GalleryError("invalid_album", 400, f"相册不存在：{album}")
            fields["album_id"] = album
        tags = None
        if "tags" in payload:
            tags = self._store.resolve_tags(key, normalize_names(payload.get("tags")))
        try:
            with self._store._connect() as conn:  # noqa: SLF001
                with conn.transaction():
                    if fields:
                        self._store.update_item(key, doc_id, fields)
                    if tags is not None:
                        self._store.set_item_tags(
                            conn, doc_id, [tag["tag_id"] for tag in tags])
        except GalleryError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise GalleryError(
                "pg_failed", 503, f"图库条目更新失败：{exc.__class__.__name__}") from exc
        return self.get_item(key, doc_id)

    def set_caption(self, library_id: str, doc_id: str, caption: str) -> dict:
        """补写画面描述正文：追加新版本 → 重写切片 → 清旧向量（同事务）→ 触发补嵌。

        与日记正文更新同一套版本机制（检索按最新 version 取切片）；title/note/相册/
        标签均保持原值不动。空描述或占位符拒绝写入（调用方补生成面已先校验）。
        """
        row = self._row(library_id)
        key = str(row["library_id"])
        current = self._store.get_item(key, doc_id)
        if current is None:
            raise GalleryError("item_not_found", 404, f"图库条目不存在：{doc_id}")
        text = str(caption or "").strip()
        if not text or text == NO_CAPTION_PLACEHOLDER:
            raise GalleryError("caption_empty", 422, "画面描述为空，未写入")
        stem = str(current.get("title") or "").strip() or "未命名图片"
        name = str(current.get("filename") or "未命名图片")
        parsed = ParsedDoc(text=text, title=stem, sections=[(stem, text)])
        chunks = chunk_doc(parsed) or [text]
        doc_key = str(current["doc_id"])
        try:
            with self._store._connect() as conn:  # noqa: SLF001 — 同包内的连接面
                with conn.transaction():
                    new_version = self._writes.append_version(
                        conn, doc_key, text, len(chunks))
                    self._writes.write_chunks(conn, doc_key, new_version, [
                        ChunkRow(seq=seq, text=chunk, metadata={
                            "chunk_index": seq,
                            "filename": name,
                            "title": stem,
                            "source": "gallery",
                            "modality": "image",
                            "library_id": key,
                            "asset_id": current.get("asset_id"),
                        })
                        for seq, chunk in enumerate(chunks)
                    ])
                    self._writes.delete_vectors(conn, doc_key)
        except GalleryError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库画面描述写入失败（{}）：{!r}", doc_key, exc)
            raise GalleryError(
                "pg_failed", 503, f"画面描述写入失败：{exc.__class__.__name__}") from exc
        self._trigger_reindex(key)
        return self.get_item(key, doc_key)

    def _require_trash(self):
        if self._trash is None:
            raise GalleryError("unavailable", 503, "知识回收站未装配")
        return self._trash

    def _trash_emits_events(self) -> bool:
        """回收站服务是否已在内部落账生命周期事件（是则本层不重复发）。"""
        return bool(getattr(self._trash, "emits_lifecycle_events", False))

    @staticmethod
    def _translate(exc: TrashError) -> GalleryError:
        code = "item_not_found" if exc.code == "document_not_found" else exc.code
        status = 404 if code == "item_not_found" else exc.status
        return GalleryError(code, status, exc.detail or code, **exc.extra)

    def delete_item(self, library_id: str, doc_id: str) -> dict:
        """进统一最近删除（原件挪进 data/knowledge_trash/<库>/，写墓碑、摘向量）。"""
        row = self._row(library_id)
        key = str(row["library_id"])
        trash = self._require_trash()
        try:
            result = trash.trash_document(
                doc_id, expected_library_id=key, expected_item_type="gallery")
        except TrashError as exc:
            raise self._translate(exc) from exc
        if not self._trash_emits_events() and self._events is not None:
            item: dict = {}
            try:
                item = self._store.get_item(key, doc_id, include_deleted=True) or {}
            except Exception:  # noqa: BLE001 — 事件字段读取失败按无原件处理
                item = {}
            self._emit(
                EVENT_DOCUMENT_REMOVED,
                library_id=key, doc_id=doc_id, reason="gallery_trashed",
                asset_disposition="trashed" if item.get("asset_id") else "none",
            )
        return result

    def batch(self, library_id: str, payload: dict) -> dict:
        """批量操作：删除/恢复/加标签/去标签/改相册（部分失败逐条报告）。"""
        row = self._row(library_id)
        key = str(row["library_id"])
        action = str(payload.get("action") or "").strip()
        if action not in ("delete", "restore", "add_tags", "remove_tags", "set_album"):
            raise GalleryError(
                "invalid_action", 400,
                "action 只能是 delete / restore / add_tags / remove_tags / set_album")
        raw_ids = payload.get("doc_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise GalleryError("invalid_doc_ids", 400, "doc_ids 必须是非空数组")
        doc_ids = [str(item).strip() for item in raw_ids if str(item).strip()]
        if not doc_ids or len(doc_ids) > 200:
            raise GalleryError("invalid_doc_ids", 400, "一次最多处理 200 个条目")
        album_id = payload.get("album_id")
        album_id = str(album_id).strip() if album_id not in (None, "") else None
        if action == "set_album" and album_id and self._store.get_album(key, album_id) is None:
            raise GalleryError("invalid_album", 400, f"相册不存在：{album_id}")
        tag_rows = []
        if action in ("add_tags", "remove_tags"):
            tag_rows = self._store.resolve_tags(key, normalize_names(payload.get("tags")))
            if not tag_rows:
                raise GalleryError("invalid_tags", 400, "tags 不能为空")
        succeeded = 0
        failed: list[dict] = []
        for doc_id in doc_ids:
            try:
                if action == "delete":
                    self.delete_item(key, doc_id)
                elif action == "restore":
                    self.restore(key, doc_id)
                elif action == "set_album":
                    self.update_item(key, doc_id, {"album_id": album_id})
                else:
                    current = self._store.get_item(key, doc_id)
                    if current is None:
                        raise GalleryError("item_not_found", 404, "条目不存在")
                    names = {tag["name"] for tag in (current.get("tags") or [])}
                    add = {tag["name"] for tag in tag_rows}
                    wanted = names | add if action == "add_tags" else names - add
                    self.update_item(key, doc_id, {"tags": sorted(wanted)})
                succeeded += 1
            except GalleryError as exc:
                failed.append({"doc_id": doc_id, "error": exc.code})
            except Exception as exc:  # noqa: BLE001 — 单条失败不拖垮整批
                failed.append({"doc_id": doc_id, "error": exc.__class__.__name__})
        return {
            "action": action,
            "requested": len(doc_ids),
            "succeeded": succeeded,
            "failed": failed,
        }

    # ------------------------------------------------------------- 最近删除（统一回收站）

    def trash(self, library_id: str, *, limit: int = 50,
              cursor: str | None = None) -> dict:
        """图库最近删除列表（统一回收站，进入时惰性清理到期条目）。"""
        row = self._row(library_id)
        key = str(row["library_id"])
        trash = self._require_trash()
        page = trash.list_items(
            library_id=key, limit=limit, cursor=cursor, item_types=("gallery",))
        items: list[dict] = []
        for entry in page.get("items") or []:
            doc_id = entry.get("doc_id")
            base = (
                self._store.get_item(key, doc_id, include_deleted=True)
                if doc_id else None)
            if base is None:
                asset_id = entry.get("asset_id")
                base = {
                    "doc_id": doc_id, "library_id": key, "asset_id": asset_id,
                    "filename": entry.get("filename"), "size": entry.get("size"),
                    "modality": "image", "status": "deleted", "tags": [],
                    "url": f"/assets/{asset_id}" if asset_id else None,
                }
            item = dict(base)
            item["deleted_at"] = entry.get("deleted_at")
            item["expires_at"] = entry.get("expires_at")
            item["days_remaining"] = entry.get("days_remaining")
            item["retention_days"] = entry.get("retention_days")
            item["trash"] = True
            items.append(item)
        return {
            "items": items,
            "next_cursor": page.get("next_cursor"),
            "count": len(items),
            "retention_days": page.get("retention_days", TRASH_RETENTION_DAYS),
            "purged_expired": int(page.get("purged_expired") or 0),
        }

    def restore(self, library_id: str, doc_id: str) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        trash = self._require_trash()
        try:
            trash.restore_document(
                doc_id, expected_library_id=key, expected_item_type="gallery")
        except TrashError as exc:
            raise self._translate(exc) from exc
        item = self.get_item(key, doc_id)
        if not self._trash_emits_events() and self._events is not None:
            info = item or {}
            filename = str(info.get("filename") or info.get("title") or doc_id)
            self._emit(
                EVENT_DOCUMENT_ADDED,
                library_id=key, doc_id=doc_id,
                sha256=str(info.get("sha256") or doc_id),
                modality="image", source="gallery",
                filename=PurePosixPath(filename.replace("\\", "/")).name or filename,
                asset_id=info.get("asset_id"), restored=True,
            )
        return {"restored": True, "item": item}

    def purge_trash(self, library_id: str, *, confirm=None) -> dict:
        """清空图库最近删除：永久删除文档/切片/向量与回收目录原件，释放空间。"""
        row = self._row(library_id)
        key = str(row["library_id"])
        trash = self._require_trash()
        pending: list[dict] = []
        if not self._trash_emits_events() and self._events is not None:
            try:
                page = trash.list_items(
                    library_id=key, limit=200, cursor=None, item_types=("gallery",))
                pending = list(page.get("items") or [])
            except Exception:  # noqa: BLE001 — 事件字段读取失败不反转清空
                pending = []
        try:
            stats = trash.purge_trash(
                confirm=confirm, library_id=key, item_types=("gallery",))
        except TrashError as exc:
            raise self._translate(exc) from exc
        if pending and not self._trash_emits_events() and self._events is not None:
            batch: list[tuple[str, dict]] = []
            for entry in pending:
                doc_id = entry.get("doc_id")
                if not doc_id:
                    continue
                batch.append((EVENT_DOCUMENT_REMOVED, {
                    "library_id": key, "doc_id": str(doc_id),
                    "reason": "trash_purged",
                    "asset_disposition": "purged" if entry.get("asset_id") else "none",
                }))
            self._emit_batch(batch)
        return {
            "purged": int(stats.get("purged") or 0),
            "documents_removed": int(stats.get("documents_removed") or 0),
            "libraries_removed": int(stats.get("libraries_removed") or 0),
            "assets_purged": int(stats.get("assets_purged") or 0),
            "files_removed": int(stats.get("files_removed") or 0),
            "bytes_freed": int(stats.get("bytes_freed") or 0),
            "cleanup_failed": int(stats.get("cleanup_failed") or 0),
        }

    def trash_thumbnail(self, library_id: str, doc_id: str) -> tuple[bytes, str]:
        """最近删除条目预览：从回收目录（或旧数据仍留在资产目录的原件）读字节。"""
        row = self._row(library_id)
        key = str(row["library_id"])
        trash = self._require_trash()
        try:
            result = trash.read_trash_file(
                doc_id, expected_library_id=key, item_types=("gallery",))
        except TrashError as exc:
            raise self._translate(exc) from exc
        if result is None:
            raise GalleryError("item_not_found", 404, f"最近删除里没有该条目：{doc_id}")
        return result

    # ------------------------------------------------------------- 相册/标签

    def list_albums(self, library_id: str) -> dict:
        row = self._row(library_id)
        albums = self._store.list_albums(str(row["library_id"]))
        return {"albums": albums, "count": len(albums)}

    def create_album(self, library_id: str, payload: dict) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        name = _clean(payload.get("name"), field="相册名")
        sort_order = payload.get("sort_order", 0)
        try:
            album = self._store.create_album(
                key, new_id("alb"), name, int(sort_order or 0))
        except Exception as exc:  # noqa: BLE001
            if exc.__class__.__name__ in ("UniqueViolation", "UniqueViolationError"):
                raise GalleryError("album_exists", 409, f"相册已存在：{name}") from exc
            raise GalleryError(
                "pg_failed", 503, f"相册写入失败：{exc.__class__.__name__}") from exc
        return {"album": album}

    def update_album(self, library_id: str, album_id: str, payload: dict) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        fields: dict = {}
        if "name" in payload:
            fields["name"] = _clean(payload.get("name"), field="相册名")
        if "sort_order" in payload:
            fields["sort_order"] = int(payload.get("sort_order") or 0)
        if fields:
            try:
                updated = self._store.update_album(key, album_id, fields)
            except Exception as exc:  # noqa: BLE001
                if exc.__class__.__name__ in ("UniqueViolation", "UniqueViolationError"):
                    raise GalleryError(
                        "album_exists", 409, f"相册已存在：{fields.get('name')}") from exc
                raise GalleryError(
                    "pg_failed", 503, f"相册更新失败：{exc.__class__.__name__}") from exc
            if updated is None:
                raise GalleryError("album_not_found", 404, f"相册不存在：{album_id}")
        album = self._store.get_album(key, album_id)
        if album is None:
            raise GalleryError("album_not_found", 404, f"相册不存在：{album_id}")
        return {"album": album}

    def delete_album(self, library_id: str, album_id: str) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        unfiled = self._store.delete_album(key, album_id)
        if unfiled < 0:
            raise GalleryError("album_not_found", 404, f"相册不存在：{album_id}")
        return {"deleted": True, "album_id": album_id, "items_unfiled": unfiled}

    def list_tags(self, library_id: str) -> dict:
        row = self._row(library_id)
        tags = self._store.list_tags(str(row["library_id"]))
        return {"tags": tags, "count": len(tags)}

    def create_tag(self, library_id: str, payload: dict) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        name = _clean(payload.get("name"), field="标签名")
        try:
            tag = self._store.create_tag(key, new_id("tag"), name)
        except Exception as exc:  # noqa: BLE001
            if exc.__class__.__name__ in ("UniqueViolation", "UniqueViolationError"):
                raise GalleryError("tag_exists", 409, f"标签已存在：{name}") from exc
            raise GalleryError(
                "pg_failed", 503, f"标签写入失败：{exc.__class__.__name__}") from exc
        return {"tag": tag}

    def update_tag(self, library_id: str, tag_id: str, payload: dict) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        name = _clean(payload.get("name"), field="标签名")
        try:
            tag = self._store.rename_tag(key, tag_id, name)
        except Exception as exc:  # noqa: BLE001
            if exc.__class__.__name__ in ("UniqueViolation", "UniqueViolationError"):
                raise GalleryError("tag_exists", 409, f"标签已存在：{name}") from exc
            raise GalleryError(
                "pg_failed", 503, f"标签更新失败：{exc.__class__.__name__}") from exc
        if tag is None:
            raise GalleryError("tag_not_found", 404, f"标签不存在：{tag_id}")
        return {"tag": tag}

    def delete_tag(self, library_id: str, tag_id: str) -> dict:
        row = self._row(library_id)
        key = str(row["library_id"])
        unbound = self._store.delete_tag(key, tag_id)
        if unbound < 0:
            raise GalleryError("tag_not_found", 404, f"标签不存在：{tag_id}")
        return {"deleted": True, "tag_id": tag_id, "items_untagged": unbound}


def _clean(value, *, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise GalleryError("invalid_name", 400, f"{field}不能为空")
    if len(text) > 64:
        raise GalleryError("invalid_name", 400, f"{field}最多 64 个字符")
    return text


def _expires_at(deleted_at, days: int) -> str | None:
    parsed = _parse_iso(deleted_at)
    if parsed is None:
        return None
    return (parsed + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _album_filter(album_id: str | None, unfiled: bool) -> str | None:
    """相册过滤归一：``unfiled`` 与具体相册互斥（未整理 = 不属于任何相册）。"""
    album = str(album_id).strip() if album_id not in (None, "") else None
    if unfiled and album:
        raise GalleryError(
            "invalid_filter", 400,
            "album_id 与 unfiled 不能同时使用（未整理指不属于任何相册）")
    return album


def _encode_search_cursor(rank: int, created_at, doc_id: str) -> str | None:
    """搜索游标 = 排序键 ``(相关度, created_at, doc_id)``（不透明串）。"""
    return encode_cursor(created_at, f"{int(rank)}:{doc_id}")


def _decode_search_cursor(cursor) -> tuple[int, str, str] | None:
    """非法游标返回 ``None``（与列表口径一致：按第一页处理，不抛 5xx）。"""
    decoded = decode_cursor(cursor)
    if decoded is None:
        return None
    ts, right = decoded
    if _parse_iso(ts) is None:
        return None
    rank_text, sep, doc_id = right.partition(":")
    if not sep or not doc_id.strip():
        return None
    if not rank_text.isdigit() or len(rank_text) > 2:
        return None
    rank = int(rank_text)
    if not 1 <= rank <= 5:  # 合法编码只产出 1..5（rank 6 是不可达哨兵，不接受）
        return None
    return rank, ts, doc_id.strip()


__all__ = ["GalleryError", "GalleryService", "TRASH_RETENTION_DAYS"]
