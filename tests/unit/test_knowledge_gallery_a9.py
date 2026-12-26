"""A9a 图库服务：入库、备注/相册/标签、最近删除、清空、检索、存储占用。

只用内存替身：不连接 PostgreSQL（PG 语义在
tests/integration/test_knowledge_libraries_pg.py 覆盖，未配置 DSN 时跳过）。
"""

from __future__ import annotations

import contextlib
import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from src.knowledge.gallery import GalleryError, GalleryService
from src.knowledge.gallery.store import (
    MATCH_FIELD_BY_RANK,
    _like_pattern,
    match_rank,
    new_id,
    normalize_names,
)
from src.knowledge.trash import TrashError

LIB = "gallery"


def _rank_name(rank):
    from src.knowledge.gallery.store import MATCH_FIELD_BY_RANK

    return MATCH_FIELD_BY_RANK.get(rank, "file")


def _ts_key(value) -> float:
    """测试替身里的 ISO 时间 → 可比较时间戳（游标解码后会归一化为 +00:00）。"""
    from datetime import datetime

    text = str(value or "").strip()
    if not text:
        return 0.0
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


# ---------------------------------------------------------------- 替身


class _Conn:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=()):
        self.calls.append(" ".join(str(sql).split()))
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    @contextlib.contextmanager
    def transaction(self):
        yield self


class _Writes:
    """四表写入替身：只记录调用顺序（真实 SQL 在 test_knowledge_writes.py）。"""

    def __init__(self, store=None) -> None:
        self.calls: list = []
        self.store = store
        self.versions: dict[str, int] = {}

    def insert_upload_document(self, conn, header):
        self.calls.append(("insert_upload_document", header))
        if self.store is not None:
            self.store.sha_by_doc[header.doc_id] = header.sha256
        return True

    def set_modality(self, conn, doc_id, modality):
        self.calls.append(("set_modality", doc_id, modality))

    def insert_version(self, conn, doc_id, version, text, chunk_count):
        from src.knowledge.gallery.store import NO_CAPTION_PLACEHOLDER

        self.calls.append(("insert_version", doc_id, version, chunk_count))
        self.versions[doc_id] = version
        if self.store is not None:
            self.store.captions[doc_id] = text
            if doc_id in self.store.items:
                clean = "" if text.strip() == NO_CAPTION_PLACEHOLDER else text
                self.store.items[doc_id]["caption_preview"] = clean[:200]

    def append_version(self, conn, doc_id, text, chunk_count):
        version = int(self.versions.get(doc_id, 0)) + 1
        self.versions[doc_id] = version
        self.calls.append(("append_version", doc_id, version, text))
        if self.store is not None:
            self.store.captions[doc_id] = text
            if doc_id in self.store.items:
                self.store.items[doc_id]["caption_preview"] = text[:200]
        return version

    def write_chunks(self, conn, doc_id, version, rows, *, upsert=False):
        self.calls.append(("write_chunks", doc_id, len(rows)))

    def delete_vectors(self, conn, doc_id, *, version=None):
        self.calls.append(("delete_vectors", doc_id))

    def delete_documents(self, conn, doc_ids):
        self.calls.append(("delete_documents", tuple(doc_ids)))
        if self.store is not None:  # 文档行删除 → 图库条目级联消失
            for doc_id in doc_ids:
                self.store.items.pop(doc_id, None)


class _AssetStore:
    def __init__(self, *, existing=("ast_1",)) -> None:
        self.existing = set(existing)
        self.saved: list = []
        self.deleted: list = []

    def save(self, data, ext, *, asset_id=None, source="upload"):
        self.saved.append((len(data), ext, source))
        ast = f"ast_{hashlib.sha256(data).hexdigest()[:32]}"
        self.existing.add(ast)
        return ast

    def find(self, ast_id):
        return object() if ast_id in self.existing else None

    def load(self, ast_id):
        return (b"img", "png") if ast_id in self.existing else None

    def delete(self, ast_id):
        self.deleted.append(ast_id)
        return True


