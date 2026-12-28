"""knowledge/trash/service.py ——统一「最近删除」回收站业务面。

我是：资料 / 图库照片 / 自建知识库进入最近删除、恢复、到期或手动清空（永久
删除并释放磁盘空间）的编排，以及回收目录 ``data/knowledge_trash/<library_id>/``
的原件搬运与共享资产保护。

规则（用户已确认的产品决定）：
- 删除进回收站：原件挪进 ``data/knowledge_trash/<library_id>/`` 并保留原文件名，
  同库重名用 ``name (2).ext`` 之类的安全名字；仍被别的在用文档或对话事件引用
  的共享原件只复制一份，不挪走别人的文件；
- 删除写文档/库墓碑（重建索引、目录同步、旧备份对账不得复活）；恢复清除墓碑、
  恢复为可用文档/库并触发逐库补索引；清空/到期永久删除后保留墓碑；
- 清空/到期真正删除回收目录原件并物理清理不再被引用的资产（不再把原件丢进
  资产 trash 占空间）；
- 内置库不可删除；日记库只读；目录同步库（source_kind='directory' / 目录摄取
  文档）不在回收站范围；已删除库重名恢复返回 409 ``library_name_conflict``；
- 生命周期事件（T0 审计）在业务提交成功后尽力落账（失败只告警不反转业务）：
  移入回收站发 ``knowledge_document_removed``（reason=document_trashed /
  gallery_trashed / library_trashed），恢复发 ``knowledge_document_added``
  （restored=true），永久清空/到期发 ``knowledge_document_removed``
  （reason=trash_purged）；整库移入/恢复/永久清除同时发库级事件
  （``knowledge_library_deleted`` mode=trash / ``knowledge_library_created``
  restored=true / ``knowledge_library_deleted`` mode=hard），批量经
  ``emit_batch`` 一次写入。
"""

from __future__ import annotations

import hashlib
import math
import mimetypes
import os
import re
import secrets
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from loguru import logger

from src.common.cursor import decode_cursor, encode_cursor
from src.common.library import (
    BUILTIN_LIBRARY_IDS,
    DEFAULT_LIBRARY_ID,
    GALLERY_LIBRARY_ID,
    GALLERY_LIBRARY_NAME,
    READONLY_LIBRARY_IDS,
)
from src.knowledge.config import TRASH_RETENTION_DAYS
from src.knowledge.lifecycle_events import (
    EVENT_DOCUMENT_ADDED,
    EVENT_DOCUMENT_REMOVED,
    EVENT_LIBRARY_CREATED,
    EVENT_LIBRARY_DELETED,
)
from src.knowledge.trash.store import TrashStore
from src.storage.assets import image_media_type

DEFAULT_RETENTION_DAYS = TRASH_RETENTION_DAYS

_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_UNSAFE_FILENAME_CHARS = '<>:"|?*'


class TrashError(Exception):
    """回收站业务错误：``code`` 稳定，``status`` 是 HTTP 状态码。"""

    def __init__(self, code: str, status: int = 400, detail: str = "", **extra) -> None:
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail
        self.extra = extra


def trash_root_for(data_root=None, asset_store=None) -> Path:
    """回收目录根：``<data_root>/knowledge_trash``（缺省取资产存储的 root）。"""
    base = data_root if data_root is not None else getattr(asset_store, "root", None)
    if base is None:
        raise ValueError("回收站需要 data_root 或 asset_store.root")
    return Path(base) / "knowledge_trash"


def _new_trash_id() -> str:
    return f"tr_{secrets.token_hex(8)}"


