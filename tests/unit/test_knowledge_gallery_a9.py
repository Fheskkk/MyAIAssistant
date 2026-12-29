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
    def __init__(self, store=None) -> None:
        self.calls: list[str] = []
        self._store = store
        self._one = None
        self._all: list = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=()):
        flat = " ".join(str(sql).split())
        self.calls.append(flat)
        self._one = None
        self._all = []
        store = self._store
        if store is None:
            return self
        if "FOR UPDATE OF i" in flat:
            lib, doc_id = str(params[0]), str(params[1])
            item = store.items.get(doc_id)
            if (item is not None and item.get("library_id") == lib
                    and item.get("status") != "deleted" and not item.get("deleted_at")):
                self._one = (str(item.get("note") or ""),)
        elif flat.startswith("SELECT i.note, i.title, i.asset_id, d.filename"):
            lib, doc_id = str(params[0]), str(params[1])
            item = store.items.get(doc_id)
            if item is not None and item.get("library_id") == lib:
                self._one = (
                    str(item.get("note") or ""), str(item.get("title") or ""),
                    item.get("asset_id"), str(item.get("filename") or ""))
        elif flat.startswith("SELECT seq FROM knowledge_chunks"):
            doc_id = str(params[0])
            latest, _text = store.latest_version(doc_id)
            seqs = [row["seq"] for row in store.chunks.get((doc_id, latest), [])]
            self._all = [(seq,) for seq in seqs]
        elif flat.startswith("SELECT COALESCE(MAX(version), 0)"):
            doc_id = str(params[0])
            latest, _text = store.latest_version(doc_id)
            self._one = (latest,)
        return self

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._all)

    @contextlib.contextmanager
    def transaction(self):
        yield self


