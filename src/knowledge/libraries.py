"""knowledge/libraries.py ——逻辑库登记表。

我是：库名/路径/退役态与历史文件归属的权威面（T0 投影）；chunk 只存不可变身份键与
`library_id`，可变标签（库名、路径、标题）展示与引用解析时经本表 join。我不是：
物理分库（单 collection + metadata 过滤）、检索器。

**目录摄取已下线（2026-12）**：不再有白名单目录、目录事实对账（`LibraryReconciler`
已删）与新增 T0 库事件；登记表只剩历史事件的重放面——
1. T0 库事件（library_renamed / library_retired / file_reassigned /
   library_policy_applied）——`refresh()` 按事件流顺序重放；新装实例下为空表；
2. `state_path` 派生缓存（data_root/knowledge/library_registry_state.json）：
   纯派生，可删除；下次 `refresh()` 由 T0 全量重建同终态。

保留原因：授权目录 `LibraryCatalog` 仍按本表鸭子面装配（历史目录库的授权记录
要能解析），`resolve_citation`/`library_for` 让历史引用不死链。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from loguru import logger

from src.common.library import valid_library_id

from src.storage.reader import iter_events

# 库级事件族（命名定稿，snake_case；注册表与 src.events 同源登记）
EVENT_LIBRARY_RENAMED = "library_renamed"
EVENT_LIBRARY_RETIRED = "library_retired"
EVENT_FILE_REASSIGNED = "file_reassigned"
EVENT_LIBRARY_POLICY_APPLIED = "library_policy_applied"

LIBRARY_EVENT_TYPES = (
    EVENT_LIBRARY_RENAMED,
    EVENT_LIBRARY_RETIRED,
    EVENT_FILE_REASSIGNED,
    EVENT_LIBRARY_POLICY_APPLIED,
)

# 生命周期事件（引用解析的「条目是否仍在」判据）
_LIFECYCLE_INGESTED = "ingested"
_LIFECYCLE_UPDATED = "updated"
_LIFECYCLE_DELETED = "deleted"

# state 文件相对 data_root 的固定位置（派生数据，可删后由 T0 重建）
_STATE_RELATIVE = ("knowledge", "library_registry_state.json")
_STATE_VERSION = 1

# 逐库策略键（与 knowledge.yaml `knowledge.libraries` 同口径；name 为展示名）
_POLICY_KEYS = ("chunk_target_chars", "chunk_hard_max_chars")


def _mapping(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _norm_path(value) -> str:
    """路径归一：反斜杠 → POSIX、去 ./ 前缀与首尾分隔符；空值 → ""。"""
    if value is None:
        return ""
    text = str(value).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text or text == ".":
        return ""
    return PurePosixPath(text).as_posix()


def _library_id(value) -> str:
    return str(value or "").strip()


def _payload(event) -> Mapping:
    return _mapping(getattr(event, "payload", None))


class LibraryRegistry:
    """库登记表（T0 投影 + definitions 基线；`libraries()/library_for()/
    display_name()/state_path/resolve_citation()`）。"""

    def __init__(self, data_root, *, definitions=None) -> None:
        self._data_root = Path(data_root)
        self._state_path = self._data_root.joinpath(*_STATE_RELATIVE)
        self._definitions = self._normalize_definitions(definitions)
        self._libraries: dict[str, dict] = {}
        self._assignments: dict[str, str] = {}
        self._policies: dict[str, dict] = {}
        self._retired: set[str] = set()
        # 引用解析快照（refresh 重放生命周期事件时派生；零第二权威）
        self._live_events: dict[str, str] = {}
        self._live_versions: dict[str, str] = {}
        self._event_paths: dict[str, str] = {}
        self._loaded = False
        self._load_state_if_present()

    # ------------------------------------------------------------- 构造/状态

    @staticmethod
    def _normalize_definitions(definitions) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for library_id, value in _mapping(definitions).items():
            key = _library_id(library_id)
            if not key:
                continue
            row = _mapping(value)
            name = str(row.get("name") or key).strip() or key
            path = _norm_path(row.get("path"))
            out[key] = {
                "name": name,
                "path": path,
                "retired": bool(row.get("retired")),
            }
        return out

    def _load_state_if_present(self) -> None:
        """派生缓存可读时先装载（`refresh()` 仍以 T0 全量重放为真值源）。

        缓存只影响首帧可读性（refresh 前的 `libraries()`/`library_for()`），
        损坏/缺席一律按 definitions 基线；事件重放随后覆盖。
        """
        path = self._state_path
        if not path.is_file():
            return
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("库登记表派生状态不可读，按 definitions 基线：{}", path.name)
            return
        if not isinstance(document, Mapping):
            return
        libraries = document.get("libraries")
        if isinstance(libraries, Mapping):
            for key, row in libraries.items():
                library_id = _library_id(key)
                if not library_id or not isinstance(row, Mapping):
                    continue
                self._libraries[library_id] = {
                    "name": str(row.get("name") or library_id),
                    "path": _norm_path(row.get("path")),
                    "retired": bool(row.get("retired")),
                }
        files = document.get("files")
        if isinstance(files, Mapping):
            for key, value in files.items():
                relative, library_id = _norm_path(key), _library_id(value)
                if relative and library_id:
                    self._assignments[relative] = library_id
        policies = document.get("policies")
        if isinstance(policies, Mapping):
            for key, value in policies.items():
                library_id = _library_id(key)
                if library_id and isinstance(value, Mapping):
                    self._policies[library_id] = dict(value)
        retired = document.get("retired")
        if isinstance(retired, (list, tuple, set)):
            self._retired = {
                _library_id(value) for value in retired if _library_id(value)
            }
        # 有缓存并不等于已按 T0 重放；保持未加载态，首次只读面仍 refresh。

    @property
    def data_root(self) -> Path:
        return self._data_root

    @property
    def state_path(self) -> Path:
        """派生状态文件（data_root 下 JSON；删除后由 definitions + T0 重建）。"""
        return self._state_path

    def define_library(self, library_id, *, name=None, path="",
                       refresh: bool = False) -> bool:
        """登记/更新 definitions 基线（目录事实新增库；不做 T0 落账）。

        只补定义面：已加载视图需 `refresh()`（或 `refresh=True`）才即时反映。
        库标识非法 → False（零变更）。
        """
        key = _library_id(library_id)
        if not valid_library_id(key):
            return False
        base = _norm_path(path)
        self._definitions[key] = {
            "name": str(name or "").strip() or key,
            "path": base,
            "retired": False,
        }
        if refresh:
            self.refresh()
        return True

    def definitions(self) -> dict[str, dict]:
        """definitions 基线只读视图（配置/目录事实；不含 T0 覆盖）。"""
        return {
            key: dict(row) for key, row in sorted(self._definitions.items())
        }

    # ------------------------------------------------------------- T0 重放

    def refresh(self) -> dict:
        """按 T0 顺序全量重放库事件 → 登记表/文件归属/引用快照，落派生状态。

        基线 = definitions（配置/目录事实）；库事件逐条覆盖。生命周期事件只
        用于引用解析快照（当前 live 版本），不改变登记表。幂等：多次 refresh
        终态一致。
        """
        libraries = {
            key: {
                "name": row["name"],
                "path": row["path"],
                "retired": bool(row.get("retired")),
            }
            for key, row in self._definitions.items()
        }
        assignments: dict[str, str] = {}
        policies: dict[str, dict] = {}
        retired: set[str] = set()
        live_events: dict[str, str] = {}
        live_versions: dict[str, str] = {}
        event_paths: dict[str, str] = {}
        for event in iter_events(self._data_root):
            event_type = str(getattr(event, "type", "") or "")
            payload = _payload(event)
            if event_type in (_LIFECYCLE_INGESTED, _LIFECYCLE_UPDATED):
                relative = _norm_path(payload.get("path"))
                if not relative:
                    continue
                if event_type == _LIFECYCLE_UPDATED:
                    moved_from = _norm_path(payload.get("moved_from"))
                    if moved_from and moved_from != relative:
                        live_events.pop(moved_from, None)
                        live_versions.pop(moved_from, None)
                live_events[relative] = str(event.event_id)
                live_versions[relative] = str(payload.get("content_hash") or "")
                event_paths[str(event.event_id)] = relative
                continue
            if event_type == _LIFECYCLE_DELETED:
                relative = _norm_path(payload.get("path"))
                live_events.pop(relative, None)
                live_versions.pop(relative, None)
                continue
            if event_type == EVENT_LIBRARY_RENAMED:
                self._apply_renamed(libraries, payload)
            elif event_type == EVENT_LIBRARY_RETIRED:
                self._apply_retired(libraries, retired, payload)
            elif event_type == EVENT_FILE_REASSIGNED:
                relative = _norm_path(payload.get("path"))
                # to_library 缺席/空 = 移出库到无库区域（可重放事实），
                # 显式归属随之清除；非空 = 换库归属。
                target = _library_id(payload.get("to_library"))
                if relative:
                    if target:
                        assignments[relative] = target
                    else:
                        assignments.pop(relative, None)
            elif event_type == EVENT_LIBRARY_POLICY_APPLIED:
                library_id = _library_id(payload.get("library_id"))
                policy = _mapping(payload.get("policy"))
                if library_id and policy:
                    policies[library_id] = dict(policy)
        self._libraries = libraries
        self._assignments = assignments
        self._policies = policies
        self._retired = retired
        self._live_events = live_events
        self._live_versions = live_versions
        self._event_paths = event_paths
        self._loaded = True
        self._save_state()
        return self.libraries()

    @staticmethod
    def _apply_renamed(libraries: dict, payload: Mapping) -> None:
        library_id = _library_id(payload.get("library_id"))
        new_name = str(payload.get("new_name") or "").strip()
        if not library_id or not new_name:
            return
        row = libraries.get(library_id)
        if row is None:
            row = {"name": library_id, "path": "", "retired": False}
            libraries[library_id] = row
        row["name"] = new_name

    @staticmethod
    def _apply_retired(libraries: dict, retired: set[str],
                       payload: Mapping) -> None:
        library_id = _library_id(payload.get("library_id"))
        if not library_id:
            return
        row = libraries.get(library_id)
        if row is None:
            row = {"name": library_id, "path": "", "retired": False}
            libraries[library_id] = row
        row["retired"] = True
        retired.add(library_id)

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.refresh()

    def _save_state(self) -> None:
        path = self._state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "version": _STATE_VERSION,
            "libraries": {
                key: {
                    "name": row["name"],
                    "path": row["path"],
                    "retired": bool(row.get("retired")),
                }
                for key, row in sorted(self._libraries.items())
            },
            "files": {
                key: self._assignments[key] for key in sorted(self._assignments)
            },
            "policies": {
                key: self._policies[key] for key in sorted(self._policies)
            },
            "retired": sorted(self._retired),
        }
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, path)

    # ------------------------------------------------------------- 只读面

    def libraries(self) -> dict[str, dict]:
        """只读视图：{library_id: {name, path, retired}}（库事件即时生效）。"""
        self._ensure_loaded()
        return {
            key: {
                "name": row["name"],
                "path": row["path"],
                "retired": bool(row.get("retired")),
            }
            for key, row in self._libraries.items()
        }

    def policies(self) -> dict[str, dict]:
        """逐库策略覆盖（library_policy_applied 事件投影；缺省不含）。"""
        self._ensure_loaded()
        return {key: dict(value) for key, value in self._policies.items()}

    def display_name(self, library_id) -> str:
        """库展示名（登记表 join；未知库回退标识本身，空值回退「未归属」）。"""
        self._ensure_loaded()
        key = _library_id(library_id)
        if not key:
            return "未归属资料库"
        row = self._libraries.get(key)
        if row is not None and str(row.get("name") or "").strip():
            return str(row["name"])
        return key

    def library_for(self, relative_path) -> str | None:
        """路径 → library_id：file_reassigned 显式归属优先，否则最长路径前缀。

        边界感知：`notes/diary` 只匹配自身与 `notes/diary/…`，不匹配
        `notes/diaryX`。未命中任何库 → None。
        """
        self._ensure_loaded()
        relative = _norm_path(relative_path)
        if not relative:
            return None
        assigned = self._assignments.get(relative)
        if assigned:
            return assigned
        best: str | None = None
        best_length = -1
        for library_id in sorted(self._libraries):
            base = _norm_path(self._libraries[library_id].get("path"))
            if not base:
                continue
            if relative == base or relative.startswith(base + "/"):
                if len(base) > best_length:
                    best = library_id
                    best_length = len(base)
        return best

    # ------------------------------------------------------------- 引用解析

    def _citation_fields(self, citation) -> tuple[str, Mapping]:
        if isinstance(citation, Mapping):
            meta = dict(citation)
            event_id = str(meta.get("event_id") or "").strip()
            return event_id, meta
        text = str(citation or "").strip()
        return text, {}

    def _citation_view(self, event_id: str, meta: Mapping) -> dict:
        relative = _norm_path(meta.get("path")) or self._event_paths.get(event_id, "")
        filename = str(meta.get("filename") or "").strip()
        if not filename and relative:
            filename = PurePosixPath(relative).name
        location = meta.get("location")
        location_text = "" if location is None else str(location)
        original_library = _library_id(meta.get("library_id"))
        current_library = self.library_for(relative) if relative else None
        library_id = current_library or original_library or None
        library_name = (
            self.display_name(current_library or original_library)
            if (current_library or original_library)
            else "未归属资料库"
        )
        present = False
        replaced = False
        if relative:
            # 在场判据只看该 path 的最新生命周期事件是否为 INGESTED/UPDATED。
            # 同哈希移动保留旧 event_id（UPDATED 只改 path/filename），不得要求
            # citation.event_id == 最新事件 id——否则移动后的当前引用会误判 removed。
            present = relative in self._live_events
        if present:
            # 版本感知：UPDATED 后旧 version_hash 引用 = 已被新版本替代。
            # citation 不带 version_hash、或事件缺 content_hash 时无从比较，
            # 按 path 判在场。
            citation_version = str(meta.get("version_hash") or "").strip()
            live_version = str(self._live_versions.get(relative, "") or "").strip()
            if citation_version and live_version and citation_version != live_version:
                present = False
                replaced = True
        if present and library_id in self._retired:
            present = False
        if present:
            text = f"《{filename or '未命名资料'}》{location_text or '未知定位'}"
            text += f"（{library_name}）"
            status = "present"
        else:
            if not filename and not location_text:
                detail = "（条目已摘除）"
            else:
                detail = f"（《{filename or '未命名资料'}》{location_text or '未知定位'}"
                detail += "，已被新版本替代）" if replaced else "）"
            text = f"曾存在于 {library_name}，已移除{detail}"
            status = "removed"
        return {
            "status": status,
            "text": text,
            "library_id": library_id,
            "library_name": library_name,
            "path": relative,
            "filename": filename,
            "location": location_text,
        }

    def resolve_citation(self, citation) -> dict:
        """chunk metadata（或 event_id 字符串）→ {status, text, library_id,
        library_name}；present = 正常「文件名 + 定位（库名）」，removed =
        「曾存在于 X，已移除」。条目在场判据 = T0 当前 live 版本 + 库退役
        投影，不依赖索引（索引可重建、可缺席）。
        """
        self._ensure_loaded()
        event_id, meta = self._citation_fields(citation)
        return self._citation_view(event_id, meta)
