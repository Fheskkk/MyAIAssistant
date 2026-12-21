"""notes/store.py ——AI 文档区的唯一存储实现（文件系统即唯一权威）。

我是：``data/notes/`` 这棵 Markdown 文档树的全部读写语义——路径校验后的
``list/read/write/mkdir/move/delete/restore/tree/search/trash_list/trash_empty``、
配额全量扫描、原子写（``notes_tmp`` + fsync + rename + 目录 fsync）、覆盖前快照、
回收站（``notes_trash``，30 天）与机会式清理。我不是：索引/PG/事件（本域不建第二
权威）、工具 schema（tools/notes_tools.py）、HTTP 协议（adapters/web/routers/notes.py）。

边界：笔记工具只操作合规的 ``.md`` 文件与目录（命名规则见 config/paths）；
手工放入的非 ``.md``、不合规名字、符号链接与特殊文件一律跳过或拒绝，不替运维删除。

纪律：
- 目录结构只在首次写入时懒建；``notes/`` 不存在 = 空文档区（读不建目录）。
- 每次写/删/移动前**全量扫描**做配额与重名判定——没有内存计数缓存，也就没有
  「缓存与磁盘不一致」。
- 写操作串行化：进程内一把 ``RLock`` + 跨进程有界非阻塞文件锁（``LOCK_NB``，
  预算 2 秒），拿不到就失败，不无限阻塞。
- 所有路径都经 ``paths.normalize_relative`` 与目录 fd 逐段 ``O_NOFOLLOW`` 打开；
  任何异常都不把绝对路径/errno 带给模型或客户端。
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import shutil
import stat
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loguru import logger

from src.common.timeutil import SHANGHAI
from src.notes import config, paths
from src.notes.errors import (
    BUSY_TEXT,
    DIRTY_DIR_TEXT,
    NOT_MANAGED_TEXT,
    PATH_INVALID_TEXT,
    RESTORE_BROKEN_TEXT,
    RESTORE_MISMATCH_TEXT,
    TRASH_UNAVAILABLE_TEXT,
    Conflict,
    InvalidPath,
    NotFound,
    NotesError,
    QuotaExceeded,
    Unavailable,
    UnsupportedType,
)

try:  # 服务端限定 POSIX（与 runtime_lock 同口径）；Windows 只跑客户端
    import fcntl
except ImportError:  # pragma: no cover - 非 POSIX 平台
    fcntl = None  # type: ignore[assignment]


def _human_bytes(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} {unit}"


def _fmt_local(ts: float) -> str:
    """时间戳 → 北京时间 ISO 8601（``+08:00``，与 /history 同口径）。"""
    return datetime.fromtimestamp(float(ts), SHANGHAI).isoformat(timespec="seconds")


def _fmt_short(ts: float) -> str:
    """工具输出里的紧凑时间（``2026-12-21 09:12``）。"""
    return datetime.fromtimestamp(float(ts), SHANGHAI).strftime("%Y-%m-%d %H:%M")


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _safe_meta_int(value, *, maximum: int) -> int:
    """回收站 ``meta.json`` 数字字段 → 0..maximum 的 int（坏值按 0，不抛异常）。

    ``json.loads`` 默认接受 ``Infinity``/``NaN`` 与超长数字；``int()`` 对它们
    可能抛 ``OverflowError``/``ValueError``/``TypeError``。这里统一兜底并封顶，
    避免单条损坏记录阻断列表、清理或后续写入。
    """
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            return 0
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return 0
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 20:
            return 0
        try:
            parsed = int(text, 10)
        except (TypeError, ValueError, OverflowError):
            return 0
    else:
        return 0
    if parsed < 0:
        return 0
    cap = max(1, int(maximum))
    return min(parsed, cap)


def _meta_bytes_max() -> int:
    return max(int(config.TRASH_MAX_BYTES), int(config.MAX_TOTAL_BYTES), 1)


def _meta_files_max() -> int:
    return max(int(config.TRASH_MAX_ENTRIES), int(config.MAX_FILES),
               int(config.DELETE_MAX_ENTRIES), 1)


def _too_deep_text() -> str:
    return f"目标位置的目录层级超过上限（最多 {config.MAX_DEPTH} 层）"


def _too_long_text() -> str:
    return f"目标位置的路径长度超过上限（最多 {config.MAX_PATH_CHARS} 个字符）"


def _close_quiet(fd: int, what: str, *, effective: bool = True) -> None:
    """关闭 fd；失败只告警（effective=True 表示操作已生效，不能因收尾失败误报）。"""
    try:
        os.close(fd)
    except OSError as exc:
        if effective:
            logger.warning("{}关闭失败（操作已生效，忽略）：{!r}", what, exc)
        else:
            logger.warning("{}关闭失败：{!r}", what, exc)


def _fold(name: str) -> str:
    """重名判定口径：NFC + casefold（跨 Windows/macOS 大小写不敏感撞名）。"""
    import unicodedata

    return unicodedata.normalize("NFC", name).casefold()


def _line_count(body: bytes) -> int:
    if not body:
        return 0
    return body.count(b"\n") + (0 if body.endswith(b"\n") else 1)


def _truthy(value) -> bool:
    """严格真值：只有 True / 1 / "true"-like 才算真（"false" 不算）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Usage:
    """文档区当前用量（只统计合规的 ``.md`` 与目录）。"""

    files: int = 0
    dirs: int = 0
    bytes: int = 0