class _GalleryStore:
    """图库四表的内存替身（形状与 GalleryStore 对齐，只实现被调用的方法）。"""

    dsn = "postgresql://u:p@127.0.0.1:1/db"
    schema = "public"

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.sha_by_doc: dict[str, str] = {}
        self.captions: dict[str, str] = {}
        self.albums: dict[str, dict] = {}
        self.tags: dict[str, dict] = {}
        self.item_tags: dict[str, list[str]] = {}
        self.calls: list = []
        self.conn = _Conn()

    def _connect(self):
        return self.conn

    # 相册
    def get_album(self, library_id, album_id):
        return self.albums.get(album_id)

    def list_albums(self, library_id):
        return list(self.albums.values())

    def create_album(self, library_id, album_id, name, sort_order=0):
        self.albums[album_id] = {
            "album_id": album_id, "library_id": library_id, "name": name,
            "sort_order": sort_order, "item_count": 0,
            "created_at": "2026-12-18T00:00:00Z", "updated_at": "2026-12-18T00:00:00Z",
        }
        return self.albums[album_id]

    def update_album(self, library_id, album_id, fields):
        if album_id in self.albums:
            self.albums[album_id].update(fields)
        return self.albums.get(album_id)

    def delete_album(self, library_id, album_id):
        if album_id not in self.albums:
            return -1
        del self.albums[album_id]
        unfiled = 0
        for item in self.items.values():
            if item["album_id"] == album_id:
                item["album_id"] = None
                unfiled += 1
        return unfiled

    # 标签
    def list_tags(self, library_id):
        return list(self.tags.values())

    def get_tag(self, library_id, tag_id):
        return self.tags.get(tag_id)

    def create_tag(self, library_id, tag_id, name):
        self.tags[tag_id] = {
            "tag_id": tag_id, "library_id": library_id, "name": name,
            "item_count": 0, "created_at": "2026-12-18T00:00:00Z",
        }
        return self.tags[tag_id]

    def rename_tag(self, library_id, tag_id, name):
        if tag_id not in self.tags:
            return None
        self.tags[tag_id]["name"] = name
        return self.tags[tag_id]

    def delete_tag(self, library_id, tag_id):
        if tag_id not in self.tags:
            return -1
        del self.tags[tag_id]
        unbound = 0
        for doc_id, tag_ids in list(self.item_tags.items()):
            if tag_id in tag_ids:
                tag_ids.remove(tag_id)
                unbound += 1
        return unbound

    def resolve_tags(self, library_id, names):
        wanted = normalize_names(names)
        existing = {row["name"]: row for row in self.tags.values()}
        out = []
        for name in wanted:
            row = existing.get(name) or self.create_tag(library_id, new_id("tag"), name)
            out.append(row)
        return out

    # 条目
    def insert_item(self, conn, **kwargs):
        from src.knowledge.gallery.store import NO_CAPTION_PLACEHOLDER

        initial = self.captions.get(kwargs["doc_id"], "")
        preview = "" if initial.strip() == NO_CAPTION_PLACEHOLDER else initial[:200]
        self.items[kwargs["doc_id"]] = {
            **kwargs,
            "deleted_at": None,
            "modality": "image",
            "created_at": "2026-12-18T00:00:00Z",
            "updated_at": "2026-12-18T00:00:00Z",
            "filename": kwargs["title"] or "IMG.png",
            "size": 3, "sha256": "x", "status": "ready", "caption_preview": preview,
        }

    def set_item_tags(self, conn, doc_id, tag_ids):
        self.item_tags[doc_id] = list(tag_ids)

    def get_item(self, library_id, doc_id, *, include_deleted=False):
        item = self.items.get(doc_id)
        if item is None:
            return None
        if item.get("status") == "deleted" and not include_deleted:
            return None
        return self._view(item)

    def find_doc_by_sha(self, library_id, sha256):
        for doc_id, item in self.items.items():
            if (item.get("library_id") == library_id
                    and self.sha_by_doc.get(doc_id) == sha256):
                return {"doc_id": doc_id, "library_id": library_id,
                        "status": item.get("status")}
        return None

    def list_items(self, library_id, *, album_id=None, unfiled=False, tag=None,
                   query=None, limit=50, before=None, deleted=False):
        from src.knowledge.gallery.store import match_rank

        rows = []
        for item in self.items.values():
            is_deleted = item.get("status") == "deleted"
            if is_deleted is not bool(deleted):
                continue
            if unfiled:
                if item["album_id"] is not None:
                    continue
            elif album_id and item["album_id"] != album_id:
                continue
            view = self._view(item)
            if tag and not any(t["name"] == tag for t in view["tags"]):
                continue
            if query is not None and query.strip() and match_rank(view, query) is None:
                continue
            rows.append(view)
        rows.sort(key=lambda view: view["doc_id"], reverse=True)
        rows.sort(key=lambda view: _ts_key(view["created_at"]), reverse=True)
        if before:
            before_key = (_ts_key(before[0]), str(before[1]))
            rows = [view for view in rows
                    if (_ts_key(view["created_at"]), view["doc_id"]) < before_key]
        return rows[:max(1, min(int(limit), 201))]

    def search_items(self, library_id, query, *, album_id=None, unfiled=False,
                     tag=None, limit=50, before=None):
        """相关度排序（标题 1 / 标签 2 / 备注 3 / 画面描述 4 / 文件名 5）+ 稳定排序。"""
        from src.knowledge.gallery.store import match_rank

        rows = []
        for item in self.items.values():
            if item["deleted_at"]:
                continue
            if unfiled:
                if item["album_id"] is not None:
                    continue
            elif album_id and item["album_id"] != album_id:
                continue
            view = self._view(item)
            if tag and not any(t["name"] == tag for t in view["tags"]):
                continue
            rank = match_rank(view, query)
            if rank is None:
                continue
            rows.append((rank, view))
        # 升序 rank，同分按 created_at DESC、doc_id DESC（稳定排序分步做）
        rows.sort(key=lambda pair: pair[1]["doc_id"], reverse=True)
        rows.sort(key=lambda pair: _ts_key(pair[1]["created_at"]), reverse=True)
        rows.sort(key=lambda pair: pair[0])
        total = len(rows)
        if before:
            rank_before, ts_before, doc_before = before
            before_key = (_ts_key(ts_before), str(doc_before))
            rows = [
                pair for pair in rows
                if pair[0] > rank_before
                or (pair[0] == rank_before
                    and (_ts_key(pair[1]["created_at"]), pair[1]["doc_id"]) < before_key)
            ]
        page = []
        for rank, view in rows[:max(1, min(int(limit), 201))]:
            view = dict(view)
            view["match"] = _rank_name(rank)
            page.append(view)
        return page, total

    def _view(self, item):
        view = dict(item)
        view["tags"] = [
            {"tag_id": tid, "name": self.tags[tid]["name"]}
            for tid in self.item_tags.get(item["doc_id"], []) if tid in self.tags
        ]
        view["modality"] = "image"
        if "caption" in view:
            view["caption_preview"] = str(item.get("caption") or "")[:200]
        else:
            view.setdefault("caption_preview", "")
        view["caption_pending"] = not bool(str(view["caption_preview"] or "").strip())
        view["url"] = f"/assets/{item['asset_id']}"
        return view

    def update_item(self, library_id, doc_id, fields):
        self.items[doc_id].update(fields)

    def soft_delete(self, conn, library_id, doc_id):
        item = self.items.get(doc_id)
        if item is None or item.get("status") == "deleted":
            return False
        item["deleted_at"] = "2026-12-18T00:00:00Z"
        item["status"] = "deleted"
        return True

    def restore_item(self, conn, library_id, doc_id):
        item = self.items.get(doc_id)
        if item is None or item.get("status") != "deleted":
            return False
        item["deleted_at"] = None
        item["status"] = "ready"
        return True

    def storage(self, library_id):
        live = [item for item in self.items.values() if not item["deleted_at"]]
        trash = [item for item in self.items.values() if item["deleted_at"]]
        return {
            "items": len(live), "bytes": 3 * len(live),
            "trash_items": len(trash), "trash_bytes": 3 * len(trash),
            "albums": [], "unfiled": {"items": len(live), "bytes": 3 * len(live)},
        }


class _Libraries:
    """库服务替身：只提供 require_library（类型判定入口）。"""

    def __init__(self, type_="image", missing=()) -> None:
        self.type = type_
        self.missing = set(missing)

    def require_library(self, library_id):
        from src.knowledge.catalog import LibraryError

        if library_id in self.missing:
            raise LibraryError("library_not_found", 404, "不存在")
        if library_id == "diary":
            return {"library_id": "diary", "type": "text", "status": "active"}
        return {"library_id": library_id, "type": self.type, "status": "active"}


