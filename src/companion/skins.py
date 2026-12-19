"""companion/skins.py ——companion 配置装载与形象 profile 校验。

我是：两件事的所在。其一，companion.yaml（tracked 出厂默认）叠
companion.local.yaml（gitignored 本机覆盖层）的装载：enabled、active_skin（当前
选中的形象 id）、lexicon（情绪词典），其他键被忽略。其二，SkinProfile 全键冻结
dataclass 与 _build_profile 校验：目录形象 avatars/<id>/avatar.json 的 manifest
经它校验（见 avatar_store.py）。我不是：形象注册表（注册权威是 avatars/<id>/
目录，归 avatar_store.py）、行为实现（情绪分类归 emotion.py，落流与帧下发归消费方
装配层）。

装载定位：显式 configs_dir 最优先（tracked 与覆盖层都取该目录）；否则取
src.common.config_sources.companion 的单点口径（体检与运行时同源）。同根内 local
覆盖层 > tracked：enabled/active_skin 标量 local 在场才覆盖；lexicon 按族拼接
去重。

校验（装载期 CompanionConfigError 名录清晰 = 报文即施工单）：
- 配置文件不是合法 YAML / 顶层不是映射 / config_version 高于程序支持；
- profile 缺必填键 → 点名缺失键清单；
- profile.id 与目录名不一致 → 双侧点名；
- active_skin 空串 = 未选形象（出厂形态）。active_skin 指向的形象是否存在由
  avatar_store 按目录判定，装载期不校验。

依赖方向：本单元只依赖 stdlib、yaml 与 src.common。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from src.common import config_sources as _config_sources
from src.common import config_version as _config_version
from src.common import paths as _paths

# ---------------------------------------------------------------- 装载接缝

# 包锚定默认配置目录（取自 common/paths 单点）
_DEFAULT_CONFIG_DIR = _paths.TRACKED_CONFIG_DIR
_TRACKED_NAME = "companion.yaml"        # tracked 出厂默认
_LOCAL_NAME = "companion.local.yaml"    # 本机覆盖层（gitignored）

# SkinProfile 必填键（缺一 = CompanionConfigError）
_REQUIRED_PROFILE_KEYS = (
    "id",
    "display_name",
    "model_dir",
    "model_entry",
    "canvas",
    "params",
    "states",
    "emotions",
    "hit_areas",
)


class CompanionConfigError(ValueError):
    """companion 配置或形象 manifest 非法（结构/必填键/id 一致性）——装载期
    拒绝，错误尽早暴露。ValueError 子类。"""


# ---------------------------------------------------------------- 产物

@dataclass(frozen=True)
class SkinProfile:
    """形象 profile（全键冻结；Cubism 标准名为默认，profile 可覆盖）。嵌套结构
    以 dict 承载（descriptor 端点按键透传：JSON 面即本结构的直译 + model_url
    追加键）。"""

    id: str                    # 形象 id（= avatars/<id>/ 目录名，须与 manifest.id 一致）
    display_name: str          # 展示名
    model_dir: str             # 模型目录名（目录形象缺省 = 目录名）
    model_entry: str           # 模型入口文件（如 index.model3.json）
    canvas: dict = field(default_factory=dict)   # {scale, x, y}
    params: dict = field(default_factory=dict)   # {angle_x, angle_y, mouth_open}（Cubism 标准名可覆盖）
    states: dict = field(default_factory=dict)   # {idle, thinking, speaking, error} → {group, index}
    emotions: dict = field(default_factory=dict) # label → expression 映射
    hit_areas: list = field(default_factory=list)  # 命中区域名清单
    hidden_drawables: list = field(default_factory=list)  # 按形象屏蔽的 ArtMesh ID 清单
    # 可选：VTS 来源、能力目录与语义映射；缺省为空。
    source: dict = field(default_factory=dict)
    capabilities: list = field(default_factory=list)
    emotion_map: dict = field(default_factory=dict)
    action_map: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 解析

def _build_capabilities(raw: object) -> list[dict]:
    """能力项只接受白名单结构；缺省为空，非法字段明确拒绝。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise CompanionConfigError("capabilities 必须是列表")
    result: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise CompanionConfigError("capabilities 每项必须是映射")
        capability_id = item.get("id")
        kind = item.get("kind")
        name = item.get("name")
        if not isinstance(capability_id, str) or not capability_id or len(capability_id) > 128:
            raise CompanionConfigError("capabilities.id 必须是非空短字符串")
        if capability_id in seen:
            raise CompanionConfigError(f"capabilities.id 重复：{capability_id!r}")
        if kind not in {"expression_toggle", "action", "clear_expressions", "idle"}:
            raise CompanionConfigError(f"capabilities.kind 不支持：{kind!r}")
        if not isinstance(name, str) or not name:
            raise CompanionConfigError(f"capabilities[{capability_id}].name 必须是非空字符串")
        if "file" in item and (not isinstance(item["file"], str) or not item["file"]):
            raise CompanionConfigError(f"capabilities[{capability_id}].file 非法")
        if kind in {"action", "idle"}:
            if not isinstance(item.get("group"), str) or not item["group"]:
                raise CompanionConfigError(f"capabilities[{capability_id}].group 缺失")
            if not isinstance(item.get("index"), int) or item["index"] < 0:
                raise CompanionConfigError(f"capabilities[{capability_id}].index 非法")
        seen.add(capability_id)
        result.append(dict(item))
    return result


