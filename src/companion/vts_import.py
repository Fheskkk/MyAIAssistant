"""原始 VTube Studio 模型配置发现与运行时清单生成。

VTS 文件只作为只读事实源：本模块读取 ``*.vtube.json`` 的模型、表情、动作和
待机引用，生成项目自己的 ``avatar.json`` 与 ``runtime/model3.json``。生成文件
中的路径均相对 ``runtime/``，但解析后不得越出形象目录。

支持 Add/Multiply/Overwrite 表情、明确的 TriggerAnimation 与无面捕待机；
其他热键动作和 Blend 会进入 warnings，不伪装成可用能力。
"""

from __future__ import annotations

import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path, PurePosixPath

from src.companion.avatar_store import (
    _AVATAR_ID_RE,
    _REF_KEYS,
    AvatarManifestError,
    _safe_relative,
)
from src.companion.capabilities import read_expression, read_motion_meta, unique_name

VTS_ACTIONS_GROUP = "VTSActions"
VTS_IDLE_GROUP = "VTSIdle"
VTS_TRACKING_LOST_IDLE_GROUP = "VTSIdleWhenTrackingLost"
_CLEAR_ID = "vts:clear-expressions"
# 前端 ExpressionComposer 可合成的 exp3 Blend（其余进入 warnings 并置 supported=False）
_SUPPORTED_EXPRESSION_BLENDS = {"Add", "Multiply", "Overwrite"}


def _read_json(path: Path, label: str) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise AvatarManifestError(f"{label} 读取失败：{exc}") from None
    except json.JSONDecodeError as exc:
        raise AvatarManifestError(f"{label} 不是合法 JSON：{exc}") from None
    if not isinstance(raw, dict):
        raise AvatarManifestError(f"{label} 必须是 JSON 映射")
    return raw


def find_vts_config(directory: Path) -> Path | None:
    """唯一的 .vtube.json；存在多个时拒绝猜测模型配置。"""
    candidates = sorted(
        path for path in directory.rglob("*.vtube.json")
        if path.is_file() and "runtime" not in path.relative_to(directory).parts
    )
    if len(candidates) > 1:
        names = ", ".join(path.relative_to(directory).as_posix() for path in candidates[:3])
        raise AvatarManifestError(f"ZIP 含多个 .vtube.json（歧义）：{names}")
    return candidates[0] if candidates else None


def _stable_id(vts: dict, vts_relative: str, model_relative: str) -> str:
    model_id = vts.get("ModelID")
    if isinstance(model_id, str):
        candidate = f"vts-{model_id.strip().lower()}"
        if _AVATAR_ID_RE.fullmatch(candidate):
            return candidate
    digest = hashlib.sha256(
        f"{vts_relative}\0{model_relative}".encode("utf-8")
    ).hexdigest()[:16]
    return f"vts-{digest}"


def _relative_name(path: Path, directory: Path) -> str:
    return path.relative_to(directory).as_posix()


def _file_index(directory: Path) -> dict[str, list[Path]]:
    index: dict[str, list[Path]] = {}
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(directory)
        if any(part.startswith(".") for part in relative.parts):
            continue
        index.setdefault(path.name, []).append(path)
    return index


def _resolve_reference(
    directory: Path,
    vts_path: Path,
    model_path: Path,
    value: object,
    *,
    label: str,
    file_index: dict[str, list[Path]],
) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise AvatarManifestError(f"VTS {label} 缺少文件引用")
    text = value.strip()
    if "\\" in text or text.startswith("/") or ".." in PurePosixPath(text).parts:
        raise AvatarManifestError(f"VTS {label} 含不安全路径：{text!r}")

    candidates: list[Path] = []
    for base in (model_path.parent, vts_path.parent):
        candidate = (base / text).resolve()
        if candidate.is_relative_to(directory.resolve()) and candidate.is_file():
            candidates.append(candidate)
    if candidates:
        return candidates[0]

    # 只有裸文件名才允许跨 Exp3/Animation 唯一查找；显式目录必须精确命中，
    # 不能在失败后拿同名文件顶替。
    if "/" in text:
        raise AvatarManifestError(f"VTS {label} 引用文件不存在：{text!r}")
    matches = [path for path in file_index.get(text, []) if path.is_file()]
    if len(matches) == 1:
        return matches[0].resolve()
    if len(matches) > 1:
        raise AvatarManifestError(f"VTS {label} 文件 {text!r} 有多个匹配（歧义）")
    raise AvatarManifestError(f"VTS {label} 引用文件不存在：{text!r}")