class NotesStore:
    """AI 文档区存储（构造零副作用：不建目录、不扫描）。"""

    def __init__(self, data_root: Path | str, *, now=None) -> None:
        self.root = Path(data_root)
        self.notes_root = self.root / config.DATA_DIR_NAME
        self.trash_root = self.root / config.TRASH_DIR_NAME
        self.tmp_root = self.root / config.TMP_DIR_NAME
        self._lock = threading.RLock()
        self._clock = now or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------ 读面（无锁）

    def tree(self) -> dict:
        """整棵文档树 + 全量统计（空文档区 = 200 空树，不是错误）。"""
        now = datetime.now(SHANGHAI)
        result = {
            "root": config.DATA_DIR_NAME,
            "generated_at": now.isoformat(timespec="seconds"),
            "counts": {"files": 0, "dirs": 0, "bytes": 0},
            "truncated": False,
            "children": [],
        }
        if not self.notes_root.is_dir():
            return result
        try:
            root_dev = os.stat(self.notes_root).st_dev
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        counts = Usage()
        budget = [config.TREE_MAX_ENTRIES]
        truncated = [False]

        def walk(dir_path: Path, rel_parts: tuple[str, ...], depth: int) -> list[dict]:
            try:
                entries = list(os.scandir(dir_path))
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            dirs: list[dict] = []
            files: list[dict] = []
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode) or info.st_dev != root_dev:
                    continue
                name = entry.name
                if not paths.segment_ok(name):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if name.lower().endswith(config.MARKDOWN_SUFFIX):
                        continue
                    if depth + 1 > config.MAX_DEPTH:
                        continue
                    counts.dirs += 1
                    if budget[0] <= 0:
                        truncated[0] = True
                        continue
                    budget[0] -= 1
                    children = walk(Path(entry.path), (*rel_parts, name), depth + 1)
                    dirs.append({
                        "type": "dir",
                        "name": name,
                        "path": "/".join((*rel_parts, name)),
                        "children": children,
                    })
                elif stat.S_ISREG(info.st_mode):
                    if not name.lower().endswith(config.MARKDOWN_SUFFIX):
                        continue
                    if depth + 1 > config.MAX_DEPTH:
                        continue
                    counts.files += 1
                    counts.bytes += int(info.st_size)
                    if budget[0] <= 0:
                        truncated[0] = True
                        continue
                    budget[0] -= 1
                    files.append({
                        "type": "file",
                        "name": name,
                        "path": "/".join((*rel_parts, name)),
                        "size": int(info.st_size),
                        "mtime": _fmt_local(info.st_mtime),
                    })
            dirs.sort(key=lambda item: item["name"])
            files.sort(key=lambda item: item["name"])
            return dirs + files

        result["children"] = walk(self.notes_root, (), 0)
        result["counts"] = {
            "files": counts.files,
            "dirs": counts.dirs,
            "bytes": counts.bytes,
        }
        result["truncated"] = bool(truncated[0])
        return result

    def read(self, path: str) -> dict:
        """单文件元信息 + 完整正文（≤ 256 KiB，不截断）。"""
        rel, parts = paths.normalize_relative(path, kind="file")
        with paths.open_root(self.notes_root, create=False) as (root_fd, dev):
            parent = paths.open_dir_chain(root_fd, dev, parts[:-1], create=False)
            try:
                fd, info = paths.open_file(parent, parts[-1])
                try:
                    raw = paths.read_all(fd)
                finally:
                    os.close(fd)
            finally:
                os.close(parent)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise UnsupportedType("笔记不是 UTF-8 文本，无法读取") from None
        return {
            "path": rel,
            "name": parts[-1],
            "size": len(raw),
            "mtime": _fmt_local(info.st_mtime),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "encoding": "utf-8",
            "content": text,
            "truncated": False,
        }

    def list_text(self, path: str = "") -> str:
        """``notes_list`` 的返回文本（目录在前、文件在后，单次最多 200 项）。"""
        rel = ""
        parts: list[str] = []
        if str(path or "").strip():
            rel, parts = paths.normalize_relative(path, kind="dir")
        if not self.notes_root.is_dir():
            return "（共 0 项）"
        with paths.open_root(self.notes_root, create=False) as (root_fd, dev):
            target = paths.open_dir_chain(root_fd, dev, parts, create=False)
            try:
                entries = self._scandir_compliant(target)
            finally:
                os.close(target)
        dirs = sorted(
            (name for name, info, is_dir in entries if is_dir and info is not None),
        )
        files = sorted(
            (item for item in entries if not item[2]),
        )
        rows: list[str] = []
        for name in dirs:
            rows.append(f"{name}/")
        for name, info, _ in files:
            assert info is not None
            rows.append(f"{name}  {_human_bytes(info.st_size)}  {_fmt_short(info.st_mtime)}")
        total = len(rows)
        shown = rows[:config.LIST_MAX_ENTRIES]
        lines = list(shown)
        if total > len(shown):
            lines.append(f"另有 {total - len(shown)} 项未列出，请用 path 缩小范围")
        lines.append(f"（共 {total} 项）")
        if rel:
            lines.insert(0, f"目录：{rel}/")
        return "\n".join(lines)

    def read_text(self, path: str, start_line: int = 1,
                  max_lines: int = config.READ_MAX_LINES) -> str:
        """``notes_read`` 的返回文本（自己分页，保证结果 < 执行边界 8000 字符）。"""
        data = self.read(path)
        text = data["content"]
        lines = text.split("\n")
        if text == "":
            lines = []
        total = len(lines)
        try:
            start = max(1, int(start_line))
        except (TypeError, ValueError):
            start = 1
        try:
            limit = max(1, int(max_lines))
        except (TypeError, ValueError):
            limit = config.READ_MAX_LINES
        limit = min(limit, config.READ_MAX_LINES)
        header = (
            f"文件：{data['path']}（共 {total} 行，{_human_bytes(data['size'])}，"
            f"更新于 {_fmt_short(_mtime_epoch(data['mtime']))}）"
        )
        if total == 0:
            return f"{header}\n\n（文件为空）"
        if start > total:
            return f"{header}\n\n（start_line={start} 超出文件行数，共 {total} 行）"
        end = min(total, start - 1 + limit)
        selected = lines[start - 1:end]
        body = "\n".join(selected)
        if len(body) > config.READ_MAX_CHARS:
            body = body[:config.READ_MAX_CHARS]
            end = start - 1 + body.count("\n") + 1
        if end < total:
            body += f"\n…（还有 {total - end} 行，继续读请用 start_line={end + 1}）"
        return f"{header}\n\n{body}"

    def search_text(self, query: str, path: str = "",
                    max_results: int = config.SEARCH_MAX_RESULTS_DEFAULT) -> str:
        """``notes_search`` 的返回文本：纯文件系统扫描，不建索引。

        只扫描合规 ``.md`` 文件与目录（跳过符号链接、隐藏项、非 ``.md`` 与
        特殊文件）；按文件名与正文做不区分大小写的子串匹配，结果按路径 +
        行号有序。返回文本限制在 ``SEARCH_MAX_CHARS`` 内（保证 < 8000）。
        """
        if not isinstance(query, str):
            raise InvalidPath("搜索关键词必须是非空字符串")
        display_query = " ".join(query.strip().split())
        needle = unicodedata.normalize("NFC", display_query).casefold()
        if not needle:
            raise InvalidPath("搜索关键词必须是非空字符串")
        if len(display_query) > 40:
            display_query = display_query[:40] + "…"
        raw_path = "" if path is None else path
        if not isinstance(raw_path, str):
            raise InvalidPath(PATH_INVALID_TEXT)
        prefix_parts: list[str] = []
        if raw_path.strip():
            _rel, prefix_parts = paths.normalize_relative(raw_path, kind="dir")
        try:
            if isinstance(max_results, bool):
                raise ValueError
            limit = int(max_results)
        except (TypeError, ValueError):
            limit = config.SEARCH_MAX_RESULTS_DEFAULT
        limit = min(max(limit, 1), config.SEARCH_MAX_RESULTS_MAX)
        if not self.notes_root.is_dir():
            return f"搜索「{display_query}」：共 0 条匹配"
        files: list[tuple[str, tuple[str, ...]]] = []
        with paths.open_root(self.notes_root, create=False) as (root_fd, dev):
            if prefix_parts:
                start_fd = paths.open_dir_chain(
                    root_fd, dev, prefix_parts, create=False)
            else:
                start_fd = os.dup(root_fd)
            try:
                self._collect_search_files(
                    start_fd, dev, tuple(prefix_parts), len(prefix_parts), files)
            finally:
                os.close(start_fd)
            files.sort(key=lambda item: item[0])
            total = 0
            shown: list[str] = []
            used = 0
            budget = max(200, config.SEARCH_MAX_CHARS - 200)
            for rel, parts in files:
                lines_hit: list[tuple[int, str]] = []
                if needle in parts[-1].casefold():
                    lines_hit.append((0, "（文件名匹配）"))
                try:
                    parent = paths.open_dir_chain(
                        root_fd, dev, parts[:-1], create=False)
                    try:
                        fd, _info = paths.open_file(parent, parts[-1])
                        try:
                            raw = paths.read_all(fd)
                        finally:
                            os.close(fd)
                    finally:
                        os.close(parent)
                    text = raw.decode("utf-8")
                except (NotesError, OSError, UnicodeDecodeError):
                    text = None
                if text is not None:
                    for index, line in enumerate(text.split("\n"), start=1):
                        if needle in line.casefold():
                            lines_hit.append((index, _search_snippet(line, needle)))
                for lineno, snippet in lines_hit:
                    total += 1
                    if len(shown) >= limit:
                        continue
                    row = f"{rel}:{lineno}: {snippet}"
                    if used + 1 + len(row) > budget:
                        continue
                    shown.append(row)
                    used += 1 + len(row)
        if total == 0:
            return f"搜索「{display_query}」：共 0 条匹配"
        header = f"搜索「{display_query}」：共 {total} 条匹配"
        if len(shown) < total:
            header += f"（显示前 {len(shown)} 条）"
            footer = (
                f"（还有 {total - len(shown)} 条未显示，"
                "可用 path 缩小范围或调大 max_results）"
            )
            return "\n".join([header, *shown, footer])
        return "\n".join([header, *shown])

    # ------------------------------------------------------------ 写面（串行）

    def write(self, path: str, content: str, mode: str = "replace") -> str:
        """写文件：``create`` / ``replace`` / ``append`` 三模式（原子替换）。"""
        if mode not in ("create", "replace", "append"):
            raise InvalidPath("写入模式不合法（create / replace / append）")
        if not isinstance(content, str):
            raise InvalidPath("content 必须是字符串")
        text = content.replace("\r\n", "\n").replace("\r", "\n")
        try:
            body = text.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidPath("内容不是合法的 UTF-8 文本") from None
        if len(body) > config.MAX_WRITE_BYTES:
            raise QuotaExceeded(
                f"单次写入超过 {_human_bytes(config.MAX_WRITE_BYTES)} 上限"
                f"（当前 {_human_bytes(len(body))}）"
            )
        if mode == "append" and not body:
            raise InvalidPath("内容为空，无法追加")
        rel, parts = paths.normalize_relative(path, kind="file")
        with self._write_guard():
            self._maybe_purge()
            with paths.open_root(self.notes_root, create=True) as (root_fd, dev):
                missing = paths.count_missing_dirs(root_fd, parts[:-1])
                usage = self._scan_usage()
                if usage.dirs + missing > config.MAX_DIRS:
                    raise QuotaExceeded(
                        f"目录数量已满（{usage.dirs} / {config.MAX_DIRS} 个目录）"
                    )
                parent = paths.open_dir_chain(root_fd, dev, parts[:-1], create=True)
                try:
                    info = paths.stat_entry(parent, parts[-1])
                    existed = info is not None
                    if existed and not stat.S_ISREG(info.st_mode):
                        raise InvalidPath("目标不是普通文件")
                    if existed and mode == "create":
                        raise Conflict(f"笔记已存在：{rel}")
                    if not existed and mode == "append":
                        raise NotFound("笔记不存在")
                    old = b""
                    if existed:
                        fd, _ = paths.open_file(parent, parts[-1])
                        try:
                            old = paths.read_all(fd)
                        finally:
                            os.close(fd)
                    if mode == "append":
                        if old and not old.endswith(b"\n"):
                            body = old + b"\n" + body
                        else:
                            body = old + body
                    if len(body) > config.MAX_FILE_BYTES:
                        raise QuotaExceeded(
                            f"单文件超过 {_human_bytes(config.MAX_FILE_BYTES)} 上限"
                            f"（当前 {_human_bytes(len(body))}）"
                        )
                    if existed and body == old:
                        return f"内容未变化：{rel}"
                    files_after = usage.files + (0 if existed else 1)
                    if files_after > config.MAX_FILES:
                        raise QuotaExceeded(
                            f"笔记数量已满（{usage.files} / {config.MAX_FILES} 个文件），"
                            "请先删除一些笔记"
                        )
                    total_after = usage.bytes - (len(old) if existed else 0) + len(body)
                    if total_after > config.MAX_TOTAL_BYTES:
                        raise QuotaExceeded(
                            f"笔记总量已满（{_human_bytes(total_after)} / "
                            f"{_human_bytes(config.MAX_TOTAL_BYTES)}），请先删除一些笔记"
                        )
                    self._collision_check(parent, parts[-1], allow_same=existed)
                    snapshot_path = None
                    if existed and len(old) >= config.PREWRITE_MIN_BYTES:
                        # 覆盖前快照（P0 安全措施）：旧内容进回收站，可 notes_restore
                        snapshot_path = self._trash_snapshot(rel, parts, old)
                    try:
                        self._atomic_replace(parent, parts[-1], body, dev)
                    except BaseException:
                        if snapshot_path is not None:
                            shutil.rmtree(snapshot_path, ignore_errors=True)
                        raise
                    if snapshot_path is not None:
                        try:
                            self._trim_prewrite(rel)
                        except Exception as exc:  # noqa: BLE001 — 清理旧快照失败不影响已完成的写入
                            logger.warning("笔记旧覆盖快照清理失败（本次跳过）：{!r}", exc)
                    written = paths.stat_entry(parent, parts[-1])
                    assert written is not None
                finally:
                    os.close(parent)
        logger.info(
            "笔记写入：path={} mode={} bytes={}", rel, mode, len(body))
        return (
            f"已写入 {rel}（{len(body)} 字节，共 {_line_count(body)} 行；"
            f"更新于 {_fmt_short(written.st_mtime)}）"
        )

    def mkdir(self, path: str) -> str:
        """建目录（自动建父级；已存在不报错）。"""
        rel, parts = paths.normalize_relative(path, kind="dir")
        with self._write_guard():
            self._maybe_purge()
            with paths.open_root(self.notes_root, create=True) as (root_fd, dev):
                missing = paths.count_missing_dirs(root_fd, parts)
                usage = self._scan_usage()
                if usage.dirs + missing > config.MAX_DIRS:
                    raise QuotaExceeded(
                        f"目录数量已满（{usage.dirs} / {config.MAX_DIRS} 个目录）"
                    )
                parent = paths.open_dir_chain(root_fd, dev, parts[:-1], create=True)
                try:
                    info = paths.stat_entry(parent, parts[-1])
                    if info is not None:
                        if not stat.S_ISDIR(info.st_mode):
                            raise Conflict(f"同名文件已存在：{rel}")
                        return f"目录已存在：{rel}/"
                    self._collision_check(parent, parts[-1], allow_same=False)
                    os.mkdir(parts[-1], 0o700, dir_fd=parent)
                    os.fsync(parent)
                finally:
                    os.close(parent)
        logger.info("笔记建目录：path={}", rel)
        return f"已创建目录 {rel}/"

    def move(self, from_path: str, to_path: str) -> str:
        """移动/重命名文件或目录（目标必须不存在，不自动建父级）。

        只操作合规条目：先用 fd 安全 lstat 源条目判断真实类型，再按类型校验
        源/目标路径：只允许文件与文件互移（合规 ``.md``）、目录与目录互移
        （不得以 ``.md`` 结尾）；源目录含不合规条目（非 ``.md``、不合规名字、
        符号链接、特殊文件等）时拒绝；符号链接、设备、FIFO 等特殊条目一律
        拒绝。目录按目标位置的层级与整路径长度重新校验整棵子树，超限拒绝且
        源位置不动。
        """
        src_rel, src_parts = paths.normalize_relative(from_path, kind="any")
        with self._write_guard():
            self._maybe_purge()
            with paths.open_root(self.notes_root, create=False) as (root_fd, dev):
                src_parent = paths.open_dir_chain(root_fd, dev, src_parts[:-1], create=False)
                try:
                    info = paths.stat_entry(src_parent, src_parts[-1])
                    if info is None:
                        raise NotFound("笔记不存在")
                    if stat.S_ISREG(info.st_mode):
                        if (not src_parts[-1].lower().endswith(config.MARKDOWN_SUFFIX)
                                or int(info.st_size) > config.MAX_FILE_BYTES):
                            raise InvalidPath(NOT_MANAGED_TEXT)
                        dst_rel, dst_parts = paths.normalize_relative(to_path, kind="file")
                        is_dir = False
                    elif stat.S_ISDIR(info.st_mode):
                        if src_parts[-1].lower().endswith(config.MARKDOWN_SUFFIX):
                            raise InvalidPath(
                                f"目录名不能以 {config.MARKDOWN_SUFFIX} 结尾")
                        dst_rel, dst_parts = paths.normalize_relative(to_path, kind="dir")
                        is_dir = True
                    else:
                        raise InvalidPath(NOT_MANAGED_TEXT)
                    if is_dir and len(dst_parts) > len(src_parts):
                        folded_src = [_fold(part) for part in src_parts]
                        folded_dst = [_fold(part) for part in dst_parts[:len(src_parts)]]
                        if folded_src == folded_dst:
                            raise InvalidPath("不能把目录移动到它自己的子目录里")
                    try:
                        if dst_parts[:-1]:
                            dst_parent = paths.open_dir_chain(
                                root_fd, dev, dst_parts[:-1], create=False)
                        else:
                            dst_parent = os.dup(root_fd)
                    except NotFound:
                        raise NotFound("目标父目录不存在") from None
                    try:
                        if paths.stat_entry(dst_parent, dst_parts[-1]) is not None:
                            raise Conflict(f"目标已存在：{dst_rel}")
                        self._collision_check(dst_parent, dst_parts[-1], allow_same=False)
                        if is_dir:
                            (_entries, _dirs, _files, _size,
                             max_rel_depth, max_rel_chars) = self._inspect_subtree(
                                src_parent, src_parts[-1], dev, limit=None)
                            if len(dst_parts) + max_rel_depth > config.MAX_DEPTH:
                                raise InvalidPath(_too_deep_text())
                            if (_entries > 0
                                    and len(dst_rel) + 1 + max_rel_chars
                                    > config.MAX_PATH_CHARS):
                                raise InvalidPath(_too_long_text())
                        try:
                            os.rename(
                                src_parts[-1], dst_parts[-1],
                                src_dir_fd=src_parent, dst_dir_fd=dst_parent)
                            os.fsync(dst_parent)
                            os.fsync(src_parent)
                        except OSError as exc:
                            raise paths.map_os_error(exc) from None
                    finally:
                        os.close(dst_parent)
                finally:
                    os.close(src_parent)
        logger.info("笔记移动：{} -> {}", src_rel, dst_rel)
        return f"已移动 {src_rel} → {dst_rel}"

    def delete(self, path: str, recursive: bool = False) -> str:
        """删除到回收站（目录需 ``recursive``，子树 > 50 项要求分批）。

        只接受合规 ``.md`` 文件或只含合规条目的目录；手工放入的非 ``.md``、
        不合规名字、符号链接与特殊文件一律拒绝，不替运维清理这些文件。
        """
        rel, parts = paths.normalize_relative(path, kind="any")
        with self._write_guard():
            self._maybe_purge()
            with paths.open_root(self.notes_root, create=False) as (root_fd, dev):
                parent = paths.open_dir_chain(root_fd, dev, parts[:-1], create=False)
                try:
                    info = paths.stat_entry(parent, parts[-1])
                    if info is None:
                        raise NotFound("笔记不存在")
                    if stat.S_ISDIR(info.st_mode):
                        if parts[-1].lower().endswith(config.MARKDOWN_SUFFIX):
                            raise InvalidPath(
                                f"目录名不能以 {config.MARKDOWN_SUFFIX} 结尾")
                        if not _truthy(recursive):
                            raise Conflict("目标是目录，删除目录需要 recursive=true")
                        (count, _dirs, _files, size,
                         max_rel_depth, max_rel_chars) = self._inspect_subtree(
                            parent, parts[-1], dev, limit=config.DELETE_MAX_ENTRIES)
                        if count > config.DELETE_MAX_ENTRIES:
                            raise Conflict(
                                f"目录太大（{count} 项），请先分批删除")
                        if len(parts) + max_rel_depth > config.MAX_DEPTH:
                            raise InvalidPath(DIRTY_DIR_TEXT)
                        if (count > 0
                                and len(rel) + 1 + max_rel_chars
                                > config.MAX_PATH_CHARS):
                            raise InvalidPath(DIRTY_DIR_TEXT)
                        self._trash_move(rel, parts, parent, count, size)
                    elif stat.S_ISREG(info.st_mode):
                        if (not parts[-1].lower().endswith(config.MARKDOWN_SUFFIX)
                                or int(info.st_size) > config.MAX_FILE_BYTES):
                            raise InvalidPath(NOT_MANAGED_TEXT)
                        self._trash_move(rel, parts, parent, 1, int(info.st_size))
                    else:
                        raise InvalidPath(NOT_MANAGED_TEXT)
                finally:
                    os.close(parent)
        logger.info("笔记删除（进回收站）：path={}", rel)
        return (
            f"已移入回收站：{rel}（{config.TRASH_RETENTION_DAYS} 天内可用 "
            "notes_restore 恢复）"
        )

    def restore(self, path: str) -> str:
        """按路径恢复回收站里最新一份记录（目标已存在则拒绝）。

        只接受合规 ``.md`` 文件路径或目录路径；记录的实际条目类型必须与路径
        期望一致（文件记录不能恢复成目录，反之亦然；``prewrite`` 只针对
        文件），损坏/不合规记录拒绝并给固定文案。恢复前检查目标不存在、撞名、
        配额、目录层级与子树合规性。
        """
        rel, parts = paths.normalize_relative(path, kind="any")
        expect_file = parts[-1].lower().endswith(config.MARKDOWN_SUFFIX)
        with self._write_guard():
            records = [
                item for item in self._trash_records()
                if item[1].get("original_path") == rel
                and item[1].get("kind") in ("delete", "prewrite")
            ]
            if not records:
                raise NotFound("回收站里没有这篇笔记")
            record_name, meta, record_path = records[-1]
            kind = meta.get("kind")
            if kind == "prewrite" and not expect_file:
                raise Conflict(RESTORE_MISMATCH_TEXT)
            if _parse_ts(meta.get("deleted_at")) is None:
                raise Conflict(RESTORE_BROKEN_TEXT)
            restored = False
            with self._open_trash(
                    create=False, close_effective=lambda: restored) as (
                    trash_fd, trash_dev):
                try:
                    rec_fd = paths.open_subdir(
                        trash_fd, record_name, trash_dev, create=False)
                except (InvalidPath, NotFound):
                    raise Conflict(RESTORE_BROKEN_TEXT) from None
                try:
                    try:
                        payload_fd = paths.open_subdir(
                            rec_fd, "payload", trash_dev, create=False)
                    except (InvalidPath, NotFound):
                        raise Conflict(RESTORE_BROKEN_TEXT) from None
                    try:
                        try:
                            payload_parent = paths.open_dir_chain(
                                payload_fd, trash_dev, parts[:-1], create=False)
                        except (InvalidPath, NotFound):
                            raise Conflict(RESTORE_BROKEN_TEXT) from None
                        try:
                            try:
                                info = paths.stat_entry(payload_parent, parts[-1])
                            except InvalidPath:
                                raise Conflict(RESTORE_BROKEN_TEXT) from None
                            if info is None:
                                raise NotFound("回收站里的备份已损坏")
                            if expect_file:
                                if stat.S_ISDIR(info.st_mode):
                                    raise Conflict(RESTORE_MISMATCH_TEXT)
                                if not stat.S_ISREG(info.st_mode):
                                    raise Conflict(RESTORE_BROKEN_TEXT)
                                size = int(info.st_size)
                                if size > config.MAX_FILE_BYTES:
                                    raise QuotaExceeded(
                                        f"单文件超过 {_human_bytes(config.MAX_FILE_BYTES)} 上限"
                                        f"（当前 {_human_bytes(size)}）")
                                added_dirs, added_files, added_bytes = 0, 1, size
                            else:
                                if stat.S_ISREG(info.st_mode):
                                    raise Conflict(RESTORE_MISMATCH_TEXT)
                                if not stat.S_ISDIR(info.st_mode):
                                    raise Conflict(RESTORE_BROKEN_TEXT)
                                try:
                                    dir_fd = paths.open_subdir(
                                        payload_parent, parts[-1], trash_dev,
                                        create=False)
                                except (InvalidPath, NotFound):
                                    raise Conflict(RESTORE_BROKEN_TEXT) from None
                                try:
                                    try:
                                        (_entries, sub_dirs, sub_files, sub_bytes,
                                         max_rel_depth, max_rel_chars) = (
                                            self._inspect_dir_fd(
                                                dir_fd, trash_dev, limit=None))
                                    except InvalidPath as exc:
                                        if str(exc) == _too_deep_text():
                                            raise
                                        raise Conflict(RESTORE_BROKEN_TEXT) from None
                                    except (QuotaExceeded, NotFound):
                                        raise Conflict(RESTORE_BROKEN_TEXT) from None
                                finally:
                                    _close_quiet(dir_fd, "回收站目录", effective=restored)
                                if len(parts) + max_rel_depth > config.MAX_DEPTH:
                                    raise InvalidPath(_too_deep_text())
                                if (_entries > 0
                                        and len(rel) + 1 + max_rel_chars
                                        > config.MAX_PATH_CHARS):
                                    raise InvalidPath(_too_long_text())
                                added_dirs = 1 + sub_dirs
                                added_files = sub_files
                                added_bytes = sub_bytes
                            with paths.open_root(self.notes_root, create=True) as (
                                    root_fd, dev):
                                missing = paths.count_missing_dirs(root_fd, parts[:-1])
                                usage = self._scan_usage()
                                if usage.dirs + missing + added_dirs > config.MAX_DIRS:
                                    raise QuotaExceeded(
                                        f"目录数量已满（{usage.dirs} / {config.MAX_DIRS} 个目录）"
                                    )
                                if usage.files + added_files > config.MAX_FILES:
                                    raise QuotaExceeded(
                                        f"笔记数量已满（{usage.files} / "
                                        f"{config.MAX_FILES} 个文件），请先删除一些笔记"
                                    )
                                total_after = usage.bytes + added_bytes
                                if total_after > config.MAX_TOTAL_BYTES:
                                    raise QuotaExceeded(
                                        f"笔记总量已满（{_human_bytes(total_after)} / "
                                        f"{_human_bytes(config.MAX_TOTAL_BYTES)}），"
                                        "请先删除一些笔记"
                                    )
                                parent = paths.open_dir_chain(
                                    root_fd, dev, parts[:-1], create=True)
                                try:
                                    if paths.stat_entry(parent, parts[-1]) is not None:
                                        raise Conflict("目标已存在，先移动或删除它")
                                    self._collision_check(
                                        parent, parts[-1], allow_same=False)
                                    try:
                                        os.rename(
                                            parts[-1], parts[-1],
                                            src_dir_fd=payload_parent,
                                            dst_dir_fd=parent)
                                    except OSError as exc:
                                        if getattr(exc, "errno", None) == errno.EXDEV:
                                            raise Unavailable(
                                                "回收站与文档区不在同一文件系统") from None
                                        raise paths.map_os_error(exc) from None
                                    restored = True
                                    try:
                                        os.fsync(parent)
                                    except OSError as exc:
                                        logger.warning(
                                            "笔记恢复后的目录 fsync 失败（恢复已生效）：{!r}",
                                            exc)
                                finally:
                                    _close_quiet(
                                        parent, "笔记恢复目标目录", effective=restored)
                        finally:
                            _close_quiet(
                                payload_parent, "回收站 payload 目录", effective=restored)
                    finally:
                        _close_quiet(payload_fd, "回收站 payload", effective=restored)
                finally:
                    _close_quiet(rec_fd, "回收站记录目录", effective=restored)
            shutil.rmtree(record_path, ignore_errors=True)
        deleted_at = str(meta.get("deleted_at") or "")
        try:
            restored_at_text = _fmt_short(_mtime_epoch(deleted_at))
        except (OverflowError, OSError, ValueError, TypeError):
            restored_at_text = deleted_at
        logger.info("笔记恢复：path={} 回收于={}", rel, deleted_at)
        return f"已恢复 {rel}（回收于 {restored_at_text}）"

    def trash_list_text(self) -> str:
        """``notes_trash_list`` 的返回文本（新→旧，条数与字符数均有上限）。"""
        records = self._trash_records()
        if not records:
            return "回收站是空的"
        now_ts = self._clock().timestamp()
        rows: list[str] = []
        invalid = 0
        for _name, meta, _path in reversed(records):
            original = meta.get("original_path")
            kind = meta.get("kind")
            deleted = _parse_ts(meta.get("deleted_at"))
            if (not isinstance(original, str)
                    or kind not in ("delete", "prewrite") or deleted is None):
                invalid += 1
                continue
            try:
                rel, _parts = paths.normalize_relative(original, kind="any")
            except NotesError:
                invalid += 1
                continue
            if rel != original:
                invalid += 1
                continue
            try:
                expires = deleted + timedelta(days=config.TRASH_RETENTION_DAYS)
                deleted_ts = deleted.timestamp()
                expires_ts = expires.timestamp()
                deleted_text = _fmt_short(deleted_ts)
                expires_text = _fmt_short(expires_ts)
                remaining = max(0, math.ceil((expires_ts - now_ts) / 86400))
            except (OverflowError, OSError, ValueError, TypeError):
                invalid += 1
                continue
            size = _safe_meta_int(meta.get("bytes"), maximum=_meta_bytes_max())
            files = _safe_meta_int(meta.get("files"), maximum=_meta_files_max())
            detail = _human_bytes(size)
            if kind == "delete" and files > 1:
                detail += f"，{files} 项"
            rows.append(
                f"[{kind}] {rel}（{detail}）删除于 "
                f"{deleted_text}，剩余 {remaining} 天"
                f"（到期 {expires_text}）"
            )
        if not rows:
            return (
                f"回收站有 {invalid} 条记录，但均已损坏或格式不合规，无法列出"
                "（可用 notes_trash_empty 清空回收站）"
            )
        total = len(rows)
        budget = max(200, config.TRASH_LIST_MAX_CHARS - 200)
        header = (
            f"回收站共 {total} 条记录（按删除时间从新到旧，保留 "
            f"{config.TRASH_RETENTION_DAYS} 天）："
        )
        lines = [header]
        used = len(header)
        shown = 0
        for row in rows:
            if shown >= config.TRASH_LIST_MAX_ENTRIES:
                break
            if used + 1 + len(row) > budget:
                break
            lines.append(row)
            used += 1 + len(row)
            shown += 1
        notes: list[str] = []
        if total > shown:
            notes.append(f"（还有 {total - shown} 条未列出，仅显示前 {shown} 条）")
        if invalid:
            notes.append(f"（另有 {invalid} 条记录已损坏或格式不合规，未列出）")
        lines.extend(notes)
        return "\n".join(lines)

    def trash_empty(self, confirm=False) -> str:
        """永久清空回收站（需显式布尔 ``confirm=True``；同时清理临时区残留）。"""
        if confirm is not True:
            raise Conflict(
                "清空回收站需要显式确认：请传 confirm=true（本次未删除任何内容）")
        with self._write_guard():
            now = self._clock()
            deleted = 0
            freed = 0
            failed = 0
            root_info = None
            try:
                root_info = os.lstat(self.trash_root)
            except FileNotFoundError:
                root_info = None
            except OSError as exc:
                logger.error("笔记回收站清空失败（无法读取回收站目录）：{!r}", exc)
                raise Unavailable(TRASH_UNAVAILABLE_TEXT) from None
            if root_info is not None:
                if (stat.S_ISLNK(root_info.st_mode)
                        or not stat.S_ISDIR(root_info.st_mode)):
                    logger.error("笔记回收站清空被拒绝：回收站路径不是普通目录")
                    raise Unavailable(TRASH_UNAVAILABLE_TEXT)
                try:
                    fd = os.open(
                        os.fspath(self.trash_root),
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                except OSError as exc:
                    logger.error("笔记回收站清空失败（无法打开回收站目录）：{!r}", exc)
                    raise paths.map_os_error(exc) from None
                try:
                    try:
                        names = sorted(os.listdir(fd))
                    except OSError as exc:
                        logger.error("笔记回收站清空失败（无法列出回收站目录）：{!r}", exc)
                        raise paths.map_os_error(exc) from None
                    for name in names:
                        try:
                            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            failed += 1
                            logger.error("笔记回收站清空：读取条目失败：{!r}", exc)
                            continue
                        path = self.trash_root / name
                        try:
                            if stat.S_ISLNK(info.st_mode):
                                os.unlink(name, dir_fd=fd)  # 只删链接本身，不跟随
                                deleted += 1
                            elif stat.S_ISDIR(info.st_mode):
                                freed += _tree_bytes_no_follow(path)
                                shutil.rmtree(path)
                                deleted += 1
                            else:
                                freed += max(0, int(info.st_size))
                                os.unlink(name, dir_fd=fd)
                                deleted += 1
                        except OSError as exc:
                            failed += 1
                            logger.error("笔记回收站清空：删除条目失败：{!r}", exc)
                finally:
                    os.close(fd)
            self._purge_tmp(now)
            if failed:
                logger.error(
                    "笔记回收站清空未完成：已删除 {} 条，{} 条删除失败",
                    deleted, failed)
                raise Unavailable(
                    f"清空回收站未完成：已删除 {deleted} 条，"
                    f"{failed} 条删除失败，请稍后重试")
            if deleted == 0:
                return "回收站已经是空的"
            logger.info(
                "笔记回收站已清空：删除 {} 条记录，释放 {} 字节", deleted, freed)
            return f"已清空回收站：删除 {deleted} 条记录，释放 {_human_bytes(freed)}"

    # ------------------------------------------------------------ 内部：锁与清理

    @contextlib.contextmanager
    def _write_guard(self):
        """进程内 RLock + 跨进程有界非阻塞锁（拿不到即失败，不阻塞）。"""
        with self._lock:
            if fcntl is None:  # pragma: no cover - 服务端限定 POSIX
                yield
                return
            state_dir = self.root / "state"
            try:
                os.makedirs(state_dir, mode=0o700, exist_ok=True)
                fd = os.open(
                    os.fspath(state_dir / (config.LOCK_NAME + ".lock")),
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            deadline = time.monotonic() + config.WRITE_LOCK_BUDGET_S
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            logger.warning("笔记写锁在预算内未获取（有界非阻塞）")
                            raise Unavailable(BUSY_TEXT) from None
                        time.sleep(config.LOCK_RETRY_INTERVAL_S)
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def _read_state(self) -> dict:
        from src.storage import governance

        try:
            return governance.read_state(self.root, config.STATE_NAME)
        except Exception as exc:  # noqa: BLE001 — 状态坏了不阻塞写入
            logger.warning("笔记状态读取失败（按首次清理处理）：{!r}", exc)
            return {"schema_version": 1}

    def _maybe_purge(self) -> None:
        """机会式清理：距上次清理超过 1 小时才真正扫回收站（不新增时钟任务）。"""
        try:
            state = self._read_state()
            last = _parse_ts(state.get("last_purge_at"))
            now = self._clock()
            if last is not None and (now - last).total_seconds() < config.PURGE_INTERVAL_S:
                return
            self._purge_trash(now)
            from src.storage import governance

            governance.write_state(
                self.root, config.STATE_NAME,
                {"last_purge_at": now.isoformat(timespec="seconds")})
        except Exception as exc:  # noqa: BLE001 — 清理失败（含坏记录）不阻塞本次写入
            logger.warning("笔记回收站清理失败（本次跳过）：{!r}", exc)

    def purge_now(self) -> None:
        """显式清理（运维/测试用；等价于「到期 + 超限」一次全量）。"""
        with self._write_guard():
            self._purge_trash(self._clock())

    def _purge_trash(self, now: datetime) -> None:
        cutoff = now - timedelta(days=config.TRASH_RETENTION_DAYS)
        records = self._trash_records()
        kept: list[tuple[str, dict, Path, int]] = []
        for name, meta, path in records:
            try:
                deleted = _parse_ts(meta.get("deleted_at"))
                size = _safe_meta_int(meta.get("bytes"), maximum=_meta_bytes_max())
                if deleted is not None and deleted < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
                    continue
                kept.append((name, meta, path, size))
            except Exception as exc:  # noqa: BLE001 — 单条坏记录不阻断清理
                logger.warning("笔记回收站清理跳过坏记录：{!r}", exc)
                continue
        while len(kept) > config.TRASH_MAX_ENTRIES:
            _, _, path, _ = kept.pop(0)
            shutil.rmtree(path, ignore_errors=True)
        total = sum(item[3] for item in kept)
        while kept and total > config.TRASH_MAX_BYTES:
            _, _, path, size = kept.pop(0)
            shutil.rmtree(path, ignore_errors=True)
            total -= size
        self._purge_tmp(now)

    def _purge_tmp(self, now: datetime) -> None:
        try:
            root_info = os.lstat(self.tmp_root)
        except OSError:
            return
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            return  # 不跟随符号链接或异常路径
        cutoff = now.timestamp() - config.TMP_MAX_AGE_S
        try:
            entries = list(os.scandir(self.tmp_root))
        except OSError:
            return
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)

    # ------------------------------------------------------------ 内部：扫描

    def _scan_usage(self) -> Usage:
        """全量扫描文档区（合规 ``.md`` 与目录；跳过符号链接与外挂载点）。"""
        usage = Usage()
        if not self.notes_root.is_dir():
            return usage
        try:
            root_dev = os.stat(self.notes_root).st_dev
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        stack: list[tuple[Path, int]] = [(self.notes_root, 0)]
        while stack:
            current, depth = stack.pop()
            try:
                entries = list(os.scandir(current))
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode) or info.st_dev != root_dev:
                    continue
                name = entry.name
                if not paths.segment_ok(name):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if name.lower().endswith(config.MARKDOWN_SUFFIX):
                        continue
                    if depth + 1 > config.MAX_DEPTH:
                        continue
                    usage.dirs += 1
                    stack.append((Path(entry.path), depth + 1))
                elif stat.S_ISREG(info.st_mode):
                    if not name.lower().endswith(config.MARKDOWN_SUFFIX):
                        continue
                    if depth + 1 > config.MAX_DEPTH:
                        continue
                    usage.files += 1
                    usage.bytes += int(info.st_size)
        return usage

    def _scandir_compliant(self, dir_fd: int):
        """打开目录 fd → [(name, stat, is_dir)]（跳过符号链接与不合规名字）。"""
        try:
            names = os.listdir(dir_fd)
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        rows = []
        for name in names:
            if not paths.segment_ok(name):
                continue
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode):
                if name.lower().endswith(config.MARKDOWN_SUFFIX):
                    continue
                rows.append((name, info, True))
            elif stat.S_ISREG(info.st_mode) and name.lower().endswith(
                    config.MARKDOWN_SUFFIX):
                rows.append((name, info, False))
        return rows

    def _inspect_subtree(self, parent_fd: int, name: str, root_dev: int, *,
                         limit: int | None
                         ) -> tuple[int, int, int, int, int, int]:
        """打开目录条目（``O_NOFOLLOW``）并扫描整棵子树；任何不合规条目即拒绝。"""
        try:
            fd = paths.open_subdir(parent_fd, name, root_dev, create=False)
        except NotesError:
            raise InvalidPath(DIRTY_DIR_TEXT) from None
        try:
            return self._inspect_dir_fd(fd, root_dev, limit=limit)
        finally:
            os.close(fd)

    def _inspect_dir_fd(self, dir_fd: int, root_dev: int, *,
                        limit: int | None
                        ) -> tuple[int, int, int, int, int, int]:
        """扫描已打开目录的子树，返回
        (entries, dirs, files, bytes, 最大相对层级, 最长相对子路径字符数)。

        只接受合规目录与合规 ``.md`` 普通文件；符号链接、非 ``.md``、隐藏名、
        保留名、特殊文件、跨设备条目或超单文件上限的条目一律抛
        ``InvalidPath(DIRTY_DIR_TEXT)``。层级与整路径长度由调用方按目标位置
        校验（这样历史上超深的目录可以移到浅层恢复）。``limit`` 非 None 时
        条目数超过即早退（只用于删除目录的分批上限判断）。
        """
        return self._scan_dir_fd(dir_fd, root_dev, (), limit=limit)

    def _scan_dir_fd(self, dir_fd: int, root_dev: int,
                     rel_prefix: tuple[str, ...], *,
                     limit: int | None) -> tuple[int, int, int, int, int, int]:
        entries = dirs = files = size = 0
        max_rel_depth = 0
        max_rel_chars = 0
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        for name in names:
            if not paths.segment_ok(name):
                raise InvalidPath(DIRTY_DIR_TEXT)
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            if stat.S_ISLNK(info.st_mode) or info.st_dev != root_dev:
                raise InvalidPath(DIRTY_DIR_TEXT)
            entry_rel = (*rel_prefix, name)
            entry_depth = len(entry_rel)
            if entry_depth > config.MAX_DEPTH:
                # 任何合法目标（目录本身至少第 1 层）都不可能容纳：提前拒绝，
                # 同时把递归深度锁在有限层，避免极深子树触发 RecursionError。
                raise InvalidPath(_too_deep_text())
            entry_chars = len("/".join(entry_rel))
            if entry_depth > max_rel_depth:
                max_rel_depth = entry_depth
            if entry_chars > max_rel_chars:
                max_rel_chars = entry_chars
            if stat.S_ISDIR(info.st_mode):
                if name.lower().endswith(config.MARKDOWN_SUFFIX):
                    raise InvalidPath(DIRTY_DIR_TEXT)
                entries += 1
                dirs += 1
                if limit is not None and entries > limit:
                    return (entries, dirs, files, size,
                            max_rel_depth, max_rel_chars)
                try:
                    child_fd = paths.open_subdir(dir_fd, name, root_dev, create=False)
                except NotesError:
                    raise InvalidPath(DIRTY_DIR_TEXT) from None
                try:
                    (sub_entries, sub_dirs, sub_files, sub_size,
                     sub_depth, sub_chars) = self._scan_dir_fd(
                        child_fd, root_dev, entry_rel, limit=limit)
                finally:
                    os.close(child_fd)
                entries += sub_entries
                dirs += sub_dirs
                files += sub_files
                size += sub_size
                if sub_depth > max_rel_depth:
                    max_rel_depth = sub_depth
                if sub_chars > max_rel_chars:
                    max_rel_chars = sub_chars
                if limit is not None and entries > limit:
                    return (entries, dirs, files, size,
                            max_rel_depth, max_rel_chars)
            elif stat.S_ISREG(info.st_mode):
                if not name.lower().endswith(config.MARKDOWN_SUFFIX):
                    raise InvalidPath(DIRTY_DIR_TEXT)
                if int(info.st_size) > config.MAX_FILE_BYTES:
                    raise InvalidPath(DIRTY_DIR_TEXT)
                entries += 1
                files += 1
                size += int(info.st_size)
                if limit is not None and entries > limit:
                    return (entries, dirs, files, size,
                            max_rel_depth, max_rel_chars)
            else:
                raise InvalidPath(DIRTY_DIR_TEXT)
        return entries, dirs, files, size, max_rel_depth, max_rel_chars

    def _collect_search_files(self, dir_fd: int, root_dev: int,
                              base_parts: tuple[str, ...], depth: int,
                              out: list[tuple[str, tuple[str, ...]]]) -> None:
        """收集搜索范围内的合规 ``.md`` 文件（跳过符号链接与不合规条目）。"""
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        for name in names:
            if not paths.segment_ok(name):
                continue
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or info.st_dev != root_dev:
                continue
            if stat.S_ISDIR(info.st_mode):
                if name.lower().endswith(config.MARKDOWN_SUFFIX):
                    continue
                if depth + 1 > config.MAX_DEPTH:
                    continue
                try:
                    child_fd = paths.open_subdir(dir_fd, name, root_dev, create=False)
                except NotesError:
                    continue
                try:
                    self._collect_search_files(
                        child_fd, root_dev, (*base_parts, name), depth + 1, out)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(info.st_mode):
                if not name.lower().endswith(config.MARKDOWN_SUFFIX):
                    continue
                if depth + 1 > config.MAX_DEPTH:
                    continue
                out.append(("/".join((*base_parts, name)), (*base_parts, name)))

    # ------------------------------------------------------------ 内部：写

    def _collision_check(self, parent_fd: int, name: str, *,
                         allow_same: bool) -> None:
        """同目录 NFC+casefold 唯一（防大小写不敏感平台撞名）。"""
        try:
            names = os.listdir(parent_fd)
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        folded = _fold(name)
        for existing in names:
            if existing == name and allow_same:
                continue
            if _fold(existing) == folded:
                raise Conflict(f"已有同名笔记（大小写不敏感）：{existing}")

    def _atomic_replace(self, parent_fd: int, name: str, body: bytes,
                        notes_dev: int) -> None:
        """临时文件 + fsync + rename + 目录 fsync（同文件系统原子替换）。

        rename 之前的失败按写入失败处理；rename 已生效后的目录 fsync 或 fd 关闭
        失败只记告警并视为成功——目标已是新内容，不能误报失败再让上层回滚快照。
        """
        moved = False
        with paths.open_root(self.tmp_root, create=True) as (tmp_fd, tmp_dev):
            if tmp_dev != notes_dev:
                raise Unavailable("笔记临时区与文档区不在同一文件系统")
            tmp_name = ".write-" + uuid.uuid4().hex
            try:
                fd = os.open(
                    tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=tmp_fd)
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            try:
                try:
                    with os.fdopen(fd, "wb", closefd=False) as stream:
                        stream.write(body)
                        stream.flush()
                        os.fsync(fd)
                except OSError as exc:
                    raise paths.map_os_error(exc) from None
                try:
                    os.rename(tmp_name, name, src_dir_fd=tmp_fd, dst_dir_fd=parent_fd)
                except OSError as exc:
                    if getattr(exc, "errno", None) == errno.EXDEV:
                        raise Unavailable("笔记临时区与文档区不在同一文件系统") from None
                    raise paths.map_os_error(exc) from None
                moved = True
                try:
                    os.fsync(parent_fd)
                except OSError as exc:
                    logger.warning("笔记替换后的目录 fsync 失败（写入已生效）：{!r}", exc)
            finally:
                try:
                    os.close(fd)
                except OSError as exc:
                    logger.warning(
                        "笔记临时文件关闭失败（{}）：{!r}",
                        "写入已生效" if moved else "写入未生效", exc)
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=tmp_fd)

    # ------------------------------------------------------------ 内部：回收站

    @contextlib.contextmanager
    def _open_trash(self, *, create: bool, close_effective=None):
        """安全打开回收站根：拒绝符号链接/非目录，逐段访问都不跟随链接。"""
        if create:
            try:
                os.makedirs(self.trash_root.parent, mode=0o700, exist_ok=True)
                try:
                    os.mkdir(self.trash_root, 0o700)
                except FileExistsError:
                    pass
            except OSError as exc:
                raise paths.map_os_error(exc) from None
        try:
            info = os.lstat(self.trash_root)
        except FileNotFoundError:
            raise NotFound("回收站不存在") from None
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise Unavailable(TRASH_UNAVAILABLE_TEXT)
        try:
            fd = os.open(
                os.fspath(self.trash_root),
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        try:
            yield fd, os.fstat(fd).st_dev
        finally:
            effective = bool(close_effective()) if callable(close_effective) else False
            _close_quiet(fd, "回收站根目录", effective=effective)

    def _trash_records(self) -> list[tuple[str, dict, Path]]:
        root = self.trash_root
        try:
            root_info = os.lstat(root)
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning("笔记回收站目录不可读：{!r}", exc)
            raise Unavailable(TRASH_UNAVAILABLE_TEXT) from None
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise Unavailable(TRASH_UNAVAILABLE_TEXT)
        records: list[tuple[str, dict, Path]] = []
        try:
            entries = list(os.scandir(root))
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning("笔记回收站目录列举失败：{!r}", exc)
            raise Unavailable(TRASH_UNAVAILABLE_TEXT) from None
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            meta_path = Path(entry.path) / "meta.json"
            if meta_path.is_symlink():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 — 单条损坏/异常 meta 跳过，不影响其余记录
                continue
            if isinstance(meta, dict):
                records.append((entry.name, meta, Path(entry.path)))
        records.sort(key=lambda item: (
            str(item[1].get("deleted_at") or ""), _path_mtime_ns(item[2])))
        return records

    def _new_trash_record(self, meta: dict) -> Path:
        stamp = self._clock().strftime("%Y%m%dT%H%M%SZ")
        record = f"{stamp}-{uuid.uuid4().hex[:8]}"
        record_path = self.trash_root / record
        with self._open_trash(create=True) as (trash_fd, trash_dev):
            try:
                os.mkdir(record, 0o700, dir_fd=trash_fd)
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            try:
                rec_fd = paths.open_subdir(trash_fd, record, trash_dev, create=False)
                try:
                    payload_fd = paths.open_subdir(
                        rec_fd, "payload", trash_dev, create=True)
                    os.close(payload_fd)
                    self._write_meta(rec_fd, meta)
                finally:
                    os.close(rec_fd)
            except BaseException:
                shutil.rmtree(record_path, ignore_errors=True)
                raise
        return record_path

    def _write_meta(self, rec_fd: int, meta: dict) -> None:
        body = json.dumps(meta, ensure_ascii=False, sort_keys=True).encode("utf-8")
        tmp = ".meta-" + uuid.uuid4().hex
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
            dir_fd=rec_fd)
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(body)
                stream.flush()
                os.fsync(fd)
            os.rename(tmp, "meta.json", src_dir_fd=rec_fd, dst_dir_fd=rec_fd)
            os.fsync(rec_fd)
        finally:
            os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=rec_fd)

    def _trash_move(self, rel: str, parts: list[str], source_parent_fd: int,
                    files: int, size: int) -> None:
        """把目标（文件或整棵子树）原样 rename 进回收站；失败时清理刚建的记录。"""
        meta = {
            "schema_version": 1,
            "kind": "delete",
            "original_path": rel,
            "deleted_at": self._clock().isoformat(timespec="seconds"),
            "files": int(files),
            "bytes": int(size),
        }
        try:
            source_dev = os.fstat(source_parent_fd).st_dev
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        with self._open_trash(create=True) as (_trash_fd, trash_dev):
            if not paths._device_matches(source_dev, trash_dev):
                raise Unavailable("笔记与回收站不在同一文件系统")
        record_path = self._new_trash_record(meta)
        moved = False
        try:
            with self._open_trash(create=True) as (trash_fd, trash_dev):
                rec_fd = paths.open_subdir(
                    trash_fd, record_path.name, trash_dev, create=False)
                try:
                    payload_fd = paths.open_subdir(
                        rec_fd, "payload", trash_dev, create=False)
                    try:
                        dest = paths.open_dir_chain(
                            payload_fd, trash_dev, parts[:-1], create=True)
                        try:
                            try:
                                os.rename(
                                    parts[-1], parts[-1],
                                    src_dir_fd=source_parent_fd, dst_dir_fd=dest)
                            except OSError as exc:
                                if getattr(exc, "errno", None) == errno.EXDEV:
                                    raise Unavailable(
                                        "笔记与回收站不在同一文件系统") from None
                                raise paths.map_os_error(exc) from None
                            moved = True
                            os.fsync(dest)
                        finally:
                            os.close(dest)
                    finally:
                        os.close(payload_fd)
                finally:
                    os.close(rec_fd)
        except OSError as exc:
            if moved:
                # rename 已生效：源已离开 notes/，回收记录必须保留；fsync/关闭
                # 失败只告警，按「移动已生效」返回成功，绝不删除记录。
                logger.warning(
                    "笔记移入回收站后的收尾失败（移动已生效，保留回收记录）：{!r}",
                    exc)
                return
            shutil.rmtree(record_path, ignore_errors=True)
            raise paths.map_os_error(exc) from None
        except BaseException:
            if not moved:
                shutil.rmtree(record_path, ignore_errors=True)
            raise

    def _trash_snapshot(self, rel: str, parts: list[str], body: bytes) -> Path:
        """覆盖前快照：把旧内容写成一条 ``prewrite`` 记录（不移动原文件）。

        返回新建记录目录；失败时清理刚建的记录目录，不留下半截快照。
        """
        meta = {
            "schema_version": 1,
            "kind": "prewrite",
            "original_path": rel,
            "deleted_at": self._clock().isoformat(timespec="seconds"),
            "files": 1,
            "bytes": len(body),
        }
        record_path = self._new_trash_record(meta)
        try:
            with self._open_trash(create=True) as (trash_fd, trash_dev):
                rec_fd = paths.open_subdir(
                    trash_fd, record_path.name, trash_dev, create=False)
                try:
                    payload_fd = paths.open_subdir(
                        rec_fd, "payload", trash_dev, create=False)
                    try:
                        dest = paths.open_dir_chain(
                            payload_fd, trash_dev, parts[:-1], create=True)
                        try:
                            self._atomic_replace(dest, parts[-1], body, trash_dev)
                        finally:
                            os.close(dest)
                    finally:
                        os.close(payload_fd)
                finally:
                    os.close(rec_fd)
        except BaseException:
            shutil.rmtree(record_path, ignore_errors=True)
            raise
        return record_path

    def _trim_prewrite(self, rel: str) -> None:
        """同路径最多保留最近 3 份覆盖快照（更旧的直接删）。"""
        records = [
            item for item in self._trash_records()
            if item[1].get("kind") == "prewrite" and item[1].get("original_path") == rel
        ]
        extra = len(records) - config.PREWRITE_MAX_VERSIONS
        for _, _, path in records[:max(0, extra)]:
            shutil.rmtree(path, ignore_errors=True)