class _Trash:
    """统一回收站服务替身：模拟图库条目的进回收站/列表/恢复/清空调用。"""

    def __init__(self, store, *, error=None) -> None:
        self.store = store
        self.error = error
        self.calls: list = []
        self.entries: dict[str, dict] = {}
        self.blobs: dict[str, bytes] = {}

    def trash_document(self, doc_id, *, expected_library_id=None,
                       expected_item_type=None):
        self.calls.append(
            ("trash_document", doc_id, expected_library_id, expected_item_type))
        if self.error is not None:
            raise self.error
        item = self.store.items.get(doc_id)
        if (item is None or item.get("status") == "deleted"
                or (expected_library_id and item["library_id"] != expected_library_id)
                or (expected_item_type == "gallery"
                    and item.get("modality") != "image")):
            raise TrashError("document_not_found", 404, "条目不存在")
        item["status"] = "deleted"
        item["deleted_at"] = "2026-12-20T12:00:00Z"
        self.entries[doc_id] = {
            "item_type": "gallery",
            "deleted_at": "2026-12-20T12:00:00Z",
            "expires_at": "2027-01-19T12:00:00Z",
            "days_remaining": 30,
            "retention_days": 30,
        }
        return {
            "deleted": True, "trash": True, "doc_id": doc_id,
            "library_id": item["library_id"], "item_type": "gallery",
            "retention_days": 30, "expires_at": "2027-01-19T12:00:00Z",
            "status": "ok",
        }

    def list_items(self, *, library_id=None, limit=50, cursor=None,
                   item_types=None):
        types = tuple(item_types or ())
        self.calls.append(("list_items", library_id, limit, cursor, types))
        if self.error is not None:
            raise self.error
        items = []
        for doc_id, overlay in self.entries.items():
            item = self.store.items.get(doc_id)
            if item is None or (library_id and item["library_id"] != library_id):
                continue
            if types and overlay.get("item_type", "gallery") not in types:
                continue
            items.append({
                "trash_id": f"tr_{doc_id}",
                "item_type": overlay.get("item_type", "gallery"),
                "doc_id": doc_id, "library_id": item["library_id"],
                "library_name": "图库", "filename": item["filename"],
                "size": item.get("size", 0), "asset_id": item["asset_id"],
                **overlay,
            })
        return {
            "items": items[:limit], "next_cursor": None, "count": len(items[:limit]),
            "retention_days": 30, "purged_expired": 0,
        }

    def read_trash_file(self, doc_id, *, expected_library_id=None,
                        item_types=("gallery",)):
        self.calls.append(
            ("read_trash_file", doc_id, expected_library_id, tuple(item_types)))
        if self.error is not None:
            raise self.error
        entry = self.entries.get(doc_id)
        item = self.store.items.get(doc_id)
        if (entry is None or item is None
                or entry.get("item_type", "gallery") not in tuple(item_types)
                or (expected_library_id
                    and item["library_id"] != expected_library_id)):
            raise TrashError("document_not_found", 404, "最近删除里没有该条目")
        return self.blobs.get(doc_id, b"\x89PNG\r\n\x1a\npreview"), "image/png"

    def restore_document(self, doc_id, *, expected_library_id=None,
                         expected_item_type=None):
        self.calls.append(
            ("restore_document", doc_id, expected_library_id, expected_item_type))
        if self.error is not None:
            raise self.error
        if doc_id not in self.entries:
            raise TrashError("document_not_found", 404, "最近删除里没有该条目")
        item = self.store.items[doc_id]
        if expected_library_id and item["library_id"] != expected_library_id:
            raise TrashError("document_not_found", 404, "最近删除里没有该条目")
        self.entries.pop(doc_id, None)
        item["status"] = "ready"
        item["deleted_at"] = None
        return {"restored": True, "item_type": "gallery", "doc_id": doc_id,
                "library_id": item["library_id"]}

    def purge_trash(self, *, confirm=None, library_id=None, item_types=None):
        types = tuple(item_types or ())
        self.calls.append(("purge_trash", confirm, library_id, types))
        token = str(confirm if confirm is not None else "").strip()
        if token not in ("1", "true", "yes") and not (
                library_id and token == str(library_id)):
            raise TrashError("confirm_required", 400, "清空最近删除需要 ?confirm=1")
        if self.error is not None:
            raise self.error
        removed = [
            doc_id for doc_id in list(self.entries)
            if doc_id in self.store.items
            and self.store.items[doc_id]["library_id"] == library_id
            and (not types or self.entries[doc_id].get("item_type", "gallery") in types)
        ]
        for doc_id in removed:
            self.entries.pop(doc_id, None)
            self.store.items.pop(doc_id, None)
        return {
            "purged": len(removed), "documents_removed": len(removed),
            "libraries_removed": 0, "assets_purged": 0,
            "files_removed": len(removed), "bytes_freed": 3 * len(removed),
        }


def _service(*, type_="image", assets=None, writes=None, reindex=None,
             missing=(), events=None, trash_service=None) -> tuple[GalleryService, _GalleryStore]:
    store = _GalleryStore()
    writer = writes or _Writes()
    writer.store = store  # delete_documents 反映到替身表（级联语义）
    service = GalleryService(
        store, _Libraries(type_, missing),
        writes=writer,
        asset_store=assets or _AssetStore(),
        reindex=reindex,
        asset_referenced=lambda asset_id: False,
        events=events,
        trash_service=trash_service if trash_service is not None else _Trash(store),
    )
    return service, store

def _image(tag: bytes = b"1") -> bytes:
    return b"\x89PNG\r\n\x1a\n" + tag


# ---------------------------------------------------------------- 入库


def test_ingest_image_writes_document_chunks_item_and_tags_in_order():
    writes = _Writes()
    service, store = _service(writes=writes)
    album = store.create_album(LIB, "alb_1", "旅行")

    item = service.ingest_image(
        LIB, "IMG_0001.png", _image(), "png", "海边日落，橙色天空",
        title="海边", note="青岛", album_id=album["album_id"], tags="海,旅行",
        width=1280, height=960,
    )

    names = [call[0] for call in writes.calls]
    assert names == [
        "insert_upload_document", "set_modality", "insert_version",
        "write_chunks",
    ]
    assert writes.calls[1][2] == "image"
    assert item["modality"] == "image"
    assert item["album_id"] == "alb_1"
    assert {tag["name"] for tag in item["tags"]} == {"海", "旅行"}
    assert item["width"] == 1280 and item["height"] == 960
    assert item["url"].startswith("/assets/ast_")


def test_ingest_image_triggers_library_scoped_reindex_only():
    calls: list = []
    service, _store = _service(reindex=lambda library_id: calls.append(library_id))

    service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    assert calls == [LIB]


def test_ingest_image_without_caption_still_persists_original_and_item():
    """用户没配看图模型也能先把照片存进图库，按备注/标签找到，描述标记待生成。"""
    reindex_calls: list = []
    service, _store = _service(reindex=lambda lib: reindex_calls.append(lib))

    item = service.ingest_image(
        LIB, "a.png", _image(), "png", "", note="海边旅行", tags="海边",
    )

    assert item["caption_pending"] is True
    assert item["caption_preview"] == ""
    assert item["note"] == "海边旅行"
    assert len(_store.items) == 1
    assert service.search(LIB, "海边旅行")["count"] == 1
    # 占位正文不对外暴露也不被搜索当描述命中（搜「图片」只可能命中文件名等）
    assert item["doc_id"] not in [
        entry["doc_id"] for entry in service.search(LIB, "图片")["items"]
    ]
    assert reindex_calls == [LIB]


