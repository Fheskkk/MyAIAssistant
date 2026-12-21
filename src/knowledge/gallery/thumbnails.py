"""knowledge/gallery/thumbnails.py ——图库缩略图的服务端切图与派生缓存。

我是：把图库条目的原图解码、按 EXIF 方向校正、等比缩小到最长边 480px（不放大），
不透明图输出 JPEG、含透明通道输出 PNG，并缓存到数据根下的 ``thumbnails/``。
我不是：资产权威（原图在 ``data/assets/``，这里的缓存删了可重建），也不是 HTTP 层。

缓存策略：
- 文件名 ``<原图 sha256>-<最长边>.<jpg|png>``，只含十六进制、数字与固定后缀；
- 写入先写同目录 ``.tmp-*`` 再 ``os.replace`` 原子发布，并发写同一键不会读到半截文件；
  命中缓存时 best-effort 刷新 mtime，按「最近使用时间」计保留期与淘汰顺序；
- 超出上限（默认 256 MiB）或超过保留期（默认 30 天未使用）的旧条目在**写入时**
  惰性清理（命中不触发扫描），残留临时文件超过 1 小时一并清理；缓存目录不进备份，
  也不随资产删除联动；
- 单张图超过 5000 万像素、Pillow 解压炸弹警告/错误、未安装 Pillow、图片损坏、
  格式不支持（含 SVG）时回退原图字节，不向上抛 5xx；SVG 回退与 /assets 同口径
  （application/octet-stream，不内联为 image/svg+xml）；
- 切图并发上限默认 2（进程级信号量），避免并发大图解码把内存打满。
  Pillow 解压炸弹警告在模块加载时一次性配置为异常（不逐次改全局 warnings 过滤器）。
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import uuid
import warnings
from pathlib import Path

from loguru import logger

from src.storage.assets import image_media_type, sniff_image_ext

try:  # Pillow 缺席时导入期仍可用：切图时回退原图
    from PIL import Image as _PILImage
except Exception:  # noqa: BLE001 — Pillow 未安装或加载失败
    _PILImage = None

THUMBNAIL_MAX_EDGE = 480
THUMBNAIL_MAX_BYTES = 256 * 1024 * 1024
THUMBNAIL_MAX_AGE_SECONDS = 30 * 24 * 3600
THUMBNAIL_MAX_PIXELS = 50_000_000
THUMBNAIL_MAX_CONCURRENCY = 2
_STALE_TEMP_SECONDS = 3600
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_CACHE_NAME_RE = re.compile(r"^[0-9a-f]{64}-[0-9]+\.(?:jpg|png)$")
_SUFFIX_MEDIA = {"jpg": "image/jpeg", "png": "image/png"}
_RENDER_LIMIT = threading.BoundedSemaphore(THUMBNAIL_MAX_CONCURRENCY)
_BOMB_FILTER_LOCK = threading.Lock()


def _ensure_bomb_filter(Image) -> None:
    """把 Pillow 的 DecompressionBombWarning 设为 error（永久过滤项，只追加不撤销）。

    模块加载时调用一次；运行期仅在过滤器被运行框架重置时于锁内补装，
    不使用 ``catch_warnings`` 临时增删全局 warnings.filters（多线程不安全）。
    """
    category = Image.DecompressionBombWarning
    for entry in warnings.filters:
        if entry[0] == "error" and entry[2] is category:
            return
    with _BOMB_FILTER_LOCK:
        for entry in warnings.filters:
            if entry[0] == "error" and entry[2] is category:
                return
        warnings.filterwarnings("error", category=category)


if _PILImage is not None:
    _ensure_bomb_filter(_PILImage)


def _looks_like_svg(data: bytes, ext: str) -> bool:
    if str(ext or "").lower() == "svg":
        return True
    head = bytes(data[:1024]).lstrip().lower()
    return head.startswith(b"<") and b"<svg" in head


def _original_media_type(data: bytes, ext: str) -> str:
    """回退原图时的 media type（与 /assets 读面一致；SVG 不内联为 image/svg+xml）。"""
    known = image_media_type(ext)
    if known:
        return known
    sniffed = sniff_image_ext(data)
    if sniffed:
        return image_media_type(sniffed) or "application/octet-stream"
    return "application/octet-stream"


def _has_alpha(image) -> bool:
    if "transparency" in getattr(image, "info", {}):
        return True
    return image.mode in ("RGBA", "LA", "PA", "RGBa", "La")


def _make_thumbnail(data: bytes, max_edge: int, *,
                    max_pixels: int | None = None) -> tuple[bytes, str]:
    """解码 → EXIF 方向校正 → 等比缩到最长边 ≤ max_edge → 编码（jpg 或 png）。

    解码前按文件头尺寸检查像素上限，并把 Pillow 的 DecompressionBombWarning 升级为
    异常；EXIF 方向校正用 in_place 避免无方向信息时复制整图；JPEG 先 draft 降采样解码。
    """
    from io import BytesIO

    from PIL import Image, ImageOps

    _ensure_bomb_filter(Image)
    pixel_limit = THUMBNAIL_MAX_PIXELS if max_pixels is None else int(max_pixels)
    with Image.open(BytesIO(data)) as raw:
        raw.seek(0)  # 动图（GIF/WebP）只取首帧
        width, height = raw.size
        if width <= 0 or height <= 0:
            raise ValueError("图片尺寸为空")
        if width * height > pixel_limit:
            raise ValueError("图片像素超过缩略图上限")
        if getattr(raw, "format", "") == "JPEG":
            raw.draft("RGB", (max_edge, max_edge))
        raw.load()  # 提前触发截断/损坏解码错误
        ImageOps.exif_transpose(raw, in_place=True)
        image = raw
        try:
            width, height = image.size
            longest = max(width, height)
            if longest > max_edge:
                scale = max_edge / float(longest)
                target = (
                    max(1, int(round(width * scale))),
                    max(1, int(round(height * scale))),
                )
                resampling = getattr(Image, "Resampling", Image)
                image = image.resize(target, resampling.LANCZOS)
            buffer = BytesIO()
            if _has_alpha(image):
                image.convert("RGBA").save(buffer, format="PNG", optimize=True)
                return buffer.getvalue(), "png"
            image.convert("RGB").save(buffer, format="JPEG", quality=82, optimize=True)
            return buffer.getvalue(), "jpg"
        finally:
            if image is not raw:
                close = getattr(image, "close", None)
                if close is not None:
                    close()


def _unlink(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except OSError:
        return False


class ThumbnailCache:
    """数据根下的派生缩略图缓存（只存 jpg/png，名字由内容哈希与尺寸决定）。"""

    def __init__(self, root: Path, *, max_edge: int = THUMBNAIL_MAX_EDGE,
                 max_bytes: int = THUMBNAIL_MAX_BYTES,
                 max_age_seconds: int = THUMBNAIL_MAX_AGE_SECONDS,
                 prune_every_bytes: int | None = None) -> None:
        self.root = Path(root)
        self.max_edge = max(1, int(max_edge))
        self.max_bytes = max(0, int(max_bytes))
        self.max_age_seconds = max(0, int(max_age_seconds))
        if prune_every_bytes is None:
            prune_every_bytes = max(1, self.max_bytes // 4)
        self.prune_every_bytes = max(1, int(prune_every_bytes))
        self._pending_bytes = 0
        self._last_prune = 0.0

    def get(self, digest: str, max_edge: int) -> tuple[bytes, str] | None:
        """命中缓存返回 ``(bytes, media_type)``；没有或读取失败返回 ``None``。

        命中时 best-effort 刷新 mtime（按最近使用时间计算保留期与淘汰顺序）。
        """
        if not _DIGEST_RE.fullmatch(str(digest or "")):
            return None
        for suffix, media in _SUFFIX_MEDIA.items():
            path = self.root / f"{digest}-{int(max_edge)}.{suffix}"
            try:
                if path.is_file() and not path.is_symlink():
                    data = path.read_bytes()
                    try:
                        os.utime(path, None)
                    except OSError:
                        pass
                    return data, media
            except OSError:
                continue
        return None

    def put(self, digest: str, max_edge: int, data: bytes, suffix: str) -> bool:
        """原子发布一条缓存；失败只记日志（缓存是派生数据，不影响出图）。"""
        if not _DIGEST_RE.fullmatch(str(digest or "")) or suffix not in _SUFFIX_MEDIA:
            return False
        target = self.root / f"{digest}-{int(max_edge)}.{suffix}"
        temp: Path | None = None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            temp = self.root / f".tmp-{uuid.uuid4().hex}"
            with open(temp, "xb") as handle:
                handle.write(data)
            os.replace(temp, target)
            temp = None
        except OSError as exc:
            logger.warning("缩略图缓存写入失败（{}）", exc.__class__.__name__)
            return False
        finally:
            if temp is not None:
                _unlink(temp)
        self._pending_bytes += len(data)
        self._maybe_prune()
        return True

    def _maybe_prune(self) -> None:
        now = time.time()
        if self._pending_bytes < self.prune_every_bytes and (
                now - self._last_prune) < _STALE_TEMP_SECONDS:
            return
        self._pending_bytes = 0
        self._last_prune = now
        try:
            self.prune(now=now)
        except OSError as exc:
            logger.warning("缩略图缓存清理失败（{}）", exc.__class__.__name__)

    def prune(self, *, now: float | None = None) -> int:
        """清理过期条目、残留临时文件，并在总量超限时按最旧使用时间（mtime）淘汰。"""
        if not self.root.is_dir():
            return 0
        current = time.time() if now is None else float(now)
        removed = 0
        entries: list[tuple[float, int, Path]] = []
        try:
            children = list(self.root.iterdir())
        except OSError:
            return 0
        for path in children:
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            name = path.name
            if name.startswith(".tmp-"):
                if current - stat.st_mtime >= _STALE_TEMP_SECONDS and _unlink(path):
                    removed += 1
                continue
            if _CACHE_NAME_RE.fullmatch(name) is None:
                continue
            if self.max_age_seconds > 0 and current - stat.st_mtime > self.max_age_seconds:
                if _unlink(path):
                    removed += 1
                continue
            entries.append((stat.st_mtime, int(stat.st_size or 0), path))
        total = sum(size for _, size, _ in entries)
        if self.max_bytes > 0 and total > self.max_bytes:
            for _, size, path in sorted(entries, key=lambda item: (item[0], item[2].name)):
                if total <= self.max_bytes:
                    break
                if _unlink(path):
                    total -= size
                    removed += 1
        return removed


class ThumbnailRenderer:
    """原图字节 → (缩略图或回退原图字节, media_type)；可选持久缓存。"""

    def __init__(self, cache: ThumbnailCache | None, *,
                 max_edge: int = THUMBNAIL_MAX_EDGE) -> None:
        self.cache = cache
        self.max_edge = max(1, int(max_edge))

    def render(self, data: bytes, ext: str) -> tuple[bytes, str]:
        payload = bytes(data or b"")
        original_ext = str(ext or "").lower()
        if not payload:
            return payload, _original_media_type(payload, original_ext)
        if _looks_like_svg(payload, original_ext):
            return payload, _original_media_type(payload, original_ext)
        digest = hashlib.sha256(payload).hexdigest()
        edge = self.max_edge
        if self.cache is not None:
            hit = self.cache.get(digest, edge)
            if hit is not None:
                return hit
        try:
            with _RENDER_LIMIT:
                thumb, suffix = _make_thumbnail(payload, edge)
        except ImportError:
            logger.warning("缩略图跳过：Pillow 不可用，回退原图")
            return payload, _original_media_type(payload, original_ext)
        except Exception as exc:  # noqa: BLE001 — 损坏/不支持格式/超大像素/解压炸弹：回退原图
            logger.info("缩略图生成失败，回退原图（{}）", exc.__class__.__name__)
            return payload, _original_media_type(payload, original_ext)
        if self.cache is not None:
            self.cache.put(digest, edge, thumb, suffix)
        return thumb, _SUFFIX_MEDIA[suffix]


__all__ = [
    "THUMBNAIL_MAX_AGE_SECONDS",
    "THUMBNAIL_MAX_BYTES",
    "THUMBNAIL_MAX_CONCURRENCY",
    "THUMBNAIL_MAX_EDGE",
    "THUMBNAIL_MAX_PIXELS",
    "ThumbnailCache",
    "ThumbnailRenderer",
]
