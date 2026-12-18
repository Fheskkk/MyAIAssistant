"""knowledge/libraries.py ——逻辑库登记表。

我是：白名单子目录 = library 的 T0 投影——库名/路径/退役态与文件归属的唯一
权威面；chunk 只存不可变身份键与 `library_id`，可变标签（库名、路径、标题）
展示与引用解析时经本表 join。我不是：物理分库（单 collection + metadata 过滤）、
检索器、删除执行器（索引摘除由 `index.IngestIndexer` 消费 T0 的
`deleted` / `library_retired` 事件完成）。

登记表三源：
1. definitions 注入（配置/目录事实）：{library_id: {"name": str, "path": 相对
   摄取根 POSIX}}——进程装配面把 `knowledge.libraries` 逐库策略与目录规划
   折算成静态定义；
2. T0 库事件（library_renamed / library_retired / file_reassigned /
   library_policy_applied）——`refresh()` 按事件流顺序重放覆盖定义；
3. `state_path` 派生缓存（data_root/knowledge/library_registry_state.json）：
   纯派生，可删除；下次 `refresh()` 由 definitions + T0 全量重建同终态。

`library_for(relative_path)`：最长路径前缀且边界感知（`notes/diary` 匹配
`notes/diary/a.md`，不匹配 `notes/diaryX`）；`file_reassigned` 的显式归属优先
于目录前缀。`resolve_citation`：chunk metadata（或 event_id）→ 展示文本——
在场判据 = 该 path 的最新生命周期事件为 ingested/updated（同哈希移动保留
旧 event_id 不误判）；未删除条目「《文件名》定位（库名）」，已摘除条目
「曾存在于 X，已移除」（T0 账本不删，引用不死链）。

`LibraryReconciler`：每轮摄取扫描后的 T0 事件生产者——白名单目录事实 +
`knowledge.libraries` 对账，幂等落 `library_renamed / library_retired /
file_reassigned / library_policy_applied`（新增目录只更新 definitions；
配置名/策略与投影不同才落事件）。策略基线 = 登记表已生效策略
（覆盖段删除/空对象同样回全局默认并落完整策略事件）；移出库到无库区域的
`file_reassigned.to_library` 允许为 null（可重放事实）。
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from loguru import logger

from src.common.library import valid_library_id
from src.events import new_event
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


def build_library_definitions(whitelist, policies=None) -> dict[str, dict]:
    """白名单子目录 + `knowledge.libraries` 名称 → definitions 基线。

    库标识 = 子目录名；同名目录冲突时退化为完整相对路径（分隔符 → `__`），
    保证确定性且不违反 `valid_library_id`。展示名优先取配置条目 `name`，
    缺省 = 子目录名。仅生成定义，不判断目录是否存在（调用方按目录事实裁剪）。
    """
    entries = [_norm_path(item) for item in (whitelist or ())]
    entries = [entry for entry in dict.fromkeys(entries) if entry]
    base_counts: dict[str, int] = {}
    for entry in entries:
        base = PurePosixPath(entry).name
        base_counts[base] = base_counts.get(base, 0) + 1
    policy_map = _mapping(policies)
    out: dict[str, dict] = {}
    for entry in entries:
        parts = PurePosixPath(entry).parts
        base = parts[-1]
        library_id = base
        if base_counts.get(base, 0) > 1 or not valid_library_id(library_id):
            library_id = "__".join(str(part) for part in parts)
        if not valid_library_id(library_id) or library_id in out:
            continue
        entry_policy = _mapping(policy_map.get(library_id))
        name = str(entry_policy.get("name") or "").strip() or base
        out[library_id] = {"name": name, "path": entry}
    return out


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


class LibraryReconciler:
    """目录事实 + 配置 → 库事件的 T0 生产者。

    每轮摄取扫描后调用 `sync()`：白名单子目录与 `knowledge.libraries` 对账，
    幂等落四类库事件（rename / retire / reassign / policy_applied）。目录不可
    达（根缺席/非目录）时整体跳过——不把「扫描不到」推断为目录消失。

    - 新增目录：补 `LibraryRegistry` definitions 基线（无对应事件）；
    - 目录消失：`library_retired`（登记表保留历史路径供引用/删除对账）；
    - 配置展示名变化：`library_renamed`（old_name = 当前投影名）；
    - 同哈希移动换库：`updated.moved_from` → `file_reassigned`（按事件序去重）；
    - 逐库策略与上次应用投影不同：`library_policy_applied`（缺省等于全局时
      首次不落账，避免无意义整库重建）。
    """

    def __init__(self, data_root, ingest_root="", *, whitelist=(), policies=None,
                 registry=None, config=None, storage=None,
                 config_provider=None) -> None:
        self._data_root = Path(data_root)
        root_text = "" if ingest_root is None else str(ingest_root).strip()
        self._ingest_root = Path(root_text) if root_text else None
        self._whitelist = tuple(
            entry for entry in dict.fromkeys(
                _norm_path(item) for item in (whitelist or ())
            ) if entry
        )
        self._policies = {
            key.strip(): dict(_mapping(value))
            for key, value in _mapping(policies).items()
            if isinstance(key, str) and key.strip()
        }
        # 每轮重新装载 config libraries（长驻进程热改知识库配置 → 对账可见）
        self._config_provider = config_provider
        # 曾观测到存在的白名单目录（避免把「配置了但尚未创建」误判为退役）
        self._present_whitelist: set[str] = set()
        if self._ingest_root is not None and self._ingest_root.is_dir():
            self._present_whitelist = {
                entry for entry in self._whitelist
                if (self._ingest_root / entry).is_dir()
            }
        self._registry = registry or LibraryRegistry(
            self._data_root,
            definitions=build_library_definitions(
                self._whitelist, self._policies),
        )
        if config is None:
            from src.knowledge.config import load_knowledge_config

            config = load_knowledge_config()
        self._default_policy = {
            "chunk_target_chars": int(
                getattr(config, "chunk_target_chars", 0) or 0),
            "chunk_hard_max_chars": int(
                getattr(config, "chunk_hard_max_chars", 0) or 0),
        }
        # 构造期配置快照（首次对账前已生效的配置事实）+ 上轮对账
        # 生效策略（缩表/整段删除后配置键消失时用它判断「是否真的变了」）。
        self._constructor_policies: dict[str, dict] = {
            key: self._policy_numbers(value)
            for key, value in self._policies.items()
        }
        self._effective_policies: dict[str, dict] = {}
        self._storage = storage

    @property
    def registry(self):
        return self._registry

    @property
    def state_path(self) -> Path:
        return self._registry.state_path

    def sync(self) -> dict:
        """一轮对账（幂等）；返回各类事件计数与跳过原因（只读观测面）。"""
        report = {
            "definitions": 0,
            "renamed": 0,
            "retired": 0,
            "reassigned": 0,
            "policy_applied": 0,
            "skipped": None,
        }
        self._refresh_config()
        root = self._ingest_root
        if root is None or not root.is_dir() or not self._whitelist:
            report["skipped"] = "no_directory_facts"
            return report
        try:
            self._registry.refresh()
        except Exception as exc:  # noqa: BLE001 — 登记表刷新失败不阻断对账
            logger.warning("库对账刷新登记表失败（按既有视图继续）：{!r}", exc)

        present = [entry for entry in self._whitelist if (root / entry).is_dir()]
        present_set = set(present)
        desired = build_library_definitions(present, self._policies)
        known = self._registry.libraries()

        # 新增目录 → definitions 基线更新（无新事件类型；配置事实即投影基线）
        for library_id, row in sorted(desired.items()):
            if library_id not in known:
                if self._registry.define_library(
                    library_id, name=row["name"], path=row["path"]
                ):
                    report["definitions"] += 1
        if report["definitions"]:
            self._registry.refresh()
            known = self._registry.libraries()

        for library_id, row in sorted(desired.items()):
            current = known.get(library_id)
            if current is None or current.get("retired"):
                continue
            # 只认配置显式给出的展示名：覆盖段删除/空对象不得把库名回退成
            # 目录名（那会把「策略缩表」误报成改名）。
            desired_name = str(
                _mapping(self._policies.get(library_id)).get("name") or ""
            ).strip()
            current_name = str(current.get("name") or "")
            if desired_name and current_name and current_name != desired_name:
                self._emit_renamed(
                    library_id=library_id,
                    old_name=current_name,
                    new_name=desired_name,
                )
                report["renamed"] += 1

        whitelist_set = set(self._whitelist)
        for library_id, row in sorted(known.items()):
            path = _norm_path(row.get("path"))
            if not path or path not in whitelist_set or path in present_set:
                continue
            if row.get("retired"):
                continue
            # 只退役「曾观测到存在、本轮消失」的目录；配置后尚未创建不算。
            if path not in self._present_whitelist:
                continue
            self._emit_retired(
                library_id=library_id,
                reason="directory_missing",
            )
            report["retired"] += 1
        self._present_whitelist = set(present_set)

        if report["renamed"] or report["retired"]:
            self._registry.refresh()
            known = self._registry.libraries()

        applied = self._registry.policies()
        effective_now: dict[str, dict] = {}
        for library_id, row in sorted(known.items()):
            path = _norm_path(row.get("path"))
            if not path or path not in present_set or row.get("retired"):
                continue
            policy = self._policy_numbers(self._policies.get(library_id))
            effective_now[library_id] = policy
            current = applied.get(library_id)
            if isinstance(current, Mapping) and current:
                # 登记表策略投影为权威基线（事件重放后可对账）
                if self._policy_numbers(current) == policy:
                    continue
            else:
                # 覆盖段已从配置消失（缩表/整段删除）：配置键不见 ≠ 策略没变，
                # 以上轮生效策略/构造期快照判定；{}/删除两形态收敛为同一生效
                # 策略（重复对账零新事件）。
                previous = self._effective_policies.get(library_id)
                if previous is not None and previous == policy:
                    continue
                base = self._constructor_policies.get(library_id)
                shrunk = (
                    previous is None
                    and base is not None
                    and self._policy_numbers(base) != policy
                )
                if not shrunk and policy == self._default_policy:
                    continue
            self._emit_policy(
                library_id=library_id,
                policy=policy,
            )
            report["policy_applied"] += 1
        self._effective_policies = effective_now
        if report["policy_applied"]:
            self._registry.refresh()

        report["reassigned"] = self._reconcile_reassignments()
        return report

    def _policy_numbers(self, entry) -> dict:
        """逐库生效策略归一：`{chunk_target_chars, chunk_hard_max_chars}` 完整值。

        非法/缺席的键继承全局默认（与 config 装载器同口径）——缩表/整段删除
        后配置键消失时，这里仍产出「回默认」的完整可重放策略。
        """
        row = _mapping(entry)
        out: dict = {}
        for key in _POLICY_KEYS:
            value = row.get(key)
            if (isinstance(value, bool) or not isinstance(value, int)
                    or value <= 0):
                value = self._default_policy.get(key, 0)
            out[key] = int(value)
        return out

    def _refresh_config(self) -> None:
        """配置热更面：重新装载 `knowledge.libraries`（名称/策略）与白名单。

        白名单清空（空元组）不覆盖现有视图——「空 = 全根」不是「无库」，
        避免把配置瞬态误判为全库退役。非字符串库标识拒绝（不 `str()` 归一）。
        """
        if self._config_provider is None:
            return
        try:
            cfg = self._config_provider()
        except Exception as exc:  # noqa: BLE001 — 配置坏 = 沿用上轮快照
            logger.warning("库对账配置重载失败（沿用上轮快照）：{!r}", exc)
            return
        libraries = cfg.libraries
        if isinstance(libraries, Mapping):
            self._policies = {
                key.strip(): dict(_mapping(value))
                for key, value in libraries.items()
                if isinstance(key, str) and key.strip()
            }
        normalized = tuple(
            entry for entry in dict.fromkeys(
                _norm_path(item) for item in cfg.whitelist
            ) if entry
        )
        if normalized:
            self._whitelist = normalized

    def _append_event(self, event) -> None:
        writer = self._storage
        if writer is None:
            raise RuntimeError("LibraryReconciler 未注入事件 writer（storage）")
        asyncio.run(writer.append(event))

    def _emit_renamed(self, **payload) -> None:
        self._append_event(new_event("library_renamed", None, **payload))

    def _emit_retired(self, **payload) -> None:
        self._append_event(new_event("library_retired", None, **payload))

    def _emit_reassigned(self, **payload) -> None:
        self._append_event(new_event("file_reassigned", None, **payload))

    def _emit_policy(self, **payload) -> None:
        self._append_event(new_event("library_policy_applied", None, **payload))

    def _reconcile_reassignments(self) -> int:
        """T0 移动事实 → `file_reassigned`（同库移动不落账，重复对账不重复）。"""
        try:
            events = list(iter_events(self._data_root))
        except Exception as exc:  # noqa: BLE001 — T0 不可读：本轮零事件
            logger.warning("库对账读取 T0 失败（跳过换库对账）：{!r}", exc)
            return 0
        last_reassign: dict[str, int] = {}
        moves: list[tuple[int, str, str]] = []
        for index, event in enumerate(events):
            payload = _payload(event)
            if event.type == EVENT_FILE_REASSIGNED:
                path = _norm_path(payload.get("path"))
                if path:
                    last_reassign[path] = index
            elif event.type == _LIFECYCLE_UPDATED:
                moved_from = _norm_path(payload.get("moved_from"))
                path = _norm_path(payload.get("path"))
                if moved_from and path and moved_from != path:
                    moves.append((index, moved_from, path))
        known = self._registry.libraries()
        count = 0
        for index, old_path, new_path in moves:
            if last_reassign.get(new_path, -1) > index:
                continue
            from_library = self._registry.library_for(old_path)
            to_library = self._registry.library_for(new_path)
            if not from_library:
                continue
            if from_library == to_library:
                continue
            if to_library and known.get(to_library, {}).get("retired"):
                continue
            # to_library=None 合法——移动落入摄取范围内但无库归属的
            # 区域（可重放事实，索引按事件清旧 library_id）。
            self._emit_reassigned(
                path=new_path,
                from_library=from_library,
                to_library=to_library,
            )
            last_reassign[new_path] = len(events) + count
            count += 1
        if count:
            self._registry.refresh()
        return count


__all__ = [
    "EVENT_FILE_REASSIGNED",
    "EVENT_LIBRARY_POLICY_APPLIED",
    "EVENT_LIBRARY_RENAMED",
    "EVENT_LIBRARY_RETIRED",
    "LIBRARY_EVENT_TYPES",
    "LibraryReconciler",
    "LibraryRegistry",
    "build_library_definitions",
    "valid_library_id",
]