class _Writes:
    """文档/切片/向量写入替身：在内存 store 上模拟版本、切片与向量表联动。"""

    def __init__(self, store=None) -> None:
        self.calls: list = []
        self.store = store
        self.versions: dict[str, int] = {}
        self.vectors: dict[str, list[dict]] = {}

    def insert_upload_document(self, conn, header):
        self.calls.append(("insert_upload_document", header))
        if self.store is not None:
            self.store.sha_by_doc[header.doc_id] = header.sha256
        return True

    def set_modality(self, conn, doc_id, modality):
        self.calls.append(("set_modality", doc_id, modality))

    def insert_version(self, conn, doc_id, version, text, chunk_count):
        self.calls.append(("insert_version", doc_id, version, chunk_count))
        self.versions[doc_id] = version
        if self.store is not None:
            self.store.versions.setdefault(doc_id, {})[version] = text
            self.store.chunks[(doc_id, version)] = []

    def append_version(self, conn, doc_id, text, chunk_count):
        version = int(self.versions.get(doc_id, 0)) + 1
        self.versions[doc_id] = version
        self.calls.append(("append_version", doc_id, version))
        if self.store is not None:
            self.store.versions.setdefault(doc_id, {})[version] = text
            self.store.chunks[(doc_id, version)] = []
        return version

    def write_chunks(self, conn, doc_id, version, rows, *, upsert=False):
        self.calls.append(("write_chunks", doc_id, version, len(rows)))
        if self.store is not None:
            self.store.chunks[(doc_id, version)] = [
                {"seq": row.seq, "text": row.text, "metadata": dict(row.metadata)}
                for row in rows
            ]

    def update_chunk_metadata(self, conn, *, doc_id, version, seq, metadata,
                              library_id, filename):
        self.calls.append(("update_chunk_metadata", doc_id, version, seq))
        if self.store is None:
            return
        for row in self.store.chunks.get((doc_id, version), []):
            if row["seq"] == seq:
                row["metadata"] = dict(metadata)
        for vec in self.vectors.get(doc_id, []):
            if vec["version"] == version and vec["seq"] == seq:
                vec["metadata"] = {
                    **dict(metadata), "doc_id": doc_id, "version": version,
                    "seq": seq, "chunk_index": seq, "library_id": library_id,
                    "filename": filename,
                }

    def delete_vectors(self, conn, doc_id, *, version=None):
        self.calls.append(("delete_vectors", doc_id))
        if version is None:
            self.vectors.pop(doc_id, None)
        else:
            kept = [v for v in self.vectors.get(doc_id, []) if v["version"] != version]
            self.vectors[doc_id] = kept

    def simulate_reindex(self, library_id: str) -> None:
        """模拟补嵌：只为当前版本里还没有向量的切片写向量（向量 text = 切片文字）。"""
        if self.store is None:
            return
        for doc_id, item in self.store.items.items():
            if item.get("library_id") != library_id or item.get("status") == "deleted":
                continue
            version, _text = self.store.latest_version(doc_id)
            existing_keys = {
                (v["version"], v["seq"]) for v in self.vectors.get(doc_id, [])
            }
            bucket = self.vectors.setdefault(doc_id, [])
            for chunk in self.store.chunks.get((doc_id, version), []):
                key = (version, chunk["seq"])
                if key in existing_keys:
                    continue
                meta = {
                    **dict(chunk["metadata"]), "doc_id": doc_id,
                    "library_id": library_id, "version": version,
                    "chunk_index": chunk["seq"],
                }
                bucket.append({
                    "version": version, "seq": chunk["seq"],
                    "text": chunk["text"], "metadata": meta,
                })

    def delete_documents(self, conn, doc_ids):
        self.calls.append(("delete_documents", tuple(doc_ids)))
        if self.store is not None:  # 文档行删除 → 图库条目级联消失
            for doc_id in doc_ids:
                self.store.items.pop(doc_id, None)
                self.store.versions.pop(doc_id, None)
                self.vectors.pop(doc_id, None)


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
        self.versions: dict[str, dict[int, str]] = {}
        self.chunks: dict[tuple[str, int], list[dict]] = {}
        self.albums: dict[str, dict] = {}
        self.tags: dict[str, dict] = {}
        self.item_tags: dict[str, list[str]] = {}
        self.calls: list = []
        self.conn = _Conn(self)
        self.writes = None  # 由 _service 注入 _Writes 以便对齐/补嵌模拟访问向量

    def _connect(self):
        return self.conn

    def latest_version(self, doc_id: str) -> tuple[int, str]:
        table = self.versions.get(doc_id) or {}
        if not table:
            return 0, ""
        latest = max(table)
        return latest, table[latest]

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
            "note": str(kwargs.get("note") or ""),
            "deleted_at": None,
            "modality": "image",
            "created_at": "2026-12-18T00:00:00Z",
            "updated_at": "2026-12-18T00:00:00Z",
            "filename": kwargs["title"] or "IMG.png",
            "size": 3, "sha256": "x", "status": "ready",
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

    def item_by_doc(self, doc_id, *, include_deleted=False):
        for item in self.items.values():
            if item["doc_id"] == doc_id:
                if item.get("status") == "deleted" and not include_deleted:
                    return None
                return self._view(item)
        return None

    def items_by_asset(self, asset_id, *, include_deleted=False):
        out = [
            self._view(item) for item in self.items.values()
            if item.get("asset_id") == asset_id
            and (include_deleted or item.get("status") != "deleted")
        ]
        out.sort(key=lambda v: (_ts_key(v["created_at"]), v["doc_id"]), reverse=True)
        return out

    def _filter_in_libraries(self, library_ids, *, album_id=None, tag=None,
                             query=None, has_note=None):
        allowed = {str(x) for x in library_ids}
        rows = []
        for item in self.items.values():
            if item.get("library_id") not in allowed or item.get("status") == "deleted":
                continue
            if album_id and item.get("album_id") != album_id:
                continue
            view = self._view(item)
            if tag and not any(t["name"] == tag for t in view["tags"]):
                continue
            note = str(item.get("note") or "").strip()
            if has_note is True and not note:
                continue
            if has_note is False and note:
                continue
            if query and match_rank(view, query) is None:
                continue
            rows.append(view)
        rows.sort(key=lambda v: v["doc_id"], reverse=True)
        rows.sort(key=lambda v: _ts_key(v["created_at"]), reverse=True)
        return rows

    def list_items_in_libraries(self, library_ids, *, album_id=None, tag=None,
                                query=None, has_note=None, limit=50, before=None):
        rows = self._filter_in_libraries(
            library_ids, album_id=album_id, tag=tag, query=query, has_note=has_note)
        if before:
            bkey = (_ts_key(before[0]), str(before[1]))
            rows = [
                v for v in rows
                if (_ts_key(v["created_at"]), v["doc_id"]) < bkey
            ]
        return rows[:max(1, min(int(limit), 201))]

    def count_items_in_libraries(self, library_ids, *, album_id=None, tag=None,
                                 query=None, has_note=None):
        return len(self._filter_in_libraries(
            library_ids, album_id=album_id, tag=tag, query=query, has_note=has_note))

    def list_note_index_mismatches(self, chunk_profile=None):
        out = []
        for doc_id, item in self.items.items():
            if item.get("status") == "deleted" or item.get("deleted_at"):
                continue
            latest, text = self.latest_version(doc_id)
            note = str(item.get("note") or "")
            current_chunks = self.chunks.get((doc_id, latest), [])
            profile_ok = chunk_profile is None or any(
                (c.get("metadata") or {}).get("chunk_profile") == chunk_profile
                for c in current_chunks)
            if (latest == 0 or text != note
                    or (note.strip() and (not current_chunks or not profile_ok))):
                out.append({
                    "doc_id": doc_id, "library_id": item["library_id"],
                    "note": note, "title": item.get("title") or "",
                    "asset_id": item.get("asset_id"),
                    "filename": item.get("filename") or "",
                })
        return out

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
        view["url"] = f"/assets/{item['asset_id']}"
        return view

    def update_item(self, library_id, doc_id, fields, *, conn=None):
        self.items[doc_id].update(fields)
        if "title" in fields:
            self.items[doc_id]["filename"] = fields["title"] or "未命名图片"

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
             missing=(), events=None, trash_service=None,
             auto_reindex: bool = True) -> tuple[GalleryService, _GalleryStore]:
    store = _GalleryStore()
    writer = writes or _Writes()
    writer.store = store  # delete_documents 反映到替身表（级联语义）
    store.writes = writer
    reindex_hook = reindex
    if reindex_hook is None and auto_reindex:
        reindex_hook = writer.simulate_reindex
    service = GalleryService(
        store, _Libraries(type_, missing),
        writes=writer,
        asset_store=assets or _AssetStore(),
        reindex=reindex_hook,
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

    item = service.ingest_image(LIB, "IMG_0001.png", _image(), "png", title="海边", note="青岛", album_id=album["album_id"], tags="海,旅行", width=1280, height=960)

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

    service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")

    assert calls == [LIB]


def test_ingest_image_without_note_still_persists_original_and_item():
    """没写备注（也没配任何模型）照片照常入库，0 切片 0 向量，可按标签/文件名找到。"""
    reindex_calls: list = []
    service, store = _service(reindex=lambda lib: reindex_calls.append(lib))

    item = service.ingest_image(
        LIB, "IMG_42.png", _image(), "png", note="", tags="海边")
    store.items[item["doc_id"]]["filename"] = "IMG_42.png"

    assert item["note"] == ""
    assert "caption_preview" not in item and "caption_pending" not in item
    assert store.latest_version(item["doc_id"]) == (1, "")
    assert store.chunks[(item["doc_id"], 1)] == []
    assert service._writes.vectors.get(item["doc_id"], []) == []
    assert reindex_calls == []  # 没有文字切片时不发无意义的补嵌
    assert service.search(LIB, "IMG_42")["count"] == 1
    assert service.search(LIB, "海边")["items"][0]["match"] == "tag"


def test_ingest_with_note_indexes_note_text_into_vectors():
    """上传时写的备注直接成为正文并算出文字向量；向量只含备注文字、不含图片字节。"""
    service, store = _service()
    item = service.ingest_image(
        LIB, "family.png", _image(), "png", note="这是我女儿朵朵的周岁照")

    assert item["note"] == "这是我女儿朵朵的周岁照"
    assert store.latest_version(item["doc_id"])[1] == item["note"]
    vectors = service._writes.vectors[item["doc_id"]]
    assert [v["text"] for v in vectors] == ["这是我女儿朵朵的周岁照"]
    assert all(v["metadata"]["doc_id"] == item["doc_id"] for v in vectors)
    assert all(v["metadata"]["asset_id"] == item["asset_id"] for v in vectors)
    assert service.search(LIB, "朵朵")["items"][0]["match"] == "note"


def test_update_note_clears_old_vectors_and_indexes_new_note():
    """改备注后旧向量清掉、只按新备注重算向量；新词可搜、旧词不再从备注命中。"""
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(), "png", note="旧词苹果", title="猫")

    updated = service.update_item(LIB, item["doc_id"], {"note": "新词香蕉"})

    assert updated["note"] == "新词香蕉"
    version, text = store.latest_version(item["doc_id"])
    assert version == 2 and text == "新词香蕉"
    vectors = service._writes.vectors[item["doc_id"]]
    assert len(vectors) == 1
    assert vectors[0]["version"] == 2 and vectors[0]["text"] == "新词香蕉"
    assert service.search(LIB, "苹果")["count"] == 0
    assert service.search(LIB, "香蕉")["items"][0]["match"] == "note"


