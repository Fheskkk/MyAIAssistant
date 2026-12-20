"""assets.py —— 本地文件资产的唯一读写面。

正式文件位于 ``data/assets/<category>/<id 前两位>/<次两位>/<ast_id>.<ext>``。
目录就是资产权威。事件 payload 和 ``GET /assets/{ast_id}`` 都用 ``ast_`` ID
引用资产；原始文件名只属于知识文档元数据，不参与物理路径。

新写入先写同文件系统的 ``incoming/*.part``，flush/fsync 后原子重命名。删除只把
正式文件移入 ``trash/``，不直接销毁用户数据；对账只报告，不删除文件。
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from pathlib import Path, PurePosixPath

from loguru import logger


# ast_id 形态闸（冻结正则；形态即契约）
_AST_ID_RE = re.compile(r"^ast_[0-9a-f]{32}$")
# ext 白名单（字母数字，防路径注入）
_EXT_RE = re.compile(r"^[0-9a-zA-Z]+$")

_ASSETS_DIR_NAME = "assets"
_CATEGORIES = ("image", "audio", "document", "other")
_IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "bmp", "svg"}
_AUDIO_EXTS = {"mp3", "wav", "ogg", "opus", "m4a", "flac", "aac", "webm"}
_DOCUMENT_EXTS = {"txt", "md", "markdown", "pdf", "json", "csv", "yaml", "yml"}
_RELATIVE_PATH_RE = re.compile(
    r"^(image|audio|document|other)/([0-9a-f]{2})/([0-9a-f]{2})/"
    r"(ast_[0-9a-f]{32})\.([0-9A-Za-z]+)$"
)


class AssetConflict(RuntimeError):
    """同一资产 ID 已存在不同内容或扩展名。"""


def asset_category(ext: str, source: str | None = None) -> str:
    """按实际扩展名分类；明确的语音/图片来源优先，避免容器格式误分。"""
    extension = str(ext or "").lower()
    origin = str(source or "").lower()
    if origin in {"speech", "audio", "recording"} or extension in _AUDIO_EXTS:
        return "audio"
    if origin in {"image_upload", "knowledge_image", "image_gen", "screen_capture"} \
            or extension in _IMAGE_EXTS:
        return "image"
    if extension in _DOCUMENT_EXTS:
        return "document"
    return "other"


def normalize_asset_relative_path(value: str) -> str:
    """校验资产相对路径（category/xx/yy/ast_id.ext），并要求分片与 ast_id 一致。"""
    text = str(value or "")
    if "\\" in text or "\x00" in text or text.startswith("/"):
        raise ValueError("非法资产相对路径")
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise ValueError("非法资产相对路径")
    match = _RELATIVE_PATH_RE.fullmatch(text)
    if match is None:
        raise ValueError("资产相对路径不符合 category/xx/yy/ast_id.ext")
    asset_id = match.group(4)
    identity = asset_id.removeprefix("ast_")
    if match.group(2) != identity[:2] or match.group(3) != identity[2:4]:
        raise ValueError("资产路径分片与 ast_id 不一致")
    return text


def asset_relative_path(ast_id: str, ext: str, *, source: str = "upload") -> str:
    if not _AST_ID_RE.fullmatch(str(ast_id or "")):
        raise ValueError(f"非法 asset_id: {ast_id!r}")
    if not isinstance(ext, str) or not _EXT_RE.fullmatch(ext):
        raise ValueError(f"asset ext 必须是非空字母数字：{ext!r}")
    identity = ast_id.removeprefix("ast_")
    category = asset_category(ext, source)
    return f"{category}/{identity[:2]}/{identity[2:4]}/{ast_id}.{ext.lower()}"


def _path_without_symlink(root: Path, path: Path) -> Path | None:
    """确认 root 到 path 的每一级都不是符号链接，且解析后仍在 root 内。"""
    try:
        root_stat = root.stat()
        current = path
        while current != root.parent:
            stat = current.lstat()
            import stat as stat_module

            if stat_module.S_ISLNK(stat.st_mode):
                return None
            if current == root:
                break
            current = current.parent
        if root.stat().st_ino != root_stat.st_ino:
            return None
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        return None
    return path


class AssetStore:
    """目录资产存储；``root`` 是数据根，资产目录是 ``root/assets``。"""

    backend = "filesystem"

    def __init__(self, root: Path, *, source: str = "upload") -> None:
        self.root = Path(root)
        self.assets_root = self.root / _ASSETS_DIR_NAME
        self.incoming = self.assets_root / "incoming"
        self.trash = self.assets_root / "trash"
        self.source = source

    # ------------------------------------------------------------------ 定位
    def _category_directory(self, category: str, identity: str) -> Path:
        return self.assets_root / category / identity[:2] / identity[2:4]

    def _find_in_categories(self, ast_id: str) -> Path | None:
        identity = ast_id.removeprefix("ast_")
        for category in _CATEGORIES:
            directory = self._category_directory(category, identity)
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob(f"{ast_id}.*")):
                if path.is_file():
                    safe = _path_without_symlink(self.assets_root, path)
                    if safe is not None:
                        return safe
        return None

    def find(self, ast_id: str) -> Path | None:
        """按 ast_id 在分类目录里定位文件；非法 ID、符号链接和已移入 trash 的文件均返回 None。"""
        if not isinstance(ast_id, str) or not _AST_ID_RE.fullmatch(ast_id):
            return None
        return self._find_in_categories(ast_id)

    def relative_path(self, ast_id: str) -> str | None:
        path = self.find(ast_id)
        if path is None:
            return None
        try:
            return path.relative_to(self.assets_root).as_posix()
        except ValueError:
            return None

    # ------------------------------------------------------------------ 写入
    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError as exc:
            logger.warning("资产目录 fsync 不可用（{}）", exc.__class__.__name__)
            return
        try:
            os.fsync(fd)
        except OSError as exc:
            logger.warning("资产目录 fsync 失败（{}）", exc.__class__.__name__)
        finally:
            os.close(fd)

    def _publish(self, data: bytes, ast_id: str, ext: str, *, source: str) -> Path:
        relative = asset_relative_path(ast_id, ext, source=source)
        target = self.assets_root.joinpath(*PurePosixPath(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        resolved_parent = target.parent.resolve(strict=True)
        resolved_parent.relative_to(self.assets_root.resolve(strict=True))
        if target.is_symlink():
            raise AssetConflict("正式资产路径不能是符号链接")
        if target.exists():
            existing = target.read_bytes()
            if existing != data:
                raise AssetConflict("同一 ast_id 已关联不同内容")
            return target

        self.incoming.mkdir(parents=True, exist_ok=True)
        self.incoming.resolve(strict=True).relative_to(self.assets_root.resolve(strict=True))
        temp = self.incoming / f"{uuid.uuid4().hex}.part"
        try:
            with open(temp, "xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if temp.stat().st_size != len(data) or hashlib.sha256(
                temp.read_bytes()
            ).hexdigest() != hashlib.sha256(data).hexdigest():
                raise AssetConflict("临时资产写入校验失败")
            os.replace(temp, target)
            self._fsync_directory(target.parent)
            return target
        except BaseException:
            # 未发布的 .part 留给对账；不自动删除可能用于故障排查的现场。
            raise

    def save(self, data: bytes, ext: str, *, asset_id: str | None = None,
             source: str = "upload") -> str:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("asset data 必须是 bytes")
        payload = bytes(data)
        if not isinstance(ext, str) or not _EXT_RE.fullmatch(ext):
            raise ValueError(f"asset ext 必须是非空字母数字：{ext!r}")
        ext = ext.lower()
        digest = hashlib.sha256(payload).hexdigest()
        if asset_id is not None:
            ast_id = asset_id
        else:
            ast_id = f"ast_{digest[:32]}"
            # 同一文本可能先以 txt、再以 md 上传；仅在原 ID 已被不同扩展名
            # 占用时使用扩展名派生 ID；其余情况 ID 只由内容摘要决定（相同内容去重）。
            previous = self.find(ast_id)
            if previous is not None and previous.suffix.lower().lstrip(".") != ext:
                ast_id = (
                    "ast_"
                    + hashlib.sha256(payload + b"\x00" + ext.encode()).hexdigest()[:32]
                )
        if not _AST_ID_RE.fullmatch(ast_id):
            raise ValueError(f"非法 asset_id: {ast_id!r}")

        existing = self.find(ast_id)
        if existing is not None:
            if existing.read_bytes() != payload:
                raise AssetConflict("同一 ast_id 已关联不同内容")
            if existing.suffix.lower().lstrip(".") != ext:
                raise AssetConflict("同一 ast_id 已关联不同扩展名")
            return ast_id
        self._publish(payload, ast_id, ext, source=source)
        return ast_id

    # ------------------------------------------------------------------ 读取/删除
    def load(self, ast_id: str) -> tuple[bytes, str] | None:
        path = self.find(ast_id)
        if path is None:
            return None
        try:
            data = path.read_bytes()
        except OSError:
            logger.warning("资产文件读取失败：{}", ast_id)
            return None
        return data, path.suffix.lstrip(".").lower()

    def in_trash(self, ast_id: str) -> bool:
        """该 ID 是否已有意删除到 trash；仅供恢复对账区分缺失与墓碑。"""
        if not _AST_ID_RE.fullmatch(str(ast_id or "")) or not self.trash.is_dir():
            return False
        return any(self.trash.rglob(f"{ast_id}.*"))

    def delete(self, ast_id: str) -> bool:
        """把活动文件移入 trash；重复删除同一合法 ID 保持不可读。"""
        if not _AST_ID_RE.fullmatch(str(ast_id or "")):
            return False
        path = self.find(ast_id)
        if path is None:
            return True
        try:
            relative = path.relative_to(self.assets_root)
        except ValueError:
            relative = Path("other") / ast_id
        target = self.trash / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            target = target.with_name(
                f"{target.stem}.{stamp}.{uuid.uuid4().hex[:8]}{target.suffix}"
            )
        os.replace(path, target)
        return True

    def purge(self, ast_id: str) -> bool:
        """物理删除原件（活动文件与 trash 同名副本都删），用于不可恢复的删除。

        与 ``delete`` 的区别：``delete`` 只移入 trash，仍占磁盘；``purge`` 释放空间。
        只接受合法 ``ast_`` 标识，且只在资产根/trash 内按 ``find`` 与 ``rglob`` 定位，
        不接受调用方传入路径。任何单文件删除失败只记日志并继续，返回是否有文件被删。
        """
        if not _AST_ID_RE.fullmatch(str(ast_id or "")):
            return False
        removed = False
        path = self.find(ast_id)
        if path is not None:
            try:
                path.unlink()
                removed = True
            except OSError as exc:  # noqa: BLE001 — 删除失败留日志，不阻断 DB 删除
                logger.warning("资产物理删除失败（{}）：{}", ast_id, exc.__class__.__name__)
        if self.trash.is_dir():
            for stale in self.trash.rglob(f"{ast_id}.*"):
                try:
                    if stale.is_file() and not stale.is_symlink():
                        stale.unlink()
                        removed = True
                except OSError as exc:  # noqa: BLE001
                    logger.warning(
                        "资产 trash 物理删除失败（{}）：{}", ast_id, exc.__class__.__name__)
        return removed

    # ------------------------------------------------------------------ 对账
    def reconcile(self, *, stale_after_seconds: int = 86400) -> dict:
        """只读盘点分类目录、incoming 残留与 trash，不修改任何文件。"""
        report = {
            "files": 0, "bytes": 0, "by_category": {},
            "duplicate_asset_ids": [], "invalid_names": [],
            "stale_incoming": [], "trash_files": 0,
        }
        seen: dict[str, str] = {}
        for category in _CATEGORIES:
            root = self.assets_root / category
            if not root.is_dir():
                continue
            count = 0
            for path in sorted(root.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                relative = path.relative_to(self.assets_root).as_posix()
                try:
                    normalize_asset_relative_path(relative)
                except ValueError:
                    report["invalid_names"].append(relative)
                ast_id = path.name.split(".", 1)[0]
                if ast_id in seen:
                    report["duplicate_asset_ids"].append(ast_id)
                seen[ast_id] = relative
                count += 1
                report["files"] += 1
                report["bytes"] += path.stat().st_size
            report["by_category"][category] = count
        if self.incoming.is_dir():
            now = time.time()
            for path in sorted(self.incoming.glob("*.part")):
                try:
                    if now - path.stat().st_mtime >= max(0, int(stale_after_seconds)):
                        report["stale_incoming"].append(path.name)
                except OSError:
                    continue
        if self.trash.is_dir():
            report["trash_files"] = sum(
                1 for path in self.trash.rglob("*") if path.is_file()
            )
        return report

    def iter_files(self, *, include_trash: bool = False):
        """迭代正式文件 ``(ast_id, path)``；供健康统计和恢复对账使用。"""
        for category in _CATEGORIES:
            root = self.assets_root / category
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    yield path.name.split(".", 1)[0], path
        if include_trash and self.trash.is_dir():
            for path in sorted(self.trash.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    yield path.name.split(".", 1)[0], path


# 图片魔数嗅探：生图字节落盘前定 ext、GET /assets 读面定 content-type
# 的共用纯函数（零 I/O）——(魔数前缀判定, 扩展名) 序表，命中即返回。
_IMAGE_SIGNATURES = (
    (lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"), "png"),
    (lambda b: b.startswith(b"\xff\xd8\xff"), "jpg"),
    (lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP", "webp"),
    (lambda b: b[:6] in (b"GIF87a", b"GIF89a"), "gif"),
)


# 图片扩展名 → media type（GET /assets 读面 content-type 与原生 content-part
# data URI 的同源表——双写漂移守卫：web 读面与 kernel 组装面都经下方函数取值）
_IMAGE_MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


def image_media_types() -> dict[str, str]:
    """图片扩展名 → media type 映射表副本（读面映射的单一事实源）。"""
    return dict(_IMAGE_MEDIA_TYPES)


def image_media_type(ext: str) -> str | None:
    """扩展名（大小写不敏感）→ image/* media type；非已知图片扩展 → None。"""
    return _IMAGE_MEDIA_TYPES.get(str(ext or "").lower())


def sniff_image_ext(data: bytes) -> str | None:
    """字节头 → 图片扩展名（png/jpg/webp/gif）；非已知图片形态 → None。"""
    head = bytes(data[:16]) if isinstance(data, (bytes, bytearray, memoryview)) else b""
    for matches, ext in _IMAGE_SIGNATURES:
        if matches(head):
            return ext
    return None