def _build_profile(skin_id: str, raw: object) -> SkinProfile:
    """形象 id（目录名）+ manifest 原始映射 → SkinProfile（全键校验 + id 一致性校验）。"""
    if not isinstance(raw, dict):
        raise CompanionConfigError(
            f"形象 {skin_id!r} 的 manifest 必须是映射，实得 {raw.__class__.__name__}"
        )
    missing = [key for key in _REQUIRED_PROFILE_KEYS if key not in raw]
    if missing:
        raise CompanionConfigError(
            f"形象 {skin_id!r} 的 manifest 缺必填键: {missing}"
        )
    raw_id = raw["id"]
    if not isinstance(raw_id, str) or raw_id != skin_id:
        raise CompanionConfigError(
            f"manifest.id 与目录名不一致: 目录 {skin_id!r} != manifest.id "
            f"{raw_id!r}（目录名为权威）"
        )
    return SkinProfile(
        id=skin_id,
        display_name=str(raw["display_name"]),
        model_dir=str(raw["model_dir"]),
        model_entry=str(raw["model_entry"]),
        canvas=dict(raw["canvas"]) if isinstance(raw["canvas"], dict) else {},
        params=dict(raw["params"]) if isinstance(raw["params"], dict) else {},
        states=dict(raw["states"]) if isinstance(raw["states"], dict) else {},
        emotions=dict(raw["emotions"]) if isinstance(raw["emotions"], dict) else {},
        hit_areas=list(raw["hit_areas"]) if isinstance(raw["hit_areas"], list) else [],
        hidden_drawables=(
            [item for item in raw.get("hidden_drawables", [])
             if isinstance(item, str) and item]
            if isinstance(raw.get("hidden_drawables", []), list) else []
        ),
        source=dict(raw.get("source", {})) if isinstance(raw.get("source"), dict) else {},
        capabilities=_build_capabilities(raw.get("capabilities")),
        emotion_map=(
            dict(raw.get("emotion_map", {}))
            if isinstance(raw.get("emotion_map"), dict) else {}
        ),
        action_map=(
            dict(raw.get("action_map", {}))
            if isinstance(raw.get("action_map"), dict) else {}
        ),
    )


