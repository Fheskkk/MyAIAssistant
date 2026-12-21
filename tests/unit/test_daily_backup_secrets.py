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
