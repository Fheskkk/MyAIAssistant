"""裸 Git 备份仓库与备份目录路径/挂载校验。

仓库形态：备份目录本身就是裸 Git 仓库（没有工作区），提交树根即备份包内容；
每次成功备份一个独立根提交与唯一标签 ``backup-YYYYMMDD-HHMMSS``，``latest``
分支指向最新成功快照；恢复前安全备份用 ``before-restore-*`` 标签且不参与自动
清理。所有 Git 子进程均使用参数数组、清洗环境、隔离全局配置、禁用 hooks 与
自动 gc。
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from src.backup.errors import BackupPathError, BackupRepositoryError
from src.common.timeutil import SHANGHAI

MARKER_NAME = ".assistant-backup.json"
LOCK_NAME = ".assistant-backup.lock"
STAGING_PREFIX = ".assistant-backup-staging-"
INDEX_PREFIX = ".assistant-backup-index-"
PROBE_PREFIX = ".assistant-backup-probe-"

WRITE_PERMISSION_MESSAGE = (
    "服务端运行账号没有这个目录的写入权限；请检查目录权限后重试"
    "（Docker 部署请给 UID 10001 授权）"
)
ACCESS_PERMISSION_MESSAGE = (
    "服务端运行账号无法访问这个目录（没有进入或读取权限）；请检查目录权限"
    "（Docker 部署请给 UID 10001 授权）"
)
HOOKS_DIR = ".assistant-backup-hooks"
TAG_PREFIX = "backup-"
SAFETY_TAG_PREFIX = "before-restore-"
MARKER_FORMAT = "assistant-backup-repository"
MARKER_VERSION = 1
MIN_GIT_MAJOR, MIN_GIT_MINOR = 2, 30

_VOLATILE_PREFIXES = (
    "/proc", "/sys", "/dev", "/run", "/tmp", "/var/run", "/var/tmp",
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot",
)
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,100}$")


class GitCommandError(BackupRepositoryError):
    """Git 子进程失败（保留 stderr 供日志，不直接回显给客户端）。"""

    def __init__(self, detail: str, *, stderr: str = "") -> None:
        super().__init__("backup_git_failed", detail)
        self.stderr = stderr[-2000:]


@dataclass(frozen=True)
class PathPolicy:
    data_root: Path
    log_dir: Path
    config_dir: Path
    code_root: Path
    legacy_targets: tuple[Path, ...] = ()
    allow_tmp: bool = False


def _git_env(extra: dict | None = None) -> dict:
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("GIT_")
    }
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "SSH_ASKPASS": "/bin/false",
        "LC_ALL": "C",
        "LANG": "C",
        "GIT_AUTHOR_NAME": "MyAIAssistant Backup",
        "GIT_AUTHOR_EMAIL": "backup@localhost",
        "GIT_COMMITTER_NAME": "MyAIAssistant Backup",
        "GIT_COMMITTER_EMAIL": "backup@localhost",
    })
    env.pop("XDG_CONFIG_HOME", None)
    if extra:
        env.update(extra)
    return env


def _parse_version(text: str) -> tuple[int, int] | None:
    match = re.search(r"(\d+)\.(\d+)", text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def git_capability() -> dict:
    binary = shutil.which("git")
    if not binary:
        return {"available": False, "version": None, "path": None,
                "message": "服务器未安装 git，无法使用内置备份"}
    try:
        proc = subprocess.run(
            [binary, "--version"], capture_output=True, text=True,
            env=_git_env(), timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {"available": False, "version": None, "path": binary,
                "message": "无法运行 git"}
    version_text = (proc.stdout or "").strip()
    parsed = _parse_version(version_text)
    available = proc.returncode == 0 and parsed is not None and parsed >= (MIN_GIT_MAJOR, MIN_GIT_MINOR)
    return {
        "available": bool(available),
        "version": (parsed and f"{parsed[0]}.{parsed[1]}") or None,
        "path": binary,
        "message": None if available else f"需要 git ≥ {MIN_GIT_MAJOR}.{MIN_GIT_MINOR}",
    }


def _overlaps(a: Path, b: Path) -> bool:
    from src.common import paths
    return paths.is_within(a, b) or paths.is_within(b, a)


def _user_entries(directory: Path) -> list[Path]:
    """列出目录内非探测临时文件的条目（忽略并发/残留探测文件，避免误判非空）。"""
    try:
        return [
            entry for entry in directory.iterdir()
            if not entry.name.startswith(PROBE_PREFIX)
        ]
    except PermissionError:
        raise BackupPathError("backup_path_conflict", ACCESS_PERMISSION_MESSAGE) from None


def _probe_writable(directory: Path) -> None:
    """真实试写一个小临时文件并立即删除，确认当前进程身份对目录确有写入权限。"""
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=PROBE_PREFIX, dir=str(directory))
    except PermissionError:
        raise BackupPathError("backup_path_conflict", WRITE_PERMISSION_MESSAGE) from None
    except OSError as exc:
        if exc.errno == errno.EROFS:
            raise BackupPathError(
                "backup_path_conflict", "备份目录所在的磁盘或挂载为只读，无法写入备份"
            ) from None
        raise BackupPathError(
            "backup_path_conflict",
            "备份目录暂时无法写入；请检查目录权限、剩余磁盘空间或挂载状态",
        ) from None
    with contextlib.suppress(OSError):
        os.close(fd)
    with contextlib.suppress(OSError):
        os.unlink(tmp_name)


def _reject_symlink_components(candidate: Path) -> None:
    current = Path(candidate.anchor or "/")
    parts = candidate.parts[1:] if candidate.anchor else candidate.parts
    for part in parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break
        except PermissionError:
            raise BackupPathError("backup_path_conflict", ACCESS_PERMISSION_MESSAGE) from None
        except OSError as exc:
            raise BackupPathError(
                "backup_path_invalid", f"无法检查备份目录路径：{type(exc).__name__}"
            ) from None
        if stat.S_ISLNK(info.st_mode):
            raise BackupPathError("backup_path_invalid", "备份目录路径不能包含符号链接")


def _in_container() -> bool:
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "docker" in cgroup or "containerd" in cgroup or "kubepods" in cgroup


def _mount_info(path: Path) -> dict:
    """返回路径所在挂载点/文件系统信息（Linux；失败返回空字段）。"""
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        st = probe.stat()
    except OSError:
        return {}
    info = {
        "device": int(st.st_dev),
        "mount_point": None,
        "fs_type": None,
    }
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return info
    target = str(probe.resolve(strict=False))
    best = ""
    for line in lines:
        parts = line.split()
        if " - " not in parts:
            continue
        sep = parts.index("-")
        if len(parts) < sep + 2 or len(parts) < 6:
            continue
        mount_point = parts[4].replace("\\040", " ")
        fs_type = parts[sep + 1]
        if target == mount_point or target.startswith(mount_point.rstrip("/") + "/"):
            if len(mount_point) >= len(best):
                best = mount_point
                info["mount_point"] = mount_point
                info["fs_type"] = fs_type
    return info


def validate_repository_path(raw: object, policy: PathPolicy) -> Path:
    """严格校验备份目录，返回规范化后的绝对路径（不创建任何目录）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise BackupPathError("backup_path_invalid", "请填写备份目录（服务器上的绝对路径）")
    text = raw.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise BackupPathError("backup_path_invalid", "备份目录包含非法控制字符")
    candidate = Path(text)
    if not candidate.is_absolute():
        raise BackupPathError("backup_path_invalid", "备份目录必须是服务器上的绝对路径")
    if os.name != "nt" and not text.startswith("/"):
        raise BackupPathError("backup_path_invalid", "备份目录必须是 Linux 绝对路径")
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        raise BackupPathError("backup_path_invalid", "备份目录路径不可解析") from None
    _reject_symlink_components(candidate)
    # 自身若是符号链接也拒绝（resolve 前已检查各段）
    try:
        if candidate.is_symlink():
            raise BackupPathError("backup_path_invalid", "备份目录不能是符号链接")
    except OSError:
        pass

    protected = [
        policy.data_root, policy.log_dir, policy.config_dir, policy.code_root,
        *policy.legacy_targets,
    ]
    for item in protected:
        try:
            real = Path(item).resolve(strict=False)
        except OSError:
            real = Path(item)
        if _overlaps(resolved, real):
            raise BackupPathError(
                "backup_path_invalid", "备份目录不能与数据、日志、配置或代码目录重叠")

    if os.name != "nt":
        resolved_text = str(resolved)
        if resolved_text == "/":
            raise BackupPathError("backup_path_invalid", "不能使用系统根目录作为备份目录")
        if not policy.allow_tmp:
            for prefix in _VOLATILE_PREFIXES:
                if resolved_text == prefix or resolved_text.startswith(prefix + "/"):
                    raise BackupPathError(
                        "backup_path_invalid", "备份目录不能位于系统或临时目录，请使用持久目录")

    # 目标目录不能位于另一个 Git 工作树内（避免备份数据被外层仓库误提交）
    check_parent = resolved if resolved.exists() else resolved.parent
    while True:
        if (check_parent / ".git").exists():
            raise BackupPathError(
                "backup_path_conflict", "备份目录位于另一个 Git 仓库内，请换一个独立目录")
        if check_parent.parent == check_parent:
            break
        check_parent = check_parent.parent

    # 容器 overlay 可写层不是持久卷
    mount = _mount_info(resolved if resolved.exists() else resolved.parent)
    if _in_container() and mount.get("fs_type") == "overlay":
        raise BackupPathError(
            "backup_path_conflict", "容器内该路径位于临时可写层；请挂载宿主机卷后再设置")

    if resolved.exists():
        try:
            info = resolved.lstat()
        except PermissionError:
            raise BackupPathError("backup_path_conflict", ACCESS_PERMISSION_MESSAGE) from None
        except OSError:
            raise BackupPathError("backup_path_invalid", "无法读取备份目录") from None
        if not stat.S_ISDIR(info.st_mode):
            raise BackupPathError("backup_path_invalid", "备份目录路径不是文件夹")
        entries = _user_entries(resolved)
        marker = resolved / MARKER_NAME
        if marker.exists():
            if not _valid_marker_file(marker):
                raise BackupPathError("backup_path_conflict", "备份目录标记文件损坏，拒绝使用")
            if not _is_bare_repo(resolved):
                raise BackupPathError("backup_path_conflict", "备份目录不是有效的 Git 仓库")
            return resolved
        if entries:
            raise BackupPathError(
                "backup_path_conflict", "备份目录已有其他文件；请换一个空目录或新目录")
        return resolved

    # 不存在：最近存在的父目录必须可写
    parent = resolved.parent
    while not parent.exists() and parent.parent != parent:
        parent = parent.parent
    if not parent.is_dir():
        raise BackupPathError("backup_path_invalid", "备份目录的上级路径不是文件夹")
    if not os.access(parent, os.W_OK | os.X_OK):
        raise BackupPathError(
            "backup_path_conflict",
            "备份目录的上级目录不可写（请检查目录权限；Docker 部署需授权 UID 10001）",
        )
    return resolved