def test_clearing_note_removes_chunks_and_vectors_without_removing_item():
    """清空备注后旧检索内容清空，但照片原件与图库条目保留、还能按文件名搜到。"""
    service, store = _service()
    item = service.ingest_image(LIB, "keep.png", _image(), "png", note="准备删掉的说明")

    updated = service.update_item(LIB, item["doc_id"], {"note": "   "})

    assert updated["note"] == ""
    assert store.latest_version(item["doc_id"])[1] == ""
    assert service._writes.vectors.get(item["doc_id"], []) == []
    assert service.search(LIB, "删掉")["count"] == 0
    assert service.search(LIB, "keep")["count"] == 1


def test_note_embedding_failure_does_not_block_note_save():
    """向量服务故障时备注照样保存成功（嵌入与写备注解耦）。"""
    def _broken(_library_id):
        raise RuntimeError("embedding down")

    service, store = _service(reindex=_broken)
    item = service.ingest_image(LIB, "a.png", _image(), "png", note="断网也要存下的话")

    updated, wrote = service.set_note(LIB, item["doc_id"], "补充说明", mode="append")

    assert item["note"] == "断网也要存下的话"
    assert wrote is True and updated["note"] == "断网也要存下的话\n\n补充说明"
    assert store.latest_version(item["doc_id"])[1] == updated["note"]
    assert service.search(LIB, "断网也要存下的话")["count"] == 1