def _merge_overlay(base: dict, overlay: dict) -> dict:
    """覆盖层合并（叠加不是替换面）：enabled/active_skin 标量 local 在场才
    覆盖；lexicon 按族拼接去重（本机扩词不丢出厂词）；default_avatar 子块
    逐键合并（本机只改下载地址/开关时不丢出厂许可与来源信息）。"""
    merged = dict(base)
    for key in ("enabled", "active_skin"):
        if key in overlay:
            merged[key] = overlay[key]
    lex = {k: list(v) for k, v in (merged.get("lexicon") or {}).items()
           if isinstance(v, list)}
    for family, words in (overlay.get("lexicon") or {}).items():
        if not isinstance(words, list):
            continue
        seen = lex.get(family, [])
        lex[family] = seen + [w for w in words if w not in seen]
    merged["lexicon"] = lex
    base_default = merged.get("default_avatar")
    overlay_default = overlay.get("default_avatar")
    if isinstance(base_default, dict) and isinstance(overlay_default, dict):
        merged["default_avatar"] = {**base_default, **overlay_default}
    elif overlay_default is not None:
        merged["default_avatar"] = overlay_default
    return merged


def _read_yaml(path: Path) -> dict:
    """单文件读取（缺席 → 空映射；YAML 损坏 → CompanionConfigError）。"""
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CompanionConfigError(f"companion 配置读取失败: {path}：{exc}") from exc
    except yaml.YAMLError as exc:
        raise CompanionConfigError(
            f"companion 配置不是合法 YAML: {path}：{exc}"
        ) from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise CompanionConfigError(
            f"companion 配置必须是映射，实得 {raw.__class__.__name__}: {path}"
        )
    try:
        _config_version.ensure_supported(raw, path)  # 未来版本拒绝装载
    except _config_version.ConfigVersionError as exc:
        raise CompanionConfigError(str(exc)) from None
    return raw


def _resolve_paths(configs_dir: str | Path | None = None) -> tuple[Path, Path]:
    """装载定位：返回 (base 文件, 覆盖层文件)。显式 configs_dir 最优先；否则取
    config_sources.companion 的单点口径（环境变量指名 base 文件时，覆盖层取其
    同目录的 companion.local.yaml）。"""
    if configs_dir is not None:
        root = Path(configs_dir)
        return root / _TRACKED_NAME, root / _LOCAL_NAME
    # 单点选择口径（src/common/config_sources——启动预检/体检同源）
    src = _config_sources.companion(default_dir=_DEFAULT_CONFIG_DIR)
    return src.tracked, src.local


def _parse(raw: dict) -> dict:
    """合并产物 → 全量配置 dict（enabled/active_skin/lexicon/default_avatar；
    其他键被忽略）。default_avatar 保持原始子块，由 default_avatar.py 做字段
    校验（装载层不把可选下载能力变成 companion 的硬依赖）。"""
    active_skin = str(raw.get("active_skin") or "")
    lexicon_raw = raw.get("lexicon") or {}
    lexicon: dict[str, list[str]] = {}
    if isinstance(lexicon_raw, dict):
        for family, words in lexicon_raw.items():
            if isinstance(words, list):
                lexicon[str(family)] = [str(w) for w in words]
    default_avatar = raw.get("default_avatar")
    return {
        "enabled": bool(raw.get("enabled", False)),
        "active_skin": active_skin,
        "lexicon": lexicon,
        "default_avatar": default_avatar if isinstance(default_avatar, dict) else None,
    }


# ---------------------------------------------------------------- 装载

def load_companion(configs_dir: str | Path | None = None) -> dict:
    """companion 配置全量装载（装配层与自装配共用缝）：tracked 叠 local 覆盖层
    → {enabled, active_skin, lexicon}。active_skin 是当前选中的形象 id，装载期不
    校验它是否存在（形象的注册权威在 avatars/ 目录，由 avatar_store 判定）。
    配置非法 = CompanionConfigError(ValueError)（错误尽早暴露）；base 文件缺席
    = 空产物（出厂干净形态，不抛）。"""
    base_path, overlay_path = _resolve_paths(configs_dir)
    merged = _merge_overlay(_read_yaml(base_path), _read_yaml(overlay_path))
    return _parse(merged)