def _parse_time(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _iso_z(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cursor_ts(value) -> str:
    parsed = _parse_time(value)
    return parsed.astimezone(timezone.utc).isoformat() if parsed is not None else ""


def _library_component(library_id: str) -> str:
    """库标识 → 回收目录子目录名（正常标识原样；异常标识用摘要避免越界）。"""
    text = str(library_id or "")
    if _SAFE_COMPONENT_RE.fullmatch(text) and ".." not in text:
        return text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"x_{digest}"


def _safe_filename(value, fallback: str) -> str:
    """回收目录内文件名：去目录分隔符/控制字符/前导点，保留原名；空/非法用 fallback。

    前导点会被联合备份的目录复制（跳过隐藏文件/目录）漏掉，因此回收目录里的
    物理文件名一律不以点开头（文档元数据里的原始 filename 不变，恢复不受影响）。
    """
    text = str(value or "").replace("\\", "/").split("/")[-1]
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    for bad in _UNSAFE_FILENAME_CHARS:
        text = text.replace(bad, "_")
    text = text.lstrip(".").rstrip(". ")
    if not text or text in (".", ".."):
        text = str(fallback or "data").lstrip(".").rstrip(". ") or "data"
    if len(text) > 150:
        stem, dot, ext = text.rpartition(".")
        if dot and 0 < len(ext) <= 16:
            text = stem[: max(1, 150 - len(ext) - 1)] + "." + ext
        else:
            text = text[:150]
    return text


def _media_type(ext: str) -> str:
    key = str(ext or "").lower().lstrip(".")
    return (
        image_media_type(key)
        or mimetypes.guess_type(f"file.{key}")[0]
        or "application/octet-stream"
    )


def _db_file(op: dict) -> dict:
    return {
        key: op.get(key) for key in (
            "doc_id", "library_id", "asset_id", "ext", "original_filename",
            "trash_path", "size", "storage",
        )
    }


def _copy_exclusive(src: Path, dst: Path) -> None:
    """独占创建目标文件并复制内容（目标已存在由 ``open(..., 'xb')`` 拒绝）。"""
    created = False
    try:
        with open(src, "rb") as reader, open(dst, "xb") as writer:
            created = True
            shutil.copyfileobj(reader, writer)
            writer.flush()
            os.fsync(writer.fileno())
    except BaseException:
        if created:
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _move_exclusive(src: Path, dst: Path) -> None:
    """把原件挪进回收目录（目标必须不存在；跨设备回退独占复制后删除源）。"""
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError:
        _copy_exclusive(src, dst)
        try:
            src.unlink()
        except OSError:
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return
    try:
        src.unlink()
    except OSError:
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_unique_violation(exc: Exception) -> bool:
    name = exc.__class__.__name__
    return name in ("UniqueViolation", "UniqueViolationError") or getattr(
        exc, "sqlstate", None) == "23505"


class TrashService:
    """统一回收站业务面（store / asset_store / access / reindex 鸭子面注入）。"""

    def __init__(self, store: TrashStore, *, asset_store=None, data_root=None,
                 retention_days: int = DEFAULT_RETENTION_DAYS,
                 library_access=None, reindex=None, now_provider=None,
                 events=None) -> None:
        self._store = store
        self._asset_store = asset_store
        if data_root is None and getattr(asset_store, "root", None) is not None:
            data_root = asset_store.root
        self._trash_root = trash_root_for(data_root=data_root, asset_store=asset_store)
        self._retention_days = max(
            1, int(retention_days or DEFAULT_RETENTION_DAYS))
        self._access = library_access
        self._reindex = reindex
        self._events = events
        self._now = now_provider or (lambda: datetime.now(timezone.utc))

    @property
    def retention_days(self) -> int:
        return self._retention_days

    @property
    def trash_root(self) -> Path:
        return self._trash_root

    @property
    def emits_lifecycle_events(self) -> bool:
        """本实例是否负责落账生命周期事件（装配层包装器据此避免重复发）。"""
        return self._events is not None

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
            logger.warning(
                "知识回收站生命周期事件发射失败（{}）：{!r}",
                event_type, exc.__class__.__name__)
            return False

    def _emit_batch(self, items: list[tuple[str, dict]]) -> bool:
        """批量事件落账（单次 writer 调用/单事务；失败只记日志）。"""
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
            logger.warning(
                "知识回收站生命周期事件批量发射失败：{!r}",
                exc.__class__.__name__)
            return False

    # ------------------------------------------------------------- 目录与文件

    def _trash_lib_dir(self, library_id: str, *, create: bool = False) -> Path:
        root = self._trash_root
        if create:
            root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink():
            raise TrashError("storage_failed", 503, "回收目录不能是符号链接")
        base = root / _library_component(library_id)
        if create:
            base.mkdir(parents=True, exist_ok=True)
        if base.is_symlink():
            raise TrashError("storage_failed", 503, "回收目录不能是符号链接")
        if create:
            resolved_root = root.resolve(strict=True)
            resolved = base.resolve(strict=True)
            if resolved_root != resolved and resolved_root not in resolved.parents:
                raise TrashError("storage_failed", 503, "回收目录越出允许范围")
        return base

    def _safe_path(self, base: Path, relative) -> Path:
        text = str(relative or "")
        if (not text or text in (".", "..") or "/" in text or "\\" in text
                or "\x00" in text):
            raise TrashError("storage_failed", 503, "回收文件路径非法")
        path = base / text
        if path.is_symlink():
            raise TrashError("storage_failed", 503, "回收文件不能是符号链接")
        return path

    def _unique_name(self, base: Path, filename, fallback: str) -> str:
        candidate = _safe_filename(filename, fallback)
        if not os.path.lexists(base / candidate):
            return candidate
        stem, dot, ext = candidate.rpartition(".")
        if not dot:
            stem, ext = candidate, ""
        for index in range(2, 10000):
            name = f"{stem} ({index}).{ext}" if dot else f"{candidate} ({index})"
            if not os.path.lexists(base / name):
                return name
        raise TrashError("storage_failed", 503, "回收目录重名过多")

    def _make_file_op(self, doc: dict, *, library_id: str,
                      exclude_doc_ids) -> dict | None:
        asset_id = str(doc.get("asset_id") or "")
        if not asset_id or self._asset_store is None:
            return None
        try:
            src = self._asset_store.find(asset_id)
        except Exception as exc:  # noqa: BLE001
            raise TrashError(
                "storage_failed", 503,
                f"原件定位失败：{exc.__class__.__name__}") from exc
        if src is None:
            return None
        src_path = Path(src)
        try:
            shared = self._store.asset_referenced_excluding(
                asset_id, exclude_doc_ids)
            base = self._trash_lib_dir(library_id, create=True)
            fallback = f"{doc.get('doc_id') or 'document'}.{doc.get('ext') or 'bin'}"
            trash_name = self._unique_name(base, doc.get("filename"), fallback)
            dst = base / trash_name
            if shared:
                _copy_exclusive(src_path, dst)
                storage = "copied"
            else:
                _move_exclusive(src_path, dst)
                storage = "moved"
            size = dst.stat().st_size
        except TrashError:
            raise
        except Exception as exc:  # noqa: BLE001 — 文件搬运失败保留原状
            raise TrashError(
                "storage_failed", 503,
                f"原件移入回收目录失败：{exc.__class__.__name__}") from exc
        ext = str(doc.get("ext") or src_path.suffix.lstrip(".") or "bin")
        return {
            "doc_id": doc.get("doc_id"),
            "library_id": library_id,
            "asset_id": asset_id,
            "ext": ext,
            "original_filename": str(doc.get("filename") or trash_name),
            "trash_path": trash_name,
            "size": int(size),
            "storage": storage,
            "asset_path": src_path,
        }

    def _undo_ops(self, ops: list[dict]) -> None:
        """文件已挪/复制但 DB 写入失败时尽力回滚（只动本次新建的）。"""
        for op in reversed(ops or ()):
            if op.get("reused"):
                continue
            try:
                base = self._trash_lib_dir(str(op.get("library_id") or ""))
                dst = base / str(op.get("trash_path") or "")
                if op.get("storage") == "moved":
                    original = op.get("asset_path")
                    if original is not None and dst.exists() and not Path(original).exists():
                        Path(original).parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(dst), str(original))
                elif dst.exists() and not dst.is_symlink():
                    dst.unlink()
            except Exception as exc:  # noqa: BLE001 — 回滚失败留日志
                logger.warning(
                    "回收文件回滚失败（{}）：{!r}", op.get("trash_path"), exc)

    def _restore_file_op(self, op: dict, library_id: str) -> Path | None:
        """恢复一个回收原件到可读位置（资产已存在则只清回收副本）。"""
        base = self._trash_lib_dir(library_id)
        path = self._safe_path(base, op.get("trash_path"))
        if not path.is_file():
            logger.warning("回收原件缺失，按无原件继续恢复：{}", op.get("trash_path"))
            return None
        asset_id = str(op.get("asset_id") or "")
        if asset_id and self._asset_store is not None:
            try:
                existing = self._asset_store.find(asset_id)
            except Exception as exc:  # noqa: BLE001
                raise TrashError(
                    "storage_failed", 503,
                    f"原件定位失败：{exc.__class__.__name__}") from exc
            if existing is None:
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    raise TrashError(
                        "storage_failed", 503,
                        f"回收原件读取失败：{exc.__class__.__name__}") from exc
                ext = str(op.get("ext") or path.suffix.lstrip(".") or "bin")
                try:
                    self._asset_store.save(
                        data, ext, asset_id=asset_id, source="knowledge")
                except Exception as exc:  # noqa: BLE001
                    raise TrashError(
                        "storage_failed", 503,
                        f"原件恢复失败：{exc.__class__.__name__}") from exc
        elif asset_id and self._asset_store is None:
            raise TrashError("asset_store_missing", 503, "资产存储未装配")
        return path

    def _unlink_path(self, path: Path | None) -> tuple[bool, int | None]:
        """删除回收副本：返回 (是否失败, 释放字节数)。缺失不算失败。"""
        if path is None:
            return False, None
        try:
            if path.is_symlink() or not path.is_file():
                return False, None
            size = path.stat().st_size
            path.unlink()
            return False, int(size)
        except OSError as exc:
            logger.warning(
                "回收文件删除失败（{}）：{}（留待对账/重试）",
                path.name, exc.__class__.__name__)
            return True, None

    def _unlink_trash_file(self, library_id: str, trash_path) -> tuple[bool, int | None]:
        if not trash_path:
            return False, None
        try:
            base = self._trash_lib_dir(library_id)
            path = self._safe_path(base, trash_path)
        except TrashError as exc:
            logger.warning("回收文件路径非法（{}）：{}", trash_path, exc.detail)
            return True, None
        return self._unlink_path(path)

    def _trigger_reindex(self, library_id: str) -> None:
        if self._reindex is None:
            return
        try:
            self._reindex(library_id)
        except Exception as exc:  # noqa: BLE001 — 补嵌失败不影响恢复
            logger.warning("回收站恢复后补索引失败（{}）：{!r}", library_id, exc)

    # ------------------------------------------------------------- 资料/图库删除

    def _assert_library_removable(self, library_id: str, doc: dict | None = None) -> dict:
        if library_id == DEFAULT_LIBRARY_ID:
            raise TrashError("library_not_found", 404, f"知识库不存在：{library_id}")
        if library_id in READONLY_LIBRARY_IDS:
            raise TrashError(
                "library_readonly", 403,
                f"内置库 {library_id} 在资料面只读（日记条目由日记页管理）")
        lib = self._store.library(library_id)
        if lib is None:
            if library_id == GALLERY_LIBRARY_ID:
                lib = {
                    "library_id": library_id,
                    "name": GALLERY_LIBRARY_NAME,
                    "source_kind": "upload",
                    "status": "active",
                }
            else:
                raise TrashError(
                    "library_directory_managed", 409,
                    "目录同步的知识库由源目录管理，不能移入最近删除")
        if str(lib.get("source_kind") or "") == "directory":
            raise TrashError(
                "library_directory_managed", 409,
                "目录同步的知识库由源目录管理，不能移入最近删除")
        if (str(lib.get("status") or "") == "archived"
                or self._store.library_trash_item(library_id) is not None):
            raise TrashError("document_not_found", 404, "资料不存在或已删除")
        if doc is not None and str(doc.get("mode") or "") == "ingested":
            raise TrashError(
                "library_directory_managed", 409,
                "目录同步的资料由源目录管理，不能移入最近删除")
        return lib

    def trash_document(self, doc_id: str, *, expected_library_id=None,
                       expected_item_type=None) -> dict:
        """把单个文档/图库条目移入最近删除（原件挪进回收目录、写墓碑、摘向量）。"""
        doc = self._store.document(doc_id)
        if doc is None or str(doc.get("status") or "") == "deleted":
            raise TrashError(
                "document_not_found", 404, f"资料不存在或已删除：{doc_id}")
        library_id = str(doc.get("library_id") or "")
        if expected_library_id is not None and library_id != str(expected_library_id):
            raise TrashError("document_not_found", 404, f"资料不存在：{doc_id}")
        lib = self._assert_library_removable(library_id, doc)
        if self._store.trash_item_for_doc(doc_id) is not None:
            raise TrashError("document_not_found", 404, f"资料已在最近删除：{doc_id}")
        item_type = (
            "gallery" if doc.get("is_gallery") or library_id == GALLERY_LIBRARY_ID
            else "document")
        if expected_item_type is not None and item_type != expected_item_type:
            raise TrashError("document_not_found", 404, f"条目不存在：{doc_id}")
        now = self._now()
        expires = now + timedelta(days=self._retention_days)
        trash_id = _new_trash_id()
        metadata = {
            "library_name": str(lib.get("name") or library_id),
            "previous_status": str(doc.get("status") or "ready"),
        }
        ops: list[dict] = []
        op = self._make_file_op(
            doc, library_id=library_id, exclude_doc_ids=[str(doc_id)])
        if op is not None:
            ops.append(op)
        primary = ops[0] if ops else None
        try:
            created = self._store.trash_document(
                doc_id, item_type=item_type, trash_id=trash_id,
                filename=str(doc.get("filename") or doc_id),
                library_id=library_id, size=int(doc.get("size") or 0),
                asset_id=doc.get("asset_id"),
                trash_path=(primary or {}).get("trash_path"),
                deleted_at=now, expires_at=expires, metadata=metadata,
                files=[_db_file(item) for item in ops],
                reason="gallery_trashed" if item_type == "gallery"
                else "document_trashed",
            )
        except TrashError:
            self._undo_ops(ops)
            raise
        except Exception as exc:  # noqa: BLE001
            self._undo_ops(ops)
            logger.warning("资料移入最近删除失败（{}）：{!r}", doc_id, exc)
            raise TrashError("pg_failed", 503, "资料移入最近删除失败") from exc
        if not created:
            self._undo_ops(ops)
            raise TrashError(
                "document_not_found", 404, f"资料不存在或已删除：{doc_id}")
        logger.info("资料已移入最近删除：{}（库 {}）", doc_id, library_id)
        self._emit(
            EVENT_DOCUMENT_REMOVED,
            library_id=library_id,
            doc_id=str(doc_id),
            reason="gallery_trashed" if item_type == "gallery" else "document_trashed",
            asset_disposition="trashed" if doc.get("asset_id") else "none",
        )
        return {
            "deleted": True,
            "trash": True,
            "doc_id": str(doc_id),
            "library_id": library_id,
            "item_type": item_type,
            "retention_days": self._retention_days,
            "expires_at": _iso_z(expires),
            "status": "ok",
        }

    # ------------------------------------------------------------- 整库删除

    def trash_library(self, library_id: str, *, ai_access: bool = False) -> dict:
        """把自建知识库整体移入最近删除（库归档 + 全部资料/原件进回收目录）。

        库里已单独在回收站的文档/图库条目由 `TrashStore.trash_library` 在同一事务
        （锁库行后）吸收并合并原件清单与文档状态，这里不再在事务外快照旧条目。
        """
        key = str(library_id or "").strip()
        lib = self._store.library(key)
        if lib is None:
            raise TrashError("library_not_found", 404, f"知识库不存在：{library_id}")
        if lib.get("builtin") or key in BUILTIN_LIBRARY_IDS:
            raise TrashError(
                "library_builtin_protected", 403,
                "内置库不可删除（可改名或改 AI 访问）")
        if (str(lib.get("status") or "") == "archived"
                or self._store.library_trash_item(key) is not None):
            raise TrashError("library_not_found", 404, f"知识库不存在：{library_id}")
        if str(lib.get("source_kind") or "") == "directory":
            raise TrashError(
                "library_directory_managed", 409,
                "目录同步的知识库由源目录管理，不能移入最近删除")
        docs = self._store.library_docs(key)
        if any(str(doc.get("mode") or "") == "ingested" for doc in docs):
            raise TrashError(
                "library_directory_managed", 409,
                "目录同步的知识库由源目录管理，不能移入最近删除")
        now = self._now()
        expires = now + timedelta(days=self._retention_days)
        trash_id = _new_trash_id()
        doc_ids = [str(doc.get("doc_id")) for doc in docs]
        doc_statuses: dict[str, str] = {}
        ops: list[dict] = []
        files: list[dict] = []
        try:
            for doc in docs:
                doc_id = str(doc.get("doc_id"))
                if str(doc.get("status") or "") == "deleted":
                    # 已在最近删除里的单文档/图库条目：原件已在回收目录或仍在
                    # assets（旧迁移条目），由 TrashStore.trash_library 在同一事务
                    # 内查旧条目合并 file 行与 previous_status；这里不重复搬运/复制。
                    continue
                previous = str(doc.get("status") or "ready")
                doc_statuses[doc_id] = (
                    previous if previous != "deleted" else "ready")
                # 文件搬运发生在 DB 事务之外（锁只能串行化 DB 状态）；失败由
                # _undo_ops 回滚，进程崩溃留下的孤儿/缺失由 reconcile 告警。
                op = self._make_file_op(
                    doc, library_id=key, exclude_doc_ids=doc_ids)
                if op is not None:
                    ops.append(op)
                    files.append(_db_file(op))
            metadata = {
                "library_name": str(lib.get("name") or key),
                "description": str(lib.get("description") or ""),
                "type": str(lib.get("type") or "text"),
                "source_kind": str(lib.get("source_kind") or "upload"),
                "embedding_space_id": lib.get("embedding_space_id"),
                "ai_access": bool(ai_access),
                "document_count": len(docs),
                "doc_statuses": doc_statuses,
            }
            total_size = sum(int(doc.get("size") or 0) for doc in docs)
            created = self._store.trash_library(
                key, trash_id=trash_id,
                filename=str(lib.get("name") or key), size=total_size,
                deleted_at=now, expires_at=expires, metadata=metadata,
                files=files,
            )
        except TrashError:
            self._undo_ops(ops)
            raise
        except Exception as exc:  # noqa: BLE001
            self._undo_ops(ops)
            logger.warning("知识库移入最近删除失败（{}）：{!r}", key, exc)
            raise TrashError("pg_failed", 503, "知识库移入最近删除失败") from exc
        if not created:
            self._undo_ops(ops)
            raise TrashError("library_not_found", 404, f"知识库不存在：{library_id}")
        logger.info("知识库已移入最近删除：{}（{} 份文档）", key, len(docs))
        active_docs = [
            doc for doc in docs
            if str(doc.get("status") or "") != "deleted"
        ]
        batch: list[tuple[str, dict]] = [
            (EVENT_DOCUMENT_REMOVED, {
                "library_id": key,
                "doc_id": str(doc.get("doc_id")),
                "reason": "library_trashed",
                "asset_disposition": "trashed" if doc.get("asset_id") else "none",
            })
            for doc in sorted(active_docs, key=lambda item: str(item.get("doc_id") or ""))
        ]
        batch.append((EVENT_LIBRARY_DELETED, {
            "library_id": key,
            "mode": "trash",
            "documents_removed": len(active_docs),
        }))
        self._emit_batch(batch)
        return {
            "deleted": True,
            "trash": True,
            "mode": "trash",
            "restorable": True,
            "item_type": "library",
            "library_id": key,
            "name": str(lib.get("name") or key),
            "document_count": len(docs),
            "retention_days": self._retention_days,
            "expires_at": _iso_z(expires),
        }

    # ------------------------------------------------------------- 查询

    def _public_item(self, row: dict, *, now: datetime) -> dict:
        deleted_at = _parse_time(row.get("deleted_at"))
        expires_at = _parse_time(row.get("expires_at"))
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if deleted_at is not None and expires_at is not None:
            retention = max(1, int(round(
                (expires_at - deleted_at).total_seconds() / 86400)))
            days_remaining = max(0, math.ceil(
                (expires_at - now).total_seconds() / 86400))
        else:
            retention = self._retention_days
            days_remaining = 0
        item_type = str(row.get("item_type") or "document")
        return {
            "trash_id": str(row.get("trash_id") or ""),
            "item_type": item_type,
            "doc_id": row.get("doc_id"),
            "library_id": str(row.get("library_id") or ""),
            "library_name": str(
                row.get("library_name") or metadata.get("library_name")
                or row.get("library_id") or ""),
            "filename": str(row.get("filename") or ""),
            "size": int(row.get("size") or 0),
            "asset_id": row.get("asset_id"),
            "trash_path": row.get("trash_path"),
            "deleted_at": _iso_z(deleted_at),
            "expires_at": _iso_z(expires_at),
            "retention_days": int(retention),
            "days_remaining": int(days_remaining),
            "document_count": (
                int(metadata.get("document_count") or 1)
                if item_type == "library" else 1),
        }

    def list_items(self, *, library_id: str | None = None, limit: int = 50,
                   cursor: str | None = None, item_types=None) -> dict:
        """统一最近删除列表（进入时惰性清理到期条目）。"""
        now = self._now()
        purged = self.purge_expired(now=now, library_id=library_id)
        size = max(1, min(50 if limit is None else int(limit), 200))
        types = [str(item) for item in (item_types or ()) if str(item).strip()]
        rows = self._store.list_items(
            library_id=library_id, limit=size + 1,
            before=decode_cursor(cursor), item_types=types or None)
        page = rows[:size]
        items = [self._public_item(row, now=now) for row in page]
        next_cursor = None
        if len(rows) > size and page:
            last = page[-1]
            next_cursor = encode_cursor(
                _cursor_ts(last.get("deleted_at")), last.get("trash_id"))
        return {
            "items": items,
            "next_cursor": next_cursor,
            "count": len(items),
            "retention_days": self._retention_days,
            "purged_expired": purged,
        }

    def read_trash_file(self, doc_id: str, *, expected_library_id=None,
                        item_types=("gallery",)) -> tuple[bytes, str] | None:
        """读取回收站里某条目的原件字节（供最近删除预览，不恢复/不删除）。"""
        item = self._store.trash_item_for_doc(doc_id)
        allowed_types = tuple(item_types or ("gallery",))
        if item is None or item.get("item_type") not in allowed_types:
            raise TrashError(
                "document_not_found", 404, f"最近删除里没有该条目：{doc_id}")
        if expected_library_id is not None and (
                str(item.get("library_id")) != str(expected_library_id)):
            raise TrashError(
                "document_not_found", 404, f"最近删除里没有该条目：{doc_id}")
        expires_at = _parse_time(item.get("expires_at"))
        if expires_at is not None and expires_at <= self._now():
            self._purge_items([item])
            raise TrashError(
                "document_not_found", 404, f"该条目在最近删除里已到期并被清理：{doc_id}")
        files = self._store.trash_files(str(item["trash_id"]))
        for row in files:
            base = self._trash_lib_dir(str(item["library_id"]))
            path = self._safe_path(base, row.get("trash_path"))
            if not path.is_file():
                continue
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise TrashError(
                    "storage_failed", 503,
                    f"回收原件读取失败：{exc.__class__.__name__}") from exc
            ext = str(row.get("ext") or path.suffix.lstrip(".") or "bin")
            return data, _media_type(ext)
        # 旧图库软删除迁移条目没有回收文件行：原件仍在资产目录里。
        asset_id = str(item.get("asset_id") or "")
        if not files and asset_id and self._asset_store is not None:
            try:
                loaded = self._asset_store.load(asset_id)
            except Exception as exc:  # noqa: BLE001
                raise TrashError(
                    "storage_failed", 503,
                    f"原件读取失败：{exc.__class__.__name__}") from exc
            if loaded is not None:
                data, ext = loaded
                return data, _media_type(ext)
        raise TrashError(
            "document_not_found", 404, f"回收站里没有该条目的原件：{doc_id}")

    def reconcile(self) -> dict:
        """轻量对账（只读 + 日志）：记录回收站缺失原件、孤儿文件与非法路径。"""
        report = {
            "items": 0, "files": 0,
            "missing_files": [], "orphan_files": [], "unsafe_paths": [],
        }
        try:
            items = self._store.all_items()
        except Exception as exc:  # noqa: BLE001 — 对账失败只告警不阻断
            logger.warning("知识回收站对账读取条目失败：{!r}", exc)
            return report
        report["items"] = len(items)
        referenced: set[tuple[str, str]] = set()
        for item in items:
            library_id = str(item.get("library_id") or "")
            try:
                files = self._store.trash_files(str(item.get("trash_id") or ""))
            except Exception as exc:  # noqa: BLE001
                logger.warning("知识回收站对账读取文件清单失败：{!r}", exc)
                continue
            if not files:
                asset_id = str(item.get("asset_id") or "")
                if asset_id and self._asset_store is not None:
                    try:
                        exists = self._asset_store.find(asset_id) is not None
                    except Exception:  # noqa: BLE001
                        exists = False
                    if not exists:
                        report["missing_files"].append({
                            "trash_id": item.get("trash_id"),
                            "doc_id": item.get("doc_id"),
                            "library_id": library_id,
                            "trash_path": item.get("trash_path"),
                            "asset_id": asset_id,
                        })
                continue
            for row in files:
                report["files"] += 1
                trash_path = str(row.get("trash_path") or "")
                try:
                    base = self._trash_lib_dir(library_id)
                    path = self._safe_path(base, trash_path)
                except TrashError as exc:
                    report["unsafe_paths"].append({
                        "trash_id": item.get("trash_id"),
                        "library_id": library_id,
                        "trash_path": trash_path,
                        "reason": exc.detail,
                    })
                    continue
                referenced.add((base.name, trash_path))
                if not path.is_file():
                    report["missing_files"].append({
                        "trash_id": item.get("trash_id"),
                        "doc_id": row.get("doc_id"),
                        "library_id": library_id,
                        "trash_path": trash_path,
                        "asset_id": row.get("asset_id"),
                    })
        root = self._trash_root
        if root.is_dir() and not root.is_symlink():
            for library_dir in sorted(root.iterdir()):
                if library_dir.is_symlink():
                    report["unsafe_paths"].append({
                        "library_id": library_dir.name,
                        "trash_path": None,
                        "reason": "回收目录不能是符号链接",
                    })
                    continue
                if not library_dir.is_dir():
                    report["orphan_files"].append(library_dir.name)
                    continue
                for path in sorted(library_dir.rglob("*")):
                    if path.is_dir():
                        continue
                    relative = path.relative_to(root).as_posix()
                    if path.is_symlink():
                        report["unsafe_paths"].append({
                            "library_id": library_dir.name,
                            "trash_path": path.relative_to(library_dir).as_posix(),
                            "reason": "回收文件不能是符号链接",
                        })
                        continue
                    key = (library_dir.name,
                           path.relative_to(library_dir).as_posix())
                    if key not in referenced:
                        report["orphan_files"].append(relative)
        if (report["missing_files"] or report["orphan_files"]
                or report["unsafe_paths"]):
            logger.warning(
                "知识回收站对账：缺失原件 {} 个，孤儿文件 {} 个，非法路径 {} 个",
                len(report["missing_files"]), len(report["orphan_files"]),
                len(report["unsafe_paths"]))
        return report

    # ------------------------------------------------------------- 恢复

    def restore_document(self, doc_id: str, *, expected_library_id=None,
                         expected_item_type=None) -> dict:
        """从最近删除恢复单个文档/图库条目（清墓碑、原件挪回、触发补索引）。"""
        item = self._store.trash_item_for_doc(doc_id)
        if item is None or item.get("item_type") not in ("document", "gallery"):
            raise TrashError(
                "document_not_found", 404, f"最近删除里没有该资料：{doc_id}")
        if expected_library_id is not None and (
                str(item.get("library_id")) != str(expected_library_id)):
            raise TrashError(
                "document_not_found", 404, f"最近删除里没有该资料：{doc_id}")
        if expected_item_type is not None and item.get("item_type") != expected_item_type:
            raise TrashError(
                "document_not_found", 404, f"最近删除里没有该条目：{doc_id}")
        now = self._now()
        expires_at = _parse_time(item.get("expires_at"))
        if expires_at is not None and expires_at <= now:
            self._purge_items([item])
            raise TrashError(
                "document_not_found", 404, f"该资料在最近删除里已到期并被清理：{doc_id}")
        if str(item.get("library_id") or "") == DEFAULT_LIBRARY_ID:
            raise TrashError(
                "library_not_found", 404,
                f"默认知识库已取消，这份资料不能恢复：{doc_id}")
        files = self._store.trash_files(str(item["trash_id"]))
        paths: list[Path] = []
        cleanup_failed = 0
        for row in files:
            path = self._restore_file_op(row, str(item["library_id"]))
            if path is not None:
                paths.append(path)
        try:
            result = self._store.restore_document(doc_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除恢复失败（{}）：{!r}", doc_id, exc)
            raise TrashError("pg_failed", 503, "资料恢复失败") from exc
        if result is None:
            raise TrashError(
                "document_not_found", 404, f"最近删除里没有该资料：{doc_id}")
        for path in paths:
            failed, _freed = self._unlink_path(path)
            if failed:
                cleanup_failed += 1
        added_payload = self._restored_added_payload(doc_id, item=item)
        if added_payload is not None:
            self._emit(EVENT_DOCUMENT_ADDED, **added_payload)
        self._trigger_reindex(str(item["library_id"]))
        restore_result = {
            "restored": True,
            "item_type": str(item.get("item_type")),
            "doc_id": str(doc_id),
            "library_id": str(item["library_id"]),
            "title": str(item.get("filename") or ""),
            "cleanup_failed": cleanup_failed,
        }
        return restore_result

    def _restored_added_payload(self, doc_id: str, *, item: dict | None = None) -> dict | None:
        """构造恢复后的 knowledge_document_added 载荷（资料/图库统一，restored=true）。

        只对恢复后可检索（status 非 failed/deleted）的文档落账；字段取自恢复后的
        文档事实，filename 只记录 basename（事件不含绝对路径或正文）。"""
        doc: dict = {}
        try:
            found = self._store.document(str(doc_id))
            if isinstance(found, dict):
                doc = found
        except Exception:  # noqa: BLE001 — 读详情失败不拖垮恢复
            doc = {}
        item = item if isinstance(item, dict) else {}
        status = str(doc.get("status") or "ready")
        if status in ("deleted", "failed"):
            return None
        item_type = str(item.get("item_type") or "")
        is_gallery = item_type == "gallery" or bool(doc.get("is_gallery"))
        library_id = str(doc.get("library_id") or item.get("library_id") or "")
        if not library_id:
            return None
        raw_name = str(doc.get("filename") or item.get("filename") or doc_id)
        filename = PurePosixPath(raw_name.replace("\\", "/")).name or raw_name
        modality = "image" if is_gallery else str(doc.get("modality") or "text")
        if modality not in ("text", "image"):
            modality = "text"
        return {
            "library_id": library_id,
            "doc_id": str(doc_id),
            "sha256": str(doc.get("sha256") or item.get("sha256") or doc_id),
            "modality": modality,
            "source": "gallery" if is_gallery else "upload",
            "filename": filename,
            "asset_id": doc.get("asset_id") or item.get("asset_id"),
            "restored": True,
        }

    def restore_library(self, library_id: str) -> dict:
        """恢复整库：同名冲突 409；恢复文档状态、AI 授权与索引。"""
        key = str(library_id or "").strip()
        if key == DEFAULT_LIBRARY_ID:
            raise TrashError("library_not_found", 404, f"知识库不存在：{library_id}")
        item = self._store.library_trash_item(key)
        if item is None:
            if self._store.library(key) is not None:
                raise TrashError(
                    "library_not_archived", 409,
                    f"知识库不在最近删除里：{library_id}")
            raise TrashError("library_not_found", 404, f"知识库不存在：{library_id}")
        now = self._now()
        expires_at = _parse_time(item.get("expires_at"))
        if expires_at is not None and expires_at <= now:
            self._purge_items([item])
            raise TrashError(
                "library_not_found", 404, f"知识库在最近删除里已到期并被清理：{library_id}")
        name = str(item.get("filename") or key)
        if self._store.active_library_name_conflict(name, exclude_library_id=key):
            raise TrashError(
                "library_name_conflict", 409,
                f"已有同名知识库「{name}」，请先改名后再恢复")
        files = self._store.trash_files(str(item["trash_id"]))
        paths: list[Path] = []
        cleanup_failed = 0
        for row in files:
            path = self._restore_file_op(row, key)
            if path is not None:
                paths.append(path)
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        doc_statuses = metadata.get("doc_statuses")
        try:
            result = self._store.restore_library(
                str(item["trash_id"]),
                doc_statuses=doc_statuses if isinstance(doc_statuses, dict) else None,
            )
        except Exception as exc:  # noqa: BLE001
            if _is_unique_violation(exc):
                raise TrashError(
                    "library_name_conflict", 409,
                    f"已有同名知识库「{name}」，请先改名后再恢复") from exc
            logger.warning("知识库恢复失败（{}）：{!r}", key, exc)
            raise TrashError("pg_failed", 503, "知识库恢复失败") from exc
        if result is None:
            raise TrashError(
                "library_not_found", 404, f"知识库不在最近删除里：{library_id}")
        for path in paths:
            failed, _freed = self._unlink_path(path)
            if failed:
                cleanup_failed += 1
        restored_access = bool(metadata.get("ai_access"))
        if restored_access and self._access is not None:
            try:
                self._access.set_access(key, True)
            except Exception as exc:  # noqa: BLE001 — 授权恢复失败不回滚恢复
                logger.warning("恢复知识库时恢复 AI 访问失败（{}）：{!r}", key, exc)
                restored_access = False
        doc_ids: list[str] = []
        if isinstance(doc_statuses, dict):
            doc_ids = [str(doc_id) for doc_id in doc_statuses.keys()]
        else:
            try:
                doc_ids = [
                    str(row.get("doc_id"))
                    for row in (self._store.library_docs(key) or [])
                    if row.get("doc_id")
                    and str(row.get("status") or "") not in ("deleted", "failed")
                ]
            except Exception:  # noqa: BLE001 — 读不到文档清单仍可恢复库
                doc_ids = []
        batch: list[tuple[str, dict]] = []
        for doc_id in sorted(dict.fromkeys(doc_ids)):
            payload = self._restored_added_payload(
                doc_id, item={"library_id": key, "filename": name})
            if payload is not None:
                batch.append((EVENT_DOCUMENT_ADDED, payload))
        type_ = str(metadata.get("type") or "text")
        if type_ not in ("text", "image", "mixed"):
            type_ = "text"
        space_id = metadata.get("embedding_space_id")
        batch.append((EVENT_LIBRARY_CREATED, {
            "library_id": key,
            "name": name,
            "type": type_,
            "builtin": None,
            "description": str(metadata.get("description") or ""),
            "embedding_space_id": str(space_id) if space_id else None,
            "restored": True,
        }))
        self._emit_batch(batch)
        self._trigger_reindex(key)
        logger.info("知识库已从最近删除恢复：{}", key)
        return {
            "restored": True,
            "item_type": "library",
            "library_id": key,
            "name": name,
            "documents_restored": len(doc_statuses)
            if isinstance(doc_statuses, dict) else 0,
            "ai_access": restored_access,
            "cleanup_failed": cleanup_failed,
        }

    # ------------------------------------------------------------- 清空/到期

    def _asset_still_exists(self, asset_id: str) -> bool:
        finder = getattr(self._asset_store, "find", None)
        if not callable(finder):
            return True
        try:
            return finder(asset_id) is not None
        except Exception:  # noqa: BLE001 — 查询失败按仍存在处理
            return True

    def _purge_asset(self, asset_id: str, stats: dict) -> str:
        """清理不再被引用的原件并返回事件 asset_disposition（purged/trashed/kept/none/failed）。"""
        if not asset_id or self._asset_store is None:
            return "none"
        try:
            if self._store.asset_referenced_excluding(asset_id, ()):
                return "kept"
            purge = getattr(self._asset_store, "purge", None)
            if callable(purge):
                if purge(asset_id):
                    stats["assets_purged"] += 1
                    return "purged"
                return "failed" if self._asset_still_exists(asset_id) else "none"
            if self._asset_store.delete(asset_id):
                stats["assets_purged"] += 1
                return "trashed"
            return "failed" if self._asset_still_exists(asset_id) else "none"
        except Exception as exc:  # noqa: BLE001 — 原件清理失败留日志
            logger.warning(
                "最近删除原件物理清理失败（{}）：{!r}", asset_id, exc)
            return "failed"

    def _purge_items(self, items: list[dict]) -> dict:
        stats = {
            "purged": 0, "documents_removed": 0, "libraries_removed": 0,
            "assets_purged": 0, "files_removed": 0, "bytes_freed": 0,
            "cleanup_failed": 0,
        }
        batch: list[tuple[str, dict]] = []
        for item in items or ():
            trash_id = str(item.get("trash_id") or "")
            item_type = str(item.get("item_type") or "document")
            library_id = str(item.get("library_id") or "")
            try:
                if item_type == "library":
                    result = self._store.purge_library(trash_id)
                else:
                    result = self._store.purge_document(trash_id)
            except Exception as exc:  # noqa: BLE001 — 单个失败不中断清空
                logger.warning("最近删除清理失败（{}）：{!r}", trash_id, exc)
                continue
            if result is None:
                continue
            stats["purged"] += 1
            docs_removed = int(result.get("documents_removed") or 0)
            stats["documents_removed"] += docs_removed
            stats["libraries_removed"] += int(result.get("libraries_removed") or 0)
            files = [
                row for row in (result.get("files") or ())
                if isinstance(row, dict)
            ]
            asset_ids: list[str] = []
            if item.get("asset_id"):
                asset_ids.append(str(item["asset_id"]))
            for row in files:
                if row.get("asset_id"):
                    asset_ids.append(str(row["asset_id"]))
            dispositions: dict[str, str] = {}
            for asset_id in dict.fromkeys(asset_ids):
                dispositions[asset_id] = self._purge_asset(asset_id, stats)
            for row in files:
                failed, freed = self._unlink_trash_file(
                    str(item.get("library_id") or row.get("library_id") or ""),
                    row.get("trash_path"),
                )
                if failed:
                    stats["cleanup_failed"] += 1
                elif freed is not None:
                    stats["files_removed"] += 1
                    stats["bytes_freed"] += int(freed)
            result_item = result.get("item") if isinstance(result.get("item"), dict) else {}
            if item_type == "library":
                doc_ids = [str(value) for value in (result.get("doc_ids") or ()) if value]
                if not doc_ids:
                    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                    statuses = metadata.get("doc_statuses")
                    if isinstance(statuses, dict):
                        doc_ids = [str(value) for value in statuses.keys()]
                file_assets: dict[str, str] = {}
                for row in files:
                    doc_id = row.get("doc_id")
                    if doc_id and row.get("asset_id"):
                        file_assets.setdefault(str(doc_id), str(row["asset_id"]))
                for doc_id in sorted(dict.fromkeys(doc_ids)):
                    asset_id = file_assets.get(doc_id)
                    disposition = dispositions.get(asset_id, "none") if asset_id else "none"
                    batch.append((EVENT_DOCUMENT_REMOVED, {
                        "library_id": library_id,
                        "doc_id": doc_id,
                        "reason": "trash_purged",
                        "asset_disposition": disposition,
                    }))
                batch.append((EVENT_LIBRARY_DELETED, {
                    "library_id": library_id,
                    "mode": "hard",
                    "documents_removed": docs_removed if docs_removed else len(doc_ids),
                }))
            else:
                doc_id = item.get("doc_id") or result_item.get("doc_id")
                if doc_id:
                    asset_id = (
                        item.get("asset_id") or result_item.get("asset_id")
                        or next((row.get("asset_id") for row in files if row.get("asset_id")), None)
                    )
                    disposition = dispositions.get(str(asset_id), "none") if asset_id else "none"
                    batch.append((EVENT_DOCUMENT_REMOVED, {
                        "library_id": library_id,
                        "doc_id": str(doc_id),
                        "reason": "trash_purged",
                        "asset_disposition": disposition,
                    }))
        self._emit_batch(batch)
        return stats

    def purge_expired(self, *, now: datetime | None = None,
                      library_id: str | None = None) -> int:
        """惰性清理到期条目（永久删除并释放空间），返回清理条数。"""
        moment = now or self._now()
        rows = self._store.expired_items(moment, library_id=library_id)
        if not rows:
            return 0
        stats = self._purge_items(rows)
        if stats["purged"]:
            logger.info(
                "最近删除到期清理：{} 条（{} 份文档，释放 {} 字节）",
                stats["purged"], stats["documents_removed"], stats["bytes_freed"])
        return int(stats["purged"])

    def purge_trash(self, *, confirm=None, library_id: str | None = None,
                    item_types=None) -> dict:
        """手动清空最近删除（全部或指定库/类型）：永久删除原件并释放空间。"""
        token = str(confirm if confirm is not None else "").strip()
        allowed = {"1", "true", "yes"}
        if library_id:
            allowed.add(str(library_id))
        if token not in allowed:
            raise TrashError("confirm_required", 400, "清空最近删除需要 ?confirm=1")
        types = [str(item) for item in (item_types or ()) if str(item).strip()]
        rows = self._store.all_items(library_id=library_id,
                                     item_types=types or None)
        return self._purge_items(rows)


__all__ = ["DEFAULT_RETENTION_DAYS", "TrashError", "TrashService", "trash_root_for"]
