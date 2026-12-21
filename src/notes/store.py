"""notes/store.py ——AI 文档区的唯一存储实现（文件系统即唯一权威）。

我是：``data/notes/`` 这棵 Markdown 文档树的全部读写语义——路径校验后的
``list/read/write/mkdir/move/delete/restore/tree``、配额全量扫描、原子写
（``notes_tmp`` + fsync + rename + 目录 fsync）、覆盖前快照、回收站
（``notes_trash``，30 天）与机会式清理。我不是：索引/PG/事件（本域不建第二
权威）、工具 schema（tools/notes_tools.py）、HTTP 协议（adapters/web/routers/notes.py）。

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
import hashlib
import json
import os
import shutil
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loguru import logger

from src.common.timeutil import SHANGHAI
from src.notes import config, paths
from src.notes.errors import (
    BUSY_TEXT,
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
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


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
                    if existed and len(old) >= config.PREWRITE_MIN_BYTES:
                        # 覆盖前快照（P0 安全措施）：旧内容进回收站，可 notes_restore
                        self._trash_snapshot(rel, parts, old)
                        self._trim_prewrite(rel)
                    self._atomic_replace(parent, parts[-1], body, dev)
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
        """移动/重命名文件或目录（目标必须不存在，不自动建父级）。"""
        src_rel, src_parts = paths.normalize_relative(from_path, kind="any")
        dst_rel, dst_parts = paths.normalize_relative(to_path, kind="any")
        with self._write_guard():
            self._maybe_purge()
            with paths.open_root(self.notes_root, create=False) as (root_fd, dev):
                src_parent = paths.open_dir_chain(root_fd, dev, src_parts[:-1], create=False)
                try:
                    info = paths.stat_entry(src_parent, src_parts[-1])
                    if info is None:
                        raise NotFound("笔记不存在")
                    if dst_parts[:-1]:
                        dst_parent = paths.open_dir_chain(
                            root_fd, dev, dst_parts[:-1], create=False)
                    else:
                        dst_parent = os.dup(root_fd)
                    try:
                        if paths.stat_entry(dst_parent, dst_parts[-1]) is not None:
                            raise Conflict(f"目标已存在：{dst_rel}")
                        self._collision_check(dst_parent, dst_parts[-1], allow_same=False)
                        os.rename(
                            src_parts[-1], dst_parts[-1],
                            src_dir_fd=src_parent, dst_dir_fd=dst_parent)
                        os.fsync(dst_parent)
                    finally:
                        os.close(dst_parent)
                finally:
                    os.close(src_parent)
        logger.info("笔记移动：{} -> {}", src_rel, dst_rel)
        return f"已移动 {src_rel} → {dst_rel}"

    def delete(self, path: str, recursive: bool = False) -> str:
        """删除到回收站（目录需 ``recursive``，子树 > 50 项要求分批）。"""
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
                        if not _truthy(recursive):
                            raise Conflict(
                                "目标是非空目录，删除目录需要 recursive=true")
                        count, size = self._subtree_size(parts)
                        if count > config.DELETE_MAX_ENTRIES:
                            raise Conflict(
                                f"目录太大（{count} 项），请先分批删除")
                        self._trash_move(rel, parts, parent, count, size)
                    elif stat.S_ISREG(info.st_mode):
                        self._trash_move(rel, parts, parent, 1, int(info.st_size))
                    else:
                        raise InvalidPath("目标不是普通文件或目录")
                finally:
                    os.close(parent)
        logger.info("笔记删除（进回收站）：path={}", rel)
        return (
            f"已移入回收站：{rel}（{config.TRASH_RETENTION_DAYS} 天内可用 "
            "notes_restore 恢复）"
        )

    def restore(self, path: str) -> str:
        """按路径恢复回收站里最新一份记录（目标已存在则拒绝）。"""
        rel, parts = paths.normalize_relative(path, kind="any")
        with self._write_guard():
            records = [
                item for item in self._trash_records()
                if item[1].get("original_path") == rel
                and item[1].get("kind") in ("delete", "prewrite")
            ]
            if not records:
                raise NotFound("回收站里没有这篇笔记")
            _, meta, record_path = records[-1]
            payload = record_path / "payload" / Path(*parts)
            if not payload.exists():
                raise NotFound("回收站里的备份已损坏")
            with paths.open_root(self.notes_root, create=True) as (root_fd, dev):
                missing = paths.count_missing_dirs(root_fd, parts[:-1])
                usage = self._scan_usage()
                if usage.dirs + missing > config.MAX_DIRS:
                    raise QuotaExceeded(
                        f"目录数量已满（{usage.dirs} / {config.MAX_DIRS} 个目录）"
                    )
                parent = paths.open_dir_chain(root_fd, dev, parts[:-1], create=True)
                try:
                    if paths.stat_entry(parent, parts[-1]) is not None:
                        raise Conflict("目标已存在，先移动或删除它")
                    self._collision_check(parent, parts[-1], allow_same=False)
                    src_fd = os.open(
                        os.fspath(payload.parent), os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.rename(
                            payload.name, parts[-1],
                            src_dir_fd=src_fd, dst_dir_fd=parent)
                        os.fsync(parent)
                    finally:
                        os.close(src_fd)
                finally:
                    os.close(parent)
            shutil.rmtree(record_path, ignore_errors=True)
        deleted_at = str(meta.get("deleted_at") or "")
        logger.info("笔记恢复：path={} 回收于={}", rel, deleted_at)
        return f"已恢复 {rel}（回收于 {_fmt_short(_mtime_epoch(deleted_at))}）"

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
        state = self._read_state()
        last = _parse_ts(state.get("last_purge_at"))
        now = self._clock()
        if last is not None and (now - last).total_seconds() < config.PURGE_INTERVAL_S:
            return
        try:
            self._purge_trash(now)
            from src.storage import governance

            governance.write_state(
                self.root, config.STATE_NAME,
                {"last_purge_at": now.isoformat(timespec="seconds")})
        except (NotesError, OSError) as exc:  # 清理失败不阻塞本次写入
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
            deleted = _parse_ts(meta.get("deleted_at"))
            size = int(meta.get("bytes") or 0)
            if deleted is not None and deleted < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                continue
            kept.append((name, meta, path, size))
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
        if not self.tmp_root.is_dir():
            return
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
                rows.append((name, info, True))
            elif stat.S_ISREG(info.st_mode) and name.lower().endswith(
                    config.MARKDOWN_SUFFIX):
                rows.append((name, info, False))
        return rows

    def _subtree_size(self, parts: list[str]) -> tuple[int, int]:
        """子树条目数（目录 + 文件）与字节合计（早退：超过删除上限即停）。

        祖先链已在打开时逐段 ``O_NOFOLLOW`` 校验；这里从相对路径起走
        ``scandir(follow_symlinks=False)``，符号链接只跳过不跟随。
        """
        count = 0
        size = 0
        root = self.notes_root.joinpath(*parts)
        try:
            stack = [list(os.scandir(root))]
        except FileNotFoundError:
            return 0, 0
        except OSError as exc:
            raise paths.map_os_error(exc) from None
        while stack:
            batch = stack.pop()
            for entry in batch:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    continue
                count += 1
                if count > config.DELETE_MAX_ENTRIES:
                    return count, size
                if stat.S_ISDIR(info.st_mode):
                    try:
                        stack.append(list(os.scandir(entry.path)))
                    except OSError:
                        continue
                elif stat.S_ISREG(info.st_mode):
                    size += int(info.st_size)
        return count, size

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
        """临时文件 + fsync + rename + 目录 fsync（同文件系统原子替换）。"""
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
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(fd)
                os.rename(tmp_name, name, src_dir_fd=tmp_fd, dst_dir_fd=parent_fd)
                os.fsync(parent_fd)
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            finally:
                os.close(fd)
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=tmp_fd)

    # ------------------------------------------------------------ 内部：回收站

    def _trash_records(self) -> list[tuple[str, dict, Path]]:
        root = self.trash_root
        if not root.is_dir():
            return []
        records: list[tuple[str, dict, Path]] = []
        try:
            entries = list(os.scandir(root))
        except OSError:
            return []
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            meta_path = Path(entry.path) / "meta.json"
            if meta_path.is_symlink():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict):
                records.append((entry.name, meta, Path(entry.path)))
        records.sort(key=lambda item: (
            str(item[1].get("deleted_at") or ""), _path_mtime_ns(item[2])))
        return records

    def _new_trash_record(self, meta: dict) -> Path:
        stamp = self._clock().strftime("%Y%m%dT%H%M%SZ")
        record = f"{stamp}-{uuid.uuid4().hex[:8]}"
        with paths.open_root(self.trash_root, create=True) as (trash_fd, trash_dev):
            try:
                os.mkdir(record, 0o700, dir_fd=trash_fd)
            except OSError as exc:
                raise paths.map_os_error(exc) from None
            rec_fd = paths.open_subdir(trash_fd, record, trash_dev, create=False)
            try:
                payload_fd = paths.open_subdir(rec_fd, "payload", trash_dev, create=True)
                os.close(payload_fd)
                self._write_meta(rec_fd, meta)
            finally:
                os.close(rec_fd)
        return self.trash_root / record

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
        """把目标（文件或整棵子树）原样 rename 进回收站。"""
        meta = {
            "schema_version": 1,
            "kind": "delete",
            "original_path": rel,
            "deleted_at": self._clock().isoformat(timespec="seconds"),
            "files": int(files),
            "bytes": int(size),
        }
        record_path = self._new_trash_record(meta)
        with paths.open_root(self.trash_root, create=True) as (trash_fd, trash_dev):
            rec_fd = paths.open_subdir(
                trash_fd, record_path.name, trash_dev, create=False)
            try:
                payload_fd = paths.open_subdir(rec_fd, "payload", trash_dev, create=False)
                try:
                    dest = paths.open_dir_chain(
                        payload_fd, trash_dev, parts[:-1], create=True)
                    try:
                        os.rename(
                            parts[-1], parts[-1],
                            src_dir_fd=source_parent_fd, dst_dir_fd=dest)
                        os.fsync(dest)
                    finally:
                        os.close(dest)
                finally:
                    os.close(payload_fd)
            finally:
                os.close(rec_fd)

    def _trash_snapshot(self, rel: str, parts: list[str], body: bytes) -> None:
        """覆盖前快照：把旧内容写成一条 ``prewrite`` 记录（不移动原文件）。"""
        meta = {
            "schema_version": 1,
            "kind": "prewrite",
            "original_path": rel,
            "deleted_at": self._clock().isoformat(timespec="seconds"),
            "files": 1,
            "bytes": len(body),
        }
        record_path = self._new_trash_record(meta)
        with paths.open_root(self.trash_root, create=True) as (trash_fd, trash_dev):
            rec_fd = paths.open_subdir(
                trash_fd, record_path.name, trash_dev, create=False)
            try:
                payload_fd = paths.open_subdir(rec_fd, "payload", trash_dev, create=False)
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

    def _trim_prewrite(self, rel: str) -> None:
        """同路径最多保留最近 3 份覆盖快照（更旧的直接删）。"""
        records = [
            item for item in self._trash_records()
            if item[1].get("kind") == "prewrite" and item[1].get("original_path") == rel
        ]
        extra = len(records) - config.PREWRITE_MAX_VERSIONS
        for _, _, path in records[:max(0, extra)]:
            shutil.rmtree(path, ignore_errors=True)


def _mtime_epoch(value) -> float:
    """ISO 8601（含 +08:00）→ epoch；解析失败按 0（只影响展示）。"""
    if isinstance(value, (int, float)):
        return float(value)
    parsed = _parse_ts(value)
    return parsed.timestamp() if parsed is not None else 0.0


def _path_mtime_ns(path: Path) -> int:
    """回收站记录的目录 mtime（同秒内多条记录的稳定次序）。"""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


__all__ = ["NotesStore", "Usage"]