def test_set_note_modes_and_only_if_empty():
    """AI/用户写备注支持替换、追加、清空与不覆盖已有备注（only_if_empty）。"""
    service, _store = _service()
    item = service.ingest_image(LIB, "a.png", _image(), "png")

    filled, wrote = service.set_note(
        LIB, item["doc_id"], "第一张写的是朵朵", only_if_empty=True)
    assert wrote is True and filled["note"] == "第一张写的是朵朵"

    skipped, wrote = service.set_note(
        LIB, item["doc_id"], "不该覆盖", only_if_empty=True)
    assert wrote is False and skipped["note"] == "第一张写的是朵朵"

    appended, wrote = service.set_note(
        LIB, item["doc_id"], "补充：左边是她外婆", mode="append")
    assert wrote is True and appended["note"] == "第一张写的是朵朵\n\n补充：左边是她外婆"

    cleared, wrote = service.set_note(LIB, item["doc_id"], "", mode="replace")
    assert wrote is True and cleared["note"] == ""


def test_ingest_image_rejects_text_library():
    service, _store = _service(type_="text")

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")

    assert excinfo.value.code == "library_type_mismatch"


def test_ingest_image_rejects_diary_library():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image("diary", "a.png", _image(), "png", note="一只猫")

    assert excinfo.value.code == "library_readonly"


def test_duplicate_image_is_reported_as_item_exists():
    class _DedupWrites(_Writes):
        def insert_upload_document(self, conn, header):
            self.calls.append(("insert_upload_document", header))
            if self.store is not None:
                self.store.sha_by_doc[header.doc_id] = header.sha256
            return False

    service, _store = _service(writes=_DedupWrites())
    service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")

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

    first = service.ingest_image(LIB, "sea.png", raw, "png", title="旧标题", note="旧备注", album_id="alb_sea", tags=["旅行"])
    assert first["duplicate"] is False
    service.delete_item(LIB, first["doc_id"])
    assert store.items[first["doc_id"]]["status"] == "deleted"

    # 用户在最近删除之外重新上传同一文件（即便换了文件名、填了不同备注和标签）：直接恢复且不改原信息
    again = service.ingest_image(LIB, "renamed.png", raw, "png", note="新备注", tags=["别的"])
    assert again["duplicate"] is True
    assert again["doc_id"] == first["doc_id"]
    assert again["title"] == "旧标题"
    assert again["note"] == "旧备注"
    assert store.latest_version(again["doc_id"])[1] == "旧备注"
    assert again["album_id"] == "alb_sea"
    assert store.items[first["doc_id"]]["status"] == "ready"
    assert trash.list_items()["count"] == 0

    # 恢复后再传一次（此时已在正常图库）→ 才是 409 item_exists
    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "sea.png", raw, "png", note="傍晚的海")
    assert excinfo.value.code == "item_exists"
    assert excinfo.value.status == 409


def test_reupload_trashed_image_restore_failure_is_503_not_item_exists():
    """最近删除里的原件恢复失败时：如实报 503 恢复失败，绝不误报 409 已在图库。"""
    service, store = _service()
    raw = _image(b"restore-fails")
    first = service.ingest_image(LIB, "a.png", raw, "png", note="一只猫")
    service.delete_item(LIB, first["doc_id"])

    service._trash = _Trash(store, error=TrashError("storage_failed", 503, "磁盘故障"))
    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", raw, "png", note="一只猫")

    assert excinfo.value.code == "storage_failed"
    assert excinfo.value.status == 503
    assert store.items[first["doc_id"]]["status"] == "deleted"


def test_reupload_expired_trashed_image_is_ingested_as_new():
    """重传时对应回收条目刚好到期被清理：按全新图片正常入库，不报错也不误报重复。"""
    service, store = _service()
    raw = _image(b"expired-purged")
    first = service.ingest_image(LIB, "a.png", raw, "png", note="一只猫")
    service.delete_item(LIB, first["doc_id"])

    class _ExpiredTrash(_Trash):
        def restore_document(self, doc_id, **kwargs):
            # 模拟到期触发物理清理后抛 404：回收条目与文档行都已删除
            self.entries.pop(doc_id, None)
            self.store.items.pop(doc_id, None)
            raise TrashError("document_not_found", 404, "已到期清理")

    service._trash = _ExpiredTrash(store)
    item = service.ingest_image(LIB, "a.png", raw, "png", note="一只猫")
    assert item["duplicate"] is False
    assert item["doc_id"] == first["doc_id"]
    assert store.items[first["doc_id"]]["status"] == "ready"