def test_set_caption_updates_caption_and_clears_old_vectors():
    """补生成画面描述后描述可搜索，旧版本向量被清掉并重新触发补嵌，备注等不变。"""
    reindex_calls: list = []
    service, _store = _service(reindex=lambda lib: reindex_calls.append(lib))
    item = service.ingest_image(LIB, "a.png", _image(), "png", "", note="原备注")

    updated = service.set_caption(LIB, item["doc_id"], "橙色天空下的海边日落")

    assert updated["caption_pending"] is False
    assert updated["caption_preview"].startswith("橙色天空")
    assert updated["note"] == "原备注"
    assert service.search(LIB, "橙色天空")["count"] == 1
    call_names = [call[0] for call in service._writes.calls]
    assert "append_version" in call_names
    assert ("delete_vectors", item["doc_id"]) in service._writes.calls
    assert reindex_calls == [LIB, LIB]


def test_set_caption_rejects_blank_caption():
    service, _store = _service()
    item = service.ingest_image(LIB, "a.png", _image(), "png", "已有描述")

    with pytest.raises(GalleryError) as excinfo:
        service.set_caption(LIB, item["doc_id"], "   ")

    assert excinfo.value.code == "caption_empty"
    assert service.get_item(LIB, item["doc_id"])["caption_pending"] is False


def test_ingest_image_rejects_text_library():
    service, _store = _service(type_="text")

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    assert excinfo.value.code == "library_type_mismatch"


def test_ingest_image_rejects_diary_library():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image("diary", "a.png", _image(), "png", "一只猫")

    assert excinfo.value.code == "library_readonly"


def test_duplicate_image_is_reported_as_item_exists():
    class _DedupWrites(_Writes):
        def insert_upload_document(self, conn, header):
            self.calls.append(("insert_upload_document", header))
            if self.store is not None:
                self.store.sha_by_doc[header.doc_id] = header.sha256
            return False

    service, _store = _service(writes=_DedupWrites())
    service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    assert excinfo.value.code == "item_exists"


def test_reupload_trashed_image_auto_restores_with_original_metadata():
    """用户把图删进最近删除后再传同一文件：自动恢复回原相册/标签/备注，不报错也不覆盖原信息。"""
    service, store = _service(writes=None)
    trash = _Trash(store)
    service._trash = trash

    class _UniqueWrites(_Writes):
        def insert_upload_document(self, conn, header):
            super().insert_upload_document(conn, header)
            return header.doc_id not in self.store.items

    service._writes = _UniqueWrites(store)
    service._store.create_album(LIB, "alb_sea", "海边")
    raw = _image(b"reupload-same-bytes")

    first = service.ingest_image(
        LIB, "sea.png", raw, "png", "傍晚的海", title="旧标题", note="旧备注",
        album_id="alb_sea", tags=["旅行"])
    assert first["duplicate"] is False
    service.delete_item(LIB, first["doc_id"])
    assert store.items[first["doc_id"]]["status"] == "deleted"

    # 用户在最近删除之外重新上传同一文件（即便换了文件名、填了不同备注和标签）：直接恢复且不改原信息
    again = service.ingest_image(
        LIB, "renamed.png", raw, "png", "新描述", note="新备注", tags=["别的"])
    assert again["duplicate"] is True
    assert again["doc_id"] == first["doc_id"]
    assert again["title"] == "旧标题"
    assert again["note"] == "旧备注"
    assert again["caption_preview"] == "傍晚的海"
    assert again["album_id"] == "alb_sea"
    assert store.items[first["doc_id"]]["status"] == "ready"
    assert trash.list_items()["count"] == 0

    # 恢复后再传一次（此时已在正常图库）→ 才是 409 item_exists
    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "sea.png", raw, "png", "傍晚的海")
    assert excinfo.value.code == "item_exists"
    assert excinfo.value.status == 409


def test_reupload_trashed_image_restore_failure_is_503_not_item_exists():
    """最近删除里的原件恢复失败时：如实报 503 恢复失败，绝不误报 409 已在图库。"""
    service, store = _service()
    raw = _image(b"restore-fails")
    first = service.ingest_image(LIB, "a.png", raw, "png", "一只猫")
    service.delete_item(LIB, first["doc_id"])

    service._trash = _Trash(store, error=TrashError("storage_failed", 503, "磁盘故障"))
    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", raw, "png", "一只猫")

    assert excinfo.value.code == "storage_failed"
    assert excinfo.value.status == 503
    assert store.items[first["doc_id"]]["status"] == "deleted"


def test_reupload_expired_trashed_image_is_ingested_as_new():
    """重传时对应回收条目刚好到期被清理：按全新图片正常入库，不报错也不误报重复。"""
    service, store = _service()
    raw = _image(b"expired-purged")
    first = service.ingest_image(LIB, "a.png", raw, "png", "一只猫")
    service.delete_item(LIB, first["doc_id"])

    class _ExpiredTrash(_Trash):
        def restore_document(self, doc_id, **kwargs):
            # 模拟到期触发物理清理后抛 404：回收条目与文档行都已删除
            self.entries.pop(doc_id, None)
            self.store.items.pop(doc_id, None)
            raise TrashError("document_not_found", 404, "已到期清理")

    service._trash = _ExpiredTrash(store)
    item = service.ingest_image(LIB, "a.png", raw, "png", "一只猫")
    assert item["duplicate"] is False
    assert item["doc_id"] == first["doc_id"]
    assert store.items[first["doc_id"]]["status"] == "ready"


def test_reference_asset_requires_existing_asset():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.reference_asset(LIB, "ast_missing", b"img", "png", "一只猫")

    assert excinfo.value.code == "asset_not_found"


def test_reference_asset_links_without_copying_bytes():
    assets = _AssetStore(existing=("ast_chat",))
    service, store = _service(assets=assets)

    item = service.reference_asset(
        LIB, "ast_chat", b"img", "png", "对话里收藏的图", source="chat_favorite")

    assert item["asset_id"] == "ast_chat"
    assert item["source"] == "chat_favorite"
    assert assets.saved == []  # 不复制字节


def test_ingest_image_rejects_unknown_album():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫", album_id="alb_x")

    assert excinfo.value.code == "invalid_album"


# ---------------------------------------------------------------- 编辑


def test_update_item_note_and_tags():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫", tags="猫")

    updated = service.update_item(LIB, item["doc_id"], {
        "note": "家里那只", "tags": ["猫", "橘猫"], "title": "橘子"})

    assert updated["note"] == "家里那只"
    assert {tag["name"] for tag in updated["tags"]} == {"猫", "橘猫"}
    assert updated["title"] == "橘子"


