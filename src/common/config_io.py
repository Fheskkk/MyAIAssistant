"""common/config_io.py ——配置面文件 I/O 机械层。

我是：配置写面唯一原子落盘点（atomic_write_bytes/text：同目录 tmp + fsync +
os.replace——写入中途崩溃不留截断文件；config_lifecycle、tools/mcp_bridge 与
各 provider 管理桥的写面同经本单元）、yaml 文档写回（write_yaml_doc：父目录
惰性创建、键插入序保持）、写盘可行性探测（probe_writable）与写盘失败的安全
提示（write_error_hint）。
我不是：配置语义（校验/合并/密钥纪律归调用方——provider 管理桥持），不是
事件写面（归 storage），不是投影物化（storage/state_store 归口）。

落位说明（双边界）：src/llm/ 单元禁一切文件写原语与目录/文件系统变更调用
（LLM 零文件写入能力——零工具原则），而 provider 管理桥的写面契约
（models.local.yaml 覆盖层落盘）是真实文件变更；src/storage/ 则是事件追加的
唯一域（write_text/truncate 族即违规——配置覆盖写不是它的语义域，MCP 桥写
覆盖层落 tools/ 是因为 tools 无此约束）。故机械面按「全部模块 →
{events, common, storage}」基础设施依赖落本单元（common = 横切基础设施，
与 logging 同层）：桥持语义与落盘顺序，本单元持笔画。

本层零日志（值不落任何日志面）。
"""

from __future__ import annotations

import errno
import os
import tempfile
from pathlib import Path

import yaml


def write_error_hint(exc: BaseException | str) -> str:
    """写盘失败的安全修复提示（不含路径、文件内容或底层异常原文）。"""
    if isinstance(exc, str):
        return exc
    code = getattr(exc, "errno", None)
    if isinstance(exc, PermissionError) or code == errno.EACCES:
        return "服务用户对目标文件及其父目录没有写权限"
    if code is not None and code == getattr(errno, "EROFS", None):
        return "目标文件或目录位于只读文件系统"
    if code == errno.EBUSY:
        return "目标可能是独立单文件挂载点，无法原子替换；请改为可写的父目录挂载"
    if isinstance(exc, NotADirectoryError):
        return "目标路径的某一级父目录不是目录"
    return "请检查目标文件及其父目录是否可写、是否为异常挂载点"


def _mount_points() -> set[str]:
    """读取当前 mount namespace 的挂载点（仅 Linux；失败 = 空集，不影响主流程）。"""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    points: set[str] = set()
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            continue
        # mountinfo 对空格等字符使用八进制转义；只需还原常见的 \040。
        points.add(fields[4].replace("\\040", " "))
    return points


def _is_file_mount_point(path: Path) -> bool:
    """目标文件是否为独立挂载点（单文件 bind mount 常导致 rename EBUSY）。"""
    if not path.is_file():
        return False
    try:
        target = str(path.resolve(strict=False))
    except OSError:
        target = str(path.absolute())
    return target in _mount_points()


def probe_writable(path: Path) -> str | None:
    """探测配置文件能否按原子写方式更新；返回 None = 可写，否则返回安全原因。

    在目标父目录创建两个临时文件并执行 rename，不读取/改写现有目标。父目录
    尚不存在时，在最近的现存祖先目录探测；路径链中间有普通文件会明确报错；
    一路到根目录都不存在（如 Windows 上没挂载的盘符）也返回原因，不会循环。
    root 下也以实际系统调用结果为准，不只看 mode 位或 os.access。
    """
    path = Path(path)
    try:
        if path.exists() and not path.is_file():
            return "目标路径不是普通文件"
        # 与 atomic_write_bytes 一致：目标为符号链接时写其真实目标，探测也应
        # 落在真实父目录，而不是链接所在目录。
        if path.is_symlink():
            path = Path(os.path.realpath(path))
        if _is_file_mount_point(path):
            return "目标文件是独立挂载点，原子替换可能返回 EBUSY；请挂载其父目录"
        parent = path.parent
        while not parent.exists():
            # Windows 上不存在/未就绪的盘符或 UNC 根：Path("Z:\\").parent 仍是它自己，
            # 不在锚点停下就会永远循环（config_lifecycle check 因此不返回）
            if parent.parent == parent:
                return "路径不可访问（直到根目录都不存在）"
            parent = parent.parent
        if not parent.is_dir():
            return "目标父路径不是目录"
        probe_dir = path.parent if path.parent.is_dir() else parent
    except OSError as exc:
        return f"路径不可访问（{exc.__class__.__name__}）"

    tmp = dst = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.write-probe.", dir=probe_dir)
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"probe")
        fd2, dst = tempfile.mkstemp(prefix=f".{path.name}.replace-probe.", dir=probe_dir)
        os.close(fd2)
        os.replace(tmp, dst)
        tmp = None
        return None
    except OSError as exc:
        return f"{exc.__class__.__name__}（errno={exc.errno}）：{write_error_hint(exc)}"
    finally:
        for name in (tmp, dst):
            if name:
                try:
                    os.unlink(name)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass


