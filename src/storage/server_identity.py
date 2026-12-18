"""服务端持久身份：数据根下 ``server_identity.json`` 的随机 UUID。

生成一次、重启复用：首次启动写入，之后每次读取同一 ``server_id``。文件写入
采用同目录临时文件 + ``os.replace`` 原子替换；首次并发生成由文件锁串行化
（POSIX ``fcntl.flock``；无 fcntl 平台退回进程内锁——单进程 gui/服务场景）。
文件内容只有 ``server_id`` 与生成时间，不含任何凭证；读取失败/畸形值视为
缺席并重新生成，调用面零异常（除 IO 错误由上层声明式 503）。
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import uuid
from pathlib import Path

from loguru import logger

IDENTITY_FILENAME = "server_identity.json"
LOCK_FILENAME = "server_identity.lock"

_PROCESS_LOCK = threading.Lock()


def _valid_uuid(value: object) -> str | None:
    """规范化为 UUID 字符串（畸形/非串 → None）。"""
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _read_identity(path: Path) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return _valid_uuid(payload.get("server_id"))


def _atomic_write(path: Path, server_id: str) -> None:
    """同目录临时文件 + fsync + os.replace（并发读者只看到完整文件）。"""
    payload = json.dumps(
        {"server_id": server_id, "created_at": _utc_now()},
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "x", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _utc_now() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@contextlib.contextmanager
def _file_lock(path: Path):
    """跨进程互斥（POSIX flock；Windows msvcrt；均不可用 = 仅进程内锁）。"""
    handle = open(path, "a+b")
    locked = False
    try:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            locked = True
        except ImportError:  # pragma: no cover - Windows 支路
            try:
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            except (ImportError, OSError):
                locked = False
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except ImportError:  # pragma: no cover - Windows 支路
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()


def get_or_create_server_id(data_root) -> str:
    """读取/生成数据根的持久 ``server_id``。

    - 已有合法文件 → 原样返回（重启同一身份）；
    - 缺席/畸形 → 生成 uuid4 并原子落盘；
    - 并发生成由进程内锁 + 文件锁串行化，首轮所有调用者得到同一 id。
    """
    root = Path(data_root)
    root.mkdir(parents=True, exist_ok=True)
    identity_path = root / IDENTITY_FILENAME
    lock_path = root / LOCK_FILENAME

    with _PROCESS_LOCK:
        with _file_lock(lock_path):
            existing = _read_identity(identity_path)
            if existing is not None:
                return existing
            server_id = str(uuid.uuid4())
            _atomic_write(identity_path, server_id)
            logger.info("生成服务端持久身份 server_id={}", server_id)
            return server_id