def test_update_item_rejects_overlong_note_and_bad_album():
    service, _store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")

    with pytest.raises(GalleryError) as long_note:
        service.update_item(LIB, item["doc_id"], {"note": "字" * 2001})
    assert long_note.value.code == "invalid_note"

    with pytest.raises(GalleryError) as bad_album:
        service.update_item(LIB, item["doc_id"], {"album_id": "alb_none"})
    assert bad_album.value.code == "invalid_album"


def test_album_delete_unfiles_items_instead_of_deleting_them():
    service, store = _service()
    album = service.create_album(LIB, {"name": "旅行"})["album"]
    item = service.ingest_image(
        LIB, "a.png", _image(), "png", "一只猫", album_id=album["album_id"])

    result = service.delete_album(LIB, album["album_id"])

    assert result["items_unfiled"] == 1
    assert store.get_item(LIB, item["doc_id"])["album_id"] is None


def test_tag_delete_untags_items():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫", tags="猫")
    tag_id = store.item_tags[item["doc_id"]][0]

    result = service.delete_tag(LIB, tag_id)

    assert result["items_untagged"] == 1
    assert store.item_tags[item["doc_id"]] == []


# ---------------------------------------------------------------- 最近删除（统一回收站委托）


def test_delete_item_delegates_to_unified_trash():
    service, store = _service()
    trash = service._trash
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")

    result = service.delete_item(LIB, item["doc_id"])

    assert result["trash"] is True and result["retention_days"] == 30
    assert result["expires_at"].endswith("Z")
    assert ("trash_document", item["doc_id"], LIB, "gallery") in trash.calls
    assert store.items[item["doc_id"]]["status"] == "deleted"
    with pytest.raises(GalleryError) as hidden:
        service.get_item(LIB, item["doc_id"])
    assert hidden.value.code == "item_not_found"


def test_delete_item_maps_missing_and_rejected_cases():
    service, _store = _service()
    with pytest.raises(GalleryError) as missing:
        service.delete_item(LIB, "kdoc_missing")
    assert missing.value.code == "item_not_found"

    text_service, _ = _service(type_="text")
    with pytest.raises(GalleryError) as mismatch:
        text_service.delete_item(LIB, "kdoc_1")
    assert mismatch.value.code == "library_type_mismatch"

    diaryService, _ = _service()
    with pytest.raises(GalleryError) as readonly:
        diaryService.delete_item("diary", "kdoc_1")
    assert readonly.value.code == "library_readonly" and readonly.value.status == 403


def test_trash_lists_unified_items_with_expiry_overlay():
    service, _store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫", note="青岛")
    service.delete_item(LIB, item["doc_id"])
    trash = service._trash
    trash.calls.clear()

    page = service.trash(LIB, limit=20, cursor=None)

    assert trash.calls == [("list_items", LIB, 20, None, ("gallery",))]
    assert page["retention_days"] == 30 and page["purged_expired"] == 0
    entry = page["items"][0]
    assert entry["doc_id"] == item["doc_id"]
    assert entry["deleted_at"] == "2026-12-20T12:00:00Z"
    assert entry["expires_at"] == "2027-01-19T12:00:00Z"
    assert entry["days_remaining"] == 30 and entry["retention_days"] == 30
    assert entry["note"] == "青岛" and entry["modality"] == "image"


def test_restore_delegates_to_unified_trash_and_returns_live_item():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")
    service.delete_item(LIB, item["doc_id"])

    restored = service.restore(LIB, item["doc_id"])

    assert restored["restored"] is True
    assert restored["item"]["deleted_at"] is None
    assert restored["item"]["status"] == "ready"
    assert ("restore_document", item["doc_id"], LIB, "gallery") in service._trash.calls
    assert store.items[item["doc_id"]]["status"] == "ready"


def test_restore_rejects_item_not_in_trash():
    service, _store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")

    with pytest.raises(GalleryError) as excinfo:
        service.restore(LIB, item["doc_id"])

    assert excinfo.value.code == "item_not_found" and excinfo.value.status == 404


def test_purge_trash_requires_confirm_and_delegates_true_delete():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")
    service.delete_item(LIB, item["doc_id"])

    with pytest.raises(GalleryError) as missing_confirm:
        service.purge_trash(LIB)
    assert missing_confirm.value.code == "confirm_required"

    result = service.purge_trash(LIB, confirm="1")

    assert result["purged"] == 1 and result["documents_removed"] == 1
    assert result["bytes_freed"] == 3
    assert "assets_purged" in result and "files_removed" in result
    assert item["doc_id"] not in store.items
    assert ("purge_trash", "1", LIB, ("gallery",)) in service._trash.calls


def test_trash_thumbnail_returns_recycled_bytes_and_maps_missing():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")
    service.delete_item(LIB, item["doc_id"])
    service._trash.blobs[item["doc_id"]] = b"\x89PNG\r\n\x1a\nbytes"

    data, media_type = service.trash_thumbnail(LIB, item["doc_id"])

    assert data == b"\x89PNG\r\n\x1a\nbytes" and media_type == "image/png"
    assert ("read_trash_file", item["doc_id"], LIB, ("gallery",)) in service._trash.calls
    with pytest.raises(GalleryError) as missing:
        service.trash_thumbnail(LIB, "kdoc_missing")
    assert missing.value.code == "item_not_found" and missing.value.status == 404
    # 只读预览：条目仍在最近删除里，恢复/清空不受影响
    assert [row["doc_id"] for row in service.trash(LIB)["items"]] == [item["doc_id"]]


def test_trash_and_purge_only_handle_gallery_items_in_mixed_library():
    service, store = _service(type_="mixed")
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")
    service.delete_item(LIB, item["doc_id"])
    # 模拟统一回收站里同库还有一条文本资料回收条目：图库端点只列/只清图库条目。
    service._trash.entries["kdoc_text"] = {
        "item_type": "document", "deleted_at": "2026-12-20T12:00:00Z",
        "expires_at": "2027-01-19T12:00:00Z", "days_remaining": 30,
        "retention_days": 30,
    }
    store.items["kdoc_text"] = {
        "doc_id": "kdoc_text", "library_id": LIB, "asset_id": "ast_t",
        "filename": "note.md", "status": "deleted", "deleted_at": None,
        "modality": "text", "title": "", "note": "", "album_id": None,
        "width": None, "height": None, "source": "upload", "created_at": None,
        "updated_at": None,
    }

    page = service.trash(LIB)

    assert [row["doc_id"] for row in page["items"]] == [item["doc_id"]]
    assert service._trash.calls[-1] == (
        "list_items", LIB, 50, None, ("gallery",))
    result = service.purge_trash(LIB, confirm="1")
    assert result["purged"] == 1
    assert "kdoc_text" in service._trash.entries  # 文本资料条目不由图库端点清空


