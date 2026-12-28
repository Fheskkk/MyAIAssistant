"""统一「最近删除」回收站：回收目录落盘、共享资产保护、恢复/清空/到期、整库回收、
同名冲突、配置保留天数与边界拒绝。

只用 tmp_path 里的真实 AssetStore 与内存替身 TrashStore（不连接 PostgreSQL；真实
SQL/迁移在 tests/integration/test_knowledge_libraries_pg.py 覆盖，未配置 DSN 时跳过）。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from src.common.config_lifecycle import semantic_problems
from src.knowledge.config import TRASH_RETENTION_DAYS, load_trash_config
from src.knowledge.trash import TrashError, TrashService
from src.storage.assets import AssetStore

UTC = timezone.utc


class _UniqueViolationError(Exception):
    sqlstate = "23505"


class _FakeTrashStore:
    """与 TrashStore 同形状的内存替身（保留事务语义的结果：状态、墓碑、条目、文件）。"""

    def __init__(self) -> None:
        self.libraries: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}
        self.items: dict[str, dict] = {}
        self.files: dict[str, list[dict]] = {}
        self.doc_tombstones: set[str] = set()
        self.lib_tombstones: set[str] = set()
        self.vectors: set[str] = set()
        self.event_assets: set[str] = set()
        self.calls: list = []
        self.fail_writes = False
        self._file_seq = 0

    # ---- 准备数据
    def add_library(self, library_id: str, **kw) -> dict:
        row = {
            "library_id": library_id,
            "name": kw.get("name", library_id),
            "description": kw.get("description", ""),
            "type": kw.get("type", "text"),
            "builtin": kw.get("builtin"),
            "source_kind": kw.get("source_kind", "upload"),
            "embedding_space_id": kw.get("embedding_space_id"),
            "status": kw.get("status", "active"),
            "revision": 1,
        }
        self.libraries[library_id] = row
        return row

    def add_doc(self, doc_id: str, **kw) -> dict:
        row = {
            "doc_id": doc_id,
            "filename": kw.get("filename", "notes.md"),
            "library_id": kw.get("library_id", "notes"),
            "asset_id": kw.get("asset_id"),
            "sha256": kw.get("sha256", "x"),
            "scope": kw.get("scope", "permanent"),
            "mode": kw.get("mode", "document"),
            "status": kw.get("status", "ready"),
            "ext": kw.get("ext", "md"),
            "size": int(kw.get("size", 0)),
            "modality": kw.get("modality", "text"),
            "is_gallery": bool(kw.get("is_gallery")),
        }
        self.docs[doc_id] = row
        self.vectors.add(doc_id)
        return row

    def _lib_name(self, item: dict) -> str:
        lib = self.libraries.get(item["library_id"])
        if lib is not None and lib.get("name"):
            return str(lib["name"])
        return str((item.get("metadata") or {}).get("library_name")
                   or item["library_id"])

    def _view(self, item: dict) -> dict:
        view = dict(item)
        view["library_name"] = self._lib_name(item)
        return view

    def _put_files(self, trash_id: str, library_id: str, files) -> None:
        rows = []
        for row in files or ():
            self._file_seq += 1
            rows.append({
                "file_id": f"trf_{self._file_seq}",
                "trash_id": trash_id,
                "doc_id": row.get("doc_id"),
                "library_id": row.get("library_id") or library_id,
                "asset_id": row.get("asset_id"),
                "ext": row.get("ext") or "",
                "original_filename": row.get("original_filename") or "",
                "trash_path": row.get("trash_path") or "",
                "size": int(row.get("size") or 0),
                "storage": row.get("storage") or "moved",
            })
        self.files[trash_id] = rows

    def _new_item(self, **kw) -> dict:
        item = {
            "trash_id": kw["trash_id"],
            "item_type": kw["item_type"],
            "library_id": kw["library_id"],
            "doc_id": kw.get("doc_id"),
            "filename": kw.get("filename", ""),
            "size": int(kw.get("size") or 0),
            "asset_id": kw.get("asset_id"),
            "trash_path": kw.get("trash_path"),
            "deleted_at": kw["deleted_at"],
            "expires_at": kw["expires_at"],
            "metadata": dict(kw.get("metadata") or {}),
        }
        self.items[item["trash_id"]] = item
        return item

    # ---- 读
    def document(self, doc_id):
        row = self.docs.get(str(doc_id))
        return dict(row) if row is not None else None

    def library(self, library_id):
        row = self.libraries.get(str(library_id))
        return dict(row) if row is not None else None

    def library_docs(self, library_id):
        return [dict(row) for row in self.docs.values()
                if row["library_id"] == str(library_id)]

    def active_library_name_conflict(self, name, *, exclude_library_id=""):
        for lib in self.libraries.values():
            if (lib["name"] == name and lib["library_id"] != exclude_library_id
                    and lib["status"] != "archived" and lib.get("builtin") is None):
                return lib["library_id"]
        return None

    def trash_item(self, trash_id):
        item = self.items.get(str(trash_id))
        return self._view(item) if item is not None else None

    def trash_item_for_doc(self, doc_id):
        for item in self.items.values():
            if item["doc_id"] == str(doc_id) and item["item_type"] in ("document", "gallery"):
                return self._view(item)
        return None

    def library_trash_item(self, library_id):
        for item in self.items.values():
            if item["library_id"] == str(library_id) and item["item_type"] == "library":
                return self._view(item)
        return None

    def doc_trash_items_for_library(self, library_id):
        return [self._view(item) for item in self.items.values()
                if item["library_id"] == str(library_id)
                and item["item_type"] in ("document", "gallery")]

    def trash_files(self, trash_id):
        return [dict(row) for row in self.files.get(str(trash_id), [])]

    def _ordered(self, library_id=None, before=None, item_types=None):
        types = {str(item) for item in (item_types or ()) if str(item).strip()}
        rows = [item for item in self.items.values()
                if (not library_id or item["library_id"] == str(library_id))
                and (not types or item["item_type"] in types)]
        rows.sort(key=lambda item: (item["deleted_at"], item["trash_id"]), reverse=True)
        if before is not None:
            ts = datetime.fromisoformat(str(before[0]).replace("Z", "+00:00"))
            rows = [item for item in rows
                    if (item["deleted_at"], item["trash_id"]) < (ts, str(before[1]))]
        return rows

    def list_items(self, *, library_id=None, limit=50, before=None, item_types=None):
        rows = self._ordered(
            library_id=library_id, before=before, item_types=item_types)[: int(limit)]
        return [self._view(item) for item in rows]

    def all_items(self, library_id=None, item_types=None):
        return [self._view(item) for item in self._ordered(
            library_id=library_id, item_types=item_types)]

    def expired_items(self, now, *, library_id=None):
        return [self._view(item) for item in self.items.values()
                if not library_id or item["library_id"] == str(library_id)
                if item["expires_at"] <= now]

    def asset_referenced_excluding(self, asset_id, exclude_doc_ids=()):
        if str(asset_id) in self.event_assets:
            return True
        excluded = {str(item) for item in (exclude_doc_ids or ())}
        for doc in self.docs.values():
            if (doc.get("asset_id") == asset_id and doc.get("status") != "deleted"
                    and doc["doc_id"] not in excluded):
                return True
        for item in self.items.values():
            if (item.get("asset_id") == asset_id
                    and str(item.get("doc_id") or "") not in excluded):
                return True
        for rows in self.files.values():
            for row in rows:
                if (row.get("asset_id") == asset_id
                        and str(row.get("doc_id") or "") not in excluded):
                    return True
        return False

    # ---- 写
    def trash_document(self, doc_id, *, item_type, trash_id, filename,
                       library_id, size, asset_id, trash_path, deleted_at,
                       expires_at, metadata, files=(), reason="document_trashed"):
        self.calls.append(("trash_document", doc_id))
        if self.fail_writes:
            raise RuntimeError("simulated db failure")
        row = self.docs.get(str(doc_id))
        if row is None or row["status"] == "deleted":
            return False
        if self.trash_item_for_doc(doc_id) is not None:
            return False
        row["status"] = "deleted"
        self.doc_tombstones.add(str(doc_id))
        self.vectors.discard(str(doc_id))
        self._new_item(
            trash_id=trash_id, item_type=item_type, library_id=library_id,
            doc_id=str(doc_id), filename=filename, size=size, asset_id=asset_id,
            trash_path=trash_path, deleted_at=deleted_at, expires_at=expires_at,
            metadata=metadata,
        )
        self._put_files(trash_id, library_id, files)
        return True

    def restore_document(self, doc_id):
        item = next((row for row in self.items.values()
                     if row["doc_id"] == str(doc_id)
                     and row["item_type"] in ("document", "gallery")), None)
        if item is None:
            return None
        files = [dict(row) for row in self.files.get(item["trash_id"], [])]
        previous = str(item["metadata"].get("previous_status") or "ready")
        if previous == "deleted":
            previous = "ready"
        if str(doc_id) in self.docs:
            self.docs[str(doc_id)]["status"] = previous
        self.doc_tombstones.discard(str(doc_id))
        self.files.pop(item["trash_id"], None)
        self.items.pop(item["trash_id"], None)
        return {"item": dict(item), "files": files}

    def trash_library(self, library_id, *, trash_id, filename, size,
                      deleted_at, expires_at, metadata, files=()):
        if self.fail_writes:
            raise RuntimeError("simulated db failure")
        key = str(library_id)
        lib = self.libraries.get(key)
        if lib is None or lib["status"] == "archived":
            return False
        if self.library_trash_item(key) is not None:
            return False
        docs = [doc for doc in self.docs.values() if doc["library_id"] == key]
        existing_items = [row for row in self.items.values()
                          if row["library_id"] == key
                          and row["item_type"] in ("document", "gallery")]
        existing_files = []
        for item in existing_items:
            existing_files.extend(self.files.get(item["trash_id"], []))
        merged_metadata = dict(metadata or {})
        doc_statuses = dict(merged_metadata.get("doc_statuses") or {})
        for item in existing_items:
            if item.get("doc_id"):
                previous = str(
                    (item.get("metadata") or {}).get("previous_status") or "ready")
                doc_statuses[item["doc_id"]] = (
                    previous if previous != "deleted" else "ready")
        for doc in docs:
            if doc["doc_id"] not in doc_statuses:
                doc_statuses[doc["doc_id"]] = (
                    doc["status"] if doc["status"] != "deleted" else "ready")
        merged_metadata["doc_statuses"] = doc_statuses
        merged_metadata["document_count"] = len(docs)
        merged_files = []
        seen = set()
        for row in existing_files:
            marker = (str(row.get("doc_id") or ""), str(row.get("trash_path") or ""))
            if marker in seen:
                continue
            seen.add(marker)
            merged_files.append({
                "doc_id": row.get("doc_id"), "library_id": row.get("library_id") or key,
                "asset_id": row.get("asset_id"), "ext": row.get("ext"),
                "original_filename": row.get("original_filename"),
                "trash_path": row.get("trash_path"), "size": row.get("size"),
                "storage": row.get("storage"),
            })
        for row in files or ():
            marker = (str(row.get("doc_id") or ""), str(row.get("trash_path") or ""))
            if marker in seen:
                continue
            seen.add(marker)
            merged_files.append(row)
        self.lib_tombstones.add(key)
        for doc in docs:
            self.doc_tombstones.add(doc["doc_id"])
            self.vectors.discard(doc["doc_id"])
            doc["status"] = "deleted"
        lib["status"] = "archived"
        lib["revision"] = int(lib.get("revision") or 0) + 1
        for old_id in [row["trash_id"] for row in existing_items]:
            self.items.pop(old_id, None)
            self.files.pop(old_id, None)
        self._new_item(
            trash_id=trash_id, item_type="library", library_id=key,
            doc_id=None, filename=filename, size=size, asset_id=None,
            trash_path=None, deleted_at=deleted_at, expires_at=expires_at,
            metadata=merged_metadata,
        )
        self._put_files(trash_id, key, merged_files)
        return True

    def restore_library(self, trash_id, *, doc_statuses=None):
        item = self.items.get(str(trash_id))
        if item is None or item["item_type"] != "library":
            return None
        key = item["library_id"]
        lib = self.libraries.get(key)
        if lib is None:
            return None
        for other in self.libraries.values():
            if (other["library_id"] != key and other["name"] == lib["name"]
                    and other["status"] != "archived" and other.get("builtin") is None):
                raise _UniqueViolationError("duplicate library name")
        files = [dict(row) for row in self.files.get(str(trash_id), [])]
        lib["status"] = "active"
        statuses = doc_statuses if isinstance(doc_statuses, dict) else {}
        for doc in self.docs.values():
            if doc["library_id"] == key:
                status = str(statuses.get(doc["doc_id"]) or "ready")
                doc["status"] = "ready" if status == "deleted" else status
                self.doc_tombstones.discard(doc["doc_id"])
        self.lib_tombstones.discard(key)
        self.files.pop(str(trash_id), None)
        self.items.pop(str(trash_id), None)
        return {"item": dict(item), "files": files}

    def purge_document(self, trash_id):
        item = self.items.get(str(trash_id))
        if item is None or item["item_type"] == "library":
            return None
        files = [dict(row) for row in self.files.get(str(trash_id), [])]
        self.files.pop(str(trash_id), None)
        self.items.pop(str(trash_id), None)
        removed = 0
        if item["doc_id"]:
            self.doc_tombstones.add(item["doc_id"])
            if self.docs.pop(item["doc_id"], None) is not None:
                removed = 1
            self.vectors.discard(item["doc_id"])
        return {"item": dict(item), "files": files,
                "documents_removed": removed, "libraries_removed": 0}

    def purge_library(self, trash_id):
        item = self.items.get(str(trash_id))
        if item is None or item["item_type"] != "library":
            return None
        files = [dict(row) for row in self.files.get(str(trash_id), [])]
        self.files.pop(str(trash_id), None)
        self.items.pop(str(trash_id), None)
        key = item["library_id"]
        docs = [doc for doc in self.docs.values() if doc["library_id"] == key]
        self.lib_tombstones.add(key)
        for doc in docs:
            self.doc_tombstones.add(doc["doc_id"])
            self.vectors.discard(doc["doc_id"])
            self.docs.pop(doc["doc_id"], None)
        deleted = self.libraries.pop(key, None)
        return {"item": dict(item), "files": files,
                "documents_removed": len(docs),
                "libraries_removed": 1 if deleted is not None else 0}


class _Access:
    def __init__(self, authorised=()) -> None:
        self.authorised = set(authorised)
        self.calls: list = []

    def authorised_ids(self):
        return frozenset(self.authorised)

    def set_access(self, library_id, ai_access):
        self.calls.append((library_id, bool(ai_access)))
        if ai_access:
            self.authorised.add(library_id)
        else:
            self.authorised.discard(library_id)
        return {}


def _digest(*parts) -> str:
    return hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()


def _setup(tmp_path, *, retention_days=30, sink=None):
    asset_store = AssetStore(tmp_path)
    store = _FakeTrashStore()
    store.add_library("notes", name="笔记库")
    store.add_library("diary", name="日记", builtin="diary")
    store.add_library("gallery", name="图库", builtin="gallery", type="image",
                      source_kind="gallery")
    access = _Access({"notes"})
    reindexed: list[str] = []
    clock = [datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)]
    events = None
    if sink is not None:
        from src.knowledge.lifecycle_events import LifecycleEvents

        events = LifecycleEvents(sink=sink)
    service = TrashService(
        store, asset_store=asset_store, data_root=tmp_path,
        retention_days=retention_days, library_access=access,
        reindex=reindexed.append, now_provider=lambda: clock[0],
        events=events,
    )
    return service, store, asset_store, access, reindexed, clock


def _doc(store, asset_store, *, library_id="notes", filename="notes.md",
         content=b"# title\n\nbody text", doc_id=None, ext="md", status="ready",
         mode="document", gallery=False, asset_id=None):
    if asset_id is None and content is not None:
        asset_id = asset_store.save(content, ext)
    doc_id = doc_id or "kdoc_" + _digest(library_id, filename, len(store.docs))[:12]
    return store.add_doc(
        doc_id, filename=filename, library_id=library_id, asset_id=asset_id,
        sha256=hashlib.sha256(content or b"").hexdigest(), mode=mode,
        status=status, ext=ext, size=len(content or b""),
        modality="image" if gallery else "text", is_gallery=gallery,
    )


# ---------------------------------------------------------------- 资料删除/恢复/清空


def test_delete_moves_original_into_library_trash_dir_and_restore_returns_it(tmp_path):
    service, store, assets, _access, reindexed, _clock = _setup(tmp_path)
    content = "# 标题\n\n正文内容".encode("utf-8")
    doc = _doc(store, assets, filename="notes.md", content=content)

    result = service.trash_document(doc["doc_id"])

    assert result["deleted"] is True and result["trash"] is True
    assert result["doc_id"] == doc["doc_id"]
    assert result["library_id"] == "notes"
    assert result["item_type"] == "document"
    assert result["retention_days"] == 30
    assert result["expires_at"] == "2027-01-19T12:00:00Z"
    trash_file = tmp_path / "knowledge_trash" / "notes" / "notes.md"
    assert trash_file.read_bytes() == content
    assert assets.find(doc["asset_id"]) is None  # 原件已从 assets 挪走
    assert store.docs[doc["doc_id"]]["status"] == "deleted"
    assert doc["doc_id"] in store.doc_tombstones
    assert doc["doc_id"] not in store.vectors

    page = service.list_items()
    assert page["count"] == 1 and page["retention_days"] == 30
    entry = page["items"][0]
    assert entry["filename"] == "notes.md"
    assert entry["library_id"] == "notes"
    assert entry["library_name"] == "笔记库"
    assert entry["size"] == len(content)
    assert entry["item_type"] == "document"
    assert entry["days_remaining"] == 30
    assert entry["deleted_at"] == "2026-12-20T12:00:00Z"
    assert entry["expires_at"] == "2027-01-19T12:00:00Z"

    restored = service.restore_document(doc["doc_id"])

    assert restored["restored"] is True and restored["doc_id"] == doc["doc_id"]
    assert assets.load(doc["asset_id"]) == (content, "md")
    assert not trash_file.exists()
    assert store.docs[doc["doc_id"]]["status"] == "ready"
    assert doc["doc_id"] not in store.doc_tombstones
    assert service.list_items()["count"] == 0
    assert reindexed == ["notes"]


def test_duplicate_filenames_in_trash_are_disambiguated_and_paths_stay_safe(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    first = _doc(store, assets, filename="notes.md", content=b"first")
    second = _doc(store, assets, filename="notes.md", content=b"second")
    nasty = _doc(store, assets, filename="..\\..\\evil.txt", content=b"nasty",
                 ext="txt")

    service.trash_document(first["doc_id"])
    service.trash_document(second["doc_id"])
    service.trash_document(nasty["doc_id"])

    base = tmp_path / "knowledge_trash" / "notes"
    assert sorted(path.name for path in base.iterdir()) == [
        "evil.txt", "notes (2).md", "notes.md"]
    assert (base / "notes.md").read_bytes() == b"first"
    assert (base / "notes (2).md").read_bytes() == b"second"
    assert (base / "evil.txt").read_bytes() == b"nasty"
    assert not (tmp_path / "knowledge_trash" / "evil.txt").exists()

    service.restore_document(second["doc_id"])
    assert assets.load(second["asset_id"]) == (b"second", "md")
    assert (base / "notes.md").read_bytes() == b"first"  # 另一个同名文件不受影响


def test_shared_asset_is_copied_and_other_reference_survives_restore_and_purge(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("alpha", name="A")
    store.add_library("beta", name="B")
    content = b"shared content"
    first = _doc(store, assets, library_id="alpha", filename="shared.md",
                 content=content)
    second = _doc(store, assets, library_id="beta", filename="shared.md",
                  content=content)
    assert first["asset_id"] == second["asset_id"]

    service.trash_document(first["doc_id"])

    asset_file = assets.find(first["asset_id"])
    assert asset_file is not None and asset_file.read_bytes() == content
    trash_file = tmp_path / "knowledge_trash" / "alpha" / "shared.md"
    assert trash_file.read_bytes() == content
    item = service.list_items()["items"][0]
    assert item["asset_id"] == first["asset_id"]
    assert store.trash_files(item["trash_id"])[0]["storage"] == "copied"

    service.restore_document(first["doc_id"])
    assert assets.load(first["asset_id"]) == (content, "md")
    assert not trash_file.exists()

    service.trash_document(first["doc_id"])
    stats = service.purge_trash(confirm="1", library_id="alpha")
    assert stats["purged"] == 1 and stats["documents_removed"] == 1
    assert stats["files_removed"] == 1 and stats["bytes_freed"] == len(content)
    assert not trash_file.exists()
    assert assets.find(first["asset_id"]) is not None  # 别人仍在用的原件保留
    assert store.docs[second["doc_id"]]["status"] == "ready"


def test_shared_with_chat_event_is_copied_not_moved(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, filename="chat.png", content=b"\x89PNG\r\n\x1a\nxx",
               ext="png", gallery=True)
    store.event_assets.add(doc["asset_id"])

    service.trash_document(doc["doc_id"])

    assert assets.find(doc["asset_id"]) is not None
    assert (tmp_path / "knowledge_trash" / "notes" / "chat.png").is_file()


def test_purge_truly_deletes_original_frees_space_and_keeps_tombstone(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    content = b"to be deleted"
    doc = _doc(store, assets, filename="gone.md", content=content)

    service.trash_document(doc["doc_id"])
    with pytest.raises(TrashError) as missing_confirm:
        service.purge_trash()
    assert missing_confirm.value.code == "confirm_required"

    stats = service.purge_trash(confirm="1")

    assert stats == {
        "purged": 1, "documents_removed": 1, "libraries_removed": 0,
        "assets_purged": 0, "files_removed": 1, "bytes_freed": len(content),
        "cleanup_failed": 0,
    }
    assert not (tmp_path / "knowledge_trash" / "notes" / "gone.md").exists()
    assert doc["doc_id"] not in store.docs
    assert assets.find(doc["asset_id"]) is None
    assert doc["doc_id"] in store.doc_tombstones  # 清空后保留墓碑
    assert service.list_items()["items"] == []
    with pytest.raises(TrashError) as gone:
        service.restore_document(doc["doc_id"])
    assert gone.value.code == "document_not_found"


def test_legacy_trash_item_without_moved_file_purges_asset_physically(tmp_path):
    """旧图库软删除迁移来的条目：原件仍在 assets，清空时按引用计数物理删除。"""
    service, store, assets, *_ = _setup(tmp_path)
    content = b"legacy image"
    doc = _doc(store, assets, filename="old.png", content=content, ext="png",
               gallery=True)
    store.docs[doc["doc_id"]]["status"] = "deleted"
    store.doc_tombstones.add(doc["doc_id"])
    store._new_item(
        trash_id="tr_mig_1", item_type="gallery", library_id="gallery",
        doc_id=doc["doc_id"], filename="old.png", size=len(content),
        asset_id=doc["asset_id"], trash_path=None,
        deleted_at=datetime(2026, 12, 1, tzinfo=UTC),
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        metadata={"previous_status": "ready"},
    )
    store._put_files("tr_mig_1", "gallery", [])

    stats = service.purge_trash(confirm="1", library_id="gallery")

    assert stats["purged"] == 1 and stats["assets_purged"] == 1
    assert assets.find(doc["asset_id"]) is None
    assert doc["doc_id"] not in store.docs
    assert doc["doc_id"] in store.doc_tombstones


def test_retention_days_configure_expiry_and_lazy_purge(tmp_path):
    service, store, assets, _access, _reindex, clock = _setup(
        tmp_path, retention_days=7)
    doc = _doc(store, assets, filename="short.md", content=b"short lived")

    result = service.trash_document(doc["doc_id"])

    assert result["retention_days"] == 7
    assert result["expires_at"] == "2026-12-27T12:00:00Z"
    assert service.list_items()["items"][0]["expires_at"] == "2026-12-27T12:00:00Z"

    clock[0] = clock[0] + timedelta(days=7, seconds=1)
    page = service.list_items()

    assert page["purged_expired"] == 1
    assert page["items"] == []
    assert not (tmp_path / "knowledge_trash" / "notes" / "short.md").exists()
    assert doc["doc_id"] not in store.docs
    assert assets.find(doc["asset_id"]) is None
    assert doc["doc_id"] in store.doc_tombstones


def test_restore_after_expiry_is_rejected_and_cleans_up(tmp_path):
    service, store, assets, _access, _reindex, clock = _setup(
        tmp_path, retention_days=3)
    doc = _doc(store, assets, filename="old.md", content=b"expired")
    service.trash_document(doc["doc_id"])
    clock[0] = clock[0] + timedelta(days=4)

    with pytest.raises(TrashError) as excinfo:
        service.restore_document(doc["doc_id"])

    assert excinfo.value.code == "document_not_found" and excinfo.value.status == 404
    assert doc["doc_id"] not in store.docs
    assert doc["doc_id"] in store.doc_tombstones


# ---------------------------------------------------------------- 边界：只读/目录库/内置


def test_retired_default_document_cannot_be_trashed(tmp_path):
    """残留 default 文档：删除抛 library_not_found，原文档与原件原样不动。"""
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, library_id="default", filename="legacy.md")
    before = dict(store.docs[doc["doc_id"]])

    with pytest.raises(TrashError) as excinfo:
        service.trash_document(doc["doc_id"])

    assert excinfo.value.code == "library_not_found" and excinfo.value.status == 404
    assert store.docs[doc["doc_id"]] == before
    assert assets.find(doc["asset_id"]) is not None
    assert doc["doc_id"] not in store.doc_tombstones
    assert service.list_items()["count"] == 0


def test_retired_default_cannot_be_restored_from_trash(tmp_path):
    """最近删除里残留的 default 资料/库不能恢复：拒绝且不搬文件。"""
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, library_id="default", filename="legacy.md")
    store.docs[doc["doc_id"]]["status"] = "deleted"
    trash_dir = tmp_path / "knowledge_trash" / "default"
    trash_dir.mkdir(parents=True, exist_ok=True)
    trash_file = trash_dir / "legacy.md"
    trash_file.write_bytes(b"recycled")
    store._new_item(
        trash_id="tr_legacy_default", item_type="document", library_id="default",
        doc_id=doc["doc_id"], filename="legacy.md", size=8,
        asset_id=doc["asset_id"], trash_path="legacy.md",
        deleted_at=datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC),
        expires_at=datetime(2027, 1, 19, 12, 0, 0, tzinfo=UTC),
        metadata={"previous_status": "ready"},
    )

    with pytest.raises(TrashError) as doc_err:
        service.restore_document(doc["doc_id"])
    assert doc_err.value.code == "library_not_found" and doc_err.value.status == 404
    assert trash_file.read_bytes() == b"recycled"  # 原件没有被搬回 assets
    assert store.docs[doc["doc_id"]]["status"] == "deleted"

    with pytest.raises(TrashError) as lib_err:
        service.restore_library("default")
    assert lib_err.value.code == "library_not_found" and lib_err.value.status == 404


def test_diary_documents_are_readonly(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, library_id="diary", filename="diary.md")

    with pytest.raises(TrashError) as excinfo:
        service.trash_document(doc["doc_id"])

    assert excinfo.value.code == "library_readonly" and excinfo.value.status == 403
    assert store.docs[doc["doc_id"]]["status"] == "ready"
    assert assets.find(doc["asset_id"]) is not None


def test_directory_libraries_and_ingested_docs_are_rejected(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("dir_notes", name="目录笔记", source_kind="directory")
    directory_doc = _doc(store, assets, library_id="dir_notes", filename="a.md")
    store.add_library("mixed_lib", name="混合")
    ingested = _doc(store, assets, library_id="mixed_lib", filename="b.md",
                    mode="ingested")

    for doc in (directory_doc, ingested):
        with pytest.raises(TrashError) as excinfo:
            service.trash_document(doc["doc_id"])
        assert excinfo.value.code == "library_directory_managed"
        assert excinfo.value.status == 409
        assert assets.find(doc["asset_id"]) is not None
        assert store.docs[doc["doc_id"]]["status"] == "ready"


def test_gallery_doc_via_files_route_becomes_gallery_item(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, library_id="gallery", filename="a.png",
               content=b"\x89PNG\r\n\x1a\nimg", ext="png", gallery=True)

    result = service.trash_document(doc["doc_id"])

    assert result["item_type"] == "gallery"
    assert (tmp_path / "knowledge_trash" / "gallery" / "a.png").is_file()


# ---------------------------------------------------------------- 整库回收


def test_library_trash_and_restore_roundtrip_restores_access_and_docs(tmp_path):
    service, store, assets, access, reindexed, _clock = _setup(tmp_path)
    store.add_library("lib_abc", name="周报", description="每周记录",
                      type="text", source_kind="upload")
    ready = _doc(store, assets, library_id="lib_abc", filename="week1.md",
                 content=b"week 1")
    failed = _doc(store, assets, library_id="lib_abc", filename="broken.pdf",
                  content=None, status="failed", ext="pdf")

    result = service.trash_library("lib_abc", ai_access=True)

    assert result["deleted"] is True and result["trash"] is True
    assert result["mode"] == "trash" and result["restorable"] is True
    assert result["item_type"] == "library"
    assert result["library_id"] == "lib_abc" and result["name"] == "周报"
    assert result["document_count"] == 2 and result["retention_days"] == 30
    assert store.libraries["lib_abc"]["status"] == "archived"
    assert store.docs[ready["doc_id"]]["status"] == "deleted"
    assert store.docs[failed["doc_id"]]["status"] == "deleted"
    assert {"lib_abc"} <= store.lib_tombstones
    assert {ready["doc_id"], failed["doc_id"]} <= store.doc_tombstones
    assert (tmp_path / "knowledge_trash" / "lib_abc" / "week1.md").is_file()
    assert assets.find(ready["asset_id"]) is None
    page = service.list_items(library_id="lib_abc")
    assert page["count"] == 1
    entry = page["items"][0]
    assert entry["item_type"] == "library"
    assert entry["filename"] == "周报" and entry["library_name"] == "周报"
    assert entry["doc_id"] is None and entry["document_count"] == 2

    restored = service.restore_library("lib_abc")

    assert restored["restored"] is True and restored["library_id"] == "lib_abc"
    assert restored["ai_access"] is True
    assert restored["documents_restored"] == 2
    assert access.calls == [("lib_abc", True)]
    assert store.libraries["lib_abc"]["status"] == "active"
    assert store.docs[ready["doc_id"]]["status"] == "ready"
    assert store.docs[failed["doc_id"]]["status"] == "failed"
    assert store.lib_tombstones == set()
    assert store.doc_tombstones == set()
    assert assets.load(ready["asset_id"]) == (b"week 1", "md")
    assert not (tmp_path / "knowledge_trash" / "lib_abc" / "week1.md").exists()
    assert service.list_items(library_id="lib_abc")["count"] == 0
    assert reindexed == ["lib_abc"]


def test_library_restore_name_conflict_returns_409_and_keeps_trash(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("lib_old", name="周报")
    doc = _doc(store, assets, library_id="lib_old", filename="w.md", content=b"w")
    service.trash_library("lib_old")
    store.add_library("lib_new", name="周报")  # 回收期新建同名库（库名唯一索引只约束在用库）

    with pytest.raises(TrashError) as excinfo:
        service.restore_library("lib_old")

    assert excinfo.value.code == "library_name_conflict"
    assert excinfo.value.status == 409
    assert store.libraries["lib_old"]["status"] == "archived"
    assert service.list_items(library_id="lib_old")["count"] == 1
    assert (tmp_path / "knowledge_trash" / "lib_old" / "w.md").is_file()
    assert store.docs[doc["doc_id"]]["status"] == "deleted"
    assert store.lib_tombstones == {"lib_old"}

    store.libraries["lib_new"]["name"] = "新周报"
    restored = service.restore_library("lib_old")
    assert restored["restored"] is True
    assert store.libraries["lib_old"]["status"] == "active"
    assert assets.load(doc["asset_id"]) == (b"w", "md")


def test_library_purge_removes_rows_docs_files_and_keeps_tombstones(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("lib_abc", name="周报")
    first = _doc(store, assets, library_id="lib_abc", filename="a.md", content=b"aaa")
    second = _doc(store, assets, library_id="lib_abc", filename="b.md", content=b"bb")
    service.trash_library("lib_abc")

    stats = service.purge_trash(confirm="lib_abc", library_id="lib_abc")

    assert stats["purged"] == 1 and stats["libraries_removed"] == 1
    assert stats["documents_removed"] == 2
    assert stats["files_removed"] == 2
    assert stats["bytes_freed"] == len(b"aaa") + len(b"bb")
    assert "lib_abc" not in store.libraries
    assert first["doc_id"] not in store.docs and second["doc_id"] not in store.docs
    assert not (tmp_path / "knowledge_trash" / "lib_abc").exists() or not any(
        (tmp_path / "knowledge_trash" / "lib_abc").iterdir())
    assert assets.find(first["asset_id"]) is None
    assert assets.find(second["asset_id"]) is None
    assert "lib_abc" in store.lib_tombstones
    assert {first["doc_id"], second["doc_id"]} <= store.doc_tombstones


def test_trashing_library_absorbs_documents_already_in_trash(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("lib_abc", name="项目")
    first = _doc(store, assets, library_id="lib_abc", filename="a.md", content=b"aaa")
    second = _doc(store, assets, library_id="lib_abc", filename="b.md", content=b"bbb")
    service.trash_document(first["doc_id"])
    assert service.list_items(library_id="lib_abc")["count"] == 1

    service.trash_library("lib_abc")

    page = service.list_items(library_id="lib_abc")
    assert page["count"] == 1 and page["items"][0]["item_type"] == "library"
    assert len(store.trash_files(page["items"][0]["trash_id"])) == 2
    assert sorted(path.name for path in
                  (tmp_path / "knowledge_trash" / "lib_abc").iterdir()) == ["a.md", "b.md"]

    service.restore_library("lib_abc")
    assert store.docs[first["doc_id"]]["status"] == "ready"
    assert store.docs[second["doc_id"]]["status"] == "ready"
    assert assets.load(first["asset_id"]) == (b"aaa", "md")
    assert assets.load(second["asset_id"]) == (b"bbb", "md")


def test_library_delete_boundaries_builtin_directory_and_restore_states(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    with pytest.raises(TrashError) as builtin:
        service.trash_library("gallery")
    assert builtin.value.code == "library_builtin_protected"
    assert builtin.value.status == 403

    store.add_library("dir_notes", name="目录笔记", source_kind="directory")
    with pytest.raises(TrashError) as directory:
        service.trash_library("dir_notes")
    assert directory.value.code == "library_directory_managed"
    assert directory.value.status == 409
    assert store.libraries["dir_notes"]["status"] == "active"

    with pytest.raises(TrashError) as active:
        service.restore_library("notes")
    assert active.value.code == "library_not_archived" and active.value.status == 409
    with pytest.raises(TrashError) as missing:
        service.restore_library("lib_missing")
    assert missing.value.code == "library_not_found" and missing.value.status == 404
    with pytest.raises(TrashError) as gone:
        service.trash_library("lib_missing")
    assert gone.value.code == "library_not_found"


def test_library_trash_skips_pretrashed_doc_and_does_not_recopy_shared_asset(tmp_path):
    """预删文档（共享资产）整库回收时跳过重新搬运，不产生 name (2).ext 重复副本。"""
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("lib_a", name="共享库")
    store.add_library("other", name="外部库")
    shared_content = b"shared asset original"
    pre = _doc(store, assets, library_id="lib_a", filename="orig.md",
               content=shared_content)
    external = _doc(store, assets, library_id="other", filename="orig.md",
                    content=shared_content)
    assert pre["asset_id"] == external["asset_id"]
    fresh = _doc(store, assets, library_id="lib_a", filename="fresh.md",
                 content=b"fresh body")

    service.trash_document(pre["doc_id"])
    base = tmp_path / "knowledge_trash" / "lib_a"
    assert (base / "orig.md").is_file()
    assert assets.find(pre["asset_id"]) is not None  # 共享原件仍留在 assets

    service.trash_library("lib_a")

    page = service.list_items(library_id="lib_a")
    assert page["count"] == 1 and page["items"][0]["item_type"] == "library"
    files = store.trash_files(page["items"][0]["trash_id"])
    assert sorted(row["trash_path"] for row in files) == ["fresh.md", "orig.md"]
    assert [row["doc_id"] for row in files if row["doc_id"] == pre["doc_id"]] == [
        pre["doc_id"]]
    assert [row["doc_id"] for row in files if row["doc_id"] == fresh["doc_id"]] == [
        fresh["doc_id"]]
    assert not (base / "orig (2).md").exists()
    assert assets.find(pre["asset_id"]) is not None

    service.restore_library("lib_a")
    assert store.docs[pre["doc_id"]]["status"] == "ready"
    assert store.docs[fresh["doc_id"]]["status"] == "ready"
    assert assets.find(pre["asset_id"]) is not None
    assert assets.load(fresh["asset_id"]) == (b"fresh body", "md")
    assert not (base / "orig (2).md").exists()


def test_library_trash_skips_missing_asset_files(tmp_path):
    """只有失败行（没有原件）的库也能进回收站并恢复。"""
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("lib_empty", name="空库")
    failed = _doc(store, assets, library_id="lib_empty", filename="bad.pdf",
                  content=None, status="failed", ext="pdf")

    service.trash_library("lib_empty")
    service.restore_library("lib_empty")

    assert store.docs[failed["doc_id"]]["status"] == "failed"


# ---------------------------------------------------------------- 列表过滤与分页


def test_trash_list_filters_by_library_and_paginates(tmp_path):
    service, store, assets, _access, _reindex, clock = _setup(tmp_path)
    store.add_library("alpha", name="A")
    store.add_library("beta", name="B")
    docs = []
    for index in range(3):
        clock[0] = clock[0] + timedelta(seconds=1)
        doc = _doc(store, assets, library_id="alpha",
                   filename=f"a{index}.md", content=f"a{index}".encode())
        service.trash_document(doc["doc_id"])
        docs.append(doc)
    clock[0] = clock[0] + timedelta(seconds=1)
    other = _doc(store, assets, library_id="beta", filename="b.md", content=b"b")
    service.trash_document(other["doc_id"])

    assert service.list_items(library_id="alpha")["count"] == 3
    assert service.list_items(library_id="beta")["count"] == 1
    first = service.list_items(library_id="alpha", limit=2)
    assert first["count"] == 2 and first["next_cursor"]
    second = service.list_items(library_id="alpha", limit=2,
                                cursor=first["next_cursor"])
    assert second["count"] == 1 and second["next_cursor"] is None
    seen = [row["doc_id"] for row in first["items"] + second["items"]]
    assert len(set(seen)) == 3


# ---------------------------------------------------------------- 安全、回滚、对账与维护


def test_leading_dot_filename_is_sanitized_and_copied_by_backup(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    content = b"hidden notes"
    doc = _doc(store, assets, filename=".notes.md", content=content)

    service.trash_document(doc["doc_id"])

    base = tmp_path / "knowledge_trash" / "notes"
    assert sorted(path.name for path in base.iterdir()) == ["notes.md"]
    assert (base / "notes.md").read_bytes() == content

    # 联合备份的目录复制会跳过点开头文件；回收目录里的实际文件名已去前导点，能进包。
    from src.storage.joint_backup import _copy_tree

    summary = _copy_tree(tmp_path / "knowledge_trash", tmp_path / "backup-trash")
    assert summary["files"] == 1
    assert (tmp_path / "backup-trash" / "notes" / "notes.md").read_bytes() == content

    service.restore_document(doc["doc_id"])
    assert assets.load(doc["asset_id"]) == (content, "md")
    assert store.docs[doc["doc_id"]]["filename"] == ".notes.md"


def test_legacy_trash_item_asset_counts_as_reference_for_other_library_delete(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("other", name="Other")
    content = b"legacy shared original"
    legacy = _doc(store, assets, library_id="gallery", filename="old.png",
                  content=content, ext="png", gallery=True)
    store.docs[legacy["doc_id"]]["status"] = "deleted"
    store.doc_tombstones.add(legacy["doc_id"])
    store._new_item(
        trash_id="tr_mig_share", item_type="gallery", library_id="gallery",
        doc_id=legacy["doc_id"], filename="old.png", size=len(content),
        asset_id=legacy["asset_id"], trash_path=None,
        deleted_at=datetime(2026, 12, 1, tzinfo=UTC),
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        metadata={"previous_status": "ready"},
    )
    store._put_files("tr_mig_share", "gallery", [])
    other = _doc(store, assets, library_id="other", filename="copy.png",
                 content=content, ext="png")
    assert other["asset_id"] == legacy["asset_id"]

    service.trash_document(other["doc_id"])

    assert assets.find(legacy["asset_id"]) is not None  # 旧回收条目仍在引用，不搬走
    item = service.list_items(library_id="other")["items"][0]
    assert store.trash_files(item["trash_id"])[0]["storage"] == "copied"
    stats = service.purge_trash(confirm="1", library_id="other")
    assert stats["purged"] == 1
    assert assets.find(legacy["asset_id"]) is not None  # 清空其他库也不清理旧条目原件

    # 旧条目恢复时原件仍在资产目录，可直接恢复并清墓碑。
    restored = service.restore_document(legacy["doc_id"])
    assert restored["restored"] is True
    assert assets.load(legacy["asset_id"]) == (content, "png")


def test_db_failure_rolls_back_moved_and_copied_originals(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, filename="rollback.md", content=b"only owner")
    store.fail_writes = True

    with pytest.raises(TrashError) as excinfo:
        service.trash_document(doc["doc_id"])

    assert excinfo.value.code == "pg_failed"
    assert assets.load(doc["asset_id"]) == (b"only owner", "md")
    assert not (tmp_path / "knowledge_trash" / "notes" / "rollback.md").exists()
    assert store.docs[doc["doc_id"]]["status"] == "ready"

    # 共享资产（复制进回收目录）在 DB 失败后也清理副本，原资产不受影响。
    store.fail_writes = False
    store.add_library("other", name="Other")
    shared = b"shared rollback"
    first = _doc(store, assets, filename="shared.md", content=shared)
    _doc(store, assets, library_id="other", filename="shared.md", content=shared)
    store.fail_writes = True

    with pytest.raises(TrashError):
        service.trash_document(first["doc_id"])

    assert assets.load(first["asset_id"]) == (shared, "md")
    assert not (tmp_path / "knowledge_trash" / "notes" / "shared.md").exists()
    assert store.docs[first["doc_id"]]["status"] == "ready"

    # 整库回收 DB 失败同样回滚已搬运的原件。
    store.fail_writes = False
    store.add_library("lib_rb", name="回滚库")
    lib_doc = _doc(store, assets, library_id="lib_rb", filename="lib.md",
                   content=b"library rollback")
    store.fail_writes = True
    with pytest.raises(TrashError) as lib_exc:
        service.trash_library("lib_rb")
    assert lib_exc.value.code == "pg_failed"
    assert assets.load(lib_doc["asset_id"]) == (b"library rollback", "md")
    assert store.libraries["lib_rb"]["status"] == "active"
    assert not (tmp_path / "knowledge_trash" / "lib_rb" / "lib.md").exists()


def test_path_safety_rejects_illegal_paths_and_symlinks(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"untouched")

    doc = _doc(store, assets, filename="safe.md", content=b"safe")
    service.trash_document(doc["doc_id"])
    item = service.list_items()["items"][0]
    trash_id = item["trash_id"]

    # 非法 trash_path（路径穿越）：恢复拒绝，清空不删越界文件并报告清理失败。
    store.files[trash_id][0]["trash_path"] = "../outside.md"
    with pytest.raises(TrashError) as excinfo:
        service.restore_document(doc["doc_id"])
    assert excinfo.value.code == "storage_failed"
    assert outside.read_bytes() == b"untouched"
    assert store.docs[doc["doc_id"]]["status"] == "deleted"
    stats = service.purge_trash(confirm="1")
    assert stats["cleanup_failed"] == 1
    assert outside.read_bytes() == b"untouched"

    # 符号链接：回收目录里的文件是符号链接时，恢复/读取都不跟随链接。
    try:
        link = tmp_path / "knowledge_trash" / "notes" / "link.md"
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持创建符号链接")
    link_doc = _doc(store, assets, filename="link.md", content=b"link")
    service.trash_document(link_doc["doc_id"])
    link_item = service.list_items()["items"][0]
    store.files[link_item["trash_id"]][0]["trash_path"] = "link.md"
    with pytest.raises(TrashError) as link_exc:
        service.restore_document(link_doc["doc_id"])
    assert link_exc.value.code == "storage_failed"
    with pytest.raises(TrashError) as read_exc:
        service.read_trash_file(
            link_doc["doc_id"], item_types=("document", "gallery"))
    assert read_exc.value.code == "storage_failed"
    assert outside.read_bytes() == b"untouched"

    # 回收目录本身是符号链接：拒绝写入（不跟随到目录外）。
    store.add_library("lib_link", name="链接库")
    target_dir = tmp_path / "outside-dir"
    target_dir.mkdir()
    try:
        (tmp_path / "knowledge_trash" / "lib_link").symlink_to(target_dir)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持创建符号链接")
    lib_doc = _doc(store, assets, library_id="lib_link", filename="x.md",
                   content=b"x")
    with pytest.raises(TrashError) as dir_exc:
        service.trash_document(lib_doc["doc_id"])
    assert dir_exc.value.code == "storage_failed"
    assert list(target_dir.iterdir()) == []


def test_cleanup_failure_is_reported_and_reconcile_lists_orphans(tmp_path, monkeypatch):
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, filename="stuck.md", content=b"stuck")
    service.trash_document(doc["doc_id"])
    monkeypatch.setattr(service, "_unlink_path", lambda path: (True, None))

    stats = service.purge_trash(confirm="1")

    assert stats["purged"] == 1 and stats["cleanup_failed"] == 1
    stuck = tmp_path / "knowledge_trash" / "notes" / "stuck.md"
    assert stuck.is_file()  # 记录已删、文件删除失败：留作孤儿，由对账告警
    report = service.reconcile()
    assert "notes/stuck.md" in report["orphan_files"]

    # 恢复时回收副本删不掉：恢复仍成功，但返回 cleanup_failed 告警，回收副本留作孤儿。
    other = _doc(store, assets, filename="restore-stuck.md", content=b"restore")
    service.trash_document(other["doc_id"])
    restored = service.restore_document(other["doc_id"])
    assert restored["restored"] is True and restored["cleanup_failed"] == 1
    assert (tmp_path / "knowledge_trash" / "notes" / "restore-stuck.md").is_file()
    assert "notes/restore-stuck.md" in service.reconcile()["orphan_files"]


def test_reconcile_reports_missing_and_unsafe_paths(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    doc = _doc(store, assets, filename="missing.md", content=b"missing")
    service.trash_document(doc["doc_id"])
    (tmp_path / "knowledge_trash" / "notes" / "missing.md").unlink()

    legacy = _doc(store, assets, filename="legacy.bin", content=b"legacy",
                  ext="bin")
    store.docs[legacy["doc_id"]]["status"] = "deleted"
    assets_legacy_path = assets.find(legacy["asset_id"])
    if assets_legacy_path is not None:
        assets_legacy_path.unlink()
    store._new_item(
        trash_id="tr_missing_legacy", item_type="document", library_id="notes",
        doc_id=legacy["doc_id"], filename="legacy.bin", size=6,
        asset_id=legacy["asset_id"], trash_path=None,
        deleted_at=datetime(2026, 12, 1, tzinfo=UTC),
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        metadata={"previous_status": "ready"},
    )
    store._put_files("tr_missing_legacy", "notes", [])
    (tmp_path / "knowledge_trash" / "notes" / "orphan.md").write_bytes(b"orphan")

    report = service.reconcile()

    assert len(report["missing_files"]) == 2
    assert {entry["trash_path"] for entry in report["missing_files"]} == {
        "missing.md", None}
    assert "notes/orphan.md" in report["orphan_files"]


def test_read_trash_file_returns_bytes_and_handles_expiry(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    content = b"\x89PNG\r\n\x1a\noriginal"
    doc = _doc(store, assets, library_id="gallery", filename="pic.png",
               content=content, ext="png", gallery=True)
    service.trash_document(doc["doc_id"])

    data, media_type = service.read_trash_file(doc["doc_id"],
                                               expected_library_id="gallery")

    assert data == content and media_type == "image/png"
    with pytest.raises(TrashError) as wrong_lib:
        service.read_trash_file(doc["doc_id"], expected_library_id="notes")
    assert wrong_lib.value.code == "document_not_found"

    # 过期条目读取时按到期清理并返回不存在。
    store.items[service.list_items()["items"][0]["trash_id"]]["expires_at"] = (
        datetime(2020, 1, 1, tzinfo=UTC))
    with pytest.raises(TrashError) as expired:
        service.read_trash_file(doc["doc_id"])
    assert expired.value.code == "document_not_found"
    assert doc["doc_id"] not in store.docs


def test_purge_expired_removes_only_expired_and_keeps_fresh(tmp_path):
    service, store, assets, _access, _reindex, clock = _setup(
        tmp_path, retention_days=1)
    expired = _doc(store, assets, filename="old.md", content=b"old")
    service.trash_document(expired["doc_id"])
    clock[0] = clock[0] + timedelta(hours=12)
    fresh = _doc(store, assets, filename="fresh.md", content=b"fresh")
    service.trash_document(fresh["doc_id"])

    clock[0] = clock[0] + timedelta(hours=13)
    purged = service.purge_expired(now=clock[0])

    assert purged == 1
    assert expired["doc_id"] not in store.docs
    assert not (tmp_path / "knowledge_trash" / "notes" / "old.md").exists()
    assert fresh["doc_id"] in store.docs
    assert (tmp_path / "knowledge_trash" / "notes" / "fresh.md").is_file()
    page = service.list_items()
    assert [row["doc_id"] for row in page["items"]] == [fresh["doc_id"]]


def test_item_types_filter_limits_list_and_purge_to_gallery(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    store.add_library("mixed_lib", name="混合", type_="mixed")
    text_doc = _doc(store, assets, library_id="mixed_lib", filename="a.md",
                    content=b"text doc")
    image_doc = _doc(store, assets, library_id="mixed_lib", filename="b.png",
                     content=b"\x89PNG\r\n\x1a\nimg", ext="png", gallery=True)
    service.trash_document(text_doc["doc_id"])
    service.trash_document(image_doc["doc_id"])

    page = service.list_items(library_id="mixed_lib", item_types=("gallery",))
    assert [row["doc_id"] for row in page["items"]] == [image_doc["doc_id"]]

    stats = service.purge_trash(confirm="1", library_id="mixed_lib",
                                item_types=("gallery",))
    assert stats["purged"] == 1
    assert image_doc["doc_id"] not in store.docs
    assert text_doc["doc_id"] in store.docs
    remaining = service.list_items(library_id="mixed_lib")
    assert [row["doc_id"] for row in remaining["items"]] == [text_doc["doc_id"]]


# ---------------------------------------------------------------- 生命周期事件


def test_document_trash_restore_and_purge_emit_lifecycle_events_in_order(tmp_path):
    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    service, store, assets, *_ = _setup(tmp_path, sink=sink)
    content = b"# title\n\nbody text"
    doc = _doc(store, assets, filename="dir/notes.md", content=content)

    service.trash_document(doc["doc_id"])
    assert sink.types() == ["knowledge_document_removed"]
    removed = sink.events[-1].payload
    assert removed == {
        "library_id": "notes", "doc_id": doc["doc_id"],
        "reason": "document_trashed", "asset_disposition": "trashed",
    }

    sink.events.clear()
    service.restore_document(doc["doc_id"])
    assert sink.types() == ["knowledge_document_added"]
    added = sink.events[-1].payload
    assert added["library_id"] == "notes"
    assert added["doc_id"] == doc["doc_id"]
    assert added["sha256"] == doc["sha256"]
    assert added["modality"] == "text" and added["source"] == "upload"
    assert added["filename"] == "notes.md"  # 只记录 basename
    assert added["asset_id"] == doc["asset_id"]
    assert added["restored"] is True

    service.trash_document(doc["doc_id"])
    sink.events.clear()
    service.purge_trash(confirm="1")
    assert sink.types() == ["knowledge_document_removed"]
    removed = sink.events[-1].payload
    assert removed["doc_id"] == doc["doc_id"]
    assert removed["reason"] == "trash_purged"
    assert removed["asset_disposition"] in ("purged", "none")


def test_gallery_trash_and_restore_emit_lifecycle_events_with_gallery_source(tmp_path):
    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    service, store, assets, *_ = _setup(tmp_path, sink=sink)
    item = _doc(
        store, assets, library_id="gallery", filename="pics/cat.png",
        content=b"\x89PNG\r\n\x1a\nimg", ext="png", gallery=True)

    service.trash_document(item["doc_id"])
    removed = sink.of_type("knowledge_document_removed")
    assert len(removed) == 1
    assert removed[0].payload == {
        "library_id": "gallery", "doc_id": item["doc_id"],
        "reason": "gallery_trashed", "asset_disposition": "trashed",
    }

    service.restore_document(item["doc_id"])
    added = sink.of_type("knowledge_document_added")
    assert len(added) == 1
    assert added[0].payload["library_id"] == "gallery"
    assert added[0].payload["doc_id"] == item["doc_id"]
    assert added[0].payload["modality"] == "image"
    assert added[0].payload["source"] == "gallery"
    assert added[0].payload["filename"] == "cat.png"
    assert added[0].payload["restored"] is True


def test_library_trash_restore_and_purge_emit_events_in_order(tmp_path):
    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    service, store, assets, access, _reindexed, _clock = _setup(tmp_path, sink=sink)
    store.add_library(
        "lib_abc", name="周报", description="每周记录", type="text",
        source_kind="upload", embedding_space_id="vsp_x")
    _doc(store, assets, library_id="lib_abc", doc_id="kdoc_b",
         filename="b.md", content=b"b content")
    _doc(store, assets, library_id="lib_abc", doc_id="kdoc_a",
         filename="a.md", content=b"a content")

    service.trash_library("lib_abc", ai_access=True)
    assert sink.types() == [
        "knowledge_document_removed", "knowledge_document_removed",
        "knowledge_library_deleted",
    ]
    removed = sink.of_type("knowledge_document_removed")
    assert [event.payload["doc_id"] for event in removed] == ["kdoc_a", "kdoc_b"]
    assert [event.payload["reason"] for event in removed] == [
        "library_trashed", "library_trashed"]
    assert sink.events[-1].payload == {
        "library_id": "lib_abc", "mode": "trash", "documents_removed": 2,
    }

    sink.events.clear()
    service.restore_library("lib_abc")
    assert sink.types() == [
        "knowledge_document_added", "knowledge_document_added",
        "knowledge_library_created",
    ]
    added = sink.of_type("knowledge_document_added")
    assert [event.payload["doc_id"] for event in added] == ["kdoc_a", "kdoc_b"]
    assert [event.payload["filename"] for event in added] == ["a.md", "b.md"]
    assert all(event.payload["restored"] is True for event in added)
    assert all(event.payload["source"] == "upload" for event in added)
    created = sink.events[-1].payload
    assert created["library_id"] == "lib_abc"
    assert created["name"] == "周报"
    assert created["type"] == "text"
    assert created["builtin"] is None
    assert created["description"] == "每周记录"
    assert created["embedding_space_id"] == "vsp_x"
    assert created["restored"] is True

    service.trash_library("lib_abc")
    sink.events.clear()
    stats = service.purge_trash(confirm="1", library_id="lib_abc")
    assert stats["purged"] == 1
    assert sink.types() == [
        "knowledge_document_removed", "knowledge_document_removed",
        "knowledge_library_deleted",
    ]
    removed = sink.of_type("knowledge_document_removed")
    assert [event.payload["doc_id"] for event in removed] == ["kdoc_a", "kdoc_b"]
    assert [event.payload["reason"] for event in removed] == [
        "trash_purged", "trash_purged"]
    assert sink.events[-1].payload == {
        "library_id": "lib_abc", "mode": "hard", "documents_removed": 2,
    }


def test_expired_trash_purge_emits_permanent_removal_event(tmp_path):
    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    service, store, assets, *_rest = _setup(tmp_path, sink=sink)
    clock = _rest[-1]
    doc = _doc(store, assets, filename="old.md", content=b"expired")
    service.trash_document(doc["doc_id"])
    sink.events.clear()
    clock[0] = clock[0] + timedelta(days=31)

    page = service.list_items()

    assert page["purged_expired"] == 1
    assert sink.types() == ["knowledge_document_removed"]
    payload = sink.events[-1].payload
    assert payload["doc_id"] == doc["doc_id"]
    assert payload["reason"] == "trash_purged"


def test_library_event_batches_use_append_many_single_transaction(tmp_path):
    from src.knowledge.lifecycle_events import LifecycleEvents

    class _BatchWriter:
        def __init__(self):
            self.batches = []
            self.single = 0

        async def append(self, event):
            self.single += 1

        async def append_many(self, events):
            self.batches.append([event.type for event in events])

    writer = _BatchWriter()
    asset_store = AssetStore(tmp_path)
    store = _FakeTrashStore()
    store.add_library("lib_abc", name="周报")
    store.add_library("notes", name="笔记库")
    service = TrashService(
        store, asset_store=asset_store, data_root=tmp_path,
        events=LifecycleEvents(writer=writer))
    _doc(store, asset_store, library_id="lib_abc", doc_id="kdoc_a",
         filename="a.md", content=b"a")
    _doc(store, asset_store, library_id="lib_abc", doc_id="kdoc_b",
         filename="b.md", content=b"b")

    service.trash_library("lib_abc")

    # 事件写入走异步 writer 的 append_many（单次批量），而不是逐条 append
    assert writer.single == 0
    assert writer.batches == [[
        "knowledge_document_removed", "knowledge_document_removed",
        "knowledge_library_deleted",
    ]]


def test_trash_event_write_failure_does_not_break_business_operations(tmp_path):
    from src.knowledge.lifecycle_events import LifecycleEvents

    def boom(_event):
        raise RuntimeError("event sink down")

    asset_store = AssetStore(tmp_path)
    store = _FakeTrashStore()
    store.add_library("lib_abc", name="周报")
    store.add_library("notes", name="笔记库")
    service = TrashService(
        store, asset_store=asset_store, data_root=tmp_path,
        events=LifecycleEvents(sink=boom))
    doc = _doc(store, asset_store, library_id="lib_abc", filename="a.md",
               content=b"a")

    assert service.trash_document(doc["doc_id"])["deleted"] is True
    assert service.restore_document(doc["doc_id"])["restored"] is True
    assert service.trash_library("lib_abc")["deleted"] is True
    assert service.restore_library("lib_abc")["restored"] is True
    assert service.trash_library("lib_abc")["deleted"] is True
    assert service.purge_trash(confirm="1", library_id="lib_abc")["purged"] == 1


def test_trash_maintenance_sync_runs_first_tick_throttled_and_keeps_recall():
    import src.main as main

    class _Trash:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def purge_expired(self):
            self.calls.append("purge")
            return 1

        def reconcile(self):
            self.calls.append("reconcile")
            return {"missing_files": [], "orphan_files": [], "unsafe_paths": []}

    class _Indexer:
        def __init__(self) -> None:
            self.calls: list[bool] = []

        def sync(self, blocking=True):
            self.calls.append(blocking)
            return {"processed": 1}

    trash = _Trash()
    indexer = _Indexer()
    sync = main._trash_maintenance_sync(trash, indexer)
    every = max(1, main.TRASH_MAINTENANCE_EVERY_TICKS)

    for _ in range(every):
        sync()

    assert indexer.calls == [False] * every  # 原文索引同步每个滴答都跑（非阻塞锁）
    assert trash.calls == ["purge", "reconcile", "purge", "reconcile"]
    # 维护失败只告警，不影响原文索引同步返回值。
    class _Broken:
        def purge_expired(self):
            raise RuntimeError("db down")

        def reconcile(self):
            raise AssertionError("不应调用")

    broken_sync = main._trash_maintenance_sync(_Broken(), indexer)
    assert broken_sync() == {"processed": 1}
    # 只挂维护、没有原文索引时也照常工作。
    only_trash = main._trash_maintenance_sync(_Trash(), None)
    assert only_trash() == {}


# ---------------------------------------------------------------- 配置


def _write_yaml(path, document: dict) -> None:
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")


def test_trash_retention_config_defaults_overrides_and_validation(tmp_path):
    tracked = tmp_path / "knowledge.yaml"
    local = tmp_path / "knowledge.local.yaml"

    assert load_trash_config(tracked_path=tmp_path / "missing.yaml",
                             local_path=tmp_path / "missing2.yaml").retention_days == 30
    assert TRASH_RETENTION_DAYS == 30

    _write_yaml(tracked, {"config_version": 1,
                          "knowledge": {"trash": {"retention_days": 14}}})
    _write_yaml(local, {"config_version": 1, "knowledge": {}})
    assert load_trash_config(tracked_path=tracked, local_path=local).retention_days == 14

    _write_yaml(local, {"config_version": 1,
                        "knowledge": {"trash": {"retention_days": 3}}})
    assert load_trash_config(tracked_path=tracked, local_path=local).retention_days == 3

    for bad in (0, -1, True, "30", 2.5, None):
        _write_yaml(local, {"config_version": 1,
                            "knowledge": {"trash": {"retention_days": bad}}})
        assert load_trash_config(tracked_path=tracked,
                                 local_path=local).retention_days == 30, bad

    _write_yaml(local, {"config_version": 1, "knowledge": {"trash": "bad"}})
    assert load_trash_config(tracked_path=tracked, local_path=local).retention_days == 30


def test_config_lifecycle_checks_knowledge_trash_section():
    assert semantic_problems(
        "knowledge",
        {"knowledge": {"trash": {"retention_days": 7}}}, set()) == []
    problems = semantic_problems(
        "knowledge",
        {"knowledge": {"trash": {"retention_days": 0, "extra": 1}}}, set())
    assert any("retention_days" in item for item in problems)
    assert any("extra" in item for item in problems)
    assert semantic_problems("knowledge", {"knowledge": {"trash": []}}, set())
