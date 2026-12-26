"""备份服务设置/路径确认/调度触发（不连接数据库，不生成真实备份包）。"""

from __future__ import annotations

import errno
import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from src.backup.errors import BackupError
from src.backup.repository import PROBE_PREFIX, git_capability
from src.backup.service import BackupService
from src.common import paths
from src.common.timeutil import SHANGHAI

pytestmark = pytest.mark.skipif(
    os.name != "posix" or not git_capability().get("available"),
    reason="备份仓库服务测试在 POSIX + git 环境运行",
)


class _Clock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def _service(tmp_path: Path, clock: _Clock, *, tracked: Path | None = None) -> BackupService:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    (data / "server_identity.json").write_text(
        json.dumps({"server_id": "srv-test-1"}), encoding="utf-8")
    for rel in ("soul", "state"):
        (data / rel).mkdir(mode=0o700)
    local = paths.local_config_dir()
    local.mkdir(mode=0o700, parents=True, exist_ok=True)
    logs = paths.log_dir()
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    tracked = tracked or paths.TRACKED_CONFIG_DIR
    return BackupService(
        data_root=data,
        dsn="postgresql://unused",
        schema="public",
        local_configs_dir=local,
        tracked_configs_dir=tracked,
        log_dir=logs,
        now_fn=clock,
        startup_grace_s=0,
        allow_tmp_paths=True,
    )


def _backup_dir(tmp_path: Path, name: str = "assistant") -> Path:
    parent = tmp_path / "srv"
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return parent / name


def test_path_preview_and_confirmed_initialization(tmp_path):
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    target = _backup_dir(tmp_path)

    preview = service.preview_path(str(target))
    assert preview["valid"] and preview["state"] == "new"
    assert preview["requires_confirm"] is True

    # 未确认不能初始化
    with pytest.raises(BackupError) as exc:
        service.save_settings({
            "repository_dir": str(target),
            "confirm_initialize": False,
        })
    assert exc.value.code == "backup_confirm_required"
    assert not target.exists()

    view = service.save_settings({
        "repository_dir": str(target),
        "confirm_initialize": True,
    })
    assert view["repository"]["state"] == "managed"
    assert view["settings"]["repository_dir"] == str(target.resolve())
    assert view["settings"]["categories"] == [
        "account", "avatar", "conversation", "knowledge", "notes", "soul", "accounting"]
    local = paths.local_config_dir() / "backup.local.yaml"
    assert local.is_file()
    section = yaml.safe_load(local.read_text(encoding="utf-8"))["backup"]
    assert section["repository_dir"] == str(target.resolve())
    assert section["schedule_enabled"] is False

    # 已管理目录后续保存无需再次确认
    view2 = service.save_settings({"schedule_enabled": True})
    assert view2["settings"]["schedule_enabled"] is True
    assert view2["repository"]["state"] == "managed"


def test_reject_nonempty_and_protected_paths(tmp_path):
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    nonempty = _backup_dir(tmp_path, "busy")
    nonempty.mkdir(mode=0o700)
    (nonempty / "x.txt").write_text("x", encoding="utf-8")
    preview = service.preview_path(str(nonempty))
    assert preview["valid"] is False
    assert preview["state"] == "invalid"
    with pytest.raises(BackupError):
        service.save_settings({"repository_dir": str(nonempty), "confirm_initialize": True})

    inside_data = tmp_path / "data" / "backup"
    preview = service.preview_path(str(inside_data))
    assert preview["valid"] is False
    with pytest.raises(BackupError):
        service.save_settings({"repository_dir": str(inside_data), "confirm_initialize": True})


def test_save_settings_rejects_unwritable_dir_with_permission_reason(tmp_path, monkeypatch):
    """保存没有写入权限的目录时直接说明缺写权限、不写配置，也不报笼统的 Git 失败。"""
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    target = _backup_dir(tmp_path, "no-write")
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

    preview = service.preview_path(str(target))
    assert preview["valid"] is False and "写入权限" in preview["message"]

    with pytest.raises(BackupError) as exc:
        service.save_settings({"repository_dir": str(target), "confirm_initialize": True})
    assert exc.value.code == "backup_path_conflict"
    assert "写入权限" in exc.value.detail
    assert not (paths.local_config_dir() / "backup.local.yaml").exists()
    assert list(target.iterdir()) == []


