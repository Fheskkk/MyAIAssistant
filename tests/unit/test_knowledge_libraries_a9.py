"""A9a 知识库实体面：库 CRUD/保护位/软删除/索引状态与重建、类型与媒体闸、路由面。

只用内存替身：不连接 PostgreSQL（PG 语义在
tests/integration/test_knowledge_libraries_pg.py 覆盖，未配置 DSN 时跳过）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.common.media import is_media_upload, sniff_media_kind
from src.knowledge.catalog import LibraryError, LibraryService, LibraryStore
from src.knowledge.documents import PGKnowledgeStore
from src.knowledge.gallery import GalleryError
from src.knowledge.trash import TrashError

AUTH = {"Authorization": "Bearer secret"}


# ---------------------------------------------------------------- 库存储替身


class _Store:
    """LibraryStore 的内存替身（形状对齐；只实现被调用的方法）。"""

    def __init__(self, rows=None, *, counts=None) -> None:
        self.data = {row["library_id"]: dict(row) for row in (rows or [])}
        self.docs: dict[str, list[dict]] = {}
        self.jobs: dict[str, dict] = {}
        self.counts = dict(counts or {})
        self.builtins = 0
        self.backfilled = 0
        self.calls: list = []

    # 种子/回填
    def ensure_builtins(self):
        self.calls.append("ensure_builtins")
        return self.builtins

    def backfill_from_documents(self):
        self.calls.append("backfill_from_documents")
        return self.backfilled

    def delete_empty_default_library(self):
        # 内存替身保留残留行（模拟库下仍有文档的环境）：代码层必须仍把 default 屏蔽。
        return 0

    # 读
    def rows(self, *, include_archived=False):
        return [dict(row) for row in self.data.values()
                if include_archived or row.get("status") != "archived"]

    def get(self, library_id):
        row = self.data.get(library_id)
        return dict(row) if row else None

    def revision_of(self, library_id):
        row = self.data.get(library_id)
        return int(row["revision"]) if row else None

    def count_documents(self, library_id):
        return int(self.counts.get(library_id, 0))

    # 写
    def insert(self, library_id, name, description, type_, *, source_kind="upload",
               embedding_space_id=None):
        row = {
            "library_id": library_id, "name": name, "description": description,
            "type": type_, "builtin": None, "source_kind": source_kind,
            "embedding_space_id": embedding_space_id, "status": "active", "settings": {},
            "revision": 1, "archived_at": None,
            "created_at": "2026-12-18T00:00:00Z",
            "updated_at": "2026-12-18T00:00:00Z",
        }
        self.data[library_id] = row
        return dict(row)

    def update(self, library_id, fields, *, expected_revision):
        row = self.data.get(library_id)
        if row is None or int(row["revision"]) != int(expected_revision):
            return None
        row.update(fields)
        row["revision"] = int(row["revision"]) + 1
        return dict(row)

    def archive(self, library_id, *, expected_revision):
        row = self.data.get(library_id)
        if row is None or int(row["revision"]) != int(expected_revision):
            return None
        row["status"] = "archived"
        row["archived_at"] = "2026-12-18T00:00:00Z"
        row["revision"] = int(row["revision"]) + 1
        return dict(row)

    def delete_library(self, library_id):
        row = self.data.get(library_id)
        if row is None:
            return None
        removed = self.data.pop(library_id)
        docs = self.docs.pop(library_id, [])
        return {
            "library": dict(removed),
            "doc_ids": [item["doc_id"] for item in docs],
            "documents": len(docs),
            "assets": [item["asset_id"] for item in docs if item.get("asset_id")],
        }

    # 索引
    def index_counts(self, library_id, space_id):
        base = {"documents": 0, "failed_documents": 0, "chunks": 0,
                "vectors": 0, "missing_vectors": 0}
        base.update(self.counts.get(library_id, {}))
        base["missing_vectors"] = max(0, base["chunks"] - base["vectors"])
        return base

    def insert_job(self, job_id, library_id, space_id, mode, total=0):
        job = {"job_id": job_id, "library_id": library_id, "space_id": space_id,
               "mode": mode, "state": "queued", "processed": 0, "total": total,
               "error": None, "created_at": "2026-12-18T00:00:00Z",
               "updated_at": "2026-12-18T00:00:00Z"}
        self.jobs[job_id] = job
        return dict(job)

    def set_job(self, job_id, *, status, processed=None, total=None, error=None):
        job = self.jobs.get(job_id)
        if job is None:
            return None
        job["state"] = status
        if processed is not None:
            job["processed"] = processed
        if total is not None:
            job["total"] = total
        job["error"] = error
        return dict(job)

    def get_job(self, job_id):
        job = self.jobs.get(job_id)
        return dict(job) if job else None

    def running_job(self, library_id):
        for job in self.jobs.values():
            if job["library_id"] == library_id and job["state"] in ("queued", "running"):
                return dict(job)
        return None

    def last_job(self, library_id):
        jobs = [job for job in self.jobs.values() if job["library_id"] == library_id]
        return dict(jobs[-1]) if jobs else None


class _Access:
    def __init__(self, authorised=("default",), *, fail=False) -> None:
        self.authorised = set(authorised)
        self.fail = fail
        self.calls: list = []

    def authorised_ids(self):
        return frozenset(self.authorised)

    def set_access(self, library_id, ai_access):
        self.calls.append((library_id, ai_access))
        if self.fail:
            raise RuntimeError("library_access_unavailable")
        if ai_access:
            self.authorised.add(library_id)
        else:
            self.authorised.discard(library_id)
        return {}


class _Trash:
    """统一回收站服务替身：只记录库级删除/恢复调用。"""

    def __init__(self, *, error=None) -> None:
        self.calls: list = []
        self.error = error

    def trash_library(self, library_id, *, ai_access=False):
        self.calls.append(("trash_library", library_id, ai_access))
        if self.error is not None:
            raise self.error
        return {
            "deleted": True, "trash": True, "mode": "trash",
            "restorable": True, "item_type": "library",
            "library_id": library_id, "name": library_id,
            "document_count": 0, "retention_days": 30,
            "expires_at": "2027-01-19T12:00:00Z",
        }

    def restore_library(self, library_id):
        self.calls.append(("restore_library", library_id))
        if self.error is not None:
            raise self.error
        return {
            "restored": True, "item_type": "library", "library_id": library_id,
            "name": library_id, "ai_access": False, "documents_restored": 0,
        }


class _TrashRoutes:
    """统一最近删除路由替身（/knowledge/trash*）。"""

    def __init__(self) -> None:
        self.calls: list = []

    def list_items(self, *, library_id=None, limit=50, cursor=None):
        self.calls.append(("list", library_id, limit, cursor))
        return {
            "items": [{
                "trash_id": "tr_1", "item_type": "document", "doc_id": "kdoc_1",
                "library_id": library_id or "notes", "library_name": "笔记库",
                "filename": "a.md", "size": 3, "asset_id": None,
                "trash_path": "a.md", "deleted_at": "2026-12-20T12:00:00Z",
                "expires_at": "2027-01-19T12:00:00Z", "retention_days": 30,
                "days_remaining": 30, "document_count": 1,
            }],
            "next_cursor": None, "count": 1, "retention_days": 30,
            "purged_expired": 0,
        }

    def restore_document(self, doc_id):
        self.calls.append(("restore", doc_id))
        if doc_id == "missing":
            raise TrashError("document_not_found", 404, "最近删除里没有该资料")
        return {
            "restored": True, "item_type": "document", "doc_id": doc_id,
            "library_id": "notes", "title": "a.md",
        }

    def purge_trash(self, *, confirm=None, library_id=None):
        self.calls.append(("purge", confirm, library_id))
        token = str(confirm if confirm is not None else "").strip()
        if token not in ("1", "true", "yes") and not (
                library_id and token == str(library_id)):
            raise TrashError("confirm_required", 400, "清空最近删除需要 ?confirm=1")
        return {
            "purged": 1, "documents_removed": 1, "libraries_removed": 0,
            "assets_purged": 0, "files_removed": 1, "bytes_freed": 3,
        }


def _row(library_id, *, name=None, type_="text", builtin=None, status="active",
         revision=1, source_kind="upload"):
    return {
        "library_id": library_id, "name": name or library_id, "description": "",
        "type": type_, "builtin": builtin, "source_kind": source_kind,
        "embedding_space_id": None, "status": status, "settings": {},
        "revision": revision, "archived_at": None,
        "created_at": "2026-12-18T00:00:00Z", "updated_at": "2026-12-18T00:00:00Z",
    }


def _service(*, store=None, access=None, plans=None, registry=None, pg_ids=None,
             space="vsp_1", reindex=None, asset_store=None,
             asset_referenced=None, embedding_spaces=None,
             events=None, trash_service=None) -> LibraryService:
    return LibraryService(
        store or _Store([_row("default", name="默认知识库", builtin="default"),
                         _row("diary", name="日记", builtin="diary"),
                         _row("gallery", name="图库", type_="image",
                              builtin="gallery", source_kind="gallery")]),
        library_access=access if access is not None else _Access(),
        plans_provider=lambda: dict(plans or {}),
        registry_provider=lambda: dict(registry or {}),
        pg_library_ids=lambda: list(pg_ids or []),
        embedding_view=(lambda: {"space_id": space, "provider": "openai",
                                 "model": "text-embedding-3-small",
                                 "dimensions": 1536, "status": "active"})
        if space else (lambda: None),
        embedding_spaces=embedding_spaces,
        reindex=reindex,
        asset_store=asset_store,
        asset_referenced=asset_referenced,
        events=events,
        trash_service=trash_service,
    )


class _Spaces:
    """EmbeddingSpaceService 替身：按库行绑定/默认空间解析有效空间。"""

    def __init__(self, store, *, default="vsp_1", spaces=None, bindable=None):
        self._store = store
        self.default = default
        self.data = {
            (default or "vsp_1"): {
                "space_id": default or "vsp_1", "provider": "openai",
                "model": "text-embedding-3-small", "dimensions": 1536,
                "status": "active", "is_default": True,
            },
            "vsp_b": {
                "space_id": "vsp_b", "provider": "openai",
                "model": "fake-16", "dimensions": 16,
                "status": "ready", "is_default": False,
            },
        }
        self.data.update(spaces or {})
        self.bindable = set(self.data) if bindable is None else set(bindable)
        self.activated: list = []
        self.cleanups: list = []

    def effective_space(self, library_id):
        row = self._store.get(library_id) or {}
        sid = row.get("embedding_space_id") or self.default
        if not sid:
            return None
        return dict(self.data[sid]) if sid in self.data else None

    def bindable_space(self, space_id):
        return dict(self.data[space_id]) if space_id in self.bindable else None

    def activate_space(self, space_id):
        self.activated.append(space_id)
        info = self.data.get(space_id)
        if info is not None:
            info["status"] = "active"
        return info

    def cleanup_unreferenced_library_vectors(self, library_id, *, keep_space_id=None):
        self.cleanups.append((library_id, keep_space_id))
        return 0


# ---------------------------------------------------------------- 清单与并集


def test_list_merges_plans_registry_and_pg_facts_without_losing_libraries():
    plans = {"home": SimpleNamespace(name="家"), "default": SimpleNamespace(name="默认知识库")}
    registry = {"notes": {"name": "笔记", "retired": False}}
    service = _service(plans=plans, registry=registry, pg_ids=["uploaded"])

    body = service.list_libraries()

    ids = [item["library_id"] for item in body["libraries"]]
    # 内置库只剩日记与图库；default（已退役）即使残留也绝不出现在清单里。
    assert ids[:2] == ["diary", "gallery"]
    assert set(ids) == {"diary", "gallery", "home", "notes", "uploaded"}
    assert "default" not in ids
    assert body["default_library_id"] is None
    assert body["count"] == len(body["libraries"])


def test_list_keeps_legacy_keys_and_reports_follow_global_embedding():
    service = _service()

    item = next(row for row in service.list_libraries()["libraries"]
                if row["library_id"] == "gallery")

    assert set(item["retrieval"]) == {
        "bm25", "vector", "rrf_k", "bm25_k1", "bm25_b", "rerank",
        "rerank_candidates", "rerank_oversample", "top_k"}
    assert set(item["generation"]) == {"role", "system_prompt", "max_context_chars"}
    assert item["ai_access"] is False  # gallery 默认未授权
    assert item["embedding"]["inherited"] is True
    assert item["embedding"]["display"] == "跟随全局"
    assert "index" not in item  # 列表默认不做逐库聚合


def test_list_include_index_adds_aggregate():
    store = _Store([_row("notes", name="笔记库")],
                   counts={"notes": {"documents": 2, "chunks": 8, "vectors": 8}})

    item = next(row for row in _service(store=store).list_libraries(
        include_index=True)["libraries"] if row["library_id"] == "notes")

    assert item["index"]["state"] == "ready"
    assert item["index"]["missing_vectors"] == 0


def test_legacy_archived_library_is_hidden_and_restore_reports_not_archived():
    store = _Store([_row("lib_a", name="旧项目", status="archived", revision=2)])
    trash = _Trash(error=TrashError("library_not_archived", 409, "不在最近删除里"))
    service = _service(store=store, trash_service=trash)

    assert "lib_a" not in [row["library_id"] for row in service.list_libraries()["libraries"]]
    assert "lib_a" in [
        row["library_id"] for row in service.list_libraries(include_archived=True)["libraries"]]
    with pytest.raises(LibraryError) as excinfo:
        service.restore_library("lib_a")
    assert excinfo.value.code == "library_not_archived"


# ---------------------------------------------------------------- CRUD 与保护位


def test_create_library_generates_id_and_defaults_to_text():
    service = _service()

    view = service.create_library({"name": "周报", "description": "每周记录"})

    assert view["library_id"].startswith("lib_")
    assert view["type"] == "text" and view["type_label"] == "文本"
    assert view["status"] == "active" and view["revision"] == 1
    assert view["ai_access"] is False  # 新库默认不授权


@pytest.mark.parametrize("payload,code", [
    ({"name": "  "}, "invalid_name"),
    ({"name": "库", "type": "audio"}, "invalid_type"),
    ({"name": "库", "description": "字" * 501}, "invalid_description"),
])
def test_create_library_validates_input(payload, code):
    service = _service()

    with pytest.raises(LibraryError) as excinfo:
        service.create_library(payload)

    assert excinfo.value.code == code


def test_builtin_library_type_change_is_protected():
    service = _service()

    with pytest.raises(LibraryError) as excinfo:
        service.update_library("gallery", {"type": "text"})

    assert excinfo.value.code == "library_builtin_protected"
    assert excinfo.value.status == 403


def test_type_change_requires_empty_library():
    store = _Store([_row("lib_a", name="项目", type_="text")], counts={"lib_a": 3})
    service = _service(store=store)

    with pytest.raises(LibraryError) as excinfo:
        service.update_library("lib_a", {"type": "image"})

    assert excinfo.value.code == "library_type_change_requires_rebuild"
    assert excinfo.value.status == 409


def test_type_change_allowed_when_library_is_empty():
    store = _Store([_row("lib_a", name="项目", type_="text")])
    service = _service(store=store)

    view = service.update_library("lib_a", {"type": "mixed"})

    assert view["type"] == "mixed"


def test_revision_conflict_reports_current_revision():
    service = _service()

    with pytest.raises(LibraryError) as excinfo:
        service.update_library("gallery", {"name": "相册", "expected_revision": 99})

    assert excinfo.value.code == "library_revision_conflict"
    assert excinfo.value.extra["current_revision"] == 1


def test_ai_access_is_delegated_to_access_record():
    access = _Access(authorised=())
    service = _service(access=access)

    view = service.update_library("gallery", {"ai_access": True})

    assert access.calls == [("gallery", True)]
    assert view["ai_access"] is True


def test_builtin_library_cannot_be_deleted():
    service = _service()

    with pytest.raises(LibraryError) as excinfo:
        service.delete_library("diary", confirm="diary")

    assert excinfo.value.code == "library_builtin_protected"


def test_delete_requires_confirm_token():
    store = _Store([_row("lib_a", name="项目")])
    service = _service(store=store)

    with pytest.raises(LibraryError) as excinfo:
        service.delete_library("lib_a", confirm=None)

    assert excinfo.value.code == "confirm_required"


def test_delete_moves_library_to_trash_and_turns_off_access():
    store = _Store([_row("lib_a", name="项目")])
    access = _Access(authorised=("default", "lib_a"))
    trash = _Trash()
    service = _service(store=store, access=access, trash_service=trash)

    result = service.delete_library("lib_a", confirm="lib_a")

    assert result["deleted"] is True and result["trash"] is True
    assert result["mode"] == "trash" and result["restorable"] is True
    assert result["item_type"] == "library" and result["library_id"] == "lib_a"
    assert result["retention_days"] == 30
    # 不再当场硬删：库行保留（由回收站服务归档），资料/原件由回收站服务处理。
    assert "lib_a" in store.data
    assert access.calls == [("lib_a", False)]
    assert trash.calls == [("trash_library", "lib_a", True)]


def test_delete_keeps_working_when_access_record_is_unwritable():
    store = _Store([_row("lib_a", name="项目")])
    trash = _Trash()
    service = _service(store=store, access=_Access(fail=True), trash_service=trash)

    result = service.delete_library("lib_a", confirm="lib_a")

    assert result["mode"] == "trash" and result["restorable"] is True
    assert trash.calls == [("trash_library", "lib_a", False)]


def test_delete_rejects_when_index_job_is_running():
    store = _Store([_row("lib_a", name="项目")])
    store.jobs["job_1"] = {
        "job_id": "job_1", "library_id": "lib_a", "state": "running",
    }
    trash = _Trash()
    service = _service(store=store, trash_service=trash)

    with pytest.raises(LibraryError) as excinfo:
        service.delete_library("lib_a", confirm="lib_a")

    assert excinfo.value.code == "index_job_running"
    assert trash.calls == []


def test_delete_rejects_directory_managed_library():
    store = _Store([_row("lib_a", name="项目")])
    trash = _Trash()
    service = _service(
        store=store, trash_service=trash,
        registry={"lib_a": {"name": "项目", "path": "lib_a", "retired": False}},
    )

    with pytest.raises(LibraryError) as excinfo:
        service.delete_library("lib_a", confirm="lib_a")

    assert excinfo.value.code == "library_directory_managed"
    assert excinfo.value.status == 409
    assert trash.calls == []


def test_retired_directory_entry_does_not_block_delete():
    store = _Store([_row("lib_a", name="项目")])
    trash = _Trash()
    service = _service(
        store=store, trash_service=trash,
        registry={"lib_a": {"name": "项目", "path": "lib_a", "retired": True}},
    )

    result = service.delete_library("lib_a", confirm="lib_a")

    assert result["mode"] == "trash" and result["restorable"] is True
    assert trash.calls == [("trash_library", "lib_a", False)]


def test_delete_failure_restores_ai_access_when_trash_raises():
    store = _Store([_row("lib_a", name="项目")])
    access = _Access(authorised=("default", "lib_a"))
    trash = _Trash(error=TrashError("pg_failed", 503, "知识库移入最近删除失败"))
    service = _service(store=store, access=access, trash_service=trash)

    with pytest.raises(LibraryError) as excinfo:
        service.delete_library("lib_a", confirm="lib_a")

    assert excinfo.value.code == "pg_failed" and excinfo.value.status == 503
    assert access.calls == [("lib_a", False), ("lib_a", True)]
    assert "lib_a" in access.authorised
    assert "lib_a" in store.data  # 库仍在原处，未归档


def test_restore_library_delegates_to_trash_and_returns_view():
    store = _Store([_row("lib_a", name="项目")])
    trash = _Trash()
    service = _service(store=store, trash_service=trash)

    result = service.restore_library("lib_a")

    assert result["restored"] is True
    assert result["library_id"] == "lib_a"
    assert result["library"]["library_id"] == "lib_a"
    assert trash.calls == [("restore_library", "lib_a")]


def test_restore_library_maps_trash_conflict_error():
    store = _Store([_row("lib_a", name="项目", status="archived")])
    trash = _Trash(error=TrashError("library_name_conflict", 409, "已有同名知识库"))
    service = _service(store=store, trash_service=trash)

    with pytest.raises(LibraryError) as excinfo:
        service.restore_library("lib_a")

    assert excinfo.value.code == "library_name_conflict"
    assert excinfo.value.status == 409


def test_archived_library_rejects_new_files():
    store = _Store([_row("lib_a", name="项目", status="archived")])
    service = _service(store=store)

    with pytest.raises(LibraryError) as excinfo:
        service.require_library("lib_a")

    assert excinfo.value.code == "library_archived"


# ---------------------------------------------------------------- 索引状态/重建


@pytest.mark.parametrize("counts,state", [
    ({"documents": 0, "chunks": 0}, "empty"),
    ({"documents": 2, "chunks": 4, "vectors": 4}, "ready"),
    ({"documents": 2, "chunks": 4, "vectors": 1}, "partial"),
    ({"documents": 2, "chunks": 0}, "error"),
])
def test_index_state_is_derived_from_counts(counts, state):
    store = _Store([_row("notes", name="笔记库")],
                   counts={"notes": counts})

    assert _service(store=store).index_status("notes")["state"] == state


def test_index_state_is_indexing_while_job_runs():
    store = _Store([_row("notes", name="笔记库")])
    store.insert_job("kjob_1", "notes", "vsp_1", "missing")
    store.set_job("kjob_1", status="running")

    status = _service(store=store).index_status("notes")

    assert status["state"] == "indexing"
    assert status["job"]["job_id"] == "kjob_1"


def test_rebuild_requires_embedding_space():
    service = _service(space=None)

    with pytest.raises(LibraryError) as excinfo:
        service.rebuild("gallery", "missing")

    assert excinfo.value.code == "embedding_unavailable"


def test_rebuild_rejects_second_job_for_same_library():
    store = _Store([_row("notes", name="笔记库")])
    store.insert_job("kjob_1", "notes", "vsp_1", "missing")
    service = _service(store=store, reindex=lambda **_kwargs: {"chunks": 0})

    with pytest.raises(LibraryError) as excinfo:
        service.rebuild("notes", "missing")

    assert excinfo.value.code == "index_job_running"


def test_rebuild_rejects_diary_library():
    service = _service()

    with pytest.raises(LibraryError) as excinfo:
        service.rebuild("diary", "missing")

    assert excinfo.value.code == "library_readonly"


def test_rebuild_only_reindexes_its_own_library():
    calls: list = []
    store = _Store([_row("lib_a", name="项目")],
                   counts={"lib_a": {"documents": 1, "chunks": 3, "vectors": 1}})
    service = _service(store=store, reindex=lambda library_ids=None, full=False,
                       space_id=None:
                       calls.append((list(library_ids), full, space_id)) or
                       {"chunks": 3, "embedded": 2})

    job = service.rebuild("lib_a", "full")
    done = service.run_job(job)

    assert calls == [(["lib_a"], True, "vsp_1")]
    assert done["state"] == "ready"
    assert done["processed"] == 2 and done["total"] == 3


def test_failed_rebuild_records_error_without_raising():
    def boom(**_kwargs):
        raise RuntimeError("embedding down")

    store = _Store([_row("lib_a", name="项目")])
    service = _service(store=store, reindex=boom)

    done = service.run_job(service.rebuild("lib_a", "missing"))

    assert done["state"] == "failed"
    assert "embedding down" in done["error"]


def test_job_lookup_is_scoped_to_library():
    store = _Store([_row("lib_a", name="项目"), _row("lib_b", name="另一个")])
    service = _service(store=store, reindex=lambda **_kwargs: {"chunks": 0})
    job = service.rebuild("lib_a", "missing")

    with pytest.raises(LibraryError) as excinfo:
        service.job("lib_b", job["job_id"])

    assert excinfo.value.code == "job_not_found"


# ---------------------------------------------------------------- 媒体与类型闸


@pytest.mark.parametrize("name,data,kind", [
    ("clip.mp4", b"\x00\x00\x00\x18ftypmp42", "video"),
    ("song.mp3", b"ID3\x04\x00\x00", "audio"),
    ("voice.wav", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio"),
    ("talk.m4a", b"\x00\x00\x00\x18ftypM4A ", "audio"),
])
def test_media_sniff_detects_audio_and_video(name, data, kind):
    assert sniff_media_kind(data) == kind
    assert is_media_upload(name, data) is True


@pytest.mark.parametrize("name,data", [
    ("photo.png", b"\x89PNG\r\n\x1a\n"),
    ("photo.jpg", b"\xff\xd8\xff\xe0"),
    ("photo.webp", b"RIFF\x24\x00\x00\x00WEBPVP8 "),
    ("note.txt", b"hello world"),
])
def test_media_sniff_passes_images_and_text(name, data):
    assert is_media_upload(name, data) is False


def test_media_extension_alone_is_enough():
    assert is_media_upload("holiday.mov", b"anything") is True


def test_store_rejects_gallery_text_upload():
    store = PGKnowledgeStore.__new__(PGKnowledgeStore)  # 走到拒绝分支前不需要连接

    result = store.ingest("笔记.txt", b"hello", library_id="gallery")

    assert result["status"] == "failed"
    assert result["error_kind"] == "library_type_mismatch"


def test_store_rejects_media_with_explicit_reason():
    store = PGKnowledgeStore.__new__(PGKnowledgeStore)

    result = store.ingest("clip.mp4", b"\x00\x00\x00\x18ftypmp42", library_id="lib_a")

    assert result["status"] == "failed"
    assert result["error_kind"] == "unsupported_media"
    assert "音视频" in result["error"]


def test_list_documents_excludes_gallery_items_from_the_plain_list():
    conn = _RecordingConn()
    store = PGKnowledgeStore.__new__(PGKnowledgeStore)
    store.dsn = ""
    store.schema = "public"
    store.asset_store = None
    store._connect = lambda: conn

    store.list_documents()

    assert "d.library_id <> 'gallery'" in conn.sql
    assert conn.params == ("diary",)


class _RecordingConn:
    def __init__(self) -> None:
        self.sql = ""
        self.params: tuple = ()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=()):
        self.sql = " ".join(str(sql).split())
        self.params = tuple(params)
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None


# ---------------------------------------------------------------- 路由面


class _Knowledge:
    def __init__(self, documents=None, *, ingest_result=None, detail=None) -> None:
        self.documents = list(documents or [])
        self.ingest_result = ingest_result or {"status": "ready", "doc_id": "kdoc_1"}
        self.detail = detail
        self.calls: list = []

    def list_documents(self, library_id=None):
        return list(self.documents)

    def page_documents(self, library_id, **kwargs):
        self.calls.append(("page", library_id, kwargs))
        return {
            "items": list(self.documents),
            "total": len(self.documents),
            "total_bytes": 0,
            "limit": kwargs.get("limit", 50),
            "next_cursor": None,
        }

    def ingest(self, filename, data, content_type=None, *, library_id=None):
        self.calls.append(("ingest", library_id))
        return dict(self.ingest_result)

    def get(self, doc_id):
        return self.detail

    def delete(self, doc_id):
        self.calls.append(("delete", doc_id))
        return True


class _GalleryRoutes:
    thumbnail_bytes = b"\x89PNG\r\n\x1a\nthumb"

    def __init__(self) -> None:
        self.calls: list = []
        self.missing_items: set[str] = set()
        self.restored_item: dict | None = None
        self.restore_error: Exception | None = None
        self.ingest_error: Exception | None = None

    def list_items(self, library_id, **kwargs):
        self.calls.append(("list", library_id, kwargs))
        return {"items": [], "next_cursor": None, "count": 0}

    def get_item(self, library_id, doc_id):
        if doc_id in self.missing_items:
            raise GalleryError("item_not_found", 404, f"图库条目不存在：{doc_id}")
        return {"doc_id": doc_id, "asset_id": "ast_1", "note": ""}

    def ingest_image(self, library_id, filename, data, ext, **kwargs):
        self.calls.append(("ingest_image", library_id, filename, kwargs))
        if self.ingest_error is not None:
            raise self.ingest_error
        note = str(kwargs.get("note") or "")
        return {"doc_id": "kdoc_img", "note": note, "asset_id": "ast_new"}

    def restore_trashed_image(self, library_id, data):
        self.calls.append(("restore_trashed_image", library_id))
        if self.restore_error is not None:
            raise self.restore_error
        return self.restored_item

    def reference_asset(self, library_id, asset_id, data, ext, **kwargs):
        self.calls.append(("reference_asset", library_id, asset_id, kwargs))
        return {"doc_id": "kdoc_ref", "asset_id": asset_id,
                "note": str(kwargs.get("note") or "")}

    def update_item(self, library_id, doc_id, payload):
        self.calls.append(("update_item", library_id, doc_id, payload))
        return {"doc_id": doc_id, "asset_id": "ast_1",
                "note": str(payload.get("note") or "")}

    def thumbnail_image(self, library_id, doc_id):
        self.calls.append(("thumbnail", library_id, doc_id))
        return self.thumbnail_bytes, "image/png"

    def search(self, library_id, query, **kwargs):
        self.calls.append(("search", library_id, query, kwargs))
        return {"query": query, "items": [], "count": 0, "total": 0, "next_cursor": None}


def _client(tmp_path, *, library_service=None, gallery_service=None,
            knowledge_store=None, trash_service=None, vision_client=None,
            asset_store=None) -> TestClient:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        knowledge_store=knowledge_store or _Knowledge(),
        library_service=library_service, gallery_service=gallery_service,
        trash_service=trash_service,
    )
    adapter._vision_client = vision_client
    if asset_store is not None:
        adapter._asset_store = asset_store
    adapter.api_token = "secret"
    return TestClient(adapter.app)


def test_library_routes_are_declared_absent_without_services(tmp_path):
    client = _client(tmp_path)

    assert client.post("/knowledge/libraries", headers=AUTH,
                       json={"name": "周报"}).status_code == 503
    assert client.get("/knowledge/libraries/gallery", headers=AUTH).status_code == 503
    assert client.get("/knowledge/libraries/gallery/items", headers=AUTH).status_code == 503


def test_create_library_route_returns_201_and_maps_errors(tmp_path):
    service = _service()
    client = _client(tmp_path, library_service=service)

    created = client.post("/knowledge/libraries", headers=AUTH,
                          json={"name": "周报", "type": "text"})
    assert created.status_code == 201
    assert created.json()["library_id"].startswith("lib_")

    bad = client.post("/knowledge/libraries", headers=AUTH, json={"name": ""})
    assert bad.status_code == 400
    assert bad.json()["error"] == "invalid_name"


def test_delete_library_route_maps_builtin_protection(tmp_path):
    client = _client(tmp_path, library_service=_service())

    response = client.delete("/knowledge/libraries/diary?confirm=diary", headers=AUTH)

    assert response.status_code == 403
    assert response.json()["error"] == "library_builtin_protected"


def test_restore_library_route_uses_trash_restore_and_old_path_is_gone(tmp_path):
    store = _Store([_row("lib_a", name="项目")])
    trash = _Trash()
    client = _client(
        tmp_path, library_service=_service(store=store, trash_service=trash))

    response = client.post("/knowledge/libraries/lib_a/trash/restore", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["restored"] is True
    assert trash.calls == [("restore_library", "lib_a")]
    # 旧的固定 410 恢复入口已移除：「恢复」改走新路径，旧路径 404 且不在 OpenAPI。
    old = client.post("/knowledge/libraries/lib_a/restore", headers=AUTH)
    assert old.status_code == 404
    assert old.json()["error"] == "not_found"
    paths = client.app.openapi()["paths"]
    assert "/knowledge/libraries/{library_id}/restore" not in paths
    assert "/knowledge/libraries/{library_id}/trash/restore" in paths


def test_unified_trash_routes_list_restore_purge_and_validation(tmp_path):
    trash = _TrashRoutes()
    client = _client(tmp_path, trash_service=trash)

    listed = client.get("/knowledge/trash?library_id=notes&limit=10", headers=AUTH)
    assert listed.status_code == 200
    body = listed.json()
    assert body["count"] == 1 and body["retention_days"] == 30
    entry = body["items"][0]
    assert entry["library_id"] == "notes" and entry["item_type"] == "document"
    assert "days_remaining" in entry and "expires_at" in entry
    assert trash.calls[-1] == ("list", "notes", 10, None)

    bad = client.get("/knowledge/trash?library_id=../bad", headers=AUTH)
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_library"

    restored = client.post("/knowledge/trash/kdoc_1/restore", headers=AUTH)
    assert restored.status_code == 200 and restored.json()["restored"] is True
    missing = client.post("/knowledge/trash/missing/restore", headers=AUTH)
    assert missing.status_code == 404
    assert missing.json()["error"] == "document_not_found"

    no_confirm = client.delete("/knowledge/trash", headers=AUTH)
    assert no_confirm.status_code == 400
    assert no_confirm.json()["error"] == "confirm_required"

    purged = client.delete("/knowledge/trash?confirm=1&library_id=notes", headers=AUTH)
    assert purged.status_code == 200
    assert purged.json()["purged"] == 1
    assert purged.json()["bytes_freed"] == 3
    assert trash.calls[-1] == ("purge", "1", "notes")


def test_unified_trash_routes_are_absent_without_service(tmp_path):
    client = _client(tmp_path)

    assert client.get("/knowledge/trash", headers=AUTH).status_code == 503
    assert client.post("/knowledge/trash/kdoc_1/restore", headers=AUTH).status_code == 503
    assert client.delete("/knowledge/trash?confirm=1", headers=AUTH).status_code == 503


def test_trash_thumbnail_route_serves_recycled_bytes_with_auth(tmp_path):
    from src.knowledge.gallery import GalleryError

    class _Gallery(_GalleryRoutes):
        def trash_thumbnail(self, library_id, doc_id):
            self.calls.append(("trash_thumbnail", library_id, doc_id))
            if doc_id == "missing":
                raise GalleryError("item_not_found", 404, "最近删除里没有该条目")
            return b"\x89PNG\r\n\x1a\nrecycled", "image/png"

    gallery = _Gallery()
    client = _client(tmp_path, library_service=_service(), gallery_service=gallery)
    url = "/knowledge/libraries/gallery/trash/kdoc_1/thumbnail"

    response = client.get(url, headers=AUTH)
    assert response.status_code == 200
    assert response.content == b"\x89PNG\r\n\x1a\nrecycled"
    assert response.headers["content-type"].startswith("image/png")
    assert gallery.calls[-1] == ("trash_thumbnail", "gallery", "kdoc_1")

    missing = client.get("/knowledge/libraries/gallery/trash/missing/thumbnail",
                         headers=AUTH)
    assert missing.status_code == 404
    assert missing.json()["error"] == "item_not_found"
    # 预览同样受访问令牌保护。
    assert client.get(url).status_code == 401


def test_upload_route_blocks_audio_video_with_explicit_reason(tmp_path):
    knowledge = _Knowledge(ingest_result={
        "status": "failed", "error_kind": "unsupported_media",
        "error": "暂不支持音视频", "doc_id": "", "library_id": "gallery",
    })
    client = _client(tmp_path, library_service=_service(), knowledge_store=knowledge)

    response = client.post(
        "/knowledge/files", headers=AUTH,
        data={"library_id": "gallery"},
        files={"file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
    )

    assert response.status_code == 415
    body = response.json()
    assert body["error"] == "unsupported_media"
    assert "暂不支持音视频" in body["detail"]
    assert knowledge.calls == [("ingest", "gallery")]


def test_upload_route_rejects_text_into_image_library(tmp_path):
    knowledge = _Knowledge(ingest_result={
        "status": "failed", "error_kind": "library_type_mismatch",
        "error": "图库只接受图片条目", "doc_id": "", "library_id": "gallery",
    })
    client = _client(tmp_path, library_service=_service(), knowledge_store=knowledge)

    response = client.post(
        "/knowledge/files", headers=AUTH,
        data={"library_id": "gallery"},
        files={"file": ("note.txt", b"hello", "text/plain")},
    )

    assert response.status_code == 400
    assert response.json()["error"] == "library_type_mismatch"
    assert knowledge.calls == [("ingest", "gallery")]


@pytest.mark.parametrize("data", [
    None,
    {"library_id": ""},
    {"library_id": "   "},
    {"library_id": "default"},
    {"library_id": " default "},
    {"library_id": "../x"},
])
def test_upload_route_requires_a_real_library_id(tmp_path, data):
    """上传必须显式指定真实存在的知识库：缺参/空白/已退役 default/非法格式都 400，不调入库。"""
    knowledge = _Knowledge()
    client = _client(tmp_path, library_service=_service(), knowledge_store=knowledge)

    response = client.post(
        "/knowledge/files", headers=AUTH, data=data or {},
        files={"file": ("note.txt", b"hello", "text/plain")},
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_library"
    assert knowledge.calls == []


def test_upload_route_rejects_missing_or_archived_library_with_404(tmp_path):
    store = _Store([_row("lib_arch", name="旧库", status="archived")])
    knowledge = _Knowledge()
    client = _client(tmp_path, library_service=_service(store=store),
                     knowledge_store=knowledge)

    missing = client.post(
        "/knowledge/files", headers=AUTH, data={"library_id": "lib_missing"},
        files={"file": ("a.txt", b"hello", "text/plain")})
    archived = client.post(
        "/knowledge/files", headers=AUTH, data={"library_id": "lib_arch"},
        files={"file": ("a.txt", b"hello", "text/plain")})

    assert missing.status_code == 404 and missing.json()["error"] == "library_not_found"
    assert archived.status_code == 404 and archived.json()["error"] == "library_not_found"
    assert knowledge.calls == []


def test_upload_route_passes_the_explicit_library_id_to_ingest(tmp_path):
    knowledge = _Knowledge()
    store = _Store([_row("lib_a", name="项目")])
    client = _client(tmp_path, library_service=_service(store=store),
                     knowledge_store=knowledge)

    ok = client.post(
        "/knowledge/files", headers=AUTH, data={"library_id": "lib_a"},
        files={"file": ("a.txt", b"hello", "text/plain")})

    assert ok.status_code == 201
    assert knowledge.calls == [("ingest", "lib_a")]


def test_files_route_pages_through_library_scope(tmp_path):
    knowledge = _Knowledge([{"doc_id": "kdoc_1", "library_id": "notes"}])
    client = _client(tmp_path, library_service=_service(), knowledge_store=knowledge)

    response = client.get(
        "/knowledge/files?library_id=notes&limit=10&status=ready&q=周报", headers=AUTH)

    assert response.status_code == 200
    assert knowledge.calls[0][0] == "page"
    assert knowledge.calls[0][1] == "notes"
    assert knowledge.calls[0][2]["status"] == "ready"
    assert knowledge.calls[0][2]["query"] == "周报"


def test_library_scoped_files_routes_are_removed(tmp_path):
    client = _client(tmp_path, library_service=_service(),
                     knowledge_store=_Knowledge())

    for method, path in (
        ("get", "/knowledge/libraries/notes/files"),
        ("post", "/knowledge/libraries/notes/files"),
        ("get", "/knowledge/libraries/notes/files/kdoc_1"),
        ("delete", "/knowledge/libraries/notes/files/kdoc_1"),
    ):
        response = getattr(client, method)(path, headers=AUTH)
        assert response.status_code == 404, (method, path)
        assert response.json()["error"] == "not_found"
    assert "/knowledge/libraries/{library_id}/files" not in client.app.openapi()["paths"]


def test_item_thumbnail_returns_image_bytes_directly(tmp_path):
    gallery = _GalleryRoutes()
    client = _client(tmp_path, library_service=_service(), gallery_service=gallery)

    response = client.get(
        "/knowledge/libraries/gallery/items/kdoc_1/thumbnail", headers=AUTH,
        follow_redirects=False)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert "location" not in response.headers
    assert response.content == gallery.thumbnail_bytes
    assert "private" in response.headers["cache-control"]
    assert gallery.calls[-1] == ("thumbnail", "gallery", "kdoc_1")


def test_item_thumbnail_requires_authentication(tmp_path):
    client = _client(tmp_path, library_service=_service(),
                     gallery_service=_GalleryRoutes())

    response = client.get("/knowledge/libraries/gallery/items/kdoc_1/thumbnail")

    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def test_item_thumbnail_maps_missing_item_to_404(tmp_path):
    class _Missing(_GalleryRoutes):
        def thumbnail_image(self, library_id, doc_id):
            raise GalleryError("item_not_found", 404, f"图库条目不存在：{doc_id}")

    client = _client(tmp_path, library_service=_service(),
                     gallery_service=_Missing())

    response = client.get(
        "/knowledge/libraries/gallery/items/kdoc_missing/thumbnail", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"] == "item_not_found"


def test_items_route_passes_filters(tmp_path):
    gallery = _GalleryRoutes()
    client = _client(tmp_path, library_service=_service(), gallery_service=gallery)

    client.get("/knowledge/libraries/gallery/items?album_id=alb_1&tag=海&q=日落",
               headers=AUTH)

    assert gallery.calls[0][2] == {
        "album_id": "alb_1", "unfiled": False, "tag": "海", "query": "日落",
        "limit": 50, "cursor": None,
    }


def test_items_route_passes_unfiled_filter(tmp_path):
    gallery = _GalleryRoutes()
    client = _client(tmp_path, library_service=_service(), gallery_service=gallery)

    response = client.get(
        "/knowledge/libraries/gallery/items?unfiled=1", headers=AUTH)

    assert response.status_code == 200
    kwargs = gallery.calls[0][2]
    assert kwargs["unfiled"] is True and kwargs["album_id"] is None


def test_search_route_passes_cursor_and_unfiled(tmp_path):
    gallery = _GalleryRoutes()
    client = _client(tmp_path, library_service=_service(), gallery_service=gallery)

    client.get(
        "/knowledge/libraries/gallery/search?q=海&limit=10&cursor=c1&unfiled=true&tag=风景",
        headers=AUTH)

    assert gallery.calls[-1] == ("search", "gallery", "海", {
        "limit": 10, "cursor": "c1", "album_id": None, "tag": "风景",
        "unfiled": True,
    })


def test_items_route_maps_album_unfiled_conflict_to_400_invalid_filter(tmp_path):
    class _Conflict(_GalleryRoutes):
        def list_items(self, library_id, **kwargs):
            raise GalleryError("invalid_filter", 400, "album_id 与 unfiled 不能同时使用")

    client = _client(tmp_path, library_service=_service(), gallery_service=_Conflict())

    response = client.get(
        "/knowledge/libraries/gallery/items?unfiled=1&album_id=alb_1", headers=AUTH)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_filter"


def test_libraries_list_route_keeps_legacy_shape_with_service(tmp_path):
    client = _client(tmp_path, library_service=_service())

    body = client.get("/knowledge/libraries", headers=AUTH).json()

    assert body["default_library_id"] is None
    assert isinstance(body["libraries"], list) and body["count"] == len(body["libraries"])
    first = body["libraries"][0]
    for key in ("library_id", "name", "retrieval", "generation", "ai_access"):
        assert key in first
    # 客户端要能读到「说明」与 AI 访问状态（ai_access 为布尔，说明为字符串）
    assert isinstance(first["description"], str)
    assert isinstance(first["ai_access"], bool)


def test_libraries_list_fallback_still_reports_description_and_ai_access(tmp_path, monkeypatch):
    """库实体面缺席（配置回退路径）也返回 description 与 ai_access 键。"""
    from src.knowledge import config as knowledge_config
    from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan

    plans = {"work": LibraryPlan(
        library_id="work", name="工作",
        retrieval=RetrievalPlan(), generation=GenerationPlan())}
    monkeypatch.setattr(knowledge_config, "load_library_plans", lambda *a, **k: plans)
    client = _client(tmp_path)  # 不注入 library_service

    body = client.get("/knowledge/libraries", headers=AUTH).json()

    assert body["default_library_id"] is None
    assert [row["library_id"] for row in body["libraries"]] == ["work"]
    for row in body["libraries"]:
        assert row["description"] == ""
        assert row["ai_access"] is False


def test_retired_default_row_is_hidden_and_rejected_everywhere():
    """default 已退役：即使库表残留历史行，清单/详情/改/删/恢复/索引/重建一律按不存在处理。"""
    store = _Store([_row("default", name="默认知识库", builtin="default"),
                    _row("diary", name="日记", builtin="diary"),
                    _row("gallery", name="图库", type_="image",
                         builtin="gallery", source_kind="gallery")])
    service = _service(store=store)

    assert "default" not in [row["library_id"] for row in service.list_libraries()["libraries"]]
    assert "default" not in service.catalog_ids()
    for call in (
        lambda: service.get_library("default"),
        lambda: service.require_library("default"),
        lambda: service.update_library("default", {"description": "x"}),
        lambda: service.delete_library("default", confirm="default"),
        lambda: service.restore_library("default"),
        lambda: service.index_status("default"),
        lambda: service.rebuild("default", "missing"),
    ):
        with pytest.raises(LibraryError) as excinfo:
            call()
        assert excinfo.value.code == "library_not_found"


def test_retired_default_endpoints_are_404_and_file_list_rejects_it(tmp_path):
    store = _Store([_row("default", name="默认知识库", builtin="default")])
    client = _client(tmp_path, library_service=_service(store=store))

    assert client.get("/knowledge/libraries/default", headers=AUTH).status_code == 404
    patched = client.patch(
        "/knowledge/libraries/default", headers=AUTH, json={"description": "x"})
    assert patched.status_code == 404 and patched.json()["error"] == "library_not_found"
    assert client.delete(
        "/knowledge/libraries/default?confirm=default", headers=AUTH).status_code == 404
    assert client.get("/knowledge/libraries/default/index", headers=AUTH).status_code == 404
    assert client.post(
        "/knowledge/libraries/default/index/rebuild", headers=AUTH, json={}).status_code == 404
    assert client.post(
        "/knowledge/libraries/default/trash/restore", headers=AUTH).status_code == 404
    listed = client.get("/knowledge/files?library_id=default", headers=AUTH)
    assert listed.status_code == 400 and listed.json()["error"] == "invalid_library"


def test_library_store_is_constructible_with_schema_guard():
    with pytest.raises(ValueError):
        LibraryStore("postgresql://u:p@127.0.0.1:1/db", schema="bad-name;")


# ---------------------------------------------------------------- 生命周期事件（A/B）

from src.knowledge.lifecycle_events import EventSink, LifecycleEvents  # noqa: E402


def test_create_update_delete_emit_lifecycle_events():
    sink = EventSink()
    access = _Access(authorised=("lib_home",))
    store = _Store([_row("lib_home", name="家"),
                    _row("lib_a", name="项目")])
    store.docs["lib_a"] = [{"doc_id": "kdoc_1", "asset_id": None}]
    service = _service(store=store, access=access, trash_service=_Trash(),
                       events=LifecycleEvents(sink=sink))

    created = service.create_library({"name": "周报", "description": "每周记录"})
    created_event = sink.of_type("knowledge_library_created")[-1]
    assert created_event.payload["library_id"] == created["library_id"]
    assert created_event.payload["name"] == "周报"
    assert created_event.payload["type"] == "text"
    assert created_event.payload["builtin"] is None
    assert created_event.payload["description"] == "每周记录"
    assert created_event.payload["embedding_space_id"] is None

    service.update_library("lib_a", {"name": "项目改名", "ai_access": True})
    updated = sink.of_type("knowledge_library_updated")[-1]
    assert updated.payload["library_id"] == "lib_a"
    assert updated.payload["changed_keys"] == ["ai_access", "name"]
    assert updated.payload["before"]["name"] == "项目"
    assert updated.payload["after"]["name"] == "项目改名"
    assert updated.payload["before"]["ai_access"] is False
    assert updated.payload["after"]["ai_access"] is True

    deleted_result = service.delete_library("lib_a", confirm="lib_a")
    assert deleted_result["mode"] == "trash"
    types = sink.types()[-1:]
    assert types == ["knowledge_library_deleted"]
    deleted = sink.events[-1]
    assert deleted.payload == {
        "library_id": "lib_a", "mode": "trash", "documents_removed": 0,
    }


def test_restore_library_emits_created_event_marked_restored():
    sink = EventSink()
    store = _Store([_row("lib_a", name="项目", type_="mixed")])
    trash = _Trash()
    service = _service(store=store, trash_service=trash,
                       events=LifecycleEvents(sink=sink))

    service.restore_library("lib_a")

    created = sink.of_type("knowledge_library_created")[-1]
    assert created.payload["library_id"] == "lib_a"
    assert created.payload["name"] == "项目"
    assert created.payload["type"] == "mixed"
    assert created.payload["builtin"] is None
    assert created.payload["restored"] is True
    assert sink.of_type("knowledge_document_added") == []


def test_update_embedding_binding_validates_and_emits_changed_keys():
    sink = EventSink()
    store = _Store([
        _row("lib_a", name="项目"),
    ], counts={"lib_a": {"documents": 1, "chunks": 3, "vectors": 0}})
    spaces = _Spaces(store)
    service = _service(store=store, embedding_spaces=spaces,
                       events=LifecycleEvents(sink=sink))

    bound = service.update_library("lib_a", {"embedding_space_id": "vsp_b"})
    assert bound["embedding"]["inherited"] is False
    assert bound["embedding"]["override"] == "vsp_b"
    assert bound["embedding"]["space_id"] == "vsp_b"
    assert bound["embedding"]["model"] == "fake-16"
    assert bound["embedding"]["requires_rebuild"] is True
    assert spaces.activated == ["vsp_b"]
    event = sink.of_type("knowledge_library_updated")[-1].payload
    assert event["changed_keys"] == ["embedding_space_id"]
    assert event["before"]["embedding_space_id"] is None
    assert event["after"]["embedding_space_id"] == "vsp_b"

    inherited = service.update_library("lib_a", {"embedding_space_id": None})
    assert inherited["embedding"]["inherited"] is True
    assert inherited["embedding"]["display"] == "跟随全局"
    event = sink.of_type("knowledge_library_updated")[-1].payload
    assert event["changed_keys"] == ["embedding_space_id"]
    assert event["before"]["embedding_space_id"] == "vsp_b"
    assert event["after"]["embedding_space_id"] is None


def test_embedding_binding_rejects_incompatible_space_and_running_job():
    store = _Store([_row("lib_a", name="项目")])
    spaces = _Spaces(store, bindable={"vsp_1"})
    service = _service(store=store, embedding_spaces=spaces)

    with pytest.raises(LibraryError) as excinfo:
        service.update_library("lib_a", {"embedding_space_id": "vsp_b"})
    assert excinfo.value.code == "embedding_space_incompatible"
    assert excinfo.value.status == 409
    assert store.get("lib_a")["embedding_space_id"] is None
    assert spaces.activated == []

    store.jobs["job_1"] = {
        "job_id": "job_1", "library_id": "lib_a", "state": "running",
    }
    with pytest.raises(LibraryError) as excinfo:
        service.update_library("lib_a", {"embedding_space_id": "vsp_1"})
    assert excinfo.value.code == "library_embedding_binding_locked"
    assert excinfo.value.status == 409


def test_index_status_and_rebuild_use_the_library_effective_space():
    calls: list = []
    store = _Store([_row("lib_a", name="项目", revision=1)],
                   counts={"lib_a": {"documents": 1, "chunks": 3, "vectors": 1}})
    spaces = _Spaces(store)
    store.data["lib_a"]["embedding_space_id"] = "vsp_b"
    service = _service(
        store=store, embedding_spaces=spaces,
        reindex=lambda **kwargs: calls.append(kwargs) or {
            "chunks": 3, "existing": 1, "embedded": 2})

    status = service.index_status("lib_a")
    assert status["space_id"] == "vsp_b"

    with pytest.raises(LibraryError) as mismatch:
        service.rebuild("lib_a", "full", space_id="vsp_1")
    assert mismatch.value.code == "embedding_space_incompatible"

    job = service.rebuild("lib_a", "full", space_id="vsp_b")
    assert job["space_id"] == "vsp_b"
    done = service.run_job(job)
    assert done["state"] == "ready"
    assert calls == [{"library_ids": ["lib_a"], "full": True, "space_id": "vsp_b"}]
    assert spaces.cleanups == [("lib_a", "vsp_b")]


def test_rebuild_success_emits_event_with_chunk_and_vector_counts():
    sink = EventSink()
    store = _Store([_row("lib_a", name="项目")],
                   counts={"lib_a": {"documents": 1, "chunks": 3, "vectors": 3}})
    spaces = _Spaces(store)
    service = _service(
        store=store, embedding_spaces=spaces, events=LifecycleEvents(sink=sink),
        reindex=lambda **kwargs: {"chunks": 3, "existing": 1, "embedded": 2})

    done = service.run_job(service.rebuild("lib_a", "full"))
    assert done["state"] == "ready"
    event = sink.of_type("knowledge_index_rebuilt")[-1].payload
    assert event == {
        "library_id": "lib_a", "space_id": "vsp_1", "mode": "full",
        "chunks": 3, "vectors": 3,
    }


def test_event_failure_never_breaks_library_operations():
    def boom(_event):
        raise RuntimeError("event store down")

    service = _service(events=LifecycleEvents(sink=boom))
    created = service.create_library({"name": "周报", "type": "text"})
    assert created["name"] == "周报" and created["library_id"].startswith("lib_")
    updated = service.update_library("gallery", {"name": "图片库"})
    assert updated["name"] == "图片库"


def test_create_library_can_bind_embedding_space():
    store = _Store()
    spaces = _Spaces(store)
    service = _service(store=store, embedding_spaces=spaces)

    view = service.create_library(
        {"name": "图片库", "type": "image", "embedding_space_id": "vsp_b"})

    assert view["embedding"]["inherited"] is False
    assert view["embedding"]["override"] == "vsp_b"
    assert store.get(view["library_id"])["embedding_space_id"] == "vsp_b"
    assert "vsp_b" in spaces.activated


def test_embedding_binding_and_rebuild_routes(tmp_path):
    store = _Store([_row("lib_a", name="项目")])
    spaces = _Spaces(store)
    calls: list = []
    service = _service(
        store=store, embedding_spaces=spaces,
        reindex=lambda **kwargs: calls.append(kwargs) or {"chunks": 0, "embedded": 0})
    client = _client(tmp_path, library_service=service)

    ok = client.patch("/knowledge/libraries/lib_a", headers=AUTH,
                      json={"embedding_space_id": "vsp_b"})
    assert ok.status_code == 200
    assert ok.json()["embedding"]["override"] == "vsp_b"
    assert ok.json()["embedding"]["inherited"] is False

    bad = client.patch("/knowledge/libraries/lib_a", headers=AUTH,
                       json={"embedding_space_id": "vsp_missing"})
    assert bad.status_code == 409
    assert bad.json()["error"] == "embedding_space_incompatible"

    mismatch = client.post(
        "/knowledge/libraries/lib_a/index/rebuild", headers=AUTH,
        json={"mode": "full", "space_id": "vsp_1"})
    assert mismatch.status_code == 409
    assert mismatch.json()["error"] == "embedding_space_incompatible"

    job = client.post(
        "/knowledge/libraries/lib_a/index/rebuild", headers=AUTH,
        json={"mode": "full", "space_id": "vsp_b"})
    assert job.status_code == 202
    assert job.json()["space_id"] == "vsp_b"


def test_failed_create_does_not_activate_ready_space():
    store = _Store()
    spaces = _Spaces(store)
    service = _service(store=store, embedding_spaces=spaces)

    def boom(*_args, **_kwargs):
        raise RuntimeError("db down")

    store.insert = boom
    with pytest.raises(LibraryError) as excinfo:
        service.create_library(
            {"name": "失败库", "type": "text", "embedding_space_id": "vsp_b"})
    assert excinfo.value.code == "catalog_unavailable"
    assert spaces.activated == []
    assert spaces.data["vsp_b"]["status"] == "ready"

    class UniqueViolation(Exception):
        pass

    def duplicate(*_args, **_kwargs):
        raise UniqueViolation("duplicate name")

    store.insert = duplicate
    with pytest.raises(LibraryError) as excinfo:
        service.create_library(
            {"name": "重名库", "type": "text", "embedding_space_id": "vsp_b"})
    assert excinfo.value.code == "library_exists"
    assert spaces.activated == []
    assert spaces.data["vsp_b"]["status"] == "ready"


def test_failed_update_binding_keeps_space_state_unchanged():
    store = _Store([_row("lib_a", name="项目", revision=2)])
    spaces = _Spaces(store)
    service = _service(store=store, embedding_spaces=spaces)

    # 版本冲突：不改库、不激活空间
    with pytest.raises(LibraryError) as conflict:
        service.update_library("lib_a", {
            "name": "改名", "embedding_space_id": "vsp_b", "expected_revision": 1})
    assert conflict.value.code == "library_revision_conflict"
    assert store.get("lib_a")["name"] == "项目"
    assert store.get("lib_a")["embedding_space_id"] is None
    assert spaces.activated == []
    assert spaces.data["vsp_b"]["status"] == "ready"

    # 写库失败：同样不激活 ready 空间
    def boom_update(*_args, **_kwargs):
        raise RuntimeError("db down")

    store.update = boom_update
    with pytest.raises(LibraryError) as failed:
        service.update_library("lib_a", {"embedding_space_id": "vsp_b"})
    assert failed.value.code == "catalog_unavailable"
    assert spaces.activated == []
    assert spaces.data["vsp_b"]["status"] == "ready"


def test_access_write_failure_leaves_library_unchanged_and_emits_no_event():
    from src.knowledge.lifecycle_events import EventSink, LifecycleEvents

    sink = EventSink()
    store = _Store([_row("lib_a", name="项目", revision=1)])
    access = _Access(fail=True)
    service = _service(
        store=store, access=access, events=LifecycleEvents(sink=sink))

    with pytest.raises(LibraryError) as excinfo:
        service.update_library("lib_a", {"name": "新名字", "ai_access": True})

    assert excinfo.value.code == "library_access_unavailable"
    assert store.get("lib_a")["name"] == "项目"
    assert store.get("lib_a")["revision"] == 1
    assert sink.events == []


def test_update_store_failure_rolls_back_access_change():
    store = _Store([_row("lib_a", name="项目", revision=1)])
    access = _Access(authorised=())
    service = _service(store=store, access=access)

    def boom_update(*_args, **_kwargs):
        raise RuntimeError("db down")

    store.update = boom_update
    with pytest.raises(LibraryError) as excinfo:
        service.update_library("lib_a", {"name": "新名字", "ai_access": True})

    assert excinfo.value.code == "catalog_unavailable"
    assert store.get("lib_a")["name"] == "项目"
    # 授权先写后回滚：最终恢复为原值
    assert access.calls == [("lib_a", True), ("lib_a", False)]
    assert "lib_a" not in access.authorised


def test_archive_space_route_maps_in_use_and_busy(tmp_path):
    """归档端点：未装配 503；默认/被绑定空间 409 space_in_use；构建中/有作业 409 space_busy；空闲 200。"""
    import asyncio
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter

    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        knowledge_store=_Knowledge())
    adapter.api_token = "secret"
    client = TestClient(adapter.app)
    assert client.post(
        "/knowledge/embeddings/spaces/sp_1/archive", headers=AUTH).status_code == 503

    def archive(space_id):
        if space_id == "busy":
            raise ValueError("space_in_use")
        if space_id == "working":
            raise ValueError("space_busy")
        if space_id == "missing":
            raise KeyError(space_id)
        return {"space_id": space_id, "status": "archived", "is_default": False}

    adapter.embedding_archive_source = archive
    busy = client.post("/knowledge/embeddings/spaces/busy/archive", headers=AUTH)
    assert busy.status_code == 409 and busy.json()["error"] == "space_in_use"
    working = client.post("/knowledge/embeddings/spaces/working/archive", headers=AUTH)
    assert working.status_code == 409 and working.json()["error"] == "space_busy"
    missing = client.post("/knowledge/embeddings/spaces/missing/archive", headers=AUTH)
    assert missing.status_code == 404 and missing.json()["error"] == "not_found"
    ok = client.post("/knowledge/embeddings/spaces/free/archive", headers=AUTH)
    assert ok.status_code == 200
    assert ok.json() == {
        "archived": True,
        "space": {"space_id": "free", "status": "archived", "is_default": False},
    }


# ---------------------------------------------------------------- 图库上传只存原件与备注（无画面描述）


def _png(color) -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (8, 6), color).save(buf, format="PNG")
    return buf.getvalue()


class _ExplodingVision:
    """任何调用都计数的看图假模型：验证图库链路完全不调它。"""

    def __init__(self) -> None:
        self.calls = 0

    def transcribe(self, content, *, mime=None, prompt=None):
        self.calls += 1
        raise AssertionError("图库上传不应调用看图模型")


class _AssetBlobs:
    def __init__(self, blobs) -> None:
        self.blobs = blobs

    def load(self, asset_id):
        return self.blobs.get(asset_id)


def test_gallery_image_upload_uses_note_and_never_calls_vision(tmp_path):
    """有看图模型也不调用；无备注/有备注/带标签都照常 201，响应只含备注没有画面描述字段。"""
    gallery = _GalleryRoutes()
    vision = _ExplodingVision()
    client = _client(tmp_path, gallery_service=gallery, vision_client=vision)

    r1 = client.post("/knowledge/libraries/gallery/images", headers=AUTH,
                     files={"file": ("a.png", _png((200, 10, 10)), "image/png")},
                     data={"note": "这是我儿子乐乐", "tags": "家人"})
    assert r1.status_code == 201
    body = r1.json()
    assert body["note"] == "这是我儿子乐乐"
    assert "caption_preview" not in body and "caption_pending" not in body

    r2 = client.post("/knowledge/libraries/gallery/images", headers=AUTH,
                     files={"file": ("b.png", _png((10, 200, 10)), "image/png")})
    assert r2.status_code == 201 and r2.json()["note"] == ""

    no_model = _client(tmp_path, gallery_service=gallery, vision_client=None)
    r3 = no_model.post("/knowledge/libraries/gallery/images", headers=AUTH,
                       files={"file": ("c.png", _png((10, 10, 200)), "image/png")},
                       data={"note": "没配模型也直接存"})
    assert r3.status_code == 201 and r3.json()["note"] == "没配模型也直接存"
    assert vision.calls == 0


def test_gallery_image_upload_note_limit_and_non_image_rejected_before_restore(tmp_path):
    """备注超 50000 字在重传恢复与入库前就返回 400 invalid_note；非图片字节仍被 415 拦截。"""
    gallery = _GalleryRoutes()
    gallery.restored_item = {"doc_id": "kdoc_trashed", "note": "原备注", "asset_id": "ast_old"}
    client = _client(tmp_path, gallery_service=gallery)

    too_long = client.post(
        "/knowledge/libraries/gallery/images", headers=AUTH,
        files={"file": ("a.png", _png((1, 2, 3)), "image/png")},
        data={"note": "字" * 50001})
    assert too_long.status_code == 400 and too_long.json()["error"] == "invalid_note"
    assert gallery.calls == []  # 参数非法时连最近删除恢复都不触发

    fake_png = client.post(
        "/knowledge/libraries/gallery/images", headers=AUTH,
        files={"file": ("fake.png", b"this is plain text, not an image", "image/png")})
    assert fake_png.status_code == 415 and fake_png.json()["error"] == "unsupported_media_type"


def test_gallery_reference_asset_uses_note_without_vision(tmp_path):
    """聊天图片点「存入图库」直接带备注引用原件，不调看图模型；备注超长返回 400。"""
    gallery = _GalleryRoutes()
    png = _png((120, 80, 40))
    vision = _ExplodingVision()
    client = _client(tmp_path, gallery_service=gallery, vision_client=vision,
                     asset_store=_AssetBlobs({"ast_chat": (png, "png")}))

    resp = client.post("/knowledge/libraries/gallery/items", headers=AUTH,
                       json={"asset_id": "ast_chat", "note": "收藏：外婆家"})
    assert resp.status_code == 201 and resp.json()["note"] == "收藏：外婆家"
    refs = [c for c in gallery.calls if c[0] == "reference_asset"]
    assert refs and refs[0][3].get("note") == "收藏：外婆家"
    assert vision.calls == 0

    too_long = client.post("/knowledge/libraries/gallery/items", headers=AUTH,
                           json={"asset_id": "ast_chat", "note": "字" * 50001})
    assert too_long.status_code == 400 and too_long.json()["error"] == "invalid_note"


def test_gallery_trashed_reupload_restores_200_and_live_duplicate_stays_409(tmp_path):
    """409 只在当前已在图库时返回；重传命中最近删除时自动恢复返回 200，全程不调看图模型。"""
    png = _png((30, 120, 80))
    gallery = _GalleryRoutes()
    vision = _ExplodingVision()
    gallery.restored_item = {
        "doc_id": "kdoc_trashed", "asset_id": "ast_old", "note": "原备注", "album_id": "alb_old",
    }

    client = _client(tmp_path, gallery_service=gallery, vision_client=vision)
    resp = client.post("/knowledge/libraries/gallery/images", headers=AUTH,
                       files={"file": ("again.png", png, "image/png")})
    assert resp.status_code == 200
    assert resp.json()["duplicate"] is True
    assert resp.json()["note"] == "原备注"
    assert vision.calls == 0
    assert not [c for c in gallery.calls if c[0] == "ingest_image"]

    asset_png = _png((10, 20, 30))
    client_ref = _client(
        tmp_path, gallery_service=gallery, vision_client=vision,
        asset_store=_AssetBlobs({"ast_chat": (asset_png, "png")}))
    ref = client_ref.post("/knowledge/libraries/gallery/items", headers=AUTH,
                          json={"asset_id": "ast_chat"})
    assert ref.status_code == 200 and ref.json()["duplicate"] is True
    assert vision.calls == 0
    assert not [c for c in gallery.calls if c[0] == "reference_asset"]

    gallery.restored_item = None
    gallery.ingest_error = GalleryError(
        "item_exists", 409, "这张图已在图库里（同库相同文件只收一次）")
    dup = client.post("/knowledge/libraries/gallery/images", headers=AUTH,
                      files={"file": ("dup.png", png, "image/png")})
    assert dup.status_code == 409 and dup.json()["error"] == "item_exists"

    gallery.ingest_error = None
    gallery.restore_error = GalleryError(
        "storage_failed", 503, "这份图片在最近删除里，恢复原件失败；请稍后重试")
    failed = client.post("/knowledge/libraries/gallery/images", headers=AUTH,
                         files={"file": ("fail.png", png, "image/png")})
    assert failed.status_code == 503 and failed.json()["error"] == "storage_failed"


def test_gallery_caption_route_is_removed_and_patch_note_works(tmp_path):
    """补描述端点已下线（404），修改备注走原有 PATCH 接口透传 note。"""
    gallery = _GalleryRoutes()
    client = _client(tmp_path, gallery_service=gallery)

    gone = client.post("/knowledge/libraries/gallery/items/kdoc_1/caption", headers=AUTH)
    assert gone.status_code in (404, 405)

    patched = client.patch(
        "/knowledge/libraries/gallery/items/kdoc_1", headers=AUTH,
        json={"note": "新备注：拍摄于西湖边"})
    assert patched.status_code == 200 and patched.json()["note"] == "新备注：拍摄于西湖边"
    assert ("update_item", "gallery", "kdoc_1", {"note": "新备注：拍摄于西湖边"}) in gallery.calls
