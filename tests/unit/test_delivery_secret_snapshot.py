"""部署前快照必须完整覆盖外置运行时密钥；联合备份另有排除测试。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _delivery_module():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("delivery_for_secret_snapshot", root / "scripts" / "delivery.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_snapshot_copy_and_verify_include_secret_file(tmp_path):
    import argparse
    import os

    delivery = _delivery_module()
    runtime = tmp_path / "runtime"
    config_dir = runtime / "configs"
    data_dir = runtime / "data"
    env_dir = runtime / "env"
    for directory in (config_dir, data_dir, env_dir):
        directory.mkdir(parents=True)
    (config_dir / "secrets.local.yaml").write_text(
        "providers:\n  custom: snapshot-secret\n", encoding="utf-8")
    (data_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")
    env_file = env_dir / ".env"
    env_file.write_text("ADMIN_KEY=placeholder\n", encoding="utf-8")
    dest = tmp_path / "snapshots"
    dest.mkdir()
    environ = {
        "ASSISTANT_PROFILE": "test",
        "ASSISTANT_DATA_DIR": str(data_dir),
        "ASSISTANT_LOG_DIR": str(runtime / "logs"),
        "ASSISTANT_LOCAL_CONFIG_DIR": str(config_dir),
        "ASSISTANT_ENV_FILE": str(env_file),
    }
    args = argparse.Namespace(
        dest=str(dest), service_stopped=True, include_logs=False,
        extra=None, label="secret", dry_run=False, show_paths=False,
    )

    messages: list[str] = []
    code = delivery.take_snapshot(args, environ=environ, out=messages.append)
    assert code == 0, messages
    snapshot = next(dest.iterdir())
    copied_secret = snapshot / "local-config" / "secrets.local.yaml"
    assert copied_secret.is_file()
    assert copied_secret.read_text(encoding="utf-8").find("snapshot-secret") >= 0
    if os.name == "posix":
        assert copied_secret.stat().st_mode & 0o077 == 0
    assert delivery.verify_snapshot(str(snapshot), out=lambda _line: None) == 0


def test_snapshot_excludes_derived_thumbnail_cache(tmp_path):
    """派生缩略图缓存（data/thumbnails/）是可重建数据，不进部署前快照。"""
    import argparse

    delivery = _delivery_module()
    runtime = tmp_path / "runtime"
    config_dir = runtime / "configs"
    data_dir = runtime / "data"
    env_dir = runtime / "env"
    for directory in (config_dir, data_dir, env_dir):
        directory.mkdir(parents=True)
    (config_dir / "app.local.yaml").write_text("a: 1\n", encoding="utf-8")
    (data_dir / "keep.json").write_text("{}\n", encoding="utf-8")
    thumbs = data_dir / "thumbnails"
    thumbs.mkdir()
    (thumbs / f"{'a' * 64}-480.jpg").write_bytes(b"thumb")
    env_file = env_dir / ".env"
    env_file.write_text("ADMIN_KEY=placeholder\n", encoding="utf-8")
    dest = tmp_path / "snapshots"
    dest.mkdir()
    environ = {
        "ASSISTANT_PROFILE": "test",
        "ASSISTANT_DATA_DIR": str(data_dir),
        "ASSISTANT_LOG_DIR": str(runtime / "logs"),
        "ASSISTANT_LOCAL_CONFIG_DIR": str(config_dir),
        "ASSISTANT_ENV_FILE": str(env_file),
    }
    args = argparse.Namespace(
        dest=str(dest), service_stopped=True, include_logs=False,
        extra=None, label="thumbs", dry_run=False, show_paths=False,
    )

    messages: list[str] = []
    code = delivery.take_snapshot(args, environ=environ, out=messages.append)

    assert code == 0, messages
    snapshot = next(dest.iterdir())
    assert (snapshot / "data" / "keep.json").is_file()
    assert not (snapshot / "data" / "thumbnails").exists()
    assert delivery.verify_snapshot(str(snapshot), out=lambda _line: None) == 0
