"""通用形象/品牌资源清单与内容哈希。

只读取 AvatarStore 已验证的模型引用和受信任静态根中的公开文件；返回给客户端
的是相对请求路径，不含服务器绝对路径。哈希按 (size, mtime_ns) 缓存，避免每次
清单请求重复读取大型 moc/贴图。
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from src.brand.store import BRAND_FILENAME
from src.companion.avatar_store import AvatarEntry, AvatarStore, _iter_file_refs

_HASH_LOCK = threading.Lock()
_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        key = (str(path.resolve()), stat.st_size, stat.st_mtime_ns)
        with _HASH_LOCK:
            cached = _HASH_CACHE.get(key)
            if cached is not None:
                return cached
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    with _HASH_LOCK:
        # 防止长期运行后无界增长；模型数量有限，保守保留最近 512 项。
        if len(_HASH_CACHE) > 512:
            _HASH_CACHE.clear()
        _HASH_CACHE[key] = value
    return value


def _url(path: str) -> str:
    return quote(path, safe="/")


def _content_type(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    if guessed:
        return guessed
    suffix = PurePosixPath(path).suffix.lower()
    return {
        ".moc3": "application/octet-stream",
        ".motion3.json": "application/json",
        ".model3.json": "application/json",
        ".physics3.json": "application/json",
        ".pose3.json": "application/json",
        ".cdi3.json": "application/json",
        ".exp3.json": "application/json",
    }.get(suffix, "application/octet-stream")


@dataclass
class _Collector:
    resources: dict[str, dict]

    def add(self, path: str, file: Path, *, kind: str, avatar_id: str | None = None,
            url_path: str | None = None) -> None:
        path = path.lstrip("/")
        parts = PurePosixPath(path).parts
        if not path or ".." in parts or any(part.startswith(".") for part in parts):
            return
        if file.is_symlink() or not file.is_file():
            return
        if self.allowed_root is not None:
            try:
                resolved = file.resolve(strict=True)
                resolved.relative_to(self.allowed_root)
            except (OSError, ValueError):
                return
        stat = file.stat()
        self.resources[path] = {
            "path": path,
            "url": _url(url_path or path),
            "size": stat.st_size,
            "sha256": _sha256(file),
            "content_type": _content_type(path),
            "kind": kind,
            **({"avatar_id": avatar_id} if avatar_id else {}),
        }

    def _add_references(self, *, root: Path, entry_file: Path, entry_rel: str,
                        prefix: str, avatar_id: str) -> None:
        """Collect refs relative to the model entry, not the avatar root."""
        try:
            doc = json.loads(entry_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        refs = doc.get("FileReferences") if isinstance(doc, dict) else None
        entry_parent = PurePosixPath(entry_rel).parent
        root_resolved = root.resolve()
        for ref in _iter_file_refs(refs):
            if not isinstance(ref, str):
                continue
            rel = ref.replace("\\", "/")
            if PurePosixPath(rel).is_absolute():
                continue
            # model3 references resolve against the entry's containing directory.
            # runtime/ 生成配置可使用 ../ 指向形象根；清单路径必须规范化为无 ..
            # 的 URL/缓存键，同时仍拒绝逃逸形象根的引用。
            logical_rel = str(entry_parent / rel) if str(entry_parent) != "." else rel
            candidate = root / logical_rel
            target = candidate.resolve()
            try:
                relative_target = target.relative_to(root_resolved)
                if candidate.is_symlink():
                    continue
            except (OSError, ValueError):
                continue
            normalized_rel = relative_target.as_posix()
            self.add(prefix + normalized_rel, target, kind="model_reference", avatar_id=avatar_id)

    def add_brand_store(self, store) -> None:
        """收集持久品牌目录的 brand.json 与顶层头像（覆盖静态根同名项）。

        头像上传后会改写这些文件；清单按 (size, mtime_ns) 重新哈希，客户端
        资源缓存据此刷新，不会继续返回换图前的旧文件。
        """
        root = Path(store.root)
        previous = self.allowed_root
        self.allowed_root = root.resolve()
        try:
            self.add("brand.json", root / BRAND_FILENAME, kind="brand")
            for file in sorted(root.glob("*-头像.png")):
                self.add(file.name, file, kind="avatar")
        except OSError:
            pass
        finally:
            self.allowed_root = previous

    def add_model(self, entry: AvatarEntry) -> None:
        avatar_id = entry.id
        entry_rel = entry.profile.model_entry.replace("\\", "/").lstrip("/")
        root = entry.directory
        prefix = f"companion/avatars/{avatar_id}/files/"
        entry_file = root / entry_rel
        if entry_file.is_symlink():
            return
        previous_root = self.allowed_root
        self.allowed_root = root.resolve()
        try:
            self.add(prefix + entry_rel, entry_file, kind="model", avatar_id=avatar_id)
            self._add_references(
                root=root, entry_file=entry_file, entry_rel=entry_rel,
                prefix=prefix, avatar_id=avatar_id,
            )
        finally:
            self.allowed_root = previous_root

    allowed_root: Path | None = None


def build_resource_manifest(*, avatar_store: AvatarStore | None,
                            static_root: Path | None,
                            brand_store=None,
                            server_id: str) -> dict:
    collector = _Collector(
        {}, allowed_root=static_root.resolve() if static_root is not None else None,
    )
    if static_root is not None:
        core = static_root / "live2d" / "live2dcubismcore.min.js"
        collector.add("live2d/live2dcubismcore.min.js", core, kind="core")
        collector.add("brand.json", static_root / "brand.json", kind="brand")
        # 品牌名可任意修改，不能在代码中枚举头像。只收集受信任静态根顶层
        # 的头像文件；brand.json 自身由客户端读取后决定还需要哪些名称。
        try:
            for file in sorted(static_root.glob("*-头像.png")):
                if file.is_file() and not file.is_symlink():
                    collector.add(file.name, file, kind="avatar")
        except OSError:
            pass

    if brand_store is not None:
        collector.add_brand_store(brand_store)

    if avatar_store is not None:
        for entry in avatar_store.scan():
            collector.add_model(entry)

    return {
        "server_id": server_id,
        "version": 1,
        "resources": [collector.resources[key] for key in sorted(collector.resources)],
    }
