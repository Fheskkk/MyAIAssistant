"""统一运行根解析：新装落到代码目录外、旧部署保持原路径、dev 可用 .runtime。"""

from __future__ import annotations

import pytest

from src.common import paths


def _dev_env(tmp_path, **extra) -> dict:
    env = {
        "ASSISTANT_PROFILE": "dev",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
    }
    env.update({key: str(value) for key, value in extra.items()})
    return env


def test_new_dev_install_uses_unified_root_outside_repo(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "legacy_layout_present", lambda: False)
    monkeypatch.setattr(paths, "_repo_config_overlays_present", lambda: False)
    monkeypatch.setattr(paths, "DEV_RUNTIME_DIR", tmp_path / "no-dev-runtime")

    env = _dev_env(tmp_path)
    root = paths.runtime_dir(env)

    assert root == tmp_path / "xdg" / paths.APP_DIR_NAME
    assert root is not None and paths.REPO_ROOT not in root.parents
    assert paths.data_root(env) == root / "data"
    assert paths.log_dir(env) == root / "logs"
    assert paths.local_config_dir(env) == root / "configs"
    assert paths.env_file(env) == root / ".env"


def test_legacy_deployment_keeps_original_repo_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "legacy_layout_present", lambda: True)

    env = _dev_env(tmp_path)

    assert paths.runtime_dir(env) is None
    assert paths.data_root(env) == paths.DEFAULT_DATA_ROOT
    assert paths.env_file(env) == paths.DEFAULT_ENV_FILE


def test_dev_runtime_directory_wins_over_platform_default(monkeypatch, tmp_path):
    dev_runtime = tmp_path / "repo" / ".runtime"
    dev_runtime.mkdir(parents=True)
    monkeypatch.setattr(paths, "legacy_layout_present", lambda: False)
    monkeypatch.setattr(paths, "_repo_config_overlays_present", lambda: False)
    monkeypatch.setattr(paths, "DEV_RUNTIME_DIR", dev_runtime)

    env = _dev_env(tmp_path)

    assert paths.runtime_dir(env) == dev_runtime
    assert paths.data_root(env) == dev_runtime / "data"


def test_existing_runtime_root_wins_over_repo_overlays(monkeypatch, tmp_path):
    """旧版本误写进代码目录的覆盖层不应把已存在的运行根抢走（P1 恢复路径）。"""
    root = tmp_path / "xdg" / paths.APP_DIR_NAME
    root.mkdir(parents=True)
    monkeypatch.setattr(paths, "legacy_layout_present", lambda: False)
    monkeypatch.setattr(paths, "_repo_config_overlays_present", lambda: True)
    monkeypatch.setattr(paths, "DEV_RUNTIME_DIR", tmp_path / "no-dev-runtime")

    env = _dev_env(tmp_path)

    assert paths.runtime_dir(env) == root


def test_explicit_runtime_dir_always_wins(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "legacy_layout_present", lambda: True)
    explicit = tmp_path / "explicit-runtime"

    env = _dev_env(tmp_path, ASSISTANT_RUNTIME_DIR=explicit)

    assert paths.runtime_dir(env) == explicit
    assert paths.data_root(env) == explicit / "data"


def test_prod_never_guesses_a_runtime_root(tmp_path):
    env = {"ASSISTANT_PROFILE": "prod", "XDG_DATA_HOME": str(tmp_path / "xdg")}

    assert paths.runtime_dir(env) is None
    # 未显式设置时 validate 会点名要求补路径（生产不猜位置）
    problems = paths.validate(paths.resolve(env))
    assert any("ASSISTANT_RUNTIME_DIR" in item or "ASSISTANT_DATA_DIR" in item
               for item in problems)


def test_test_identity_refuses_repo_runtime_locations():
    with pytest.raises(paths.RuntimePathError):
        paths.data_root({"ASSISTANT_PROFILE": "test"})