def inspect_repository_path(raw: object, policy: PathPolicy, *, probe_write: bool = False) -> dict:
    """检查目录，返回给客户端确认/预览用的结构。

    probe_write=True 时会在目标目录（不存在时为最近存在的上级目录）真实试写一个
    临时探测文件并立即删除；probe_write=False 时不写盘（供后台状态刷新使用）。
    """
    try:
        resolved = validate_repository_path(raw, policy)
        if probe_write:
            probe_dir = resolved
            while not probe_dir.exists() and probe_dir.parent != probe_dir:
                probe_dir = probe_dir.parent
            _probe_writable(probe_dir)
    except BackupPathError as exc:
        return {
            "valid": False, "state": "invalid", "path": str(raw or ""),
            "error": exc.code, "message": exc.detail,
            "requires_confirm": False, "requires_reinitialize": False,
        }
    exists = resolved.exists()
    marker = resolved / MARKER_NAME if exists else None
    managed = bool(exists and marker and marker.is_file() and _is_bare_repo(resolved))
    empty = bool(exists and not _user_entries(resolved))
    state = "managed" if managed else ("empty" if empty else ("new" if not exists else "conflict"))
    mount = _mount_info(resolved if exists else resolved.parent)
    usage = shutil.disk_usage(resolved if exists else resolved.parent)
    marker_data = _read_marker_file(marker) if managed and marker else None
    data_real = policy.data_root.resolve(strict=False)
    compare_path = resolved if exists else resolved.parent
    same_fs = bool(
        data_real.exists()
        and int(compare_path.stat().st_dev) == int(data_real.stat().st_dev)
    )
    return {
        "valid": True,
        "state": state,
        "path": str(resolved),
        "exists": exists,
        "empty": empty,
        "managed": managed,
        "server_id": (marker_data or {}).get("server_id"),
        "repository_uuid": (marker_data or {}).get("repository_uuid"),
        "requires_confirm": state in ("new", "empty"),
        "requires_reinitialize": False,
        "free_bytes": int(usage.free),
        "total_bytes": int(usage.total),
        "mount_point": mount.get("mount_point"),
        "fs_type": mount.get("fs_type"),
        "device": mount.get("device"),
        "same_filesystem_as_data": bool(same_fs),
        "message": None,
    }


