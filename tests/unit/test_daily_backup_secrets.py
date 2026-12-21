"""日常配置镜像与 rsync 均不得携带运行时密钥。"""

from __future__ import annotations

import importlib.util
import os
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


def test_daily_backup_includes_knowledge_trash_directory(tmp_path):
    """最近删除原件已从 assets 挪进 knowledge_trash/：日常镜像必须一起备份。"""
    backup = _backup_module()

    assert "knowledge_trash" in backup.DIR_SOURCES
    root = tmp_path / "data"
    target = root / "knowledge_trash" / "default"
    target.mkdir(parents=True)
    (target / "notes.md").write_text("待恢复原件", encoding="utf-8")

    planned = {plan.name: plan.src for plan in backup.plan_sources(root)}

    assert planned["knowledge_trash"] == root / "knowledge_trash"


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


def test_python_mirror_skips_symlinks_and_removes_stale_targets(tmp_path):
    """纯 Python 回退对符号链接一律跳过：不跟随、不复制，目标同名遗留物清除。"""
    backup = _backup_module()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("secret", encoding="utf-8")
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("outside", encoding="utf-8")
    source = tmp_path / "data" / "notes_trash"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "ok.md").write_text("ok", encoding="utf-8")
    os.symlink(outside_dir, source / "linkdir")
    os.symlink(outside_file, source / "link.md")

    target = tmp_path / "mirror" / "notes_trash"
    (target / "linkdir").mkdir(parents=True)
    (target / "linkdir" / "old.md").write_text("old", encoding="utf-8")
    (target / "link.md").write_text("stale", encoding="utf-8")

    backup.mirror_tree(source, target)

    assert (target / "sub" / "ok.md").read_text(encoding="utf-8") == "ok"
    assert not (target / "linkdir").exists()
    assert not (target / "link.md").exists()
    assert outside_file.read_text(encoding="utf-8") == "outside"
    assert (outside_dir / "secret.txt").read_text(encoding="utf-8") == "secret"


def test_python_mirror_does_not_follow_target_symlinks(tmp_path):
    """目标侧同名符号链接先移除，不跟随、不写入外部目标文件。"""
    backup = _backup_module()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    sentinel = outside_dir / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("outside", encoding="utf-8")

    source = tmp_path / "data" / "notes_trash"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "new.md").write_text("new", encoding="utf-8")
    (source / "file.md").write_text("source", encoding="utf-8")

    target = tmp_path / "mirror" / "notes_trash"
    target.mkdir(parents=True)
    os.symlink(outside_dir, target / "sub")
    os.symlink(outside_file, target / "file.md")

    backup.mirror_tree(source, target)

    assert not (target / "sub").is_symlink()
    assert (target / "sub" / "new.md").read_text(encoding="utf-8") == "new"
    assert not (target / "file.md").is_symlink()
    assert (target / "file.md").read_text(encoding="utf-8") == "source"
    assert list(outside_dir.iterdir()) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert outside_file.read_text(encoding="utf-8") == "outside"
