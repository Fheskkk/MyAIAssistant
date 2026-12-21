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
from src.knowledge.gallery.store import new_id, normalize_names
from src.knowledge.trash import TrashError

LIB = "gallery"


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

    def insert_upload_document(self, conn, header):
        self.calls.append(("insert_upload_document", header))
        return True

    def set_modality(self, conn, doc_id, modality):
        self.calls.append(("set_modality", doc_id, modality))

    def insert_version(self, conn, doc_id, version, text, chunk_count):
        self.calls.append(("insert_version", doc_id, version, chunk_count))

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
        self.items[kwargs["doc_id"]] = {
            **kwargs,
            "deleted_at": None,
            "modality": "image",
            "created_at": "2026-12-18T00:00:00Z",
            "updated_at": "2026-12-18T00:00:00Z",
            "filename": kwargs["title"] or "IMG.png",
            "size": 3, "sha256": "x", "status": "ready", "caption_preview": "",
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

    def list_items(self, library_id, *, album_id=None, tag=None, query=None,
                   limit=50, before=None, deleted=False):
        rows = []
        for item in self.items.values():
            is_deleted = item.get("status") == "deleted"
            if is_deleted is not bool(deleted):
                continue
            if album_id and item["album_id"] != album_id:
                continue
            rows.append(self._view(item))
        return rows[:limit]

    def _view(self, item):
        view = dict(item)
        view["tags"] = [
            {"tag_id": tid, "name": self.tags[tid]["name"]}
            for tid in self.item_tags.get(item["doc_id"], []) if tid in self.tags
        ]
        view["modality"] = "image"
        view.setdefault("caption_preview", "")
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
             missing=(), trash_service=None) -> tuple[GalleryService, _GalleryStore]:
    store = _GalleryStore()
    writer = writes or _Writes()
    writer.store = store  # delete_documents 反映到替身表（级联语义）
    service = GalleryService(
        store, _Libraries(type_, missing),
        writes=writer,
        asset_store=assets or _AssetStore(),
        reindex=reindex,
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


def test_ingest_image_rejects_empty_caption():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(), "png", "   ")

    assert excinfo.value.code == "caption_empty"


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
            return False

    service, _store = _service(writes=_DedupWrites())
    service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(), "png", "一只猫")

    assert excinfo.value.code == "item_exists"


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