def test_delete_item_reports_unavailable_without_trash_service():
    store = _GalleryStore()
    service = GalleryService(store, _Libraries(), writes=_Writes(),
                             asset_store=_AssetStore(), trash_service=None)
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", "一只猫")

    with pytest.raises(GalleryError) as excinfo:
        service.delete_item(LIB, item["doc_id"])

    assert excinfo.value.code == "unavailable" and excinfo.value.status == 503


# ---------------------------------------------------------------- 批量与检索


def test_batch_reports_per_item_failures():
    service, _store = _service()
    first = service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    result = service.batch(LIB, {
        "action": "add_tags", "doc_ids": [first["doc_id"], "kdoc_missing"],
        "tags": ["猫"]})

    assert result["succeeded"] == 1
    assert result["failed"] == [{"doc_id": "kdoc_missing", "error": "item_not_found"}]


def test_batch_rejects_unknown_action():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.batch(LIB, {"action": "explode", "doc_ids": ["x"]})

    assert excinfo.value.code == "invalid_action"


def test_search_requires_query_and_reports_match_field():
    service, _store = _service()
    service.ingest_image(LIB, "a.png", _image(), "png", "海边日落", note="青岛旅行")

    with pytest.raises(GalleryError) as excinfo:
        service.search(LIB, "  ")
    assert excinfo.value.code == "invalid_query"

    hit = service.search(LIB, "青岛")
    assert hit["count"] == 1
    assert hit["items"][0]["match"] == "note"


def test_storage_passes_through_counts():
    service, _store = _service()
    service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    usage = service.storage(LIB)

    assert usage["items"] == 1
    assert usage["trash_items"] == 0


# ---------------------------------------------------------------- 生命周期事件


def test_gallery_ingest_and_reference_emit_document_added():
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    assets = _AssetStore(existing=("ast_chat",))
    service, _store = _service(assets=assets, events=LifecycleEvents(sink=sink))

    item = service.ingest_image(
        LIB, "nested/IMG_0001.png", _image(), "png", "海边日落", title="海边")

    added = sink.of_type("knowledge_document_added")
    assert len(added) == 1
    payload = added[0].payload
    assert payload["library_id"] == LIB
    assert payload["doc_id"] == item["doc_id"]
    assert payload["modality"] == "image"
    assert payload["source"] == "gallery"
    assert payload["filename"] == "IMG_0001.png"  # 事件只记录 basename
    assert payload["asset_id"] == item["asset_id"]
    assert payload["chunk_count"] >= 1
    assert payload["sha256"]

    referenced = service.reference_asset(
        LIB, "ast_chat", b"img", "png", "对话里收藏的图", source="chat_favorite")
    added = sink.of_type("knowledge_document_added")
    assert len(added) == 2
    assert added[1].payload["doc_id"] == referenced["doc_id"]
    assert added[1].payload["asset_id"] == "ast_chat"


def test_gallery_trash_purge_emit_document_removed_with_reasons():
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    service, _store = _service(events=LifecycleEvents(sink=sink))
    item = service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    service.delete_item(LIB, item["doc_id"])
    removed = sink.of_type("knowledge_document_removed")
    assert len(removed) == 1
    assert removed[0].payload == {
        "library_id": LIB, "doc_id": item["doc_id"],
        "reason": "gallery_trashed", "asset_disposition": "trashed",
    }

    service.purge_trash(LIB, confirm="1")
    removed = sink.of_type("knowledge_document_removed")
    assert len(removed) == 2
    assert removed[1].payload["doc_id"] == item["doc_id"]
    assert removed[1].payload["reason"] == "trash_purged"
    assert removed[1].payload["asset_disposition"] == "purged"


def test_gallery_event_failure_does_not_break_ingest_or_delete():
    from src.knowledge.lifecycle_events import LifecycleEvents

    def boom(_event):
        raise RuntimeError("sink down")

    service, _store = _service(events=LifecycleEvents(sink=boom))
    item = service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")
    assert item["doc_id"]
    assert service.delete_item(LIB, item["doc_id"])["trash"] is True


def test_gallery_restore_emits_document_added_marked_restored():
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    service, _store = _service(events=LifecycleEvents(sink=sink))
    item = service.ingest_image(
        LIB, "restore.png", _image(), "png", "一只猫", title="猫")
    service.delete_item(LIB, item["doc_id"])
    assert sink.of_type("knowledge_document_removed")[-1].payload["reason"] == (
        "gallery_trashed")

    service.restore(LIB, item["doc_id"])

    added = sink.of_type("knowledge_document_added")
    assert len(added) == 2
    payload = added[-1].payload
    assert payload["library_id"] == LIB
    assert payload["doc_id"] == item["doc_id"]
    assert payload["modality"] == "image"
    assert payload["source"] == "gallery"
    assert payload["restored"] is True
    assert payload["asset_id"] == item["asset_id"]
    assert payload["filename"] == item["filename"]
    # 恢复后重新进入检索面：再次触发该库补嵌
    removed = sink.of_type("knowledge_document_removed")
    assert removed[-1].payload["reason"] == "gallery_trashed"

# ---------------------------------------------------------------- 未整理筛选


def test_list_items_unfiled_filters_null_album_and_rejects_album_conflict():
    service, store = _service()
    album = service.create_album(LIB, {"name": "旅行"})["album"]
    filed = service.ingest_image(
        LIB, "a.png", _image(b"a"), "png", "一只猫", album_id=album["album_id"])
    unfiled = service.ingest_image(LIB, "b.png", _image(b"b"), "png", "一只狗")

    page = service.list_items(LIB, unfiled=True)

    assert [item["doc_id"] for item in page["items"]] == [unfiled["doc_id"]]
    assert filed["doc_id"] not in {item["doc_id"] for item in page["items"]}

    with pytest.raises(GalleryError) as excinfo:
        service.list_items(LIB, album_id=album["album_id"], unfiled=True)
    assert excinfo.value.code == "invalid_filter"


def test_list_items_unfiled_paginates_with_cursor():
    service, store = _service()
    created = []
    for index in range(3):
        item = service.ingest_image(
            LIB, f"{index}.png", _image(str(index).encode()), "png", "一只猫")
        created.append(item["doc_id"])
    for offset, doc_id in enumerate(created):
        store.items[doc_id]["created_at"] = f"2026-12-1{offset}T00:00:00Z"

    first = service.list_items(LIB, unfiled=True, limit=2)
    second = service.list_items(LIB, unfiled=True, limit=2, cursor=first["next_cursor"])

    assert first["count"] == 2 and second["count"] == 1
    assert second["next_cursor"] is None
    seen = [item["doc_id"] for item in first["items"] + second["items"]]
    assert len(seen) == len(set(seen)) == 3


