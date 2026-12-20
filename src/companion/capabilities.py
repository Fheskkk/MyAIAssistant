"""companion/capabilities.py ——Live2D 模型能力清单扫描（纯函数，零渲染依赖）。

我是：把 ``*.model3.json`` 里作者已经写好的事实读成一份可下发给模型和客户端的
能力清单——动作组/条数/文件、表情 Name/File 与 exp3 的 Parameters、Groups
（LipSync/EyeBlink）、HitAreas；顺带读 motion3 的 ``Meta.Duration``/``Meta.Loop``。
我不是：渲染运行时、不是情绪分类、不臆造语义（``F01`` 就叫 ``F01``，``Idle 2``
就叫 ``Idle 2``）、不读 ``.moc3`` 与贴图。

稳定 id（重新导入不变，日志/节流/白名单都靠它）：
- 表情：``exp:<model3 里的 Name>``；重名/空名回落 ``exp:<相对路径去扩展名>``，
  再冲突追加 ``-2``；
- 动作：``motion:<组名>:<索引>``（索引 = model3 数组下标，0 起）；
- VTS 导入沿用它自己的 ``vts:<HotkeyID>``（见 vts_import.py），本模块不生成。

名字唯一化（给模型看的可读标签）：作者 Name 优先 > 组名（组内多条时加 1 起序号）；
重名追加 ``（2）``；≤24 字符；去控制字符；不编情绪语义。

限额（出厂常量，非配置键）：能力总数 ≤200、清单 JSON ≤256KB，超限从尾部截断并写
warning；单个 model3/motion3/exp3 文件 ≤2MB 才解析（大文件跳过并写 warning）。

路径安全：复用 ``avatar_store._safe_relative`` 的口径（拒绝绝对路径、``..`` 逃逸、
协议/反斜杠/空字节），解析后必须仍落在形象目录内；引用文件缺失/不安全 → 跳过该项
并写 warning，不抛异常（扫描永远不阻塞导入/加载）。

幂等：同一目录两次扫描产出逐字节相同的 capabilities（无时间戳、无随机数；扫描标记
``scan_marker`` 单独生成，时间由调用方给）。

依赖方向：本单元只依赖 stdlib 与 ``avatar_store``（单向；avatar_store 在函数内
局部导入本模块，避免循环）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from src.companion.avatar_store import AvatarManifestError, _safe_relative

# 扫描标记生成器标识（写进 source.scan.generator；换算法才改版本号）
GENERATOR = "live2d-scan/1"

MAX_CAPABILITIES = 200                    # 单形象能力总数上限
MAX_CAPABILITIES_BYTES = 256 * 1024       # capabilities JSON 上限（UTF-8 字节）
MAX_PARSE_BYTES = 2 * 1024 * 1024         # 单文件解析上限（model3/motion3/exp3）
MAX_NAME_CHARS = 24                       # 给模型看的名字长度上限
MAX_ID_CHARS = 128                        # capabilities.id 长度上限（skins 校验同口径）
MAX_PARAMS = 16                           # 单个表情保留的参数条数上限

# 前端 ExpressionComposer 可合成的 exp3 Blend（其余 = supported:false，不伪装可用）
SUPPORTED_BLENDS = frozenset({"Add", "Multiply", "Overwrite"})

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ORPHAN_FALLBACK_NAME = "未命名"


@dataclass(frozen=True)
class ScanResult:
    """一次扫描的产物（全部确定性：无时间戳、无随机数）。"""

    capabilities: list[dict] = field(default_factory=list)
    motions: list[dict] = field(default_factory=list)
    expressions: list[dict] = field(default_factory=list)
    groups: dict = field(default_factory=dict)      # Groups: name -> [参数 id]
    hit_areas: list[str] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    model_entry_sha256: str = ""

    @property
    def empty(self) -> bool:
        return not self.capabilities


# ---------------------------------------------------------------- 文本/命名


def _clean_text(value: object) -> str:
    """去控制字符、折叠空白（名字/id 的公共清洗面）。"""
    text = _CONTROL_RE.sub("", str(value if value is not None else ""))
    return " ".join(text.split())


def _clip_id(value: str) -> str:
    return _clean_text(value)[:MAX_ID_CHARS]


def unique_name(base: object, used: set[str], *, max_chars: int = MAX_NAME_CHARS) -> str:
    """唯一化可读名字：清洗 → ≤max_chars → 重名追加「（2）」；就地登记进 used。"""
    clean = _clean_text(base) or _ORPHAN_FALLBACK_NAME
    clean = clean[:max_chars]
    if clean not in used:
        used.add(clean)
        return clean
    ordinal = 2
    while True:
        suffix = f"（{ordinal}）"
        candidate = clean[: max(1, max_chars - len(suffix))] + suffix
        if candidate not in used:
            used.add(candidate)
            return candidate
        ordinal += 1


def _unique_id(base: str, used: set[str]) -> str:
    """id 去重（``-2`` 起）；base 已清洗并截断到 128。"""
    candidate = _clip_id(base) or "exp:unnamed"
    if candidate not in used:
        used.add(candidate)
        return candidate
    ordinal = 2
    while True:
        suffix = f"-{ordinal}"
        candidate = _clip_id(base)[: MAX_ID_CHARS - len(suffix)] + suffix
        if candidate not in used:
            used.add(candidate)
            return candidate
        ordinal += 1


# ---------------------------------------------------------------- 文件读取


def _read_json_file(path: Path, *, limit: int = MAX_PARSE_BYTES) -> tuple[dict | None, str | None]:
    """JSON 读取（≤limit 字节才解析）→ (文档, 失败原因)；只读文本面。"""
    try:
        if not path.is_file() or path.is_symlink():
            return None, "missing_file"
        if path.stat().st_size > limit:
            return None, "file_too_large"
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError:
        return None, "unreadable_file"
    except (ValueError, RecursionError):
        return None, "unparsable_json"
    if not isinstance(raw, dict):
        return None, "not_a_mapping"
    return raw, None


def read_motion_meta(path: Path) -> dict:
    """motion3.json → {"duration_s": float, "loop": bool}（缺席/超限/坏文件 = 空）。"""
    doc, reason = _read_json_file(path)
    if doc is None:
        return {}
    meta = doc.get("Meta")
    if not isinstance(meta, dict):
        return {}
    result: dict = {}
    duration = meta.get("Duration")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= 0:
        result["duration_s"] = round(float(duration), 3)
    loop = meta.get("Loop")
    if isinstance(loop, bool):
        result["loop"] = loop
    return result


def read_expression(path: Path) -> tuple[list[dict], set[str], str | None]:
    """exp3.json → (params[{id,value,blend}], blends, 失败原因)。"""
    doc, reason = _read_json_file(path)
    if doc is None:
        return [], set(), reason
    parameters = doc.get("Parameters")
    if parameters is None:
        return [], set(), None
    if not isinstance(parameters, list):
        return [], set(), "invalid_parameters"
    params: list[dict] = []
    blends: set[str] = set()
    for item in parameters:
        if not isinstance(item, dict):
            continue
        parameter_id = item.get("Id")
        if not isinstance(parameter_id, str) or not parameter_id:
            continue
        blend = item.get("Blend", "Add")
        blend = blend if isinstance(blend, str) and blend else "Add"
        blends.add(blend)
        value = item.get("Value")
        entry: dict = {"id": _clean_text(parameter_id)}
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            entry["value"] = value
        entry["blend"] = blend
        if len(params) < MAX_PARAMS:
            params.append(entry)
    return params, blends, None


def _relative(base: Path, value: object, *, root: Path) -> tuple[str | None, str | None]:
    """模型引用 → 形象目录内相对 POSIX 路径；失败返回 (None, 原因)。"""
    if not isinstance(value, str) or not value.strip():
        return None, "missing_file_reference"
    try:
        target = _safe_relative(
            base, value, kind="模型引用", root=root, allow_parent=True
        )
    except AvatarManifestError:
        return None, "unsafe_path"
    if not target.is_file():
        return None, "missing_file"
    return target.relative_to(root.resolve()).as_posix(), None


def _warn(warnings: list[dict], reason: str, **extra) -> None:
    item = {"reason": reason}
    item.update({key: value for key, value in extra.items() if value is not None})
    warnings.append(item)


# ---------------------------------------------------------------- 扫描主体


def scan_live2d(model_entry: Path, avatar_root: Path) -> ScanResult:
    """扫描一个形象目录（``model_entry`` 须在 ``avatar_root`` 内）。

    只读 JSON 面：Motions/Expressions/Groups/HitAreas + motion3/exp3 元数据；
    任何单项失败只写 warning 并跳过，不抛异常（导入/加载都不被扫描阻塞）。
    """
    root = Path(avatar_root)
    entry = Path(model_entry)
    warnings: list[dict] = []
    try:
        entry_resolved = entry.resolve()
        root_resolved = root.resolve()
    except OSError:
        return ScanResult(warnings=[{"reason": "unreadable_model_entry"}])
    if not entry_resolved.is_relative_to(root_resolved):
        _warn(warnings, "model_entry_outside_avatar", file=entry.name)
        return ScanResult(warnings=warnings)

    doc, reason = _read_json_file(entry_resolved)
    if doc is None:
        _warn(warnings, reason or "unreadable_model_entry", file=entry.name)
        return ScanResult(warnings=warnings)
    try:
        model_entry_sha256 = hashlib.sha256(entry_resolved.read_bytes()).hexdigest()
    except OSError:
        model_entry_sha256 = ""

    refs = doc.get("FileReferences")
    refs = refs if isinstance(refs, dict) else {}
    ref_base = entry_resolved.parent

    groups: dict[str, list[str]] = {}
    raw_groups = doc.get("Groups")
    if isinstance(raw_groups, list):
        for group in raw_groups:
            if not isinstance(group, dict):
                continue
            name = _clean_text(group.get("Name"))
            if not name:
                continue
            ids = group.get("Ids")
            values = [
                _clean_text(item) for item in ids
                if isinstance(item, str) and _clean_text(item)
            ] if isinstance(ids, list) else []
            groups.setdefault(name, values)
    elif raw_groups is not None:
        _warn(warnings, "invalid_groups")

    hit_areas: list[str] = []
    raw_hit_areas = doc.get("HitAreas")
    if isinstance(raw_hit_areas, list):
        for area in raw_hit_areas:
            if isinstance(area, dict):
                name = _clean_text(area.get("Name"))
                if name and name not in hit_areas:
                    hit_areas.append(name)

    used_ids: set[str] = set()
    used_names: set[str] = set()
    capabilities: list[dict] = []
    expressions_out: list[dict] = []

    # ---- 表情（Expressions）
    raw_expressions = refs.get("Expressions")
    if raw_expressions is not None and not isinstance(raw_expressions, list):
        _warn(warnings, "invalid_expressions")
        raw_expressions = []
    seen_names: set[str] = set()
    for index, item in enumerate(raw_expressions or []):
        if not isinstance(item, dict):
            _warn(warnings, "invalid_expression_item", index=index)
            continue
        name = _clean_text(item.get("Name"))
        relative, path_reason = _relative(ref_base, item.get("File"), root=root)
        if relative is None:
            _warn(warnings, path_reason, name=name or None, index=index,
                  file=item.get("File") if isinstance(item.get("File"), str) else None)
            continue
        stem_name = _clean_text(PurePosixPath(relative).with_suffix("").stem) or "unnamed"
        # 名字/id 回落都用文件名词干（F01）；id 不含路径分隔符——帧里只有 id，
        # 不下发任何文件路径（相对路径也不下发）。
        base_id = f"exp:{name}" if name and name not in seen_names else f"exp:{stem_name}"
        if name:
            seen_names.add(name)
        capability_id = _unique_id(base_id, used_ids)
        params, blends, expr_reason = read_expression(root_resolved / relative)
        supported = not expr_reason and blends.issubset(SUPPORTED_BLENDS)
        capability = {
            "id": capability_id,
            "kind": "expression_toggle",
            "name": unique_name(name or stem_name or _ORPHAN_FALLBACK_NAME, used_names),
            "source": "model3",
            "expression": capability_id,
            "file": relative,
            "supported": supported,
            "default_active": False,
        }
        if params:
            capability["params"] = params
        if expr_reason:
            _warn(warnings, expr_reason, id=capability_id, file=relative)
        elif not supported:
            _warn(
                warnings,
                "unsupported_blend:" + ",".join(sorted(blends - SUPPORTED_BLENDS)),
                id=capability_id,
                file=relative,
            )
        capabilities.append(capability)
        expressions_out.append(
            {
                "name": capability["name"],
                "id": capability_id,
                "file": relative,
                "params": params,
                "supported": supported,
            }
        )

    # ---- 动作（Motions）
    motions_out: list[dict] = []
    raw_motions = refs.get("Motions")
    if raw_motions is not None and not isinstance(raw_motions, dict):
        _warn(warnings, "invalid_motions")
        raw_motions = {}
    for group_name, items in (raw_motions or {}).items():
        group = _clean_text(group_name)
        if not group:
            _warn(warnings, "empty_motion_group")
            continue
        if not isinstance(items, list):
            _warn(warnings, "invalid_motion_group", group=group)
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                _warn(warnings, "invalid_motion_item", group=group, index=index)
                continue
            relative, path_reason = _relative(ref_base, item.get("File"), root=root)
            if relative is None:
                _warn(warnings, path_reason, group=group, index=index,
                      file=item.get("File") if isinstance(item.get("File"), str) else None)
                continue
            meta = read_motion_meta(root_resolved / relative)
            capability = {
                "id": _unique_id(f"motion:{group}:{index}", used_ids),
                "kind": "action",
                "name": unique_name(
                    group if len(items) == 1 else f"{group} {index + 1}", used_names
                ),
                "source": "model3",
                "group": group,
                "index": index,
                "file": relative,
                "supported": True,
                "default_active": False,
            }
            capability.update(meta)
            if isinstance(item.get("Sound"), str) and item["Sound"]:
                _warn(warnings, "motion_sound_ignored", group=group, index=index)
            capabilities.append(capability)
            motions_out.append(
                {
                    "group": group,
                    "index": index,
                    "file": relative,
                    "duration_s": meta.get("duration_s"),
                    "loop": meta.get("loop"),
                }
            )

    capabilities = _apply_limits(capabilities, warnings)
    return ScanResult(
        capabilities=capabilities,
        motions=motions_out,
        expressions=expressions_out,
        groups=groups,
        hit_areas=hit_areas,
        warnings=warnings,
        model_entry_sha256=model_entry_sha256,
    )


def _apply_limits(capabilities: list[dict], warnings: list[dict]) -> list[dict]:
    """总数/字节双限额：从尾部截断并写 warning（确定性）。"""
    result = list(capabilities)
    if len(result) > MAX_CAPABILITIES:
        dropped = len(result) - MAX_CAPABILITIES
        result = result[:MAX_CAPABILITIES]
        _warn(warnings, "capability_limit", limit=MAX_CAPABILITIES, dropped=dropped)
    if _json_size(result) > MAX_CAPABILITIES_BYTES:
        dropped = 0
        while result and _json_size(result) > MAX_CAPABILITIES_BYTES:
            result.pop()
            dropped += 1
        _warn(
            warnings,
            "capabilities_size_limit",
            limit_bytes=MAX_CAPABILITIES_BYTES,
            dropped=dropped,
        )
    return result


def _json_size(capabilities: list[dict]) -> int:
    return len(json.dumps(capabilities, ensure_ascii=False).encode("utf-8"))


def scan_marker(result: ScanResult, *, scanned_at: str) -> dict:
    """扫描标记（source.scan）：有它 = 清单可信；时间由调用方给（扫描器本身幂等）。"""
    return {
        "generator": GENERATOR,
        "model_entry_sha256": result.model_entry_sha256,
        "scanned_at": str(scanned_at),
    }
