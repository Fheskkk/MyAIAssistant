"""companion/avatar_import.py ——Live2D 形象 ZIP 导入/导出/删除。

我是：桌面形象设置的 ZIP 安全边界——只接受单一根（扁平根或单层包裹目录）
的 Live2D 模型目录，校验条目路径/条目类型/文件数/总量/压缩比后，先解压到
``avatars/`` 根下的隐藏临时目录，再复用 ``AvatarStore`` 既有 manifest 规则
（``avatar.json`` 全键 + ``model_entry`` + ``FileReferences`` 路径安全）复检，
最后原子发布为 ``avatars/<id>``。我不是：渲染运行时、不是通用资源导入器、
不写 PostgreSQL 或通用资产目录、不自动上传/合并其它后端资产。

安全纪律（全部失败路径都不留扫描可见的半成品）：
- ZIP 条目拒绝加密、符号链接、绝对路径、盘符、反斜杠、``..`` 逃逸、空名；
- 拒绝多顶层根/多 ``avatar.json``/多个根级 ``*.model3.json``（歧义）；
- ``MAX_FILES`` / ``MAX_TOTAL_BYTES`` / ``MAX_COMPRESSION_RATIO`` 三道限额
  （压缩比只在超过 ``COMPRESSION_RATIO_MIN_BYTES`` 时判定，避免小文本误杀）；
- 解压目标必须仍落在临时目录内；实际字节数不得超出声明值；
- 临时目录名以 ``.`` 开头，``AvatarStore`` 扫描天然忽略——失败/中断清理后
  列表不可见；发布用 ``os.replace`` 原子改名，永不覆盖既有目录。

导入永不写 ``active_skin``：旧形象保持生效，直到用户显式调用既有
``/companion/avatars/<id>/activate``。导出是「显式导出 → 显式导入」的唯一
跨后端复用路径（确定性顺序、跳过隐藏文件与符号链接）。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from loguru import logger

from src.companion.avatar_store import (
    AvatarEntry,
    AvatarError,
    AvatarManifestError,
    AvatarNotFoundError,
    AvatarStore,
    _AVATAR_ID_RE,
    _build_entry,
)

# ---------------------------------------------------------------- 限额

MAX_FILES = 500                              # 单个 ZIP 内最大文件条目数
MAX_TOTAL_BYTES = 200 * 1024 * 1024          # 解压后总字节上限（200MB）
MAX_COMPRESSION_RATIO = 100                  # 解压/压缩 总比上限
COMPRESSION_RATIO_MIN_BYTES = 1024 * 1024    # 小于此总量不判压缩比（防小文本误杀）
MAX_ARCHIVE_BYTES = MAX_TOTAL_BYTES          # 上传 ZIP 字节上限（压缩态）
_MAX_ENTRIES = MAX_FILES * 2 + 32            # 中央目录条目总闸（含目录条目）

_MANIFEST_NAME = "avatar.json"
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


# ---------------------------------------------------------------- 异常


class AvatarImportError(AvatarError):
    """ZIP 导入/导出/删除面基类异常（ValueError 子类，同 AvatarStore 约定）。"""


class AvatarArchiveError(AvatarImportError):
    """ZIP 结构/条目路径/条目类型/损坏/歧义（400 invalid_avatar_archive）。"""


class AvatarLimitError(AvatarImportError):
    """文件数/总大小/压缩比超限（400 invalid_avatar_archive）。"""


class AvatarDuplicateError(AvatarImportError):
    """目标 ``avatars/<id>`` 已存在（409 avatar_exists，永不覆盖）。"""


class AvatarInUseError(AvatarImportError):
    """当前活动形象不可删除（409 avatar_in_use）。"""


@dataclass(frozen=True)
class AvatarManifestPreset:
    """仅内置默认形象使用的 manifest 预设（用户手动上传不走此路径）。

    官方样例 ZIP 常含多个顶层目录且没有 ``avatar.json``；预设指定要导入的
    唯一顶层目录与模型入口，并在临时解压目录内生成 ``avatar.json``。结构校验
    与原子发布仍复用本模块既有规则；预设不放松用户上传的路径/限额/歧义校验。
    """

    archive_root: str                 # 要导入的单一顶层目录（如 hiyori_free）
    avatar_id: str                    # 发布目录名/形象 id
    display_name: str
    model_entry: str                  # 相对 archive_root 的 model3.json
    license: str = ""
    author: str = ""
    source_url: str = ""
    version: str = ""
    canvas: dict = field(default_factory=lambda: {"scale": 1.0, "x": 0, "y": 0})
    params: dict = field(default_factory=lambda: {
        "angle_x": "ParamAngleX",
        "angle_y": "ParamAngleY",
        "mouth_open": "ParamMouthOpenY",
    })
    states: dict = field(default_factory=lambda: {
        "idle": {"group": "Idle", "index": 0},
    })
    emotions: dict = field(default_factory=dict)
    hit_areas: list = field(default_factory=lambda: ["Body"])

    def manifest(self) -> dict:
        """已知元数据 → 完整 manifest（含可选许可/来源追加键）。"""
        payload = {
            "id": self.avatar_id,
            "display_name": self.display_name,
            "model_dir": self.avatar_id,
            "model_entry": self.model_entry,
            "canvas": dict(self.canvas),
            "params": dict(self.params),
            "states": dict(self.states),
            "emotions": dict(self.emotions),
            "hit_areas": list(self.hit_areas),
            "source": {
                "type": "live2d_sample",
                "archive_root": self.archive_root,
                "version": self.version,
            },
        }
        for key, value in (
            ("license", self.license),
            ("author", self.author),
            ("source_url", self.source_url),
        ):
            if value:
                payload[key] = value
        return payload


# ---------------------------------------------------------------- 条目校验


def _safe_member_path(name: str) -> PurePosixPath:
    """ZIP 条目名 → 规范化相对路径（拒绝逃逸/绝对/盘符/反斜杠/空名）。"""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise AvatarArchiveError("ZIP 条目名为空或含空字节")
    if "\\" in name:
        raise AvatarArchiveError(f"ZIP 条目不得含反斜杠：{name!r}")
    if name.startswith("/"):
        raise AvatarArchiveError(f"ZIP 条目不得为绝对路径：{name!r}")
    if _DRIVE_RE.match(name):
        raise AvatarArchiveError(f"ZIP 条目不得含盘符：{name!r}")
    path = PurePosixPath(name)
    if path.is_absolute():
        raise AvatarArchiveError(f"ZIP 条目不得为绝对路径：{name!r}")
    parts = tuple(part for part in path.parts if part not in ("", "."))
    if not parts:
        raise AvatarArchiveError(f"ZIP 条目名无效：{name!r}")
    if any(part == ".." for part in parts):
        raise AvatarArchiveError(f"ZIP 条目不得逃逸目录：{name!r}")
    return PurePosixPath(*parts)


def _is_encrypted(info: zipfile.ZipInfo) -> bool:
    return bool(info.flag_bits & 0x1)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000


def _inspect_archive(archive: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    """校验条目类型并返回文件条目（目录条目只做路径校验）。"""
    infos = archive.infolist()
    if not infos:
        raise AvatarArchiveError("ZIP 为空")
    if len(infos) > _MAX_ENTRIES:
        raise AvatarLimitError(f"ZIP 条目数超过上限 {_MAX_ENTRIES}")
    files: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    for info in infos:
        path = _safe_member_path(info.filename)
        if _is_encrypted(info):
            raise AvatarArchiveError(f"ZIP 不支持加密条目：{info.filename!r}")
        if _is_symlink(info):
            raise AvatarArchiveError(f"ZIP 不支持符号链接条目：{info.filename!r}")
        if not info.is_dir():
            files.append((info, path))
    if not files:
        raise AvatarArchiveError("ZIP 不含任何文件")
    if len(files) > MAX_FILES:
        raise AvatarLimitError(f"ZIP 文件数超过上限 {MAX_FILES}")
    return files


def _determine_prefix(paths: list[PurePosixPath]) -> str:
    """单一根判定：扁平模型根（avatar.json 或唯一/根级 VTS 配置）或单层包裹目录。"""
    root_manifest = any(len(path.parts) == 1 and path.name == _MANIFEST_NAME
                        for path in paths)
    root_vts = any(len(path.parts) == 1 and path.name.endswith(".vtube.json")
                   for path in paths)
    if root_manifest or root_vts:
        nested = [path for path in paths
                  if path.name == _MANIFEST_NAME and len(path.parts) > 1]
        if nested:
            raise AvatarArchiveError(
                f"ZIP 含多个 avatar.json（歧义）：{nested[0].as_posix()!r}"
            )
        return ""

    firsts = {path.parts[0] for path in paths}
    if len(firsts) != 1:
        sample = sorted(firsts)[:3]
        raise AvatarArchiveError(
            f"ZIP 含多个顶层根/条目（歧义）：{sample}（只接受单一模型目录）"
        )
    prefix = firsts.pop()
    expected = (prefix, _MANIFEST_NAME)
    has_vts = any(
        len(path.parts) == 2 and path.parts[0] == prefix
        and path.name.endswith(".vtube.json")
        for path in paths
    )
    if not any(path.parts == expected for path in paths) and not has_vts:
        raise AvatarArchiveError(
            f"ZIP 中缺少 {prefix}/{_MANIFEST_NAME} 或 .vtube.json（无形象配置）"
        )
    nested = [path for path in paths
              if path.name == _MANIFEST_NAME and path.parts != expected]
    if nested:
        raise AvatarArchiveError(
            f"ZIP 含多个 avatar.json（歧义）：{nested[0].as_posix()!r}"
        )
    return prefix


def _strip_prefix(path: PurePosixPath, prefix: str) -> PurePosixPath:
    if not prefix:
        return path
    parts = path.parts
    if not parts or parts[0] != prefix:
        raise AvatarArchiveError(f"ZIP 条目不在统一根内：{path.as_posix()!r}")
    rest = parts[1:]
    if not rest:
        raise AvatarArchiveError(f"ZIP 条目为根目录本身：{path.as_posix()!r}")
    return PurePosixPath(*rest)


def _preset_files(
    files: list[tuple[zipfile.ZipInfo, PurePosixPath]],
    preset: AvatarManifestPreset,
) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    """只取预设的单一顶层目录（官方样例包可能同时含 pro/free 两个根）。

    其他顶层目录整体忽略；条目仍先经 ``_safe_member_path``（调用方已完成），
    取出的相对路径仍接受后续限额与 manifest/引用规则复检。
    """
    root = _safe_member_path(preset.archive_root)
    if len(root.parts) != 1:
        raise AvatarArchiveError(
            f"预设 archive_root 必须是单一目录名：{preset.archive_root!r}"
        )
    root_name = root.parts[0]
    selected: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    for info, path in files:
        parts = path.parts
        if not parts or parts[0] != root_name or len(parts) < 2:
            continue
        selected.append((info, PurePosixPath(*parts[1:])))
    if not selected:
        raise AvatarArchiveError(
            f"ZIP 中缺少预设模型目录：{preset.archive_root!r}"
        )
    return selected


def _check_limits(files: list[tuple[zipfile.ZipInfo, PurePosixPath]]) -> None:
    total_declared = sum(info.file_size for info, _rel in files)
    total_compressed = sum(info.compress_size for info, _rel in files)
    if total_declared > MAX_TOTAL_BYTES:
        raise AvatarLimitError(
            f"ZIP 解压总大小 {total_declared} 超过上限 {MAX_TOTAL_BYTES}"
        )
    if (
        total_declared >= COMPRESSION_RATIO_MIN_BYTES
        and total_declared > max(total_compressed, 1) * MAX_COMPRESSION_RATIO
    ):
        raise AvatarLimitError(
            f"ZIP 压缩比异常（解压 {total_declared} / 压缩 {total_compressed}"
            f" 超过 {MAX_COMPRESSION_RATIO}×）"
        )


def _check_model_entry_ambiguity(
    files: list[tuple[zipfile.ZipInfo, PurePosixPath]]
) -> None:
    """根级多个 ``*.model3.json`` = 模型入口歧义（manifest 也无法消歧）。"""
    candidates = [
        rel for _info, rel in files
        if len(rel.parts) == 1 and rel.name.endswith(".model3.json")
    ]
    if len(candidates) > 1:
        raise AvatarArchiveError(
            "ZIP 根级含多个模型入口（歧义）："
            + ", ".join(sorted(rel.as_posix() for rel in candidates))
        )


def _extract(
    archive: zipfile.ZipFile,
    files: list[tuple[zipfile.ZipInfo, PurePosixPath]],
    destination: Path,
) -> None:
    """流式解压：目标必须留在临时目录内；实际字节数不得超出声明值。"""
    total = 0
    base = destination.resolve()
    for info, rel in files:
        target = destination.joinpath(*rel.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.resolve().is_relative_to(base):
            raise AvatarArchiveError(f"ZIP 条目逃逸解压目录：{info.filename!r}")
        written = 0
        try:
            with archive.open(info) as source, open(target, "xb") as sink:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    total += len(chunk)
                    if written > info.file_size:
                        raise AvatarArchiveError(
                            f"ZIP 条目实际大小超出声明：{info.filename!r}"
                        )
                    if total > MAX_TOTAL_BYTES:
                        raise AvatarLimitError(
                            f"ZIP 解压总大小超过上限 {MAX_TOTAL_BYTES}"
                        )
                    sink.write(chunk)
        except AvatarError:
            raise
        except (zipfile.BadZipFile, RuntimeError, EOFError, NotImplementedError) as exc:
            raise AvatarArchiveError(f"ZIP 解压失败：{info.filename!r}：{exc}") from None
        if written != info.file_size:
            raise AvatarArchiveError(
                f"ZIP 条目实际大小与声明不一致：{info.filename!r}"
            )


def _read_manifest(candidate: Path) -> dict:
    path = candidate / _MANIFEST_NAME
    if not path.is_file():
        raise AvatarArchiveError(f"ZIP 中缺少 {_MANIFEST_NAME}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AvatarArchiveError(f"{_MANIFEST_NAME} 读取失败：{exc}") from None
    except json.JSONDecodeError as exc:
        raise AvatarArchiveError(f"{_MANIFEST_NAME} 不是合法 JSON：{exc}") from None
    if not isinstance(raw, dict):
        raise AvatarArchiveError(f"{_MANIFEST_NAME} 必须是 JSON 映射")
    return raw


def _publish_directory(source: Path, target: Path) -> None:
    """原子发布（先判重复，再 os.replace；永不覆盖既有目录）。"""
    if os.path.lexists(target):
        raise AvatarDuplicateError(f"形象已存在：{target.name!r}")
    os.replace(source, target)


def _apply_capability_scan(directory: Path, raw: dict) -> bool:
    """扫描模型文件并只在 ``capabilities`` 缺席时补写（作者手写优先，不覆盖）。

    返回是否补写了清单。扫描失败只记日志，不影响导入（能力清单是增强面）。
    """
    if "capabilities" in raw:
        return False
    model_entry = raw.get("model_entry")
    if not isinstance(model_entry, str) or not model_entry:
        return False
    from src.companion import capabilities as _capabilities

    try:
        result = _capabilities.scan_live2d(directory / model_entry, directory)
    except Exception as exc:  # noqa: BLE001 — 扫描故障不阻塞导入
        logger.warning("形象能力清单扫描失败（导入继续，仅缺清单）：{!r}", exc)
        return False
    if not result.capabilities:
        return False
    raw["capabilities"] = result.capabilities
    source = raw.get("source")
    source = dict(source) if isinstance(source, dict) else {}
    source["scan"] = _capabilities.scan_marker(
        result, scanned_at=datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    raw["source"] = source
    return True


# ---------------------------------------------------------------- 导入


def import_avatar_zip(
    store: AvatarStore,
    data: bytes,
    *,
    preset: AvatarManifestPreset | None = None,
) -> AvatarEntry:
    """安全导入 ZIP → 发布 ``avatars/<id>``，返回新 AvatarEntry（不激活）。

    ``preset`` 只供内置默认形象使用：从官方多根样例包中选定单一顶层目录，
    并在临时目录生成 ``avatar.json``；用户手动上传（preset=None）仍走原有的
    单根/自带 manifest/VTS 严格规则，行为逐字节不变。
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise AvatarArchiveError("ZIP 内容为空")
    payload = bytes(data)
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise AvatarLimitError(f"ZIP 体积超过上限 {MAX_ARCHIVE_BYTES}")

    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except (zipfile.BadZipFile, OSError) as exc:
        raise AvatarArchiveError(f"不是合法 ZIP：{exc}") from None

    with archive:
        files = _inspect_archive(archive)
        if preset is not None:
            resolved = _preset_files(files, preset)
        else:
            prefix = _determine_prefix([path for _info, path in files])
            resolved = [(info, _strip_prefix(path, prefix)) for info, path in files]
        _check_limits(resolved)
        _check_model_entry_ambiguity(resolved)

        root = Path(store.root)
        root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".import-", dir=str(root)))
        try:
            candidate = staging / "extract"
            candidate.mkdir(mode=0o700)
            _extract(archive, resolved, candidate)

            if preset is not None:
                manifest_path = candidate / _MANIFEST_NAME
                if manifest_path.is_file():
                    raw = {**_read_manifest(candidate), **preset.manifest()}
                else:
                    raw = preset.manifest()
                # 预设路径：生成后立即扫描模型文件并写入能力清单（AI 按名字调用）
                _apply_capability_scan(candidate, raw)
                manifest_path.write_text(
                    json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            elif not (candidate / _MANIFEST_NAME).is_file():
                from src.companion.vts_import import (
                    build_vts_manifest,
                    find_vts_config,
                    write_generated_manifest,
                )

                vts_path = find_vts_config(candidate)
                if vts_path is None:
                    raise AvatarArchiveError("ZIP 中缺少 avatar.json 或 .vtube.json")
                raw, runtime_doc = build_vts_manifest(candidate, vts_path)
                write_generated_manifest(candidate, raw, runtime_doc)
            else:
                raw = _read_manifest(candidate)
                if _apply_capability_scan(candidate, raw):
                    # 作者手写清单优先；只在缺席时补写（导入行为对老包零变化）
                    (candidate / _MANIFEST_NAME).write_text(
                        json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
            avatar_id = raw.get("id")
            if not isinstance(avatar_id, str) or not _AVATAR_ID_RE.fullmatch(avatar_id):
                raise AvatarManifestError(f"manifest.id 不安全：{avatar_id!r}")
            target = root / avatar_id
            if os.path.lexists(target):
                raise AvatarDuplicateError(f"形象已存在：{avatar_id!r}")

            staged = staging / avatar_id
            os.replace(candidate, staged)
            _build_entry(staged, raw)  # AvatarStore 既有 manifest/引用/路径规则
            _publish_directory(staged, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    entry = store.get(avatar_id)
    if entry is None:
        raise AvatarImportError(f"导入后未能在注册表中找到形象：{avatar_id!r}")
    return entry


# ---------------------------------------------------------------- 导出


def export_avatar_zip(store: AvatarStore, avatar_id: str) -> tuple[str, bytes]:
    """导出完整形象目录（确定性顺序、跳过隐藏文件/符号链接）→ (文件名, ZIP)。"""
    entry = store.get(avatar_id)
    if entry is None:
        raise AvatarNotFoundError(f"形象未注册：{avatar_id!r}")
    directory = entry.directory
    if not directory.is_dir():
        raise AvatarNotFoundError(f"形象目录不存在：{avatar_id!r}")
    base = directory.resolve()

    files: list[tuple[str, Path]] = []
    for path in directory.rglob("*"):
        try:
            relative = path.relative_to(directory)
        except ValueError:  # pragma: no cover - rglob 理论内
            continue
        if any(part.startswith(".") for part in relative.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(base):
            continue
        files.append((relative.as_posix(), path))
    files.sort(key=lambda item: item[0])

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for arcname, path in files:
            info = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())
    return f"{avatar_id}.zip", buffer.getvalue()


# ---------------------------------------------------------------- 删除


def delete_avatar(store: AvatarStore, avatar_id: str) -> None:
    """删除非活动形象目录（活动 id = 409；目录必在根内；原子改名后清理）。"""
    if not isinstance(avatar_id, str) or not _AVATAR_ID_RE.fullmatch(avatar_id):
        raise AvatarNotFoundError(f"形象未注册：{avatar_id!r}")
    entry = store.get(avatar_id)
    if entry is None:
        raise AvatarNotFoundError(f"形象未注册：{avatar_id!r}")
    if store.active_id() == avatar_id:
        raise AvatarInUseError(
            "这个形象正在使用，请先切换到其他形象或关闭虚拟形象后再删除"
        )

    directory = entry.directory
    root = Path(store.root).resolve()
    if directory.is_symlink() or directory.resolve().parent != root:
        raise AvatarNotFoundError(f"形象目录不在注册根内：{avatar_id!r}")

    trash = Path(store.root) / f".trash-{uuid4().hex}"
    os.replace(directory, trash)
    shutil.rmtree(trash, ignore_errors=True)
