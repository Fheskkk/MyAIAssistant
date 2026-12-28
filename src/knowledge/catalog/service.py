"""knowledge/catalog/service.py ——知识库实体的业务面（A9a）。

我是：库的创建/改名/改类型/软删除/恢复、保护位与 revision 乐观锁、逐库索引
状态与重建的编排。我不是：SQL（`catalog.store`）、文档写入（`knowledge.documents`）、
AI 访问授权（`knowledge.access.LibraryAccess` 仍是唯一权威）。

产品规则：
- **内置库不可删除**、类型不可改（`diary` / `gallery`）；`default` 已退役
  （迁移 024）：不在目录里出现，任何库端点对它都按不存在（404）处理；
- **删除自建库 = 整库移入最近删除**（`knowledge.trash.TrashService`）：库行归档、
  文档/切片/向量保留但不可见、原件挪进回收目录，保留 N 天可恢复；删除写墓碑，
  重建索引、目录同步与备份恢复对账都不得复活；到期/清空才永久删除并释放空间。
"""

from __future__ import annotations

import secrets

from loguru import logger

from src.common.library import (
    BUILTIN_LIBRARY_IDS,
    DEFAULT_LIBRARY_ID,
    DIARY_LIBRARY_ID,
    GALLERY_LIBRARY_ID,
    GALLERY_LIBRARY_NAME,
)
from src.knowledge.catalog.store import LibraryStore
from src.knowledge.config import GenerationPlan, RetrievalPlan
from src.knowledge.lifecycle_events import (
    EVENT_LIBRARY_CREATED,
    EVENT_LIBRARY_DELETED,
    EVENT_LIBRARY_UPDATED,
    EVENT_INDEX_REBUILT,
)
from src.knowledge.trash import TrashError

LIBRARY_TYPES = ("text", "image", "mixed")
_TYPE_NAME = {"text": "文本", "image": "图片", "mixed": "混合"}
_SORT_FIRST = {DIARY_LIBRARY_ID: 0, GALLERY_LIBRARY_ID: 1}


class LibraryError(Exception):
    """库操作的业务错误：``code`` 稳定，``status`` 是 HTTP 状态码。"""

    def __init__(self, code: str, status: int = 400, detail: str = "", **extra) -> None:
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail
        self.extra = extra