# ---------------------------------------------------------------- 搜索排序与分页


def _seed_search_items(service, store):
    """五条各在一档命中字段的条目（同一关键词「海」）+ 一条不命中的。"""
    fixtures = [
        # (文件名, 标题, 备注, 标签, 画面描述)
        ("t.png", "海", "", "", ""),
        ("tag.png", "无题标签", "", "海", ""),
        ("note.png", "无题备注", "海", "", ""),
        ("cap.png", "无题描述", "", "", "画面里有海"),
        ("海上文件.png", "无题文件", "", "", ""),
        ("none.png", "无关", "无关", "", "无关"),
    ]
    ids = {}
    for filename, title, note, tags, caption in fixtures:
        item = service.ingest_image(
            LIB, filename, _image(filename.encode()), "png", caption or title or "默认",
            title=title, note=note, tags=tags)
        store.items[item["doc_id"]]["filename"] = filename
        store.items[item["doc_id"]]["caption_preview"] = caption
        ids[filename] = item["doc_id"]
    return ids


def test_search_ranks_title_over_tag_over_note_over_caption_over_filename():
    service, store = _service()
    ids = _seed_search_items(service, store)

    result = service.search(LIB, "海", limit=20)

    assert result["total"] == 5
    assert [item["match"] for item in result["items"]] == [
        "title", "tag", "note", "caption", "file"]
    assert [item["doc_id"] for item in result["items"]] == [
        ids["t.png"], ids["tag.png"], ids["note.png"], ids["cap.png"], ids["海上文件.png"]]
    assert ids["none.png"] not in {item["doc_id"] for item in result["items"]}


def test_search_tie_break_is_created_at_then_doc_id_desc_and_stable():
    service, store = _service()
    ids = {}
    for index, stamp in enumerate(("2026-12-10T00:00:00Z", "2026-12-12T00:00:00Z",
                                   "2026-12-11T00:00:00Z", "2026-12-12T00:00:00Z")):
        item = service.ingest_image(
            LIB, f"same{index}.png", _image(str(index).encode()), "png", "海边",
            title="海边")
        store.items[item["doc_id"]]["created_at"] = stamp
        ids[item["doc_id"]] = stamp

    first = service.search(LIB, "海边", limit=10)
    second = service.search(LIB, "海边", limit=10)

    order = [item["doc_id"] for item in first["items"]]
    assert order == [item["doc_id"] for item in second["items"]]  # 重复请求顺序稳定
    expected = sorted(
        ids, key=lambda doc_id: (ids[doc_id], doc_id), reverse=True)
    assert order == expected
    # 同分：2026-12-12 的两条按 doc_id 倒序排在最前
    top_two = order[:2]
    assert top_two == sorted(
        [doc_id for doc_id, stamp in ids.items() if stamp == "2026-12-12T00:00:00Z"],
        reverse=True)


def test_search_paginates_without_duplicates_or_gaps_and_degrades_bad_cursor():
    service, store = _service()
    ids = {}
    for index in range(5):
        item = service.ingest_image(
            LIB, f"page{index}.png", _image(str(index).encode()), "png", "一只猫")
        store.items[item["doc_id"]]["title"] = "猫" if index % 2 == 0 else "猫猫"
        store.items[item["doc_id"]]["created_at"] = f"2026-12-1{index}T00:00:00Z"
        ids[index] = item["doc_id"]

    # 标题命中「猫」的 3 条（rank1）排在只有标签之外：这里全是标题命中 → 同档
    all_items = []
    cursor = None
    pages = 0
    while True:
        page = service.search(LIB, "猫", limit=2, cursor=cursor)
        all_items.extend(page["items"])
        assert page["total"] == 5
        cursor = page["next_cursor"]
        pages += 1
        if cursor is None:
            break
        assert pages < 10
    seen = [item["doc_id"] for item in all_items]
    assert len(seen) == len(set(seen)) == 5
    assert pages == 3

    # 非法游标与空游标同义：按第一页降级，不报错
    first = service.search(LIB, "猫", limit=2)
    bad = service.search(LIB, "猫", limit=2, cursor="not-a-cursor")
    assert [item["doc_id"] for item in bad["items"]] == [
        item["doc_id"] for item in first["items"]]


def test_search_empty_result_and_match_field_consistency():
    service, store = _service()
    item = service.ingest_image(
        LIB, "seaside.png", _image(), "png", "画面", title="山", note="", tags=[])
    store.items[item["doc_id"]]["filename"] = "seaside.png"
    store.items[item["doc_id"]]["caption_preview"] = "海边的山"

    cap_hit = service.search(LIB, "海边")
    assert [entry["match"] for entry in cap_hit["items"]] == ["caption"]

    file_hit = service.search(LIB, "seaside")
    assert [entry["match"] for entry in file_hit["items"]] == ["file"]

    both = service.ingest_image(
        LIB, "beach.png", _image(b"beach"), "png", "海边", title="beach")
    title_hit = service.search(LIB, "beach")
    assert title_hit["items"][0]["doc_id"] == both["doc_id"]
    assert title_hit["items"][0]["match"] == "title"

    empty = service.search(LIB, "不存在")
    assert empty["items"] == [] and empty["count"] == 0 and empty["total"] == 0
    assert empty["next_cursor"] is None


def test_search_supports_unfiled_filter_and_rejects_album_conflict():
    service, store = _service()
    album = service.create_album(LIB, {"name": "旅行"})["album"]
    filed = service.ingest_image(
        LIB, "filed.png", _image(b"1"), "png", "海", title="海",
        album_id=album["album_id"])
    unfiled = service.ingest_image(
        LIB, "unfiled.png", _image(b"2"), "png", "海", title="海")

    page = service.search(LIB, "海", unfiled=True)

    assert [item["doc_id"] for item in page["items"]] == [unfiled["doc_id"]]
    assert page["total"] == 1
    assert filed["doc_id"] not in {item["doc_id"] for item in page["items"]}

    with pytest.raises(GalleryError) as excinfo:
        service.search(LIB, "海", album_id=album["album_id"], unfiled=True)
    assert excinfo.value.code == "invalid_filter"