def test_reference_asset_requires_existing_asset():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.reference_asset(LIB, "ast_missing", b"img", "png", note="一只猫")

    assert excinfo.value.code == "asset_not_found"


def test_reference_asset_links_without_copying_bytes():
    assets = _AssetStore(existing=("ast_chat",))
    service, store = _service(assets=assets)

    item = service.reference_asset(LIB, "ast_chat", b"img", "png", note="对话里收藏的图", source="chat_favorite")

    assert item["asset_id"] == "ast_chat"
    assert item["source"] == "chat_favorite"
    assert assets.saved == []  # 不复制字节


def test_ingest_image_rejects_unknown_album():
    service, _store = _service()

    with pytest.raises(GalleryError) as excinfo:
        service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫", album_id="alb_x")

    assert excinfo.value.code == "invalid_album"


# ---------------------------------------------------------------- 编辑


def test_update_item_note_and_tags():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫", tags="猫")

    updated = service.update_item(LIB, item["doc_id"], {
        "note": "家里那只", "tags": ["猫", "橘猫"], "title": "橘子"})

    assert updated["note"] == "家里那只"
    assert {tag["name"] for tag in updated["tags"]} == {"猫", "橘猫"}
    assert updated["title"] == "橘子"


def test_update_item_rejects_overlong_note_and_bad_album():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="原备注")

    with pytest.raises(GalleryError) as long_note:
        service.update_item(LIB, item["doc_id"], {"note": "字" * 50001})
    assert long_note.value.code == "invalid_note"
    assert long_note.value.status == 400
    assert store.items[item["doc_id"]]["note"] == "原备注"

    with pytest.raises(GalleryError) as bad_album:
        service.update_item(LIB, item["doc_id"], {"album_id": "alb_none"})
    assert bad_album.value.code == "invalid_album"


def test_long_note_splits_into_chunks_with_consistent_doc_metadata():
    """很长（远超 embedding 单次长度）的备注会切块，每片仍挂在同一个条目与原图编号下。"""
    service, store = _service()
    paragraph_a = "。这是第一段关于朵朵的故事，记录了她第一次走路的样子。" * 45  # ~30*45=1350 字
    paragraph_b = "无句读补充说明" * 220  # 单段无标点超长内容，验证硬上限切分
    long_note = f"{paragraph_a}\n\n{paragraph_b}\n\n结尾词：外婆的银镯子"

    item = service.ingest_image(
        LIB, "long_note.png", _image(b"long"), "png", note=long_note, title="朵朵")

    version, text = store.latest_version(item["doc_id"])
    assert version == 1 and text == long_note
    chunks = store.chunks[(item["doc_id"], 1)]
    assert len(chunks) > 1
    assert [c["seq"] for c in chunks] == list(range(len(chunks)))
    from src.retrieval.config import embedding_input_char_budget
    assert all(len(c["text"]) <= embedding_input_char_budget() for c in chunks)
    joined = "".join(c["text"] for c in chunks)
    assert "结尾词：外婆的银镯子" in joined
    assert "无句读补充说明" in joined

    # 所有切片都属于同一个 doc_id / asset_id / library_id，元数据齐全
    for idx, chunk in enumerate(chunks):
        meta = chunk["metadata"]
        assert meta["library_id"] == LIB and meta["asset_id"] == item["asset_id"]
        assert meta["title"] == "朵朵" and meta["filename"] == "long_note.png"
        assert meta["modality"] == "image" and meta["chunk_index"] == idx

    # 向量每片对应同一条目编号，没有拆成多张图
    vectors = service._writes.vectors[item["doc_id"]]
    assert len(vectors) == len(chunks)
    assert all(v["metadata"]["doc_id"] == item["doc_id"] for v in vectors)
    assert all(v["metadata"]["asset_id"] == item["asset_id"] for v in vectors)

    # 改成长新备注后旧版本向量全部清掉，只剩新版本向量
    updated = service.update_item(
        LIB, item["doc_id"], {"note": "简短的新备注：已确认身份"})
    new_version, _ = store.latest_version(updated["doc_id"])
    assert new_version == 2
    vectors = service._writes.vectors[updated["doc_id"]]
    assert len(vectors) == 1 and vectors[0]["version"] == 2
    assert vectors[0]["text"] == "简短的新备注：已确认身份"


