"""裸 Git 备份仓库：路径校验、初始化、提交/标签、导出、清理与崩溃安全。"""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

from src.backup.errors import BackupPathError, BackupRepositoryError
from src.backup.repository import (
    PROBE_PREFIX,
    BackupRepository,
    PathPolicy,
    git_capability,
    inspect_repository_path,
    validate_repository_path,
)
from src.common.timeutil import SHANGHAI

pytestmark = pytest.mark.skipif(
    os.name != "posix" or not git_capability().get("available"),
    reason="裸仓库测试在 POSIX + git 环境运行",
)


def _policy(tmp_path: Path) -> tuple[PathPolicy, Path, Path]:
    data = tmp_path / "data"
    logs = tmp_path / "logs"
    configs = tmp_path / "configs"
    code = tmp_path / "code"
    for item in (data, logs, configs, code):
        item.mkdir(mode=0o700, parents=True, exist_ok=True)
    return PathPolicy(data_root=data, log_dir=logs, config_dir=configs,
                      code_root=code, allow_tmp=True), data, logs


def _repo_path(tmp_path: Path, name: str = "backup") -> Path:
    path = tmp_path / "srv" / name
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def test_path_validation_rejects_relative_protected_nonempty_and_symlink(tmp_path):
    policy, data, _logs = _policy(tmp_path)
    with pytest.raises(BackupPathError) as exc:
        validate_repository_path("relative/path", policy)
    assert exc.value.code == "backup_path_invalid"

    with pytest.raises(BackupPathError):
        validate_repository_path(str(data / "backup"), policy)
    with pytest.raises(BackupPathError):
        validate_repository_path(str(policy.code_root / "backup"), policy)

    nonempty = _repo_path(tmp_path, "nonempty")
    nonempty.mkdir(mode=0o700)
    (nonempty / "user.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(BackupPathError) as exc:
        validate_repository_path(str(nonempty), policy)
    assert exc.value.code == "backup_path_conflict"

    target = _repo_path(tmp_path, "real-target")
    target.mkdir(mode=0o700)
    link = tmp_path / "srv" / "link-target"
    link.symlink_to(target)
    with pytest.raises(BackupPathError):
        validate_repository_path(str(link), policy)


def test_existing_directory_with_open_permissions_can_backup_unchanged(tmp_path):
    policy, _data, _logs = _policy(tmp_path)
    path = _repo_path(tmp_path, "shared")
    path.mkdir()
    os.chmod(path, 0o755)

    assert validate_repository_path(str(path), policy) == path.resolve()
    preview = inspect_repository_path(str(path), policy)
    assert preview["valid"] and preview["state"] == "empty"

    repo = BackupRepository(path, "srv-1")
    repo.initialize()
    # 已有目录沿用用户原来的权限，服务端不擅自收紧
    assert stat.S_IMODE(path.stat().st_mode) == 0o755
    result = repo.commit_package(
        _stage(tmp_path, "1"), now=datetime(2026, 12, 21, 3, 17, tzinfo=SHANGHAI))
    assert repo.resolve_tag(result["tag"]) == result["commit"]


def test_preview_and_initialize_idempotent(tmp_path):
    policy, _data, _logs = _policy(tmp_path)
    path = _repo_path(tmp_path, "assistant")
    preview = inspect_repository_path(str(path), policy)
    assert preview["valid"] and preview["state"] == "new"
    assert preview["requires_confirm"] is True

    repo = BackupRepository(path, "srv-1")
    marker = repo.initialize()
    assert marker["server_id"] == "srv-1"
    assert marker["repository_uuid"]
    assert (path / ".assistant-backup.json").is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert repo.verify_managed()["repository_uuid"] == marker["repository_uuid"]

    preview2 = inspect_repository_path(str(path), policy)
    assert preview2["valid"] and preview2["state"] == "managed"
    assert preview2["requires_confirm"] is False
    # 重复初始化幂等
    again = repo.initialize()
    assert again["repository_uuid"] == marker["repository_uuid"]

    # 其他 server_id 不能复用
    with pytest.raises(BackupRepositoryError) as exc:
        BackupRepository(path, "srv-2").verify_managed()
    assert exc.value.code == "backup_repository_invalid"


def test_unwritable_existing_dir_is_reported_before_saving(tmp_path, monkeypatch):
    """能看不能写的空目录在检查时就报没有写入权限，而不是误判为可用目录。"""
    policy, _data, _logs = _policy(tmp_path)
    target = _repo_path(tmp_path, "readonly-dir")
    target.mkdir(mode=0o755)

    real_mkstemp = tempfile.mkstemp

    def denied_mkstemp(*args, **kwargs):
        directory = kwargs.get("dir")
        prefix = kwargs.get("prefix") or (args[0] if args else "")
        if directory is not None and Path(directory) == target \
                and str(prefix).startswith(PROBE_PREFIX):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", denied_mkstemp)

    preview = inspect_repository_path(str(target), policy, probe_write=True)
    assert preview["valid"] is False, preview
    assert preview["error"] == "backup_path_conflict"
    assert "写入权限" in preview["message"] and "10001" in preview["message"]
    assert "PermissionError" not in preview["message"]
    # 不写盘的后台预检维持原只读语义
    assert inspect_repository_path(str(target), policy)["valid"] is True
    assert not list(target.iterdir())


def test_write_probe_leaves_no_files_and_does_not_create_target(tmp_path):
    """检查试写后目录里不残留探测文件，也不会替用户提前创建目标目录。"""
    policy, _data, _logs = _policy(tmp_path)
    existing = _repo_path(tmp_path, "writable-existing")
    existing.mkdir(mode=0o755)
    preview = inspect_repository_path(str(existing), policy, probe_write=True)
    assert preview["valid"] and preview["state"] == "empty"
    assert list(existing.iterdir()) == []

    fresh = _repo_path(tmp_path, "writable-new")
    fresh_preview = inspect_repository_path(str(fresh), policy, probe_write=True)
    assert fresh_preview["valid"] and fresh_preview["state"] == "new"
    assert not fresh.exists()
    leftover = [p for p in fresh.parent.iterdir() if p.name.startswith(PROBE_PREFIX)]
    assert leftover == []


def test_permission_denied_paths_return_readable_chinese_message(tmp_path, monkeypatch):
    """目录打不开或上级目录进不去时，提示中文权限原因而非英文异常名或笼统失败。"""
    policy, _data, _logs = _policy(tmp_path)
    locked = _repo_path(tmp_path, "locked")
    locked.mkdir(mode=0o700)
    blocked_parent = _repo_path(tmp_path, "blocked-parent")
    blocked_parent.mkdir(mode=0o700)
    blocked_child = blocked_parent / "sub"

    real_iterdir = Path.iterdir
    real_lstat = os.lstat

    def fake_iterdir(self):
        if self == locked:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_iterdir(self)

    def fake_lstat(path, *args, **kwargs):
        if Path(path) == blocked_child:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    monkeypatch.setattr(os, "lstat", fake_lstat)

    unreadable = inspect_repository_path(str(locked), policy, probe_write=True)
    assert unreadable["valid"] is False, unreadable
    assert unreadable["error"] == "backup_path_conflict"
    assert "权限" in unreadable["message"] and "PermissionError" not in unreadable["message"]

    with pytest.raises(BackupPathError) as exc:
        validate_repository_path(str(locked), policy)
    assert "权限" in exc.value.detail and "PermissionError" not in exc.value.detail

    ancestor = inspect_repository_path(str(blocked_child), policy, probe_write=True)
    assert ancestor["valid"] is False, ancestor
    assert "权限" in ancestor["message"] and "PermissionError" not in ancestor["message"]


def _stage(root: Path, name: str, *, extra: str = "") -> Path:
    stage = root / f"stage-{name}"
    (stage / "data").mkdir(parents=True)
    (stage / "manifest.json").write_text(json.dumps({
        "format": "assistant-git-backup", "format_version": 5,
        "created_at": f"2026-12-{name}", "categories": ["conversation"],
    }), encoding="utf-8")
    (stage / "checksums.json").write_text("{}", encoding="utf-8")
    (stage / "data" / "a.txt").write_text("hello" + extra, encoding="utf-8")
    return stage


def test_commit_tags_archive_and_prune(tmp_path):
    policy, _data, _logs = _policy(tmp_path)
    path = _repo_path(tmp_path, "assistant")
    repo = BackupRepository(path, "srv-1")
    repo.initialize()

    stage1 = _stage(tmp_path, "1")
    now1 = datetime(2026, 12, 21, 3, 17, tzinfo=SHANGHAI)
    c1 = repo.commit_package(stage1, now=now1, message="first")
    assert c1["tag"] == "backup-20261221-031700"
    assert repo.resolve_tag(c1["tag"]) == c1["commit"]
    assert repo.latest_snapshot()["tag"] == c1["tag"]

    stage2 = _stage(tmp_path, "2", extra="2")
    now2 = datetime(2026, 12, 22, 3, 17, tzinfo=SHANGHAI)
    c2 = repo.commit_package(stage2, now=now2, message="second")
    assert c2["tag"] == "backup-20261222-031700"
    assert repo.resolve_tag("backup-20261222-031700") == c2["commit"]
    # 独立历史：第二个提交没有父提交；旧标签仍可读
    listed = repo.list_snapshots(limit=10)
    assert [item["tag"] for item in listed] == [
        "backup-20261222-031700", "backup-20261221-031700"]
    assert listed[0]["is_latest"] is True

    # 同一秒再次提交得到唯一下一标签
    c3 = repo.commit_package(stage2, now=now2, message="same-second")
    assert c3["tag"] == "backup-20261222-031700-2"

    # 安全备份不参与普通保留清理
    safety = repo.commit_package(
        _stage(tmp_path, "safety"), tag_prefix="before-restore-", now=now2,
        message="safety")
    assert safety["tag"].startswith("before-restore-")

    # 导出安全包：文件内容与路径正确，可再被 git 校验
    export_dir = tmp_path / "export"
    repo.export_snapshot(c1["tag"], export_dir)
    assert (export_dir / "manifest.json").is_file()
    assert (export_dir / "data" / "a.txt").read_text(encoding="utf-8") == "hello"
    repo.fsck()

    prune = repo.prune(1)
    # 普通标签只留最新（同秒两个标签按排序保留一个），安全备份保留
    remaining = {item["tag"] for item in repo.list_snapshots(limit=20)}
    assert safety["tag"] in remaining
    assert "backup-20261221-031700" in prune["removed"]
    assert "backup-20261222-031700" in remaining or "backup-20261222-031700-2" in remaining
    assert repo.resolve_tag(safety["tag"])


def test_commit_failure_does_not_move_latest(tmp_path):
    policy, _data, _logs = _policy(tmp_path)
    path = _repo_path(tmp_path, "assistant")
    repo = BackupRepository(path, "srv-1")
    repo.initialize()
    c1 = repo.commit_package(_stage(tmp_path, "1"),
                             now=datetime(2026, 12, 21, 3, 17, tzinfo=SHANGHAI))
    # 空临时目录：没有 manifest 也仍能提交? add 得到空树；验证文件列表一致；
    # 用不存在的目录模拟提交前失败，latest 必须保持 c1。
    with pytest.raises(BackupRepositoryError):
        repo.commit_package(tmp_path / "missing", now=datetime(2026, 12, 22, 3, 17, tzinfo=SHANGHAI))
    assert repo.resolve_tag(c1["tag"]) == c1["commit"]
    assert repo.latest_snapshot()["tag"] == c1["tag"]
    # 仓库锁被占用时第二个持有者被拒
    with repo.lock():
        with pytest.raises(BackupRepositoryError) as exc:
            with repo.lock():
                pass
        assert exc.value.code == "backup_in_progress"