def _runtime_relative(target: Path, runtime_dir: Path) -> str:
    relative = Path(os.path.relpath(target, runtime_dir))
    return PurePosixPath(*relative.parts).as_posix()


def _rewrite_model_references(
    node: object, key: str, source_dir: Path, runtime_dir: Path, directory: Path
) -> object:
    """递归把原 model3.json 中已知文件键改写为相对 runtime/ 的路径。"""
    if isinstance(node, str):
        if key not in _REF_KEYS:
            return node
        target = _safe_relative(source_dir, node, kind="模型引用", root=directory, allow_parent=True)
        return _runtime_relative(target, runtime_dir)
    if isinstance(node, list):
        return [
            _rewrite_model_references(item, key, source_dir, runtime_dir, directory)
            for item in node
        ]
    if isinstance(node, dict):
        return {
            child_key: _rewrite_model_references(
                value, str(child_key), source_dir, runtime_dir, directory
            )
            for child_key, value in node.items()
        }
    return node


def _mouth_params(vts: dict, model_doc: dict) -> tuple[str, list[str]]:
    names: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str) and value and value not in names:
            names.append(value)

    settings = vts.get("ParameterSettings")
    if isinstance(settings, list):
        for item in settings:
            if not isinstance(item, dict):
                continue
            if item.get("Input") in {"MouthOpen", "MouthOpenY", "VoiceMouthOpen"}:
                add(item.get("OutputLive2D"))
    groups = model_doc.get("Groups")
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict) and group.get("Name") == "LipSync":
                ids = group.get("Ids")
                if isinstance(ids, list):
                    for name in ids:
                        add(name)
    return (names[0] if names else ""), names


def _face_param(vts: dict, input_name: str) -> str:
    settings = vts.get("ParameterSettings")
    if not isinstance(settings, list):
        return ""
    for item in settings:
        if isinstance(item, dict) and item.get("Input") == input_name:
            output = item.get("OutputLive2D")
            return output if isinstance(output, str) else ""
    return ""