def _search_snippet(line: str, needle: str) -> str:
    """命中行 → 单行内容片段（不换行，超长围绕命中位置截取，加省略号）。"""
    text = line.strip()
    if not text:
        return ""
    limit = config.SEARCH_SNIPPET_CHARS
    if len(text) <= limit:
        return text
    index = text.casefold().find(needle)
    start = 0 if index < limit // 2 else max(0, index - limit // 3)
    piece = text[start:start + limit]
    prefix = "…" if start > 0 else ""
    suffix = "…" if start + limit < len(text) else ""
    return f"{prefix}{piece}{suffix}"


def _tree_bytes_no_follow(path: Path) -> int:
    """递归统计普通文件字节数（不跟随符号链接；读不了按 0 计）。"""
    total = 0
    try:
        stack = [os.scandir(path)]
    except OSError:
        return 0
    while stack:
        iterator = stack.pop()
        try:
            with iterator:
                for entry in iterator:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        try:
                            stack.append(os.scandir(entry.path))
                        except OSError:
                            continue
                    elif stat.S_ISREG(info.st_mode):
                        total += max(0, int(info.st_size))
        except OSError:
            continue
    return total


def _mtime_epoch(value) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    parsed = _parse_ts(value)
    if parsed is None:
        return 0.0
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def _path_mtime_ns(path: Path) -> int:
    """回收站记录的目录 mtime（同秒内多条记录的稳定次序）。"""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


__all__ = ["NotesStore", "Usage"]
