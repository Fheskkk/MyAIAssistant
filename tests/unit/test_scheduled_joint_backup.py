"""定时联合备份脚本：保留期清理与 dry-run 语义（不连接数据库）。"""

from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _module():
    path = REPO_ROOT / "scripts" / "scheduled_joint_backup.py"
    spec = importlib.util.spec_from_file_location("scheduled_joint_backup", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _backup_dir(root: Path, name: str, *, age_days: float, verified: bool) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "manifest.json").write_text("{}", encoding="utf-8")
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    if verified:
        marker = root / ".verified" / f"{name}.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("{\"ok\": true}", encoding="utf-8")
    return path


def test_prune_only_removes_old_verified_backups(tmp_path):
    module = _module()
    old = _backup_dir(tmp_path, "joint-20260101-031700", age_days=10, verified=True)
    recent = _backup_dir(tmp_path, "joint-20260109-031700", age_days=1, verified=True)
    unverified = _backup_dir(
        tmp_path, "joint-20260102-031700", age_days=10, verified=False)
    failed = _backup_dir(
        tmp_path, "joint-20260103-031700-failed", age_days=10, verified=False)

    removed = module.prune_verified(tmp_path, 7)

    assert removed == [old.name]
    assert not old.exists()
    assert recent.exists() and unverified.exists() and failed.exists()
    assert not (tmp_path / ".verified" / f"{old.name}.json").exists()


def test_prune_disabled_by_zero_retention(tmp_path):
    module = _module()
    old = _backup_dir(tmp_path, "joint-20260101-031700", age_days=30, verified=True)

    assert module.prune_verified(tmp_path, 0) == []
    assert old.exists()


def test_dry_run_does_not_create_backup(tmp_path, capsys):
    module = _module()
    out_root = tmp_path / "joint"

    code = module.main([
        "--dry-run", "--root", str(tmp_path / "data"),
        "--out-root", str(out_root), "--retention-days", "7",
    ])

    assert code == 0
    body = json.loads(capsys.readouterr().out)
    assert body["dry_run"] is True
    assert body["out"].startswith(str(out_root / "joint-"))
    assert list(out_root.iterdir()) == []


def test_default_root_follows_the_configured_data_dir(tmp_path, monkeypatch, capsys):
    """不传 --root 时，定时备份对准 ASSISTANT_DATA_DIR 指定的数据根。"""
    module = _module()
    data_dir = tmp_path / "configured-data"
    monkeypatch.setenv("ASSISTANT_DATA_DIR", str(data_dir))

    code = module.main(["--dry-run", "--out-root", str(tmp_path / "joint")])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["root"] == str(data_dir)