def test_update_title_only_syncs_metadata_without_recomputing_vectors():
    """只改标题时不重切正文、不重新算向量（向量只跟备注文字走），但向量元数据里的标题同步更新。"""
    service, store = _service()
    item = service.ingest_image(
        LIB, "orig.png", _image(b"t"), "png", note="固定备注内容", title="旧标题")
    before_vectors = [dict(v) for v in service._writes.vectors[item["doc_id"]]]
    before_calls = len(service._writes.calls)

    updated = service.update_item(LIB, item["doc_id"], {"title": "新标题"})

    assert updated["title"] == "新标题"
    assert store.latest_version(item["doc_id"]) == (1, "固定备注内容")
    assert not any(c[0] in ("append_version", "write_chunks", "delete_vectors")
                   for c in service._writes.calls[before_calls:])
    after_vectors = service._writes.vectors[item["doc_id"]]
    assert [v["text"] for v in after_vectors] == [v["text"] for v in before_vectors]
    assert all(v["metadata"]["title"] == "新标题" for v in after_vectors)


def test_reconcile_note_index_repairs_drift_once():
    """升级后旧描述正文与备注不一致的条目：启动对齐为备注正文，且重复执行不重复建版本。"""
    service, store = _service()
    a = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="我的手写备注")
    b = service.ingest_image(LIB, "b.png", _image(b"b"), "png", note="")

    # 模拟旧数据：正文版本里还是旧描述（或占位词），向量也还是旧的
    store.versions[a["doc_id"]][1] = "旧机械描述：一只猫坐在沙发上"
    store.chunks[(a["doc_id"], 1)] = [{
        "seq": 0, "text": "旧机械描述：一只猫坐在沙发上",
        "metadata": {"chunk_index": 0, "title": "a", "filename": "a.png",
                     "library_id": LIB, "asset_id": a["asset_id"]},
    }]
    service._writes.vectors[a["doc_id"]] = [{
        "version": 1, "seq": 0, "text": "旧机械描述：一只猫坐在沙发上", "metadata": {},
    }]
    store.versions[b["doc_id"]][1] = "（图片）"

    report = service.reconcile_note_index()

    assert report["rebuilt"] == 2 and report["failed"] == 0
    assert store.latest_version(a["doc_id"]) == (2, "我的手写备注")
    assert store.latest_version(b["doc_id"]) == (2, "")
    assert service._writes.vectors[a["doc_id"]][0]["text"] == "我的手写备注"
    assert service._writes.vectors.get(b["doc_id"], []) == []
    assert service.search(LIB, "猫坐")["count"] == 0

    second = service.reconcile_note_index()
    assert second["rebuilt"] == 0 and second["failed"] == 0
    assert store.latest_version(a["doc_id"]) == (2, "我的手写备注")


def test_reconcile_note_index_rebuilds_chunks_with_stale_chunk_profile():
    """旧口径（没有当前 chunk_profile 标记）的图库备注切片会被启动对齐按新口径重建一次。"""
    service, store = _service()
    item = service.ingest_image(
        LIB, "old_profile.png", _image(b"old"), "png", note="旧口径备注内容")
    for chunk in store.chunks[(item["doc_id"], 1)]:
        chunk["metadata"].pop("chunk_profile", None)

    report = service.reconcile_note_index()

    assert report["rebuilt"] == 1 and report["failed"] == 0
    latest, text = store.latest_version(item["doc_id"])
    assert latest == 2 and text == "旧口径备注内容"
    chunks = store.chunks[(item["doc_id"], 2)]
    assert chunks and all(
        c["metadata"]["chunk_profile"] == service._chunk_profile for c in chunks)
    assert service.reconcile_note_index()["rebuilt"] == 0


def test_album_delete_unfiles_items_instead_of_deleting_them():
    service, store = _service()
    album = service.create_album(LIB, {"name": "旅行"})["album"]
    item = service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫", album_id=album["album_id"])

    result = service.delete_album(LIB, album["album_id"])

    assert result["items_unfiled"] == 1
    assert store.get_item(LIB, item["doc_id"])["album_id"] is None


def test_tag_delete_untags_items():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫", tags="猫")
    tag_id = store.item_tags[item["doc_id"]][0]

    result = service.delete_tag(LIB, tag_id)

    assert result["items_untagged"] == 1
    assert store.item_tags[item["doc_id"]] == []


# ---------------------------------------------------------------- 最近删除（统一回收站委托）


def test_delete_item_delegates_to_unified_trash():
    service, store = _service()
    trash = service._trash
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫")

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
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="青岛")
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
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫")
    service.delete_item(LIB, item["doc_id"])

    restored = service.restore(LIB, item["doc_id"])

    assert restored["restored"] is True
    assert restored["item"]["deleted_at"] is None
    assert restored["item"]["status"] == "ready"
    assert ("restore_document", item["doc_id"], LIB, "gallery") in service._trash.calls
    assert store.items[item["doc_id"]]["status"] == "ready"