def _fsync_dir(directory: Path) -> None:
    """父目录 fsync（rename 落盘持久化；平台/文件系统不支持即静默——原子性
    由 os.replace 保证，本步只加固掉电持久性）。"""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# 文件系统不支持硬链接（vfat/部分网络盘）→ 独占创建降级为 O_EXCL 直建
_NO_HARDLINK = frozenset(e for e in (getattr(errno, "EPERM", None),
                                     getattr(errno, "ENOTSUP", None),
                                     getattr(errno, "EOPNOTSUPP", None)) if e)


def _create_exclusive(path: Path, data: bytes, mode: int) -> bool:
    """O_EXCL 直建降级面（仅 exclusive 且无硬链接能力时）：已存在 → False。"""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return True


def atomic_write_bytes(path, data: bytes, mode: int | None = None, *,
                       exclusive: bool = False) -> bool:
    """配置写面唯一原子落盘点（config_lifecycle 的 init 写面、各管理桥与
    tools/mcp_bridge 同用本函数——全仓一份实现）。

    写序：同目录 tmp（mkstemp = O_CREAT|O_EXCL 0600，dir=目标父目录——跨
    文件系统 rename 非原子）→ 写入 + flush + fsync → chmod 目标权限位 →
    os.replace（POSIX 同目录 rename 原子；Windows 目标在场语义不同，本项目
    POSIX 主战场）→ 父目录 fsync。
    权限：mode 缺省 = 已存在文件沿用其权限位（stat 对表——replace 以 tmp 权限
    为准），新建 0600。覆盖写时目标若是符号链接 → 写到链接终点（链接本身
    保留）。
    exclusive=True：独占创建（目标在场——含空文件/目录/软链（含悬空）——
    零写入返回 False；以 os.link 落位，竞态下对方先建同样不覆盖）。
    异常：任一步失败只清理本次 tmp，目标原字节不动，异常原样上抛。
    返回 True = 已落盘。"""
    path = Path(path)
    if exclusive:
        if path.exists() or path.is_symlink():
            return False
    elif path.is_symlink():
        path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = (path.stat().st_mode & 0o7777) if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        if exclusive:
            try:
                os.link(tmp, path)
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in _NO_HARDLINK:
                    raise
                if not _create_exclusive(path, data, mode):
                    return False
            finally:
                os.unlink(tmp)
        else:
            os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    _fsync_dir(path.parent)
    return True


def atomic_write_text(path, text: str, mode: int | None = None, *,
                      exclusive: bool = False) -> bool:
    """atomic_write_bytes 的 UTF-8 文本面（语义同上）。"""
    return atomic_write_bytes(path, text.encode("utf-8"), mode, exclusive=exclusive)


def write_yaml_doc(path, doc: dict) -> None:
    """yaml 文档写回（allow_unicode + sort_keys=False——键插入序保持，写面
    文本序可对账）；父目录惰性创建（配置根首次写面）。落盘走原子面：写入
    中途崩溃不留截断文件；新建文件 0600（tmp 即 0600，先限权后写——零世界
    可读窗口），已存在文件权限位沿用。"""
    text = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False,
                          default_flow_style=False)
    atomic_write_text(path, text)