def test_search_and_list_degrade_decodable_cursor_with_bad_timestamp_or_rank():
    from src.common.cursor import encode_cursor

    service, store = _service()
    for index in range(3):
        item = service.ingest_image(
            LIB, f"badcur{index}.png", _image(f"bc{index}".encode()), "png", "猫",
            title="猫")
        store.items[item["doc_id"]]["created_at"] = f"2026-12-1{index}T00:00:00Z"

    first = service.search(LIB, "猫", limit=2)
    first_ids = [item["doc_id"] for item in first["items"]]
    bad_timestamp = encode_cursor("not-a-timestamp", "1:kdoc_x")
    assert bad_timestamp
    # base64 可解码，但时间戳非法：降级第一页，不抛 5xx
    degraded = service.search(LIB, "猫", limit=2, cursor=bad_timestamp)
    assert [item["doc_id"] for item in degraded["items"]] == first_ids

    valid_ts = "2026-12-11T00:00:00Z"
    for bad_right in ("0:kdoc_x", "6:kdoc_x", "7:kdoc_x", "abc:kdoc_x",
                      "1" + "0" * 5000 + ":kdoc_x", "1:", ":kdoc_x"):
        cursor = encode_cursor(valid_ts, bad_right)
        assert cursor
        page = service.search(LIB, "猫", limit=2, cursor=cursor)
        assert [item["doc_id"] for item in page["items"]] == first_ids, bad_right

    # 列表分页同样对非法时间戳游标降级第一页
    list_first = service.list_items(LIB, limit=2)
    list_page = service.list_items(LIB, limit=2, cursor=bad_timestamp)
    assert [item["doc_id"] for item in list_page["items"]] == [
        item["doc_id"] for item in list_first["items"]]


def test_cursor_normalizes_python_iso_extensions_before_reaching_store():
    from src.common.cursor import decode_cursor, encode_cursor

    cases = {
        "2026-W01-1": "2025-12-29T00:00:00",
        "20261221T000000": "2026-12-21T00:00:00",
        "2026-12-21T00:00:00,5": "2026-12-21T00:00:00.500000",
        "2026-12-21T00:00:00Z": "2026-12-21T00:00:00+00:00",
    }
    service, store = _service()
    item = service.ingest_image(
        LIB, "norm.png", _image(b"norm"), "png", "猫", title="猫")
    store.items[item["doc_id"]]["created_at"] = "2026-12-18T00:00:00Z"

    for raw, expected in cases.items():
        assert decode_cursor(encode_cursor(raw, "kdoc_x")) == (expected, "kdoc_x")
        search_cursor = encode_cursor(raw, f"1:{item['doc_id']}")
        search_page = service.search(LIB, "猫", limit=2, cursor=search_cursor)
        assert isinstance(search_page["items"], list)
        list_page = service.list_items(LIB, limit=2, cursor=encode_cursor(raw, "kdoc_x"))
        assert isinstance(list_page["items"], list)


def test_like_pattern_escapes_wildcards_and_backslash():
    from src.knowledge.gallery.store import _like_pattern

    assert _like_pattern("50%") == "%50!%%"
    assert _like_pattern("IMG_2024") == "%IMG!_2024%"
    assert _like_pattern("a\\b") == "%a\\b%"
    assert _like_pattern("wow!") == "%wow!!%"


def test_match_rank_uses_full_caption_lowercase_and_unique_rank_map():
    assert set(MATCH_FIELD_BY_RANK) == {1, 2, 3, 4, 5}
    assert set(MATCH_FIELD_BY_RANK.values()) == {"title", "tag", "note", "caption", "file"}
    long_caption = "x" * 300 + "秘密"
    item = {"title": "", "tags": [], "note": "",
            "caption": long_caption, "caption_preview": long_caption[:200],
            "filename": "a.png"}
    assert match_rank(item, "秘密") == 4
    assert match_rank(item, "不存在") is None
    # 与 SQL ILIKE 同口径：逐字符小写比较，不做 casefold 膨胀（ß 不等于 ss）
    assert match_rank({"title": "ABC"}, "abc") == 1
    assert match_rank({"title": "straße"}, "STRASSE") is None


def test_search_long_caption_beyond_preview_matches_as_caption():
    service, store = _service()
    item = service.ingest_image(
        LIB, "long.png", _image(b"long"), "png", "默认", title="无题")
    store.items[item["doc_id"]]["caption"] = "x" * 250 + "稀有词"
    store.items[item["doc_id"]]["caption_preview"] = "x" * 200

    hit = service.search(LIB, "稀有词")

    assert hit["count"] == 1
    assert hit["items"][0]["doc_id"] == item["doc_id"]
    assert hit["items"][0]["match"] == "caption"
    assert "稀有词" not in hit["items"][0]["caption_preview"]


def test_list_items_limit_200_still_returns_next_cursor_and_all_items():
    service, _store = _service()
    for index in range(202):
        service.ingest_image(
            LIB, f"many{index}.png", _image(f"many-{index}".encode()), "png", "一只猫")

    first = service.list_items(LIB, limit=200)
    assert first["count"] == 200 and first["next_cursor"]
    second = service.list_items(LIB, limit=200, cursor=first["next_cursor"])
    assert second["count"] == 2 and second["next_cursor"] is None
    seen = [item["doc_id"] for item in first["items"] + second["items"]]
    assert len(seen) == len(set(seen)) == 202


def test_search_limit_100_still_returns_next_cursor_and_all_items():
    service, _store = _service()
    for index in range(105):
        service.ingest_image(
            LIB, f"hit{index}.png", _image(f"hit-{index}".encode()), "png", "海",
            title="海")

    first = service.search(LIB, "海", limit=100)
    assert first["count"] == 100 and first["total"] == 105 and first["next_cursor"]
    second = service.search(LIB, "海", limit=100, cursor=first["next_cursor"])
    assert second["count"] == 5 and second["next_cursor"] is None
    seen = [item["doc_id"] for item in first["items"] + second["items"]]
    assert len(seen) == len(set(seen)) == 105


def test_store_clamps_fetch_limit_to_allow_size_plus_one_sentinel():
    from src.knowledge.gallery.store import GalleryStore

    calls: list[tuple[str, dict]] = []

    class _Cursor:
        def fetchone(self):
            return (0,)

        def fetchall(self):
            return []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, sql, params=()):
            calls.append((" ".join(str(sql).split()), dict(params)))
            return _Cursor()

    store = GalleryStore("postgresql://u:p@127.0.0.1:1/db")
    store._connect = lambda: _Conn()  # type: ignore[method-assign]

    store.list_items("gallery", limit=201)
    store.list_items("gallery", limit=999)
    store.search_items("gallery", "海", limit=201)
    store.search_items("gallery", "海", limit=999)

    list_limits = [params["limit"] for sql, params in calls if "LIMIT %(limit)s" in sql
                   and "match_rank" not in sql]
    search_limits = [params["limit"] for sql, params in calls if "match_rank" in sql]
    assert list_limits == [201, 201]
    assert search_limits == [201, 201]