def test_restore_rejects_item_not_in_trash():
    service, _store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫")

    with pytest.raises(GalleryError) as excinfo:
        service.restore(LIB, item["doc_id"])

    assert excinfo.value.code == "item_not_found" and excinfo.value.status == 404


def test_purge_trash_requires_confirm_and_delegates_true_delete():
    service, store = _service()
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫")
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
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫")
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
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫")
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
    item = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫")

    with pytest.raises(GalleryError) as excinfo:
        service.delete_item(LIB, item["doc_id"])

    assert excinfo.value.code == "unavailable" and excinfo.value.status == 503


# ---------------------------------------------------------------- 批量与检索


def test_batch_reports_per_item_failures():
    service, _store = _service()
    first = service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")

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
    service.ingest_image(LIB, "a.png", _image(), "png", note="青岛旅行")

    with pytest.raises(GalleryError) as excinfo:
        service.search(LIB, "  ")
    assert excinfo.value.code == "invalid_query"

    hit = service.search(LIB, "青岛")
    assert hit["count"] == 1
    assert hit["items"][0]["match"] == "note"


def test_storage_passes_through_counts():
    service, _store = _service()
    service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")

    usage = service.storage(LIB)

    assert usage["items"] == 1
    assert usage["trash_items"] == 0


# ---------------------------------------------------------------- 生命周期事件


def test_gallery_ingest_and_reference_emit_document_added():
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    assets = _AssetStore(existing=("ast_chat",))
    service, _store = _service(assets=assets, events=LifecycleEvents(sink=sink))

    item = service.ingest_image(LIB, "nested/IMG_0001.png", _image(), "png", note="海边日落", title="海边")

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

    referenced = service.reference_asset(LIB, "ast_chat", b"img", "png", note="对话里收藏的图", source="chat_favorite")
    added = sink.of_type("knowledge_document_added")
    assert len(added) == 2
    assert added[1].payload["doc_id"] == referenced["doc_id"]
    assert added[1].payload["asset_id"] == "ast_chat"


def test_gallery_trash_purge_emit_document_removed_with_reasons():
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    service, _store = _service(events=LifecycleEvents(sink=sink))
    item = service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")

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
    item = service.ingest_image(LIB, "a.png", _image(), "png", note="一只猫")
    assert item["doc_id"]
    assert service.delete_item(LIB, item["doc_id"])["trash"] is True


def test_gallery_restore_emits_document_added_marked_restored():
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    service, _store = _service(events=LifecycleEvents(sink=sink))
    item = service.ingest_image(LIB, "restore.png", _image(), "png", note="一只猫", title="猫")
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
    filed = service.ingest_image(LIB, "a.png", _image(b"a"), "png", note="一只猫", album_id=album["album_id"])
    unfiled = service.ingest_image(LIB, "b.png", _image(b"b"), "png", note="一只狗")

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
        item = service.ingest_image(LIB, f"{index}.png", _image(str(index).encode()), "png", note="一只猫")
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
    """四条各在一档命中字段的条目（同一关键词「海」）+ 一条不命中的。"""
    fixtures = [
        # (文件名, 标题, 备注, 标签)
        ("t.png", "海", "", ""),
        ("tag.png", "无题标签", "", "海"),
        ("note.png", "无题备注", "海", ""),
        ("海上文件.png", "无题文件", "", ""),
        ("none.png", "无关", "无关", ""),
    ]
    ids = {}
    for filename, title, note, tags in fixtures:
        item = service.ingest_image(LIB, filename, _image(filename.encode()), "png", title=title, note=note, tags=tags)
        store.items[item["doc_id"]]["filename"] = filename
        ids[filename] = item["doc_id"]
    return ids


def test_search_ranks_title_over_tag_over_note_over_filename():
    service, store = _service()
    ids = _seed_search_items(service, store)

    result = service.search(LIB, "海", limit=20)

    assert result["total"] == 4
    assert [item["match"] for item in result["items"]] == [
        "title", "tag", "note", "file"]
    assert [item["doc_id"] for item in result["items"]] == [
        ids["t.png"], ids["tag.png"], ids["note.png"], ids["海上文件.png"]]
    assert ids["none.png"] not in {item["doc_id"] for item in result["items"]}
    for item in result["items"]:
        assert "caption_preview" not in item and "caption_pending" not in item


