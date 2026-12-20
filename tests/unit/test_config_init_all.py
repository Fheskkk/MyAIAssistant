"""`config_lifecycle init --all`：一次生成 .env/覆盖层/soul/身份标记，幂等。

全部写盘落在 tmp_path，不碰仓库真实 configs/ 或 data/。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from src.common import config_lifecycle, paths

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIGS = REPO_ROOT / "configs"


def _runtime_paths(tmp_path: Path) -> paths.RuntimePaths:
    return paths.RuntimePaths(
        profile="test",
        data_root=tmp_path / "runtime" / "data",
        log_dir=tmp_path / "runtime" / "logs",
        local_config_dir=tmp_path / "runtime" / "configs",
        env_file=tmp_path / "runtime" / ".env",
        tracked_config_dir=CONFIGS,
    )


def test_init_all_creates_everything_and_is_idempotent(tmp_path):
    rp = _runtime_paths(tmp_path)
    lines: list[str] = []

    assert config_lifecycle.init(
        rp, env=True, soul=True, mark_profile=True, out=lines.append) == 0

    assert rp.env_file.is_file()
    assert (rp.local_config_dir / "models.local.yaml").is_file()
    assert (rp.local_config_dir / "speech.local.yaml").is_file()
    assert (rp.local_config_dir / "image.local.yaml").is_file()
    assert sorted(p.name for p in (rp.data_root / "soul").glob("*.md")) == [
        "identity.md", "relationship.md", "values.md"]
    assert paths.read_profile_marker(rp.data_root) == "test"
    if os.name != "nt":
        mode = stat.S_IMODE(rp.env_file.stat().st_mode)
        assert mode == 0o600, oct(mode)

    # 用户改过的覆盖层与 .env 不被第二次执行覆盖
    overlay = rp.local_config_dir / "models.local.yaml"
    overlay.write_text("# 用户自定义覆盖层\n", encoding="utf-8")
    env_before = rp.env_file.read_bytes()

    assert config_lifecycle.init(
        rp, env=True, soul=True, mark_profile=True, out=lines.append) == 0

    assert overlay.read_text(encoding="utf-8") == "# 用户自定义覆盖层\n"
    assert rp.env_file.read_bytes() == env_before
    assert paths.read_profile_marker(rp.data_root) == "test"


def test_init_all_cli_uses_resolved_paths(tmp_path):
    runtime = tmp_path / "runtime"
    env = {
        "ASSISTANT_PROFILE": "test",
        "ASSISTANT_DATA_DIR": str(runtime / "data"),
        "ASSISTANT_LOG_DIR": str(runtime / "logs"),
        "ASSISTANT_LOCAL_CONFIG_DIR": str(runtime / "configs"),
        "ASSISTANT_ENV_FILE": str(runtime / ".env"),
    }
    lines: list[str] = []

    assert config_lifecycle.main(["init", "--all"], environ=env, out=lines.append) == 0

    assert (runtime / ".env").is_file()
    assert (runtime / "configs" / "models.local.yaml").is_file()
    assert paths.read_profile_marker(runtime / "data") == "test"


def test_init_all_dry_run_writes_nothing(tmp_path):
    rp = _runtime_paths(tmp_path)

    assert config_lifecycle.init(
        rp, env=True, soul=True, mark_profile=True, dry_run=True,
        out=lambda _line: None) == 0

    assert not rp.env_file.exists()
    assert not rp.data_root.exists()
    assert not rp.local_config_dir.exists()
