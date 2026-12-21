"""notes/paths.py ——笔记路径校验与「目录 fd 逐段打开」的唯一入口。

我是：相对 ``notes/`` 的 POSIX 路径的**字面校验**（命名规则、深度、扩展名）与
**安全打开**（从根目录 fd 开始逐段 ``openat + O_NOFOLLOW``，每级校验 ``st_dev``
防挂载点逃逸）。我不是：配额、原子写、回收站（都在 store.py）。

为什么不用 ``Path.resolve()`` 后做前缀比较：
- ``O_NOFOLLOW`` 让**任何一级**符号链接直接失败，没有「校验时不是链接、打开时
  变成链接」的 TOCTOU 窗口；
- ``..`` 在字面阶段就被拒绝，不依赖 ``resolve()`` 的归一化行为；
- 绝对路径没有入口（所有段都相对 fd）；
- ``st_dev`` 校验挡住「notes 目录里被挂了一个别的文件系统」的逃逸。

失败一律抛 ``src.notes.errors`` 家族（固定中文文案，不含绝对路径与 errno）。
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Iterator, Sequence

from src.notes import config
from src.notes.errors import (
    BUSY_TEXT,
    PATH_INVALID_TEXT,
    UNAVAILABLE_TEXT,
    InvalidPath,
    NotFound,
    QuotaExceeded,
    Unavailable,
    UnsupportedType,
)

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# 逐段允许的可见 Unicode 之外的兜底：控制字符与格式字符（Cc/Cf）一律拒绝
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf"})


def _human_bytes(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


# ---------------------------------------------------------------- 字面校验


def _segment_error(name: str) -> str | None:
    """单段名字 → 不合法原因（None = 合法）。"""
    if not name:
        return PATH_INVALID_TEXT
    if len(name) > config.MAX_SEGMENT_CHARS:
        return f"名字过长（每段最多 {config.MAX_SEGMENT_CHARS} 个字符）"
    if name != name.strip():
        return "名字不能以空白开头或结尾"
    if name.endswith(".") or name.endswith(" "):
        return "名字不能以点或空格结尾"
    if name.startswith("."):
        return "不能创建隐藏文件或隐藏目录（名字不能以点开头）"
    if any(ch in config.FORBIDDEN_CHARS for ch in name):
        return "名字不能包含 / \\ : * ? \" < > | 等字符"
    for ch in name:
        if unicodedata.category(ch) in _FORBIDDEN_CATEGORIES:
            return "名字不能包含控制字符"
    stem = name.split(".", 1)[0].strip().upper()
    if stem in config.RESERVED_STEMS:
        return f"{stem} 是系统保留名，请换一个名字"
    return None


def _check_segment(name: str) -> None:
    reason = _segment_error(name)
    if reason is not None:
        raise InvalidPath(reason)


def segment_ok(name: str) -> bool:
    """单段名字是否合规（全量扫描时用来跳过运维手工放入的遗留条目）。"""
    return _segment_error(name) is None


def normalize_relative(path: str, *, kind: str = "any") -> tuple[str, list[str]]:
    """相对路径 → (规范 POSIX 路径, 段列表)。

    kind：
    - ``"file"``：最后一段必须是 ``.md``（大小写不敏感，规范化为小写 `.md`）；
      其余段按目录规则校验（不得以 ``.md`` 结尾）。
    - ``"dir"``：最后一段不得以 ``.md`` 结尾。
    - ``"any"``：以 ``.md`` 结尾按文件规范化，否则按目录。

    任何不合规都抛 ``InvalidPath``/``UnsupportedType``。
    """
    if not isinstance(path, str):
        raise InvalidPath(PATH_INVALID_TEXT)
    if "\x00" in path:
        raise InvalidPath(PATH_INVALID_TEXT)
    text = unicodedata.normalize("NFC", path)
    if len(text) > config.MAX_PATH_CHARS:
        raise InvalidPath(f"路径过长（最多 {config.MAX_PATH_CHARS} 个字符）")
    if text.startswith(("/", "\\", "~")):
        raise InvalidPath("只接受相对笔记区的路径（不能是绝对路径或以 ~ 开头）")
    if _DRIVE_RE.match(text):
        raise InvalidPath("只接受相对笔记区的路径（不能带盘符）")
    if text.startswith("//"):
        raise InvalidPath(PATH_INVALID_TEXT)
    # 反斜杠统一成 "/"（Windows 客户端习惯），其余禁止字符在逐段校验里拦下
    text = text.replace("\\", "/")
    parts = text.split("/")
    if any(part == "" for part in parts):
        raise InvalidPath(PATH_INVALID_TEXT)
    if any(part in (".", "..") for part in parts):
        raise InvalidPath("路径不能包含 . 或 .. 段")
    if len(parts) > config.MAX_DEPTH:
        raise InvalidPath(f"目录层级过深（最多 {config.MAX_DEPTH} 层）")

    last = parts[-1]
    last_is_file = last.lower().endswith(config.MARKDOWN_SUFFIX)
    if kind == "file" and not last_is_file:
        raise UnsupportedType(
            f"只支持 Markdown 文件（扩展名必须是 {config.MARKDOWN_SUFFIX}）")
    if kind == "dir" and last_is_file:
        raise InvalidPath(f"目录名不能以 {config.MARKDOWN_SUFFIX} 结尾")

    for index, part in enumerate(parts):
        _check_segment(part)
        is_last = index == len(parts) - 1
        if is_last and last_is_file and kind != "dir":
            continue  # 文件段已由扩展名规则覆盖
        if part.lower().endswith(config.MARKDOWN_SUFFIX):
            raise InvalidPath(f"目录名不能以 {config.MARKDOWN_SUFFIX} 结尾")

    if last_is_file and kind != "dir":
        parts[-1] = last[:-len(config.MARKDOWN_SUFFIX)] + config.MARKDOWN_SUFFIX
    return "/".join(parts), parts


# ---------------------------------------------------------------- 错误映射


def map_os_error(exc: OSError, *, text: str | None = None) -> Exception:
    """OS 异常 → 笔记域错误（不把 errno/异常类名透给调用方）。"""
    code = getattr(exc, "errno", None)
    if code == errno.ENOENT:
        return NotFound(text or "笔记不存在")
    if code in (errno.ELOOP, errno.ENOTDIR, errno.EXDEV, errno.EINVAL, errno.ENAMETOOLONG):
        return InvalidPath(PATH_INVALID_TEXT)
    if code in (errno.EACCES, errno.EPERM, errno.EROFS):
        return Unavailable(UNAVAILABLE_TEXT)
    return Unavailable(text or UNAVAILABLE_TEXT)


def busy_error() -> Exception:
    return Unavailable(BUSY_TEXT)


# ---------------------------------------------------------------- 安全打开


@contextlib.contextmanager
def open_root(root: Path, *, create: bool) -> Iterator[tuple[int, int]]:
    """打开笔记根目录 → (fd, st_dev)。

    ``create=True`` 时懒建（0700）；根目录本身是运维/配置给出的可信路径，
    允许它经过符号链接（不在不可信输入面）。``create=False`` 且不存在 →
    ``NotFound``。
    """
    if create:
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise map_os_error(exc) from None
    try:
        fd = os.open(os.fspath(root), os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        raise NotFound("笔记不存在") from None
    except OSError as exc:
        raise map_os_error(exc) from None
    try:
        yield fd, os.fstat(fd).st_dev
    finally:
        os.close(fd)


def _device_matches(actual: int, expected: int) -> bool:
    """子目录与文档根是否同一文件系统（独立函数便于测试注入挂载点逃逸）。"""
    return int(actual) == int(expected)


def open_subdir(parent_fd: int, name: str, root_dev: int, *, create: bool) -> int:
    """打开一级子目录（``O_NOFOLLOW``），校验不跨设备（防挂载点逃逸）。"""
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise map_os_error(exc) from None
    try:
        child = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        raise map_os_error(exc) from None
    try:
        if not _device_matches(os.fstat(child).st_dev, root_dev):
            raise InvalidPath(PATH_INVALID_TEXT)
    except BaseException:
        os.close(child)
        raise
    return child


def open_dir_chain(root_fd: int, root_dev: int, parts: Sequence[str], *,
                   create: bool) -> int:
    """从根 fd 开始逐段打开目录链（调用方负责关闭返回的 fd）。"""
    fd = os.dup(root_fd)
    try:
        for part in parts:
            child = open_subdir(fd, part, root_dev, create=create)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def count_missing_dirs(root_fd: int, parts: Sequence[str]) -> int:
    """统计链路上尚不存在的目录级数（只读探测，不创建）。"""
    fd = os.dup(root_fd)
    try:
        created = 0
        missing = False
        for part in parts:
            if missing:
                created += 1
                continue
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                missing = True
                created += 1
                continue
            except OSError as exc:
                raise map_os_error(exc) from None
            os.close(fd)
            fd = child
        return created
    finally:
        os.close(fd)


def stat_entry(parent_fd: int, name: str) -> os.stat_result | None:
    """不跟随符号链接的 stat；符号链接 → ``InvalidPath``，不存在 → None。"""
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise map_os_error(exc) from None
    if stat.S_ISLNK(info.st_mode):
        raise InvalidPath(PATH_INVALID_TEXT)
    return info


def open_file(parent_fd: int, name: str) -> tuple[int, os.stat_result]:
    """打开普通文件（``O_NOFOLLOW``），返回 (fd, stat)；非普通文件拒绝。"""
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    except OSError as exc:
        raise map_os_error(exc) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise InvalidPath("目标不是普通文件")
        if info.st_size > config.MAX_FILE_BYTES:
            raise QuotaExceeded(
                f"单文件超过 {_human_bytes(config.MAX_FILE_BYTES)} 上限"
                f"（当前 {_human_bytes(info.st_size)}）")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def read_all(fd: int) -> bytes:
    """读满一个文件 fd（调用方关闭）。"""
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


__all__ = [
    "busy_error",
    "count_missing_dirs",
    "map_os_error",
    "normalize_relative",
    "open_dir_chain",
    "open_file",
    "open_root",
    "open_subdir",
    "read_all",
    "segment_ok",
    "stat_entry",
]