def _clean_name(value, *, field: str, code: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise LibraryError(code, 400, f"{field}不能为空")
    if len(text) > 64:
        raise LibraryError(code, 400, f"{field}最多 64 个字符")
    return text


def _clean_description(value) -> str:
    text = str(value or "").strip()
    if len(text) > 500:
        raise LibraryError("invalid_description", 400, "说明最多 500 个字符")
    return text


class LibraryService:
    """库实体业务面（鸭子面注入：授权、方案、目录、embedding 视图、重建钩子）。"""

    def __init__(self, store: LibraryStore, *, library_access=None,
                 plans_provider=None, registry_provider=None, pg_library_ids=None,
                 embedding_view=None, embedding_spaces=None, reindex=None,
                 asset_store=None, asset_referenced=None, events=None,
                 trash_service=None) -> None:
        self._store = store
        self._access = library_access
        self._plans = plans_provider
        self._registry = registry_provider
        self._pg_ids = pg_library_ids
        # 逐库 embedding：embedding_spaces 是向量空间服务（effective_space /
        # bindable_space / activate_space / cleanup_unreferenced_library_vectors）；
        # embedding_view 保留为旧装配面/替身的只读回退（恒默认空间）。
        self._embedding_view = embedding_view
        self._spaces = embedding_spaces
        self._reindex = reindex
        self._asset_store = asset_store
        self._asset_referenced = asset_referenced
        self._events = events
        self._trash = trash_service
        self._ready = False

    # ------------------------------------------------------------- 启动准备

    def ensure_ready(self) -> dict:
        """内置库种子 + 旧数据回填 + 清理残留空 default 库行（幂等；启动跑一次，读面也兜底跑一次）。"""
        report = {"builtins": 0, "backfilled": 0, "removed_default": 0}
        try:
            report["builtins"] = self._store.ensure_builtins()
            report["backfilled"] = self._store.backfill_from_documents()
            report["removed_default"] = self._store.delete_empty_default_library()
        except Exception as exc:  # noqa: BLE001 — 准备失败不拦启动，读面稍后重试
            logger.warning("知识库实体初始化失败（稍后重试）：{!r}", exc)
            return report
        self._ready = True
        if report["builtins"] or report["backfilled"] or report["removed_default"]:
            logger.info(
                "知识库实体初始化：新增内置库 {} 行，回填既有库 {} 行，清理空 default 库行 {} 行",
                report["builtins"], report["backfilled"], report["removed_default"],
            )
        return report

    def _ensure(self) -> None:
        if not self._ready:
            self.ensure_ready()

    # ------------------------------------------------------------- 读面

    def catalog_ids(self, *, include_archived: bool = False) -> dict[str, str]:
        """库标识 → 展示名（库表 ∪ 配置方案 ∪ 摄取登记表 ∪ 内置 ∪ PG 事实）。

        任一「必须」来源失败（库表、配置方案、登记表）都整体失败——局部目录会
        让「记录里没有的库视为未授权」这条规则悄悄授权了错误的库。
        ``include_archived=True`` 只服务「含已删除库」的清单查询。
        """
        self._ensure()
        out: dict[str, str] = {}
        try:
            rows = self._store.rows(include_archived=True)
        except Exception as exc:  # noqa: BLE001
            raise LibraryError("catalog_unavailable", 503, "知识库实体读取失败") from exc
        archived: set[str] = set()
        for row in rows:
            library_id = str(row.get("library_id") or "")
            if not library_id or library_id == DEFAULT_LIBRARY_ID:
                continue
            if row.get("status") == "archived":
                archived.add(library_id)
                if include_archived:
                    out[library_id] = str(row.get("name") or library_id)
                continue
            out[library_id] = str(row.get("name") or library_id)
        try:
            plans = dict(self._plans() or {}) if self._plans is not None else {}
        except Exception as exc:  # noqa: BLE001
            raise LibraryError("catalog_unavailable", 503, "知识库方案读取失败") from exc
        for library_id, plan in plans.items():
            key = str(library_id or "").strip()
            if key and key != DEFAULT_LIBRARY_ID and key not in archived:
                out[key] = str(getattr(plan, "name", "") or "").strip() or out.get(key, key)
        if self._registry is not None:
            try:
                registry_rows = dict(self._registry() or {})
            except Exception as exc:  # noqa: BLE001
                raise LibraryError("catalog_unavailable", 503, "摄取库登记表读取失败") from exc
            for library_id, row in registry_rows.items():
                key = str(library_id or "").strip()
                if not key or key == DEFAULT_LIBRARY_ID or key in archived:
                    continue
                if isinstance(row, dict) and row.get("retired"):
                    continue
                out.setdefault(key, str((row or {}).get("name") or key))
        if self._pg_ids is not None:
            try:
                for library_id in self._pg_ids() or []:
                    key = str(library_id or "").strip()
                    if key and key != DEFAULT_LIBRARY_ID and key not in archived:
                        out.setdefault(key, key)
            except Exception as exc:  # noqa: BLE001 — 事实来源只做补全，失败降级
                logger.warning("知识库 PG 事实读取失败（按无补全处理）：{!r}", exc)
        out[DIARY_LIBRARY_ID] = out.get(DIARY_LIBRARY_ID) or "日记"
        out.setdefault(GALLERY_LIBRARY_ID, GALLERY_LIBRARY_NAME)
        return out

    def list_libraries(self, *, include_index: bool = False,
                       include_archived: bool = False) -> dict:
        """库清单（旧键 ``retrieval``/``generation``/``ai_access`` 逐字保留）。"""
        self._ensure()
        rows = {row["library_id"]: row for row in self._store.rows(
            include_archived=include_archived)}
        authorized = self._authorised()
        libraries = [
            self._view(library_id, rows.get(library_id), authorized=authorized,
                       include_index=include_index, name=name)
            for library_id, name in sorted(
                self.catalog_ids(include_archived=include_archived).items(),
                key=lambda item: (_SORT_FIRST.get(item[0], 9), str(item[1]), item[0]))
        ]
        return {
            # 兼容保留键：默认知识库已下线，值恒为 null
            "default_library_id": None,
            "libraries": libraries,
            "count": len(libraries),
        }

    def get_library(self, library_id: str) -> dict:
        """单库详情（含 index/embedding）；未知库与已删除（回收站）库 404。"""
        self._ensure()
        key = str(library_id or "").strip()
        self._assert_not_retired(key, library_id)
        row = self._store.get(key)
        if row is not None and str(row.get("status") or "") == "archived":
            # 已删除库（在最近删除里）不在读面返回，改由 GET /knowledge/trash 列出。
            raise LibraryError("library_not_found", 404, f"知识库不存在：{library_id}")
        known = set(self.catalog_ids())
        if row is None and key not in known:
            raise LibraryError("library_not_found", 404, f"知识库不存在：{library_id}")
        return self._view(key, row, authorized=self._authorised(), include_index=True,
                          name=(row or {}).get("name") or key)

    @staticmethod
    def _assert_not_retired(key: str, raw) -> None:
        """default 已退役：即使库表还残留历史行，库端点一律按不存在处理。"""
        if key == DEFAULT_LIBRARY_ID:
            raise LibraryError("library_not_found", 404, f"知识库不存在：{raw}")

    def require_library(self, library_id: str) -> dict:
        """按标识取库行（给按库的文件/图库端点做存在性 + 类型判定）。"""
        self._ensure()
        key = str(library_id or "").strip()
        self._assert_not_retired(key, library_id)
        row = self._store.get(key)
        if row is None:
            if key not in set(self.catalog_ids()):
                raise LibraryError("library_not_found", 404, f"知识库不存在：{library_id}")
            row = self._synthetic_row(key)
        if row.get("status") == "archived":
            raise LibraryError("library_archived", 409,
                               f"知识库已删除（可恢复）：{library_id}")
        return row

    def _synthetic_row(self, library_id: str) -> dict:
        """库表里没有行、但属于配置/事实并集的库：返回等价只读视图。"""
        return {
            "library_id": library_id,
            "name": library_id,
            "description": "",
            "type": "text",
            "builtin": library_id if library_id in BUILTIN_LIBRARY_IDS else None,
            "source_kind": "directory" if library_id not in BUILTIN_LIBRARY_IDS else "upload",
            "status": "active",
            "settings": {},
            "revision": 0,
            "archived_at": None,
            "created_at": None,
            "updated_at": None,
            "embedding_space_id": None,
        }

    def _authorised(self) -> frozenset:
        if self._access is None:
            return frozenset()
        try:
            return frozenset(self._access.authorised_ids())
        except Exception as exc:  # noqa: BLE001 — 授权读取失败按未授权报告
            logger.warning("知识库授权读取失败（按未授权报告）：{!r}", exc)
            return frozenset()

    def _plan(self, library_id: str):
        if self._plans is None:
            return None
        try:
            return dict(self._plans() or {}).get(library_id)
        except Exception:  # noqa: BLE001 — 方案失败按全局默认（列表已先校验过）
            return None

    def _view(self, library_id: str, row: dict | None, *, authorized,
              include_index: bool, name: str | None = None) -> dict:
        row = row or self._synthetic_row(library_id)
        plan = self._plan(library_id)
        # 方案来源是鸭子面（配置装载/测试替身）：缺 retrieval/generation 时按全局默认。
        retrieval = getattr(plan, "retrieval", None) or RetrievalPlan()
        generation = getattr(plan, "generation", None) or GenerationPlan()
        item = {
            "library_id": library_id,
            "name": str(row.get("name") or name or library_id),
            "description": str(row.get("description") or ""),
            "type": str(row.get("type") or "text"),
            "type_label": _TYPE_NAME.get(str(row.get("type") or "text"), "文本"),
            "builtin": row.get("builtin"),
            "source_kind": str(row.get("source_kind") or "upload"),
            "status": str(row.get("status") or "active"),
            "ai_access": library_id in authorized,
            "embedding": self._embedding_block(library_id, row),
            "retrieval": {
                "bm25": retrieval.bm25, "vector": retrieval.vector,
                "rrf_k": retrieval.rrf_k, "bm25_k1": retrieval.bm25_k1,
                "bm25_b": retrieval.bm25_b, "rerank": retrieval.rerank,
                "rerank_candidates": retrieval.rerank_candidates,
                "rerank_oversample": retrieval.rerank_oversample,
                "top_k": retrieval.top_k,
            },
            "generation": {
                "role": generation.role, "system_prompt": generation.system_prompt,
                "max_context_chars": generation.max_context_chars,
            },
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "revision": int(row.get("revision") or 0),
        }
        if include_index:
            item["index"] = self.index_status(library_id)
        return item

    def _space_info(self, library_id: str) -> dict | None:
        """库的有效向量空间（唯一口径）：绑定了用绑定空间，否则默认空间。"""
        if self._spaces is not None:
            try:
                info = self._spaces.effective_space(library_id)
            except Exception as exc:  # noqa: BLE001 — 空间读取失败按不可用显示
                logger.warning("有效向量空间解析失败（{}）：{!r}", library_id, exc)
                return None
            return dict(info) if info else None
        if self._embedding_view is not None:
            try:
                view = dict(self._embedding_view() or {})
            except Exception as exc:  # noqa: BLE001 — 空间读取失败按不可用显示
                logger.warning("向量空间视图读取失败：{!r}", exc)
                return None
            return view or None
        return None

    def _embedding_block(self, library_id: str, row: dict) -> dict:
        """embedding 显示块：真实继承/覆盖 + 是否需要按当前空间重建。

        只增键保持旧客户端兼容：``space_id`` 恒为库的有效空间（含覆盖时的绑定
        空间），``inherited``/``override`` 表示是否显式绑定，``requires_rebuild``
        看有效空间里该库是否还有缺失向量。
        """
        override = row.get("embedding_space_id") or None
        inherited = override is None
        info = self._space_info(library_id)
        info = info or {}
        model = info.get("model")
        dims = info.get("dimensions")
        if inherited:
            display = "跟随全局"
        elif info.get("space_id"):
            display = f"{model} · {dims} 维" if model and dims else str(model or override)
        else:
            display = "绑定空间不可用"
        requires_rebuild = False
        space_id = info.get("space_id")
        if space_id:
            try:
                counts = self._store.index_counts(library_id, space_id)
                requires_rebuild = bool(
                    int(counts.get("chunks") or 0) > 0
                    and int(counts.get("missing_vectors") or 0) > 0)
            except Exception:  # noqa: BLE001 — 聚合失败不影响显示块
                requires_rebuild = False
        return {
            "space_id": space_id,
            "provider": info.get("provider"),
            "model": model,
            "dimensions": dims,
            "status": info.get("status") or "unavailable",
            "inherited": inherited,
            "display": display,
            "override": override,
            "requires_rebuild": requires_rebuild,
        }

    def _emit(self, event_type: str, **payload) -> bool:
        """生命周期事件落账（尽力：失败只记日志，不反转已提交的业务操作）。"""
        if self._events is None:
            return False
        try:
            emitter = getattr(self._events, "emit", self._events)
            if not callable(emitter):
                return False
            return bool(emitter(event_type, **payload))
        except Exception as exc:  # noqa: BLE001 — 事件不拖垮业务
            logger.warning("知识库生命周期事件发射失败（{}）：{!r}",
                           event_type, exc.__class__.__name__)
            return False

    def _trash_emits_events(self) -> bool:
        """回收站服务是否已在内部落账生命周期事件（是则本层不重复发）。"""
        return bool(getattr(self._trash, "emits_lifecycle_events", False))

    def _emit_batch(self, items: list[tuple[str, dict]]) -> bool:
        """批量事件落账（单次 writer 调用/单事务锁表；失败只记日志）。"""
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
        except Exception as exc:  # noqa: BLE001 — 事件不拖垮业务
            logger.warning("知识库生命周期事件批量发射失败：{!r}", exc.__class__.__name__)
            return False

    @staticmethod
    def _normalize_binding(value) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise LibraryError(
                "embedding_space_incompatible", 409,
                "embedding_space_id 必须是向量空间标识或 null")
        return value.strip() or None

    def _require_bindable(self, space_id: str) -> dict:
        if self._spaces is None:
            raise LibraryError(
                "embedding_space_incompatible", 409,
                "向量空间管理未装配，无法绑定向量模型")
        checker = getattr(self._spaces, "bindable_space", None)
        info = None
        if callable(checker):
            try:
                info = checker(space_id)
            except Exception as exc:  # noqa: BLE001 — 校验失败 = 不可绑定
                logger.warning("向量空间绑定校验失败（{}）：{!r}", space_id, exc)
                info = None
        if not info:
            raise LibraryError(
                "embedding_space_incompatible", 409,
                "目标向量空间不可用或不兼容（需要已构建完成、属于知识域且模型可用的空间）")
        return dict(info)

    def _activate_binding(self, space_id: str) -> None:
        activate = getattr(self._spaces, "activate_space", None)
        if callable(activate):
            try:
                activate(space_id)
            except Exception as exc:  # noqa: BLE001 — 激活失败留下日志（空间保持 ready）
                logger.warning("绑定向量空间激活失败（{}）：{!r}", space_id, exc)

    # ------------------------------------------------------------- 索引状态

    def index_status(self, library_id: str) -> dict:
        key = str(library_id or "").strip()
        self._assert_not_retired(key, library_id)
        space_id = (self._space_info(key) or {}).get("space_id")
        counts = self._store.index_counts(key, space_id)
        running = self._store.running_job(key)
        if running is not None:
            state = "indexing"
        elif counts["documents"] == 0 and counts["chunks"] == 0:
            state = "empty"
        elif counts["chunks"] == 0:
            state = "error"
        elif counts["missing_vectors"] == 0:
            state = "ready"
        else:
            state = "partial"
        last = self._store.last_job(key)
        return {
            "state": state,
            "documents": counts["documents"],
            "failed_documents": counts["failed_documents"],
            "chunks": counts["chunks"],
            "vectors": counts["vectors"],
            "missing_vectors": counts["missing_vectors"],
            "space_id": space_id,
            "last_indexed_at": (
                (last or {}).get("updated_at") if (last or {}).get("state") == "ready"
                else None
            ),
            "job": running or last,
        }

    def rebuild(self, library_id: str, mode: str = "missing",
                space_id: str | None = None) -> dict:
        """逐库重建：目标空间 = 该库的有效空间；只登记作业，不动其他库。

        可选 ``space_id`` 仅用于校验（与有效空间不一致 → 409
        embedding_space_incompatible），不能把重建指向别的空间。
        """
        key = str(library_id or "").strip()
        row = self.require_library(key)
        if row.get("builtin") == DIARY_LIBRARY_ID:
            raise LibraryError("library_readonly", 403, "内置日记库的索引由日记页驱动")
        if mode not in ("missing", "full"):
            raise LibraryError("invalid_mode", 400, "mode 只能是 missing 或 full")
        info = self._space_info(key)
        effective_id = (info or {}).get("space_id")
        requested = None
        if space_id not in (None, ""):
            requested = str(space_id).strip()
        if requested is not None:
            if not effective_id or requested != str(effective_id):
                raise LibraryError(
                    "embedding_space_incompatible", 409,
                    "指定的向量空间与该知识库当前使用的空间不一致")
        target_space = requested or effective_id
        if not target_space or self._reindex is None:
            raise LibraryError("embedding_unavailable", 503, "向量空间未就绪，无法重建索引")
        status = str((info or {}).get("status") or "")
        if info is not None and status and status not in ("active", "ready"):
            raise LibraryError(
                "embedding_space_incompatible", 409,
                f"该知识库的向量空间当前不可用（状态 {status}）")
        running = self._store.running_job(key)
        if running is not None:
            raise LibraryError("index_job_running", 409, "该库已有重建作业在跑",
                               job_id=running["job_id"])
        total = self._store.index_counts(key, target_space)["chunks"]
        job = self._store.insert_job(
            f"kjob_{secrets.token_hex(8)}", key, target_space, mode, total=total)
        logger.info("知识库重建作业已登记：{}（库 {}，模式 {}，空间 {}）",
                    job["job_id"], key, mode, target_space)
        return job

    def _cleanup_old_vectors(self, library_id: str, keep_space_id) -> None:
        cleanup = getattr(self._spaces, "cleanup_unreferenced_library_vectors", None)
        if not callable(cleanup):
            return
        try:
            cleanup(library_id, keep_space_id=keep_space_id)
        except Exception as exc:  # noqa: BLE001 — 清理失败留日志，不反转已完成的重建
            logger.warning("旧空间残留向量清理失败（{}）：{!r}",
                           library_id, exc.__class__.__name__)

    def run_job(self, job: dict) -> dict:
        """执行一个已登记的作业（在后台线程里跑）；失败只落作业状态，不抛出。"""
        job_id = job["job_id"]
        library_id = job["library_id"]
        mode = job["mode"]
        space_id = job.get("space_id")
        self._store.set_job(job_id, status="running")
        try:
            report = self._reindex(
                library_ids=[library_id], full=(mode == "full"), space_id=space_id)
        except Exception as exc:  # noqa: BLE001 — 作业失败可重试，不炸后台线程
            logger.warning("知识库重建失败：{}（{}）：{!r}", job_id, library_id, exc)
            return self._store.set_job(
                job_id, status="failed", error=f"{exc.__class__.__name__}: {exc}") or job
        if report.get("paused"):
            # 向量空间已暂停：不向上游发请求，也不把没做事报到 ready
            pause = dict(report.get("pause") or {})
            reason = str(pause.get("code") or "embedding_paused")
            logger.warning("知识库重建因向量空间暂停而未执行：{}（{}）：{}", job_id, library_id, reason)
            label = str(pause.get("label") or "").strip()
            return self._store.set_job(
                job_id, status="failed",
                error=f"embedding_paused: {reason}" + (f"（{label}）" if label else ""),
            ) or job
        done = self._store.set_job(
            job_id, status="ready",
            processed=int(report.get("embedded") or 0),
            total=int(report.get("chunks") or 0),
        ) or job
        self._cleanup_old_vectors(library_id, space_id)
        chunks = int(report.get("chunks") or 0)
        vectors = int(report.get("embedded") or 0) + int(report.get("existing") or 0)
        try:
            stats = self._store.index_counts(library_id, space_id)
            chunks = int(stats.get("chunks") or chunks)
            vectors = int(stats.get("vectors") or vectors)
        except Exception:  # noqa: BLE001 — 统计失败回落 reindex 报告
            pass
        self._emit(
            EVENT_INDEX_REBUILT,
            library_id=library_id,
            space_id=str(space_id or report.get("space_id") or ""),
            mode=mode,
            chunks=chunks,
            vectors=vectors,
        )
        return done

    def job(self, library_id: str, job_id: str) -> dict:
        self._assert_not_retired(str(library_id or "").strip(), library_id)
        row = self._store.get_job(job_id)
        if row is None or row["library_id"] != str(library_id):
            raise LibraryError("job_not_found", 404, f"重建作业不存在：{job_id}")
        return row

    # ------------------------------------------------------------- 写面

    def create_library(self, payload: dict) -> dict:
        self._ensure()
        name = _clean_name(payload.get("name"), field="库名", code="invalid_name")
        description = _clean_description(payload.get("description"))
        type_ = str(payload.get("type") or "text").strip().lower()
        if type_ not in LIBRARY_TYPES:
            raise LibraryError(
                "invalid_type", 400, "type 只能是 text / image / mixed")
        binding = None
        if "embedding_space_id" in payload:
            binding = self._normalize_binding(payload.get("embedding_space_id"))
            if binding is not None:
                self._require_bindable(binding)
        library_id = f"lib_{secrets.token_hex(4)}"
        try:
            row = self._store.insert(
                library_id, name, description, type_,
                embedding_space_id=binding)
        except Exception as exc:  # noqa: BLE001 — 唯一名冲突 = 409，其余 = 503
            if _is_unique_violation(exc):
                raise LibraryError("library_exists", 409, f"库名已存在：{name}") from exc
            raise LibraryError("catalog_unavailable", 503, "知识库写入失败") from exc
        if binding is not None:
            # 先成功写库再激活 ready 空间：写库失败不留下无绑定的 active 空间
            self._activate_binding(binding)
        logger.info("知识库已创建：{}（{}，类型 {}）", library_id, name, type_)
        self._emit(
            EVENT_LIBRARY_CREATED,
            library_id=library_id, name=name, type=type_,
            builtin=None, description=description, embedding_space_id=binding,
        )
        return self._view(library_id, row, authorized=self._authorised(),
                          include_index=True)

    def update_library(self, library_id: str, payload: dict) -> dict:
        self._ensure()
        key = str(library_id or "").strip()
        self._assert_not_retired(key, library_id)
        row = self._store.get(key)
        if row is None or str(row.get("status") or "") == "archived":
            raise LibraryError("library_not_found", 404, f"知识库不存在：{library_id}")
        builtin = row.get("builtin")
        fields: dict = {}
        changes: dict[str, tuple] = {}
        if "name" in payload:
            name = _clean_name(
                payload.get("name"), field="库名", code="invalid_name")
            fields["name"] = name
            if name != (row.get("name") or ""):
                changes["name"] = (row.get("name"), name)
        if "description" in payload:
            description = _clean_description(payload.get("description"))
            fields["description"] = description
            if description != str(row.get("description") or ""):
                changes["description"] = (str(row.get("description") or ""), description)
        if "type" in payload and payload.get("type") is not None:
            type_ = str(payload.get("type")).strip().lower()
            if type_ not in LIBRARY_TYPES:
                raise LibraryError(
                    "invalid_type", 400, "type 只能是 text / image / mixed")
            if type_ != row.get("type"):
                if builtin:
                    raise LibraryError(
                        "library_builtin_protected", 403,
                        "内置库的类型不可修改（资料归属与检索口径依赖它）")
                if self._store.count_documents(key) > 0:
                    raise LibraryError(
                        "library_type_change_requires_rebuild", 409,
                        "库内已有资料，改类型需要先清空（A9a 不提供类型迁移）")
                fields["type"] = type_
                changes["type"] = (row.get("type"), type_)
        activation = None
        if "embedding_space_id" in payload:
            binding = self._normalize_binding(payload.get("embedding_space_id"))
            old_binding = row.get("embedding_space_id") or None
            if binding != old_binding:
                running = self._store.running_job(key)
                if running is not None:
                    raise LibraryError(
                        "library_embedding_binding_locked", 409,
                        "该库正在重建索引，等完成后再更换向量模型",
                        job_id=running["job_id"])
                if binding is not None:
                    self._require_bindable(binding)
                    activation = binding
                fields["embedding_space_id"] = binding
                changes["embedding_space_id"] = (old_binding, binding)
        expected = payload.get("expected_revision")
        current = self._store.revision_of(key)
        if current is None:
            raise LibraryError("library_not_found", 404, f"知识库不存在：{library_id}")
        if expected is None:
            expected = current
        elif int(expected) != current:
            raise LibraryError(
                "library_revision_conflict", 409, "库元信息已被修改",
                current_revision=current)
        access_present = "ai_access" in payload and payload.get("ai_access") is not None
        new_access = bool(payload.get("ai_access")) if access_present else None
        old_access = key in self._authorised() if access_present else None
        access_changed = bool(access_present and new_access != old_access)
        if access_changed:
            changes["ai_access"] = (old_access, new_access)
        # 顺序：授权记录先写（不可写时直接失败，库字段一字不改）→ 库字段写入 →
        # 绑定空间激活。库字段写入失败/冲突时回滚已写的授权，保证审计事件与最终
        # 成功变更一致（不会出现「库改了但没发事件」或「授权变了库没改」）。
        if access_present:
            self._set_access(key, new_access)
        updated = None
        if fields:
            try:
                updated = self._store.update(key, fields, expected_revision=current)
            except Exception as exc:  # noqa: BLE001
                if access_changed:
                    self._rollback_access(key, old_access)
                if _is_unique_violation(exc):
                    raise LibraryError(
                        "library_exists", 409,
                        f"库名已存在：{fields.get('name')}") from exc
                raise LibraryError("catalog_unavailable", 503, "知识库写入失败") from exc
            if updated is None:
                if access_changed:
                    self._rollback_access(key, old_access)
                raise LibraryError(
                    "library_revision_conflict", 409, "库元信息已被修改",
                    current_revision=self._store.revision_of(key) or current)
            if activation is not None:
                # 库行已经成功写入新绑定后再激活 ready 空间；写入被拒/冲突时空间
                # 状态保持原样（不会留下无绑定的 active 空间）。
                self._activate_binding(activation)
        if changes:
            changed_keys = sorted(changes)
            before = {name: changes[name][0] for name in changed_keys}
            after = {name: changes[name][1] for name in changed_keys}
            self._emit(
                EVENT_LIBRARY_UPDATED,
                library_id=key, changed_keys=changed_keys,
                before=before, after=after,
            )
        return self.get_library(key)

    def _rollback_access(self, library_id: str, old_access: bool | None) -> None:
        """库字段写入失败时尽力回滚已写的 AI 访问（失败只记日志）。"""
        if old_access is None:
            return
        try:
            self._set_access(library_id, bool(old_access))
        except Exception as exc:  # noqa: BLE001 — 回滚失败留下明确日志
            logger.warning("回滚 AI 访问授权失败（{}）：{!r}", library_id, exc)

    def delete_library(self, library_id: str, *, confirm: str | None) -> dict:
        """把自建知识库整体移入最近删除（可恢复，保留 N 天）。

        内置库 403；缺 ``?confirm=<id>`` 400；重建作业进行中 409；目录同步库 409。
        删除时尽力关闭 AI 访问（授权状态记在回收条目里，恢复整库时还原），
        写库/文档墓碑并隐藏读面；到期或清空才永久删除全部数据与原件。
        """
        self._ensure()
        key = str(library_id or "").strip()
        self._assert_not_retired(key, library_id)
        row = self._store.get(key)
        if row is None or str(row.get("status") or "") == "archived":
            raise LibraryError("library_not_found", 404, f"知识库不存在：{library_id}")
        if row.get("builtin") or key in BUILTIN_LIBRARY_IDS:
            raise LibraryError(
                "library_builtin_protected", 403, "内置库不可删除（可改名或改 AI 访问）")
        if str(confirm or "").strip() != key:
            raise LibraryError(
                "confirm_required", 400, f"删库需要显式确认：?confirm={key}")
        if self._directory_managed(key, row):
            raise LibraryError(
                "library_directory_managed", 409,
                "目录同步的知识库由源目录管理，不能移入最近删除")
        running = self._store.running_job(key)
        if running is not None:
            raise LibraryError(
                "index_job_running", 409, "该库正在重建索引，稍后再删",
                job_id=running["job_id"])
        if self._trash is None:
            raise LibraryError(
                "catalog_unavailable", 503, "知识回收站未装配，无法删除知识库")
        previous_access = False
        if self._access is not None:
            try:
                previous_access = key in set(self._access.authorised_ids())
            except Exception:  # noqa: BLE001 — 授权读取失败按未授权记录
                previous_access = False
        # 先关 AI 访问：即使后面的清理失败，已删库也不会继续被检索。
        if self._access is not None:
            try:
                self._set_access(key, False)
            except LibraryError as exc:
                logger.warning("删库时关闭 AI 访问失败（{}）：{}", key, exc.code)
        try:
            result = self._trash.trash_library(key, ai_access=previous_access)
        except TrashError as exc:
            if previous_access and self._access is not None:
                try:
                    self._set_access(key, True)
                except LibraryError as restore_exc:
                    logger.warning(
                        "删库失败后恢复 AI 访问失败（{}）：{}", key, restore_exc.code)
            raise LibraryError(
                exc.code, exc.status, exc.detail, **exc.extra) from exc
        if not self._trash_emits_events():
            self._emit(
                EVENT_LIBRARY_DELETED,
                library_id=key,
                mode="trash",
                documents_removed=int(
                    result.get("documents_removed",
                               result.get("document_count") or 0)),
            )
        return result

    def restore_library(self, library_id: str) -> dict:
        """从最近删除恢复整库（同名在用库冲突 409 library_name_conflict）。"""
        self._ensure()
        key = str(library_id or "").strip()
        self._assert_not_retired(key, library_id)
        if self._trash is None:
            raise LibraryError(
                "catalog_unavailable", 503, "知识回收站未装配，无法恢复知识库")
        try:
            result = self._trash.restore_library(key)
        except TrashError as exc:
            raise LibraryError(
                exc.code, exc.status, exc.detail, **exc.extra) from exc
        try:
            view = self.get_library(key)
        except LibraryError:
            view = None
        if not self._trash_emits_events():
            row: dict = {}
            try:
                row = self._store.get(key) or {}
            except Exception:  # noqa: BLE001 — 事件字段读取失败按默认值
                row = {}
            builtin = row.get("builtin")
            if builtin not in (None, "diary", "gallery"):
                builtin = None
            type_ = str(row.get("type") or "text")
            if type_ not in LIBRARY_TYPES:
                type_ = "text"
            space_id = row.get("embedding_space_id")
            self._emit(
                EVENT_LIBRARY_CREATED,
                library_id=str(result.get("library_id") or key),
                name=str((view or {}).get("name") or result.get("name")
                         or row.get("name") or key),
                type=type_,
                builtin=builtin,
                description=str(row.get("description") or ""),
                embedding_space_id=str(space_id) if space_id else None,
                restored=True,
            )
        return {
            "restored": True,
            "item_type": "library",
            "library_id": str(result.get("library_id") or key),
            "name": str(result.get("name") or ""),
            "ai_access": bool(result.get("ai_access")),
            "documents_restored": int(result.get("documents_restored") or 0),
            "library": view,
        }

    def _directory_managed(self, key: str, row: dict) -> bool:
        """目录同步来的知识库（登记表/Wik在建或 source_kind='directory'）不在回收站范围。"""
        if str(row.get("source_kind") or "") == "directory":
            return True
        if self._registry is None:
            return False
        try:
            registry = dict(self._registry() or {})
        except Exception:  # noqa: BLE001 — 登记表不可读时交给回收站按文档 mode 兜底
            return False
        entry = registry.get(key)
        if entry is None:
            return False
        if isinstance(entry, dict) and entry.get("retired"):
            return False
        return True

    def _set_access(self, library_id: str, ai_access: bool) -> None:
        if self._access is None:
            raise LibraryError(
                "library_access_unavailable", 503, "AI 访问授权未装配")
        try:
            self._access.set_access(library_id, bool(ai_access))
        except Exception as exc:  # noqa: BLE001 — 授权面错误码是稳定契约
            code = getattr(exc, "code", None) or str(exc)
            if code == "unknown_library":
                raise LibraryError(
                    "unknown_library", 404, f"授权目录里没有该库：{library_id}") from exc
            raise LibraryError(
                "library_access_unavailable", 503, "AI 访问授权记录不可写") from exc


def _is_unique_violation(exc: Exception) -> bool:
    """唯一约束冲突（库名重复）：psycopg 的 UniqueViolation 或替身的同名属性。"""
    name = exc.__class__.__name__
    return name in ("UniqueViolation", "UniqueViolationError") or getattr(
        exc, "sqlstate", None) == "23505"


__all__ = ["LibraryError", "LibraryService", "LIBRARY_TYPES"]