def _valid_marker_file(path: Path) -> bool:
    data = _read_marker_file(path)
    return bool(
        data and data.get("format") == MARKER_FORMAT
        and data.get("version") == MARKER_VERSION
        and isinstance(data.get("repository_uuid"), str)
        and isinstance(data.get("server_id"), str)
    )


def _read_marker_file(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_bare_repo(path: Path) -> bool:
    if not (path / "HEAD").is_file() or not (path / "objects").is_dir() \
            or not (path / "refs").is_dir():
        return False
    if (path / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "--git-dir", str(path), "rev-parse", "--is-bare-repository"],
            capture_output=True, text=True, env=_git_env(), timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _lock_path(repo: Path) -> Path:
    return repo / LOCK_NAME


_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


class BackupRepository:
    """一个受管理的裸 Git 备份仓库。"""

    def __init__(self, path: Path, server_id: str) -> None:
        self.path = Path(path)
        self.server_id = str(server_id or "")
        self._lock_handle = None

    # ------------------------------------------------------------------ 基础
    def _git(self, args: list[str], *, input_text: str | None = None,
             extra_env: dict | None = None, timeout: int = 120,
             check: bool = True) -> subprocess.CompletedProcess:
        env = _git_env({"GIT_DIR": str(self.path)})
        if extra_env:
            env.update(extra_env)
        cmd = ["git", "--git-dir", str(self.path), *args]
        kwargs: dict = {
            "capture_output": True, "text": True, "env": env,
            "timeout": timeout, "shell": False, "cwd": str(self.path),
        }
        if os.name == "posix":
            kwargs["umask"] = 0o077
        try:
            proc = subprocess.run(cmd, input=input_text, **kwargs)
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitCommandError(f"无法运行 git：{type(exc).__name__}") from None
        if check and proc.returncode != 0:
            raise GitCommandError(
                f"Git 操作失败（退出码 {proc.returncode}）",
                stderr=(proc.stderr or "").strip(),
            )
        return proc

    def marker(self) -> dict:
        marker = _read_marker_file(self.path / MARKER_NAME)
        if not marker or not _valid_marker_file(self.path / MARKER_NAME):
            raise BackupRepositoryError("backup_repository_invalid", "备份仓库标记缺失或损坏")
        return marker

    def verify_managed(self) -> dict:
        if not self.path.is_dir():
            raise BackupRepositoryError("backup_repository_missing", "备份目录不存在或未挂载")
        marker = self.marker()
        if marker.get("server_id") != self.server_id:
            raise BackupRepositoryError(
                "backup_repository_invalid", "备份仓库属于另一个服务端，拒绝使用")
        if not _is_bare_repo(self.path):
            raise BackupRepositoryError("backup_repository_invalid", "备份目录不是有效的裸 Git 仓库")
        return marker

    # ------------------------------------------------------------------ 初始化
    def initialize(self) -> dict:
        capability = git_capability()
        if not capability.get("available"):
            raise BackupRepositoryError(
                "backup_git_unavailable", capability.get("message") or "服务器未安装可用的 git")
        created = False
        if self.path.exists():
            if self.path.is_symlink() or not self.path.is_dir():
                raise BackupPathError("backup_path_conflict", "备份目录路径不可用")
            if (self.path / MARKER_NAME).exists():
                marker = self.verify_managed()
                return marker
            if _user_entries(self.path):
                raise BackupPathError("backup_path_conflict", "备份目录已有其他文件，拒绝初始化")
        else:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.mkdir(mode=0o700)
                created = True
            except PermissionError:
                raise BackupPathError("backup_path_conflict", WRITE_PERMISSION_MESSAGE) from None
            except OSError as exc:
                raise BackupPathError(
                    "backup_path_invalid", f"无法创建备份目录：{type(exc).__name__}") from None
        if created:
            try:
                os.chmod(self.path, 0o700)
            except OSError:
                pass
        proc = subprocess.run(
            ["git", "init", "--bare", "--quiet",
             "--initial-branch=latest", str(self.path)],
            capture_output=True, text=True, env=_git_env(),
            timeout=60, check=False, shell=False,
            **({"umask": 0o077} if os.name == "posix" else {}),
        )
        if proc.returncode != 0:
            raise GitCommandError("初始化 Git 仓库失败", stderr=(proc.stderr or "").strip())
        hooks_dir = self.path / HOOKS_DIR
        hooks_dir.mkdir(mode=0o700, exist_ok=True)
        for key, value in (
            ("core.hooksPath", str(hooks_dir)),
            ("core.autocrlf", "false"),
            ("core.fsmonitor", "false"),
            ("core.logAllRefUpdates", "false"),
            ("core.attributesFile", os.devnull),
            ("gc.auto", "0"),
            ("commit.gpgsign", "false"),
            ("user.name", "MyAIAssistant Backup"),
            ("user.email", "backup@localhost"),
        ):
            self._git(["config", "--local", key, value])
        self._git(["symbolic-ref", "HEAD", "refs/heads/latest"])
        marker = {
            "format": MARKER_FORMAT,
            "version": MARKER_VERSION,
            "repository_uuid": uuid.uuid4().hex,
            "server_id": self.server_id,
            "created_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        }
        _atomic_write_json(self.path / MARKER_NAME, marker)
        return marker

    # ------------------------------------------------------------------ 锁
    @contextlib.contextmanager
    def lock(self):
        if os.name == "posix":
            import fcntl
            lock_path = _lock_path(self.path)
            try:
                fd = os.open(lock_path, os.O_RDWR | os.O_CREAT
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except OSError as exc:
                raise BackupRepositoryError(
                    "backup_repository_invalid", f"无法打开备份锁：{type(exc).__name__}") from None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise BackupRepositoryError("backup_in_progress", "已有备份任务正在运行") from None
            except OSError:
                os.close(fd)
                raise
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            return
        key = str(self.path.resolve())
        with _THREAD_LOCKS_GUARD:
            lock = _THREAD_LOCKS.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            raise BackupRepositoryError("backup_in_progress", "已有备份任务正在运行")
        try:
            yield
        finally:
            lock.release()

    # ------------------------------------------------------------------ 标签/清理
    def _tag_exists(self, tag: str) -> bool:
        proc = self._git(["rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"], check=False)
        return proc.returncode == 0

    def _latest_commit(self) -> str | None:
        proc = self._git(["rev-parse", "--verify", "--quiet", "refs/heads/latest"], check=False)
        value = (proc.stdout or "").strip()
        return value if proc.returncode == 0 and value else None

    def _refs(self) -> list[tuple[str, str]]:
        proc = self._git(["for-each-ref", "--format=%(refname:short)%00%(objectname)",
                          "refs/tags"])
        out: list[tuple[str, str]] = []
        for line in (proc.stdout or "").splitlines():
            if "\x00" not in line:
                continue
            name, commit = line.split("\x00", 1)
            if name.startswith((TAG_PREFIX, SAFETY_TAG_PREFIX)):
                out.append((name, commit))
        return out

    def tag_exists(self, tag: str) -> bool:
        if not _TAG_RE.fullmatch(str(tag or "")):
            return False
        if not tag.startswith((TAG_PREFIX, SAFETY_TAG_PREFIX)):
            return False
        return self._tag_exists(tag)

    def resolve_tag(self, tag: str) -> str:
        if not self.tag_exists(tag):
            raise BackupRepositoryError("backup_snapshot_not_found", "找不到指定的备份版本")
        proc = self._git(["rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"])
        return (proc.stdout or "").strip()

    def read_manifest(self, tag: str) -> dict:
        proc = self._git(["show", f"{tag}:manifest.json"])
        try:
            data = json.loads(proc.stdout or "")
        except ValueError:
            raise BackupRepositoryError("backup_repository_invalid", "备份清单不可读") from None
        if not isinstance(data, dict):
            raise BackupRepositoryError("backup_repository_invalid", "备份清单格式非法")
        return data

    def list_snapshots(self, *, limit: int = 30) -> list[dict]:
        latest_commit = self._latest_commit()
        items: list[dict] = []
        for tag, commit in self._refs():
            try:
                manifest = self.read_manifest(tag)
            except BackupRepositoryError:
                manifest = {}
            items.append({
                "tag": tag,
                "commit": commit,
                "created_at": manifest.get("created_at"),
                "categories": manifest.get("categories") or [],
                "files": manifest.get("files") or {},
                "bytes": (manifest.get("files") or {}).get("bytes"),
                "table_count": len(manifest.get("tables") or {}),
                "is_safety": tag.startswith(SAFETY_TAG_PREFIX),
                "is_latest": bool(latest_commit and commit == latest_commit),
                "manifest_error": None if manifest else "清单不可读",
            })
        items.sort(key=lambda item: (str(item.get("created_at") or ""), item.get("tag") or ""),
                   reverse=True)
        return items[:max(1, int(limit))]

    def latest_snapshot(self) -> dict | None:
        commit = self._latest_commit()
        if not commit:
            return None
        for item in self.list_snapshots(limit=100):
            if item.get("commit") == commit:
                return item
        return None

    # ------------------------------------------------------------------ 提交
    def _new_tag(self, prefix: str, now: datetime) -> str:
        stamp = now.astimezone(SHANGHAI).strftime("%Y%m%d-%H%M%S")
        base = f"{prefix}{stamp}"
        if not self._tag_exists(base):
            return base
        for index in range(2, 1000):
            candidate = f"{base}-{index}"
            if not self._tag_exists(candidate):
                return candidate
        raise BackupRepositoryError("backup_git_failed", "无法生成唯一备份标签")

    def commit_package(self, staging_dir: Path, *, tag_prefix: str = TAG_PREFIX,
                       now: datetime | None = None, message: str = "") -> dict:
        """把临时包目录提交成独立根提交，并原子更新标签与 latest。"""
        staging = Path(staging_dir)
        if not staging.is_dir():
            raise BackupRepositoryError("backup_git_failed", "临时包目录不存在")
        now = now or datetime.now(SHANGHAI)
        tag = self._new_tag(tag_prefix, now)
        index_path = self.path / f"{INDEX_PREFIX}{uuid.uuid4().hex}"
        env = {
            "GIT_DIR": str(self.path),
            "GIT_WORK_TREE": str(staging),
            "GIT_INDEX_FILE": str(index_path),
        }
        try:
            proc = subprocess.run(
                ["git", "--git-dir", str(self.path), "-c", "core.bare=false",
                 "add", "-A", "--", "."],
                capture_output=True, text=True, env=_git_env(env),
                timeout=600, check=False, shell=False, cwd=str(staging),
                **({"umask": 0o077} if os.name == "posix" else {}),
            )
            if proc.returncode != 0:
                raise GitCommandError("暂存备份包失败", stderr=(proc.stderr or "").strip())
            tree = self._git(["write-tree"], extra_env=env).stdout.strip()
            if not tree:
                raise BackupRepositoryError("backup_git_failed", "生成备份树失败")
            expected = sorted(
                p.relative_to(staging).as_posix()
                for p in staging.rglob("*") if p.is_file() and not p.is_symlink()
            )
            message_text = message or f"backup {now.astimezone(SHANGHAI).isoformat(timespec='seconds')}"
            commit = self._git(
                ["commit-tree", tree, "-m", message_text],
                extra_env={**env, "GIT_AUTHOR_DATE": now.isoformat(),
                           "GIT_COMMITTER_DATE": now.isoformat()},
            ).stdout.strip()
            if not commit:
                raise BackupRepositoryError("backup_git_failed", "生成备份提交失败")
            listed_proc = self._git(["ls-tree", "-r", "-z", "--name-only", commit])
            listed = sorted(item for item in (listed_proc.stdout or "").split("\x00") if item)
            if listed != expected:
                raise BackupRepositoryError("backup_git_failed", "提交树与备份包文件不一致")
            old = self._latest_commit()
            lines = ["start", f"create refs/tags/{tag} {commit}"]
            if old:
                lines.append(f"update refs/heads/latest {commit} {old}")
            else:
                lines.append(f"create refs/heads/latest {commit}")
            lines.extend(["prepare", "commit", ""])
            self._git(["update-ref", "--stdin"], input_text="\n".join(lines), timeout=60)
            return {"tag": tag, "commit": commit, "tree": tree}
        finally:
            with contextlib.suppress(OSError):
                index_path.unlink()
            with contextlib.suppress(OSError):
                index_path.with_suffix(index_path.suffix + ".lock").unlink()

    # ------------------------------------------------------------------ 导出/校验/清理
    def export_snapshot(self, tag: str, dest_dir: Path) -> Path:
        """把快照导出到空目录（只接受普通文件与目录，防路径逃逸）。"""
        commit = self.resolve_tag(tag)
        dest = Path(dest_dir)
        if dest.exists() and any(dest.iterdir()):
            raise BackupRepositoryError("backup_restore_failed", "导出目标目录非空")
        dest.mkdir(parents=True, exist_ok=True)
        fd, tar_path = tempfile.mkstemp(prefix=".backup-export-", suffix=".tar", dir=dest.parent)
        os.close(fd)
        try:
            env = _git_env({"GIT_DIR": str(self.path)})
            proc = subprocess.run(
                ["git", "--git-dir", str(self.path), "archive", "--format=tar", commit],
                capture_output=True, env=env, timeout=600, check=False,
                cwd=str(self.path), **({"umask": 0o077} if os.name == "posix" else {}),
            )
            if proc.returncode != 0:
                raise GitCommandError("导出备份快照失败",
                                      stderr=proc.stderr.decode("utf-8", "replace").strip())
            with open(tar_path, "wb") as handle:
                handle.write(proc.stdout)
            with tarfile.open(tar_path, "r:") as archive:
                for member in archive.getmembers():
                    name = member.name
                    if not name or name.startswith("/") or "\\" in name:
                        raise BackupRepositoryError("backup_git_failed", "备份快照包含非法路径")
                    parts = Path(name).parts
                    if any(part in ("..", "") for part in parts):
                        raise BackupRepositoryError("backup_git_failed", "备份快照包含非法路径")
                    target = dest / Path(*parts)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        os.chmod(target, 0o700)
                        continue
                    if not member.isfile():
                        raise BackupRepositoryError("backup_git_failed", "备份快照包含不支持的文件类型")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = archive.extractfile(member)
                    if source is None:
                        raise BackupRepositoryError("backup_git_failed", "无法读取备份文件")
                    temp = target.with_name(f".{target.name}.extract")
                    with contextlib.suppress(FileNotFoundError):
                        temp.unlink()
                    with open(temp, "wb") as out:
                        shutil.copyfileobj(source, out, 1024 * 1024)
                    os.chmod(temp, (member.mode & 0o777) or 0o600)
                    os.replace(temp, target)
            return dest
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tar_path)

    def fsck(self) -> dict:
        proc = self._git(["fsck", "--full", "--no-progress"], timeout=600, check=False)
        ok = proc.returncode == 0
        if not ok:
            raise GitCommandError("备份仓库完整性校验失败",
                                  stderr=((proc.stderr or "") + (proc.stdout or "")).strip())
        return {"ok": True}

    def prune(self, keep: int) -> dict:
        """只清理普通 backup-* 旧标签；永远不动 latest 指向与安全备份。"""
        keep = int(keep)
        if keep <= 0:
            return {"removed": [], "gc_ok": True}
        latest_commit = self._latest_commit()
        normal: list[dict] = []
        for tag, commit in self._refs():
            if not tag.startswith(TAG_PREFIX):
                continue
            try:
                manifest = self.read_manifest(tag)
            except BackupRepositoryError:
                manifest = {}
            normal.append({
                "tag": tag, "commit": commit,
                "created_at": str(manifest.get("created_at") or ""),
            })
        normal.sort(key=lambda item: (item["created_at"], item["tag"]), reverse=True)
        keep_tags = {item["tag"] for item in normal[:keep]}
        removed: list[str] = []
        for item in normal:
            if item["tag"] in keep_tags:
                continue
            if latest_commit and item["commit"] == latest_commit:
                continue
            proc = self._git(["update-ref", "-d", f"refs/tags/{item['tag']}"], check=False)
            if proc.returncode == 0:
                removed.append(item["tag"])
        gc_ok = True
        try:
            self._git(["reflog", "expire", "--expire=now", "--all"], timeout=120, check=False)
            self._git(["gc", "--prune=now", "--quiet"], timeout=900)
        except BackupRepositoryError:
            gc_ok = False
        return {"removed": removed, "gc_ok": gc_ok}

    def usage(self) -> dict:
        try:
            proc = self._git(["count-objects", "-v"], check=False, timeout=30)
            size_kib = 0
            count = 0
            for line in (proc.stdout or "").splitlines():
                if line.startswith("size-pack:"):
                    size_kib += int(line.split(":", 1)[1].strip())
                elif line.startswith("size:"):
                    size_kib += int(line.split(":", 1)[1].strip())
                elif line.startswith("count:"):
                    count = int(line.split(":", 1)[1].strip())
        except (BackupRepositoryError, ValueError):
            size_kib, count = 0, 0
        try:
            disk = shutil.disk_usage(self.path)
            free, total = int(disk.free), int(disk.total)
        except OSError:
            free, total = 0, 0
        return {
            "bytes": int(size_kib) * 1024,
            "loose_objects": count,
            "free_bytes": free,
            "total_bytes": total,
        }

    def cleanup_staging(self) -> None:
        """清理本工具遗留的临时目录与索引文件（持锁时调用）。"""
        try:
            entries = list(self.path.iterdir())
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name.startswith((STAGING_PREFIX, INDEX_PREFIX)):
                try:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
                except OSError:
                    pass

    def make_staging_dir(self) -> Path:
        staging = self.path / f"{STAGING_PREFIX}{uuid.uuid4().hex}"
        staging.mkdir(mode=0o700, parents=True, exist_ok=False)
        try:
            os.chmod(staging, 0o700)
        except OSError:
            pass
        return staging