def build_vts_manifest(directory: Path, vts_path: Path) -> tuple[dict, dict]:
    """返回 (avatar.json 文档, runtime/model3.json 文档)，不写文件。"""
    vts = _read_json(vts_path, vts_path.name)
    references = vts.get("FileReferences")
    if not isinstance(references, dict):
        raise AvatarManifestError("VTS 缺少 FileReferences 映射")
    model_path = _resolve_reference(
        directory, vts_path, vts_path, references.get("Model"),
        label="FileReferences.Model", file_index=_file_index(directory),
    )
    model_doc = _read_json(model_path, model_path.name)
    model_relative = _relative_name(model_path, directory)
    vts_relative = _relative_name(vts_path, directory)
    avatar_id = _stable_id(vts, vts_relative, model_relative)
    display_name = vts.get("Name")
    if not isinstance(display_name, str) or not display_name.strip():
        display_name = model_path.stem

    index = _file_index(directory)
    warnings: list[dict] = []
    capabilities: list[dict] = []
    expressions: list[dict] = []
    actions: list[dict] = []
    expression_by_file: dict[str, dict] = {}
    action_count = 0
    used_names: set[str] = set()   # 给模型看的名字唯一化（同名热键追加「（2）」）

    hotkeys = vts.get("Hotkeys", [])
    if not isinstance(hotkeys, list):
        raise AvatarManifestError("VTS Hotkeys 必须是列表")
    for hotkey in hotkeys:
        if not isinstance(hotkey, dict):
            raise AvatarManifestError("VTS Hotkeys 含非法项")
        action = hotkey.get("Action")
        name = hotkey.get("Name") if isinstance(hotkey.get("Name"), str) else action
        hotkey_id = hotkey.get("HotkeyID")
        base_id = (
            f"vts:{hotkey_id}" if isinstance(hotkey_id, str) and hotkey_id
            else f"vts:{hashlib.sha256((str(action) + str(name) + str(hotkey.get('File', ''))).encode()).hexdigest()[:16]}"
        )
        capability_id = base_id
        suffix = 2
        while any(item["id"] == capability_id for item in capabilities):
            capability_id = f"{base_id}-{suffix}"
            suffix += 1
        if action == "RemoveAllExpressions":
            if not any(item["kind"] == "clear_expressions" for item in capabilities):
                capabilities.append({
                    "id": _CLEAR_ID,
                    "kind": "clear_expressions",
                    "name": unique_name(name or "清除全部表情", used_names),
                    "source": "vts",
                    "expression": _CLEAR_ID,
                    "tags": [],
                    "supported": True,
                    "default_active": False,
                })
            continue
        if action not in {"ToggleExpression", "TriggerAnimation"}:
            warnings.append({"action": action, "name": name, "reason": "unsupported_action"})
            continue
        try:
            target = _resolve_reference(
                directory, vts_path, model_path, hotkey.get("File"),
                label=f"热键 {name!r}", file_index=index,
            )
        except AvatarManifestError:
            raise
        file_relative = _relative_name(target, directory)
        if action == "ToggleExpression":
            key = target.resolve().as_posix()
            if key in expression_by_file:
                continue
            params, blends, read_reason = read_expression(target)
            supported = not read_reason and blends.issubset(_SUPPORTED_EXPRESSION_BLENDS)
            capability = {
                "id": capability_id,
                "kind": "expression_toggle",
                "name": unique_name(name, used_names),
                "source": "vts",
                "expression": capability_id,
                "tags": [],
                "file": file_relative,
                "supported": supported,
                "default_active": False,
            }
            if params:
                capability["params"] = params
            expression_by_file[key] = capability
            capabilities.append(capability)
            expressions.append({
                "Name": capability_id,
                "File": file_relative,
            })
            if read_reason:
                warnings.append({
                    "id": capability_id,
                    "name": name,
                    "reason": "expression_unreadable:" + read_reason,
                })
            elif not supported:
                warnings.append({
                    "id": capability_id,
                    "name": name,
                    "reason": "unsupported_blend:" + ",".join(sorted(blends - _SUPPORTED_EXPRESSION_BLENDS)),
                })
        else:
            capability = {
                "id": capability_id,
                "kind": "action",
                "name": unique_name(name, used_names),
                "source": "vts",
                "tags": [],
                "file": file_relative,
                "group": VTS_ACTIONS_GROUP,
                "index": action_count,
                "supported": True,
                "default_active": False,
            }
            capability.update(read_motion_meta(target))
            action_count += 1
            capabilities.append(capability)
            actions.append({"File": file_relative})

    saved = vts.get("SavedActiveExpressions", [])
    if saved is None:
        saved = []
    if not isinstance(saved, list):
        raise AvatarManifestError("VTS SavedActiveExpressions 必须是列表")
    for active in saved:
        value = active.get("File") if isinstance(active, dict) else active
        if not isinstance(value, str):
            continue
        try:
            target = _resolve_reference(
                directory, vts_path, model_path, value,
                label="SavedActiveExpressions", file_index=index,
            )
        except AvatarManifestError as exc:
            warnings.append({"name": value, "reason": str(exc)})
            continue
        capability = expression_by_file.get(target.resolve().as_posix())
        if capability is not None:
            capability["default_active"] = True

    states: dict[str, dict] = {}
    idle_motions: dict[str, list[dict]] = {}
    idle_sources = (
        ("IdleAnimation", "vts:idle", VTS_IDLE_GROUP),
        (
            "IdleAnimationWhenTrackingLost",
            "vts:idle-when-tracking-lost",
            VTS_TRACKING_LOST_IDLE_GROUP,
        ),
    )
    for reference_key, capability_id, group in idle_sources:
        idle_file = references.get(reference_key)
        if not idle_file:
            continue
        idle_path = _resolve_reference(
            directory, vts_path, model_path, idle_file,
            label=f"FileReferences.{reference_key}", file_index=index,
        )
        idle_relative = _relative_name(idle_path, directory)
        idle_motions[group] = [{"File": idle_relative}]
        if capability_id == "vts:idle-when-tracking-lost":
            name = "无面捕待机"
        elif references.get("IdleAnimationWhenTrackingLost"):
            name = "普通待机"
        else:
            name = "待机"
        capabilities.append({
            "id": capability_id,
            "kind": "idle",
            "name": unique_name(name, used_names),
            "source": "vts",
            "tags": [],
            "file": idle_relative,
            "group": group,
            "index": 0,
            "supported": True,
            "default_active": False,
            **read_motion_meta(idle_path),
        })
    active_idle_group = (
        VTS_IDLE_GROUP
        if VTS_IDLE_GROUP in idle_motions
        else VTS_TRACKING_LOST_IDLE_GROUP if VTS_TRACKING_LOST_IDLE_GROUP in idle_motions else ""
    )
    if active_idle_group:
        # 本运行时不做面捕，但普通待机是作者的主待机，负责驱动大量表情依赖的
        # 参数（如流冷汗依赖的 SweatBurst 系列）；仅当模型没有普通待机时，
        # 才回退到作者配置的无面捕待机。
        states["idle"] = {"group": active_idle_group, "index": 0}
        for capability in capabilities:
            if capability["kind"] == "idle":
                capability["default_active"] = capability["group"] == active_idle_group

    mouth_open, mouth_params = _mouth_params(vts, model_doc)
    params = {"mouth_open": mouth_open} if mouth_open else {}
    if mouth_params:
        params["mouth_params"] = mouth_params
    for key, input_name in (("angle_x", "FaceAngleX"), ("angle_y", "FaceAngleY")):
        output = _face_param(vts, input_name)
        if output:
            params[key] = output

    runtime_doc = deepcopy(model_doc)
    runtime_refs = runtime_doc.setdefault("FileReferences", {})
    if not isinstance(runtime_refs, dict):
        raise AvatarManifestError("原模型 FileReferences 必须是映射")
    runtime_doc["FileReferences"] = _rewrite_model_references(
        runtime_refs, "", model_path.parent, directory / "runtime", directory
    )
    runtime_refs = runtime_doc["FileReferences"]
    if expressions:
        existing = runtime_refs.get("Expressions")
        runtime_refs["Expressions"] = (existing if isinstance(existing, list) else []) + [
            {"Name": item["Name"], "File": "../" + item["File"]}
            for item in expressions
        ]
    motions = runtime_refs.get("Motions")
    motions = deepcopy(motions) if isinstance(motions, dict) else {}
    if actions:
        motions[VTS_ACTIONS_GROUP] = [{"File": "../" + item["File"]} for item in actions]
    for group, items in idle_motions.items():
        motions[group] = [{"File": "../" + item["File"]} for item in items]
    if motions:
        runtime_refs["Motions"] = motions

    manifest = {
        "id": avatar_id,
        "display_name": display_name,
        "model_dir": avatar_id,
        "model_entry": "runtime/model3.json",
        "canvas": {"scale": 1.0, "x": 0, "y": 0, "fit": True},
        "params": params,
        "states": states,
        "emotions": {},
        "action_map": {},
        "hit_areas": [],
        "hidden_drawables": [],
        "capabilities": capabilities,
        "source": {
            "type": "vts",
            "config": vts_relative,
            "model": model_relative,
            "warnings": warnings,
        },
    }
    return manifest, runtime_doc


def write_generated_manifest(directory: Path, manifest: dict, runtime_doc: dict) -> None:
    runtime_dir = directory / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (directory / "avatar.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (runtime_dir / "model3.json").write_text(
        json.dumps(runtime_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
