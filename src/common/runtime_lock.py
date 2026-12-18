"""common/runtime_lock.py ——生产数据根的进程级咨询锁（交付工作流收口）。

我是：`<数据根>/.assistant.lock` 上的 flock(LOCK_EX|LOCK_NB) 获取/探测面。
生产身份的常驻进程（main._amain）启动即持锁至进程退出（fd 随进程关闭自动
释放，崩溃不留死锁）；不可变快照（scripts/delivery.py snapshot）在拷贝期间
持同一把锁——常驻进程在跑 → 快照拒绝；快照进行中 → 常驻进程拒绝启动。

我不是：强制隔离。咨询锁只约束同样取锁的进程：dev/test 身份的进程、
`main --refine-now` 手动档、手工编辑都不取锁——快照前停服仍是运维者职责
（delivery.py snapshot 要求显式 --service-stopped 声明）。仅 POSIX（fcntl）。
"""

from __future__ import annotations

import os
from pathlib import Path

LOCK_NAME = ".assistant.lock"


class RuntimeLockError(RuntimeError):
    """锁被占用或无法取得（消息只含文件名，不含路径以外信息）。"""


def _flock():
    try:
        import fcntl
    except ImportError as exc:  # 非 POSIX 平台
        raise RuntimeLockError("当前平台不支持 fcntl 咨询锁") from exc
    return fcntl


def acquire(data_root) -> int:
    """取锁（必要时创建 0600 空锁文件）→ 持有的 fd；占用 → RuntimeLockError。
    调用方负责保持 fd 存活（进程退出自动释放）或调用 release。"""
    fcntl = _flock()
    root = Path(data_root)
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / LOCK_NAME, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise RuntimeLockError(
            f"数据根锁 {LOCK_NAME} 被其他进程持有（生产服务仍在运行，或快照进行中）") from None
    except OSError:
        os.close(fd)
        raise
    return fd


def release(fd: int) -> None:
    fcntl = _flock()
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def is_held(data_root) -> bool:
    """只读探测：锁文件缺席 → False（零写入）；存在则试取共享锁判断是否被占。"""
    fcntl = _flock()
    path = Path(data_root) / LOCK_NAME
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False
