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
            "status": kw.get("status", "active"),
            "revision": 1,
        }
        self.libraries[library_id] = row
        return row

    def add_doc(self, doc_id: str, **kw) -> dict:
        row = {
            "doc_id": doc_id,
            "filename": kw.get("filename", "notes.md"),
            "library_id": kw.get("library_id", "default"),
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

    def _ordered(self, library_id=None, before=None):
        rows = [item for item in self.items.values()
                if not library_id or item["library_id"] == str(library_id)]
        rows.sort(key=lambda item: (item["deleted_at"], item["trash_id"]), reverse=True)
        if before is not None:
            ts = datetime.fromisoformat(str(before[0]).replace("Z", "+00:00"))
            rows = [item for item in rows
                    if (item["deleted_at"], item["trash_id"]) < (ts, str(before[1]))]
        return rows

    def list_items(self, *, library_id=None, limit=50, before=None):
        rows = self._ordered(library_id=library_id, before=before)[: int(limit)]
        return [self._view(item) for item in rows]

    def all_items(self, library_id=None):
        return [self._view(item) for item in self._ordered(library_id=library_id)]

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
        return False

    # ---- 写
    def trash_document(self, doc_id, *, item_type, trash_id, filename,
                       library_id, size, asset_id, trash_path, deleted_at,
                       expires_at, metadata, files=(), reason="document_trashed"):
        self.calls.append(("trash_document", doc_id))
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
        key = str(library_id)
        lib = self.libraries.get(key)
        if lib is None or lib["status"] == "archived":
            return False
        if self.library_trash_item(key) is not None:
            return False
        docs = [doc for doc in self.docs.values() if doc["library_id"] == key]
        self.lib_tombstones.add(key)
        for doc in docs:
            self.doc_tombstones.add(doc["doc_id"])
            self.vectors.discard(doc["doc_id"])
            doc["status"] = "deleted"
        lib["status"] = "archived"
        lib["revision"] = int(lib.get("revision") or 0) + 1
        for old_id in [row["trash_id"] for row in list(self.items.values())
                       if row["library_id"] == key
                       and row["item_type"] in ("document", "gallery")]:
            self.items.pop(old_id, None)
            self.files.pop(old_id, None)
        self._new_item(
            trash_id=trash_id, item_type="library", library_id=key,
            doc_id=None, filename=filename, size=size, asset_id=None,
            trash_path=None, deleted_at=deleted_at, expires_at=expires_at,
            metadata=metadata,
        )
        self._put_files(trash_id, key, files)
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


def _setup(tmp_path, *, retention_days=30):
    asset_store = AssetStore(tmp_path)
    store = _FakeTrashStore()
    store.add_library("default", name="默认知识库", builtin="default")
    store.add_library("diary", name="日记", builtin="diary")
    store.add_library("gallery", name="图库", builtin="gallery", type="image",
                      source_kind="gallery")
    access = _Access({"default"})
    reindexed: list[str] = []
    clock = [datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)]
    service = TrashService(
        store, asset_store=asset_store, data_root=tmp_path,
        retention_days=retention_days, library_access=access,
        reindex=reindexed.append, now_provider=lambda: clock[0],
    )
    return service, store, asset_store, access, reindexed, clock


def _doc(store, asset_store, *, library_id="default", filename="notes.md",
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
    assert result["library_id"] == "default"
    assert result["item_type"] == "document"
    assert result["retention_days"] == 30
    assert result["expires_at"] == "2027-01-19T12:00:00Z"
    trash_file = tmp_path / "knowledge_trash" / "default" / "notes.md"
    assert trash_file.read_bytes() == content
    assert assets.find(doc["asset_id"]) is None  # 原件已从 assets 挪走
    assert store.docs[doc["doc_id"]]["status"] == "deleted"
    assert doc["doc_id"] in store.doc_tombstones
    assert doc["doc_id"] not in store.vectors

    page = service.list_items()
    assert page["count"] == 1 and page["retention_days"] == 30
    entry = page["items"][0]
    assert entry["filename"] == "notes.md"
    assert entry["library_id"] == "default"
    assert entry["library_name"] == "默认知识库"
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
    assert reindexed == ["default"]


def test_duplicate_filenames_in_trash_are_disambiguated_and_paths_stay_safe(tmp_path):
    service, store, assets, *_ = _setup(tmp_path)
    first = _doc(store, assets, filename="notes.md", content=b"first")
    second = _doc(store, assets, filename="notes.md", content=b"second")
    nasty = _doc(store, assets, filename="..\\..\\evil.txt", content=b"nasty",
                 ext="txt")

    service.trash_document(first["doc_id"])
    service.trash_document(second["doc_id"])
    service.trash_document(nasty["doc_id"])

    base = tmp_path / "knowledge_trash" / "default"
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
    assert (tmp_path / "knowledge_trash" / "default" / "chat.png").is_file()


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
    }
    assert not (tmp_path / "knowledge_trash" / "default" / "gone.md").exists()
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
    assert not (tmp_path / "knowledge_trash" / "default" / "short.md").exists()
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
    store.add_library("notes", name="笔记", source_kind="directory")
    directory_doc = _doc(store, assets, library_id="notes", filename="a.md")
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

    store.add_library("notes", name="笔记", source_kind="directory")
    with pytest.raises(TrashError) as directory:
        service.trash_library("notes")
    assert directory.value.code == "library_directory_managed"
    assert directory.value.status == 409
    assert store.libraries["notes"]["status"] == "active"

    with pytest.raises(TrashError) as active:
        service.restore_library("default")
    assert active.value.code == "library_not_archived" and active.value.status == 409
    with pytest.raises(TrashError) as missing:
        service.restore_library("lib_missing")
    assert missing.value.code == "library_not_found" and missing.value.status == 404
    with pytest.raises(TrashError) as gone:
        service.trash_library("lib_missing")
    assert gone.value.code == "library_not_found"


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
