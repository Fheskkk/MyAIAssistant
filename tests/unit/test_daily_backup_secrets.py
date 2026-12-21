"""日常配置镜像与 rsync 均不得携带运行时密钥。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _backup_module():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("backup_for_secret_exclusion", root / "scripts" / "backup.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_python_mirror_excludes_runtime_secret_file_and_lock(tmp_path):
    backup = _backup_module()
    source = tmp_path / "configs"
    target = tmp_path / "backup" / "configs"
    source.mkdir()
    (source / "models.yaml").write_text("providers: {}\n", encoding="utf-8")
    (source / "secrets.local.yaml").write_text("providers: {}\n", encoding="utf-8")
    (source / ".secrets.local.yaml.lock").write_text("", encoding="utf-8")
    (source / ".secrets.local.yaml.abc123.tmp").write_text(
        "providers:\n  custom: leaked-if-backed-up\n", encoding="utf-8")

    backup.mirror_tree(source, target)

    assert (target / "models.yaml").is_file()
    assert not (target / "secrets.local.yaml").exists()
    assert not (target / ".secrets.local.yaml.lock").exists()
    assert not (target / ".secrets.local.yaml.abc123.tmp").exists()
    assert backup.is_excluded(("configs", "secrets.local.yaml"))


def test_rsync_command_has_exact_secret_excludes(monkeypatch, tmp_path):
    backup = _backup_module()
    source = tmp_path / "configs"
    target = tmp_path / "backup" / "configs"
    source.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setattr(backup, "rsync_available", lambda: True)
    monkeypatch.setattr(backup.subprocess, "run", lambda cmd, **kwargs: commands.append(cmd))

    backup.mirror_dir(source, target)

    assert commands
    joined = " ".join(commands[0])
    assert "--exclude=secrets.local.yaml" in joined
    assert "--exclude=.secrets.local.yaml.lock" in joined
    assert "--exclude=.secrets.local.yaml.*.tmp" in joined


def test_daily_backup_plan_includes_notes_trash_but_not_tmp(tmp_path):
    """日常镜像包含 AI 笔记回收站 notes_trash/，不包含临时区 notes_tmp/。"""
    backup = _backup_module()
    root = tmp_path / "data"
    for name in ("notes", "notes_trash", "notes_tmp"):
        (root / name).mkdir(parents=True)
        (root / name / "sample.txt").write_text(name, encoding="utf-8")

    plans = {plan.name: plan.src for plan in backup.plan_sources(root)}

    assert {"notes", "notes_trash"} <= set(plans)
    assert "notes_tmp" not in plans
    assert "notes_trash" in backup.DIR_SOURCES
    assert plans["notes_trash"] == root / "notes_trash"

    target = tmp_path / "mirror" / "notes_trash"
    backup.mirror_tree(plans["notes_trash"], target)
    assert (target / "sample.txt").read_text(encoding="utf-8") == "notes_trash"