def test_background_view_and_history_do_not_probe_write(tmp_path, monkeypatch):
    """刷新备份页状态和查看历史只读目录，不在备份目录里写试写探测文件。"""
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    target = _backup_dir(tmp_path)
    service.save_settings({"repository_dir": str(target), "confirm_initialize": True})
    resolved_target = target.resolve()

    real_mkstemp = tempfile.mkstemp

    def forbid_probe_mkstemp(*args, **kwargs):
        directory = kwargs.get("dir")
        prefix = str(kwargs.get("prefix") or (args[0] if args else ""))
        if directory is not None and Path(directory).resolve() == resolved_target \
                and prefix.startswith(PROBE_PREFIX):
            raise AssertionError("后台刷新状态不应往备份目录写探测文件")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", forbid_probe_mkstemp)

    view = service.get_view()
    assert view["repository"]["state"] == "managed", view["repository"]
    assert service.history()["runs"] == []
    assert service.preview_path(str(target), probe_write=False)["valid"] is True


def test_missing_marker_requires_reinitialize_and_never_auto_creates(tmp_path):
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    target = _backup_dir(tmp_path)
    service.save_settings({"repository_dir": str(target), "confirm_initialize": True})
    # 模拟外置盘未挂载/目录被清空：仓库目录没了
    import shutil
    shutil.rmtree(target)

    preview = service.preview_path(str(target))
    assert preview["state"] == "missing_marker"
    assert preview["requires_reinitialize"] is True
    with pytest.raises(BackupError) as exc:
        service.save_settings({"repository_dir": str(target)})
    assert exc.value.code == "backup_confirm_required"
    assert not target.exists()
    # 确认后才重新初始化
    view = service.save_settings({"repository_dir": str(target), "confirm_reinitialize": True})
    assert view["repository"]["state"] == "managed"


def test_readonly_explicit_config_rejects_save(tmp_path, monkeypatch):
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text(
        "config_version: 1\nbackup:\n  local_dir: backups/\n  repository_dir: ''\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ASSISTANT_BACKUP_YAML", str(explicit))
    service = _service(tmp_path, clock)
    with pytest.raises(BackupError) as exc:
        service.save_settings({"categories": ["conversation"]})
    assert exc.value.code == "backup_settings_readonly"


def test_categories_selection_saved_and_view_exposes_options(tmp_path):
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    target = _backup_dir(tmp_path)
    view = service.save_settings({
        "repository_dir": str(target),
        "confirm_initialize": True,
        "categories": ["conversation", "knowledge", "notes"],
    })
    assert view["settings"]["categories"] == ["conversation", "knowledge", "notes"]
    options = {item["key"] for item in view["meta"]["category_options"]}
    assert "avatar" in options and "soul" in options and "accounting" in options
    with pytest.raises(BackupError) as exc:
        service.save_settings({"categories": []})
    assert exc.value.code == "invalid_parameter"
    assert exc.value.extra.get("field") == "categories"