def test_search_tie_break_is_created_at_then_doc_id_desc_and_stable():
    service, store = _service()
    ids = {}
    for index, stamp in enumerate(("2026-12-10T00:00:00Z", "2026-12-12T00:00:00Z",
                                   "2026-12-11T00:00:00Z", "2026-12-12T00:00:00Z")):
        item = service.ingest_image(LIB, f"same{index}.png", _image(str(index).encode()), "png", note="海边", title="海边")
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
        item = service.ingest_image(LIB, f"page{index}.png", _image(str(index).encode()), "png", note="一只猫")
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
    item = service.ingest_image(LIB, "seaside.png", _image(), "png", title="山", note="海边的山", tags=[])
    store.items[item["doc_id"]]["filename"] = "seaside.png"

    note_hit = service.search(LIB, "海边")
    assert [entry["match"] for entry in note_hit["items"]] == ["note"]

    file_hit = service.search(LIB, "seaside")
    assert [entry["match"] for entry in file_hit["items"]] == ["file"]

    both = service.ingest_image(LIB, "beach.png", _image(b"beach"), "png", note="海边", title="beach")
    title_hit = service.search(LIB, "beach")
    assert title_hit["items"][0]["doc_id"] == both["doc_id"]
    assert title_hit["items"][0]["match"] == "title"

    empty = service.search(LIB, "不存在")
    assert empty["items"] == [] and empty["count"] == 0 and empty["total"] == 0
    assert empty["next_cursor"] is None


def test_search_supports_unfiled_filter_and_rejects_album_conflict():
    service, store = _service()
    album = service.create_album(LIB, {"name": "旅行"})["album"]
    filed = service.ingest_image(LIB, "filed.png", _image(b"1"), "png", note="海", title="海", album_id=album["album_id"])
    unfiled = service.ingest_image(LIB, "unfiled.png", _image(b"2"), "png", note="海", title="海")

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
        item = service.ingest_image(LIB, f"badcur{index}.png", _image(f"bc{index}".encode()), "png", note="猫", title="猫")
        store.items[item["doc_id"]]["created_at"] = f"2026-12-1{index}T00:00:00Z"

    first = service.search(LIB, "猫", limit=2)
    first_ids = [item["doc_id"] for item in first["items"]]
    bad_timestamp = encode_cursor("not-a-timestamp", "1:kdoc_x")
    assert bad_timestamp
    # base64 可解码，但时间戳非法：降级第一页，不抛 5xx
    degraded = service.search(LIB, "猫", limit=2, cursor=bad_timestamp)
    assert [item["doc_id"] for item in degraded["items"]] == first_ids

    valid_ts = "2026-12-11T00:00:00Z"
    for bad_right in ("0:kdoc_x", "5:kdoc_x", "6:kdoc_x", "7:kdoc_x", "abc:kdoc_x",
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
    item = service.ingest_image(LIB, "norm.png", _image(b"norm"), "png", note="猫", title="猫")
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


def test_match_rank_covers_note_full_length_lowercase_and_unique_rank_map():
    assert set(MATCH_FIELD_BY_RANK) == {1, 2, 3, 4}
    assert set(MATCH_FIELD_BY_RANK.values()) == {"title", "tag", "note", "file"}
    long_note = "x" * 300 + "秘密"
    item = {"title": "", "tags": [], "note": long_note, "filename": "a.png"}
    assert match_rank(item, "秘密") == 3
    assert match_rank({"title": "", "tags": [], "note": "", "filename": "秘密.png"}, "秘密") == 4
    assert match_rank(item, "不存在") is None
    # 与 SQL ILIKE 同口径：逐字符小写比较，不做 casefold 膨胀（ß 不等于 ss）
    assert match_rank({"title": "ABC"}, "abc") == 1
    assert match_rank({"title": "straße"}, "STRASSE") is None


def test_search_long_note_beyond_200_chars_matches_as_note():
    """超过 200 字的长备注后半段关键词也能在图库搜索命中，且不再返回任何 caption 字段。"""
    service, store = _service()
    long_note = "x" * 250 + "稀有词"
    item = service.ingest_image(
        LIB, "long.png", _image(b"long"), "png", note=long_note, title="无题")

    hit = service.search(LIB, "稀有词")

    assert hit["count"] == 1
    assert hit["items"][0]["doc_id"] == item["doc_id"]
    assert hit["items"][0]["match"] == "note"
    assert hit["items"][0]["note"] == long_note
    assert "caption_preview" not in hit["items"][0]


def test_list_items_limit_200_still_returns_next_cursor_and_all_items():
    service, _store = _service()
    for index in range(202):
        service.ingest_image(LIB, f"many{index}.png", _image(f"many-{index}".encode()), "png", note="一只猫")

    first = service.list_items(LIB, limit=200)
    assert first["count"] == 200 and first["next_cursor"]
    second = service.list_items(LIB, limit=200, cursor=first["next_cursor"])
    assert second["count"] == 2 and second["next_cursor"] is None
    seen = [item["doc_id"] for item in first["items"] + second["items"]]
    assert len(seen) == len(set(seen)) == 202


def test_search_limit_100_still_returns_next_cursor_and_all_items():
    service, _store = _service()
    for index in range(105):
        service.ingest_image(LIB, f"hit{index}.png", _image(f"hit-{index}".encode()), "png", note="海", title="海")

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
