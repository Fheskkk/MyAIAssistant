"""companion/avatar_store.py ——目录型 Live2D 形象注册表。

我是：``avatars/<avatar_id>/avatar.json`` 目录注册权威的扫描/校验/切换面——
每个目录即一个形象，manifest 复用 ``skins.SkinProfile`` 全键语义；扫描结果
产出与既有 descriptor 同形的预览描述符（附受控 model_url）。我不是：渲染
运行时、不是 ZIP 导入、不写 PostgreSQL 或通用资产目录。

目录权威：
- 目录名 = 形象 id（安全正则），``avatar.json`` 的 id 必须与目录名一致；
- 完整 manifest 复用 SkinProfile 校验（id/display_name/model_entry/canvas/
  params/states/emotions/hit_areas；model_dir 在目录形态可省略，缺省 = 目录名）；
- ``model_entry`` 必须是目录内真实文件，且其 JSON ``FileReferences`` 引用的
  模型文件必须存在；绝对路径、``..`` 逃逸、远程 URL 一律拒绝；
- 同一 id 出现在多个目录（含符号链接别名）→ 重复 id 拒绝；
- 坏目录在列表中忽略并记 warning，按 id 取用/切换时抛 ``AvatarManifestError``；
- 没有对应目录的 id 视为未注册：不进列表，按 id 取用/切换时抛
  ``AvatarNotFoundError``。

切换语义：只有 manifest 完整时才写 ``active_skin`` 到本机覆盖层
``companion.local.yaml``（``common/config_io.atomic`` 原子落盘）；写入失败或
目标非法时旧文件逐字节不动，旧形象继续生效。目录注册表永不写入配置——
配置只保存「当前选中的 id」，重启后由新实例按目录重新扫描恢复。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import yaml
from loguru import logger

from src.common import config_io as _config_io
from src.companion import skins as _skins

_MANIFEST_NAME = "avatar.json"
# 目录名/id 安全面：字母数字开头，仅字母数字/下划线/连字符（拒绝 . / .. / 空白）
_AVATAR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# 远程/协议引用（http://、file://、C:\ 不作为协议面但由反斜杠闸拒绝）
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# model3.json FileReferences 中承载文件路径的键（其余键如 Name/Id 不算引用）
_REF_KEYS = frozenset(
    {"File", "Moc", "Textures", "Physics", "Pose", "DisplayInfo", "UserData", "Sound"}
)


class AvatarError(ValueError):
    """形象注册表基类异常（ValueError 子类——装载/切换期拒绝形态）。"""


class AvatarManifestError(AvatarError):
    """manifest 结构/引用/路径/重复 id/映射不一致（坏目录，拒绝取用）。"""


class AvatarNotFoundError(AvatarError):
    """形象 id 未注册（没有对应的形象目录）。"""


class AvatarSwitchError(AvatarError):
    """切换写盘失败（旧配置与旧形象保持不动）。"""


@dataclass(frozen=True)
class AvatarEntry:
    """扫描产物：profile + 物理目录 + 原始 manifest。"""

    profile: _skins.SkinProfile
    directory: Path
    manifest: dict

    @property
    def id(self) -> str:
        return self.profile.id

    def descriptor(self, model_url: str) -> dict:
        """转换为既有 descriptor 全键形状（model_url 为受控投递面）。"""
        data = asdict(self.profile)
        data["model_url"] = model_url
        return data


def _iter_file_refs(node: object, key: str | None = None):
    """递归收集 FileReferences 内的文件路径字符串（只认承载路径的键）。"""
    if isinstance(node, str):
        if key in _REF_KEYS:
            yield node
    elif isinstance(node, list):
        for item in node:
            yield from _iter_file_refs(item, key)
    elif isinstance(node, dict):
        for child_key, value in node.items():
            yield from _iter_file_refs(value, str(child_key))


def _safe_relative(
    base: Path,
    value: object,
    *,
    kind: str,
    root: Path | None = None,
    allow_parent: bool = False,
) -> Path:
    """相对路径解析（拒绝绝对路径/协议/反斜杠/空串）。

    默认要求目标位于 ``base`` 内。``root`` 用于 ``runtime/model3.json`` 等
    子目录生成配置：允许 ``../``，但解析后的真实目标仍必须位于整个形象目录内。
    """
    if not isinstance(value, str) or not value.strip():
        raise AvatarManifestError(f"{kind} 必须是非空相对路径，实得 {value!r}")
    text = value.strip()
    if text != value:
        raise AvatarManifestError(f"{kind} 不得含首尾空白：{value!r}")
    if "\\" in text or "\x00" in text:
        raise AvatarManifestError(f"{kind} 不得含反斜杠/空字节：{value!r}")
    if _SCHEME_RE.match(text):
        raise AvatarManifestError(f"{kind} 不得为远程/协议路径：{value!r}")
    relative = PurePosixPath(text)
    if relative.is_absolute() or (not allow_parent and any(part == ".." for part in relative.parts)):
        raise AvatarManifestError(f"{kind} 不得绝对或逃逸目录：{value!r}")
    base_resolved = base.resolve()
    target = (base_resolved / text).resolve()
    boundary = root.resolve() if root is not None else base_resolved
    if not target.is_relative_to(boundary):
        raise AvatarManifestError(f"{kind} 逃逸形象目录：{value!r}")
    return target


def _read_manifest(directory: Path) -> dict:
    path = directory / _MANIFEST_NAME
    if not path.is_file():
        raise AvatarManifestError(f"{directory.name}: {_MANIFEST_NAME} 缺席")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AvatarManifestError(f"{directory.name}: manifest 读取失败：{exc}") from None
    except json.JSONDecodeError as exc:
        raise AvatarManifestError(f"{directory.name}: manifest 不是合法 JSON：{exc}") from None
    if not isinstance(raw, dict):
        raise AvatarManifestError(
            f"{directory.name}: manifest 必须是映射，实得 {raw.__class__.__name__}"
        )
    return raw


def _scan_capabilities(model_entry: Path, directory: Path) -> list[dict]:
    """加载期能力补扫（只读、不写盘）：manifest 未自带 capabilities 时给 descriptor
    一份内存清单；扫描失败按无能力处理——不阻塞形象加载（形象是增强面）。"""
    try:
        # 局部导入：capabilities → avatar_store 是单向依赖，此处反向调用点延迟加载
        from src.companion import capabilities as _capabilities

        result = _capabilities.scan_live2d(model_entry, directory)
        return list(result.capabilities)
    except Exception as exc:  # noqa: BLE001 — 扫描故障不阻塞加载
        logger.warning(
            "形象 {} 能力清单补扫失败（按无能力处理，不阻塞加载）：{!r}",
            directory.name, exc,
        )
        return []


def _build_entry(directory: Path, raw: dict) -> AvatarEntry:
    """manifest → AvatarEntry（全键校验 + 目录名/模型入口/引用校验）。"""
    raw_id = raw.get("id")
    if not isinstance(raw_id, str) or raw_id != directory.name:
        raise AvatarManifestError(
            f"目录名与 manifest.id 不一致：目录 {directory.name!r} != id {raw_id!r}"
            f"（目录名是注册权威）"
        )
    payload = dict(raw)
    payload.setdefault("model_dir", directory.name)  # 目录形态可省略 model_dir
    try:
        profile = _skins._build_profile(directory.name, payload)
    except _skins.CompanionConfigError as exc:
        raise AvatarManifestError(str(exc)) from None

    entry_path = _safe_relative(directory, profile.model_entry, kind="model_entry")
    if not entry_path.is_file():
        raise AvatarManifestError(
            f"{directory.name}: model_entry 不存在：{profile.model_entry!r}"
        )
    try:
        model_doc = json.loads(entry_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AvatarManifestError(f"{directory.name}: model_entry 读取失败：{exc}") from None
    except json.JSONDecodeError as exc:
        raise AvatarManifestError(f"{directory.name}: model_entry 不是合法 JSON：{exc}") from None
    if not isinstance(model_doc, dict):
        raise AvatarManifestError(f"{directory.name}: model_entry 必须是 JSON 映射")

    refs = model_doc.get("FileReferences")
    if refs is not None and not isinstance(refs, dict):
        raise AvatarManifestError(f"{directory.name}: FileReferences 必须是映射")
    # Live2D model3.json 的引用相对入口文件所在目录；仍须落在形象目录内。
    ref_base = entry_path.parent
    allow_parent = raw.get("source", {}).get("type") == "vts" if isinstance(raw.get("source"), dict) else False
    for reference in _iter_file_refs(refs):
        target = _safe_relative(
            ref_base, reference, kind="模型引用", root=directory, allow_parent=allow_parent
        )
        if not target.is_file():
            raise AvatarManifestError(
                f"{directory.name}: 模型引用文件不存在：{reference!r}"
            )
    if not profile.capabilities:
        # 老 manifest 没有能力清单：内存补扫给 descriptor（不写盘——GET 无写副作用）
        scanned = _scan_capabilities(entry_path, directory)
        if scanned:
            profile = replace(profile, capabilities=scanned)
    return AvatarEntry(profile=profile, directory=directory, manifest=raw)


class AvatarStore:
    """``avatars/`` 根目录的扫描/切换服务（扫描只读；切换只写 active_skin）。"""

    def __init__(self, root, configs_dir=None) -> None:
        self.root = Path(root)
        self._configs_dir = Path(configs_dir) if configs_dir is not None else None

    # ------------------------------------------------------------- 配置面

    def _config(self) -> dict:
        """companion 合并配置（坏档 = 空映射降级，按未选中形象处理）。"""
        try:
            return _skins.load_companion(self._configs_dir)
        except _skins.CompanionConfigError as exc:
            logger.warning("companion 配置装载失败（按未选中形象处理）：{!r}", exc)
            return {}

    def _config_paths(self) -> tuple[Path, Path]:
        return _skins._resolve_paths(self._configs_dir)

    def active_id(self) -> str:
        value = self._config().get("active_skin") or ""
        return value if isinstance(value, str) else ""

    # ------------------------------------------------------------- 扫描面

    def _scan(self) -> tuple[dict[str, AvatarEntry], dict[str, AvatarError]]:
        entries: dict[str, AvatarEntry] = {}
        errors: dict[str, AvatarError] = {}
        directories: list[Path] = []
        if self.root.is_dir():
            directories = sorted(
                (path for path in self.root.iterdir()
                 if path.is_dir() and not path.name.startswith(".")),
                key=lambda path: path.name,
            )

        parsed: list[tuple[Path, dict]] = []
        for directory in directories:
            if not _AVATAR_ID_RE.fullmatch(directory.name):
                errors[directory.name] = AvatarManifestError(
                    f"形象目录名不安全：{directory.name!r}"
                )
                continue
            try:
                parsed.append((directory, _read_manifest(directory)))
            except AvatarManifestError as exc:
                errors[directory.name] = exc

        # 重复 id 先判（含符号链接别名指向同一 manifest）：两侧都拒绝，避免歧义
        counts = Counter(
            raw.get("id") for _directory, raw in parsed if isinstance(raw.get("id"), str)
        )
        for directory, raw in parsed:
            manifest_id = raw.get("id")
            if isinstance(manifest_id, str) and counts[manifest_id] > 1:
                errors[directory.name] = AvatarManifestError(
                    f"重复形象 id：{manifest_id!r}（目录 {directory.name!r}）"
                )

        for directory, raw in parsed:
            if directory.name in errors:
                continue
            try:
                entry = _build_entry(directory, raw)
            except AvatarManifestError as exc:
                errors[directory.name] = exc
                continue
            entries[entry.id] = entry

        for directory_name, error in errors.items():
            logger.warning("avatar 目录无效（已忽略）：{}：{}", directory_name, error)
        return entries, errors

    def scan(self) -> list[AvatarEntry]:
        """有效形象列表（按 id 排序；坏目录忽略并记 warning）。"""
        entries, _errors = self._scan()
        return [entries[key] for key in sorted(entries)]

    def get(self, avatar_id: str) -> AvatarEntry | None:
        """按 id 取形象：未知 → None；坏目录 → AvatarManifestError。"""
        if not isinstance(avatar_id, str) or not _AVATAR_ID_RE.fullmatch(avatar_id):
            return None
        entries, errors = self._scan()
        if avatar_id in entries:
            return entries[avatar_id]
        if avatar_id in errors:
            raise errors[avatar_id]
        return None

    # ------------------------------------------------------------- 描述符

    def model_url(self, entry: AvatarEntry) -> str:
        """受控投递面：形象文件走后端文件路由 ``/companion/avatars/<id>/files/``。"""
        return f"/companion/avatars/{entry.id}/files/"

    def _portrait_relative(self, entry: AvatarEntry) -> str:
        """Return a safe relative portrait reference; absent means no override.

        The optional ``avatar`` manifest key is explicit. VTS imports also expose
        their source model's same-stem PNG, which is commonly the original
        character portrait. Any unsafe/missing candidate simply disables the
        enhancement; it must not make an otherwise valid model unavailable.
        """
        candidates: list[object] = [entry.manifest.get("avatar")]
        source = entry.manifest.get("source")
        if isinstance(source, dict) and source.get("type") == "vts":
            model = source.get("model")
            if isinstance(model, str) and model.lower().endswith(".model3.json"):
                candidates.append(model[: -len(".model3.json")] + ".png")
        for candidate in candidates:
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            try:
                target = _safe_relative(
                    entry.directory, candidate, kind="头像", root=entry.directory
                )
                if (target.suffix.lower() == ".png" and target.is_file()
                        and not target.is_symlink()):
                    return target.relative_to(entry.directory.resolve()).as_posix()
            except (AvatarManifestError, OSError, ValueError):
                continue
        return ""

    def descriptor(self, avatar_id: str) -> dict:
        entry = self.get(avatar_id)
        if entry is None:
            raise AvatarNotFoundError(f"形象未注册：{avatar_id!r}")
        descriptor = entry.descriptor(self.model_url(entry))
        portrait = self._portrait_relative(entry)
        if portrait:
            descriptor["avatar_url"] = self.model_url(entry) + quote(portrait, safe="/")
        return descriptor

    # ------------------------------------------------------------- 文件面

    def resolve_file(self, avatar_id: str, relative: str) -> Path:
        """受控静态文件解析：仅在形象目录内，目录外/不存在一律拒绝。"""
        entry = self.get(avatar_id)
        if entry is None:
            raise AvatarNotFoundError(f"形象未注册：{avatar_id!r}")
        target = _safe_relative(entry.directory, relative, kind="模型文件")
        if not target.is_file():
            raise AvatarNotFoundError(f"模型文件不存在：{relative!r}")
        return target

    # ------------------------------------------------------------- 切换面

    def set_active(self, avatar_id: str) -> AvatarEntry:
        """校验完整 manifest 后把 active_skin 原子写入本机覆盖层。

        任何校验/写盘失败都在写前或原子替换前抛出——旧文件与旧形象保持不动。
        """
        entry = self.get(avatar_id)
        if entry is None:
            raise AvatarNotFoundError(f"形象未注册：{avatar_id!r}")

        _base, local = self._config_paths()
        try:
            doc: dict = {}
            if local.is_file():
                raw = yaml.safe_load(local.read_text(encoding="utf-8"))
                if raw is None:
                    doc = {}
                elif isinstance(raw, dict):
                    doc = dict(raw)
                else:
                    raise AvatarSwitchError(
                        f"覆盖层不是映射：{local}（拒绝覆盖写）"
                    )
            doc["active_skin"] = avatar_id
            doc.setdefault("enabled", True)
            _config_io.write_yaml_doc(local, doc)
        except AvatarError:
            raise
        except Exception as exc:  # noqa: BLE001 — 切换失败统一具名异常
            raise AvatarSwitchError(f"形象切换写盘失败：{exc}") from exc
        return entry

    def clear_active(self) -> None:
        """关闭当前形象：把 active_skin 原子清空（目录与其它配置保持不动）。

        与 set_active 同一覆盖层写面；失败抛出 AvatarSwitchError，旧文件不变。
        """
        _base, local = self._config_paths()
        try:
            doc: dict = {}
            if local.is_file():
                raw = yaml.safe_load(local.read_text(encoding="utf-8"))
                if raw is None:
                    doc = {}
                elif isinstance(raw, dict):
                    doc = dict(raw)
                else:
                    raise AvatarSwitchError(
                        f"覆盖层不是映射：{local}（拒绝覆盖写）"
                    )
            doc["active_skin"] = ""
            _config_io.write_yaml_doc(local, doc)
        except AvatarError:
            raise
        except Exception as exc:  # noqa: BLE001 — 关闭失败统一具名异常
            raise AvatarSwitchError(f"关闭形象写盘失败：{exc}") from exc