def test_scheduler_tick_respects_anchor_and_retry(tmp_path, monkeypatch):
    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    target = _backup_dir(tmp_path)
    service.save_settings({
        "repository_dir": str(target),
        "confirm_initialize": True,
        "schedule_enabled": True,
        "schedule_frequency": "daily",
        "schedule_time": "03:17",
    })
    started: list[dict] = []

    def fake_start(trigger="manual", *, now=None, occurrence_key=None):
        started.append({"trigger": trigger, "now": now, "key": occurrence_key})
        return {"run_id": "run-test", "state": "running"}

    monkeypatch.setattr(service, "start_backup", fake_start)
    # 保存时刻（12:00）之前的窗口不补跑
    assert service._scheduler_tick() is False
    assert started == []

    # 次日 03:17 到点（超过启动宽限，调度器运行中）
    clock.value = datetime(2026, 12, 23, 3, 17, tzinfo=SHANGHAI)
    assert service._scheduler_tick() is True
    assert started[-1]["trigger"] == "scheduled"
    assert started[-1]["key"] == "daily:2026-12-23:03:17"

    # 已记录成功则同窗口不再触发
    service._update_state(lambda st: st.setdefault("schedule", {}).__setitem__(
        "last_success_at", "2026-12-23 03:20:00"))
    assert service._scheduler_tick() is False

    # 下一个窗口失败后退避：记录一次失败，未到重试时间不触发
    clock.value = datetime(2026, 12, 24, 3, 17, tzinfo=SHANGHAI)
    service._update_state(lambda st: st.setdefault("schedule", {}).__setitem__(
        "failures",
        {"daily:2026-12-24:03:17": {
            "attempts": 1,
            "next_retry_at": "2026-12-24 03:22:00",
            "last_attempt_at": "2026-12-24 03:17:00",
        }}))
    before = len(started)
    assert service._scheduler_tick() is False
    clock.value = datetime(2026, 12, 24, 3, 22, tzinfo=SHANGHAI)
    assert service._scheduler_tick() is True
    assert len(started) == before + 1

def test_startup_restore_falls_back_to_safety_and_blocks_after_double_failure(tmp_path, monkeypatch):
    import contextlib

    from src.backup import service as service_module
    from src.backup.errors import BackupRestoreError, BackupStartupBlocked

    clock = _Clock(datetime(2026, 12, 22, 12, 0, tzinfo=SHANGHAI))
    service = _service(tmp_path, clock)
    target = _backup_dir(tmp_path)
    service.save_settings({"repository_dir": str(target), "confirm_initialize": True})
    settings, sources = service_module.config_unit.load_settings()

    def set_pending():
        def mutate(st):
            st.setdefault("restore", {}).update({
                "pending": True, "state": "restarting", "restore_id": "r1",
                "snapshot": "backup-x", "safety_tag": "before-restore-y",
                "categories": ["notes"], "server_id": "srv-test-1",
            })
        service._update_state(mutate)

    class _FakeRepo:
        def __init__(self, *args, **kwargs):
            pass

        def lock(self):
            return contextlib.nullcontext()

    monkeypatch.setattr(service_module.config_unit, "load_settings",
                        lambda: (settings, sources))
    monkeypatch.setattr(service_module, "validate_repository_path",
                        lambda raw, policy: Path(raw))
    monkeypatch.setattr(service_module, "BackupRepository", _FakeRepo)
    monkeypatch.setattr(service, "_verify_repo_matches_state", lambda repo, state: {})
    calls: list[str] = []

    def fake_restore(repo, tag):
        calls.append(tag)
        if tag == "backup-x":
            raise BackupRestoreError("backup_restore_failed", "目标恢复失败")
        # 模拟 _export_and_restore 的临时目录布局；其父目录会在 finally 被清理
        return tmp_path / "fake-temp-root" / "package"

    monkeypatch.setattr(service, "_export_and_restore", fake_restore)
    set_pending()
    result = service.startup_restore()
    assert result["ok"] is False and result["rolled_back"] is True
    assert calls == ["backup-x", "before-restore-y"]
    status = service.restore_status()
    assert status["state"] == "failed" and status["rolled_back"] is True
    assert status["pending"] is False and not status.get("blocked")

    # 两次都失败：拒绝启动并留下 blocked；再次启动直接拒绝，不无限重试
    calls.clear()

    def always_fail(repo, tag):
        calls.append(tag)
        raise BackupRestoreError("backup_restore_failed", "全部失败")

    monkeypatch.setattr(service, "_export_and_restore", always_fail)
    set_pending()
    with pytest.raises(BackupStartupBlocked):
        service.startup_restore()
    assert calls == ["backup-x", "before-restore-y"]
    assert service.restore_status().get("blocked") is True
    with pytest.raises(BackupStartupBlocked):
        service.startup_restore()
    assert calls == ["backup-x", "before-restore-y"]
