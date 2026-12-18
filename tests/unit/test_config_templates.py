"""配置模板用途与默认配置流程的回归测试。

冻结的契约：
- 所有受损管理的 tracked 默认均通过 `config_lifecycle.check`；
- `config_lifecycle init` 只为存在 `<local>.example` 的家族创建覆盖层；
- soul 播种只补缺、永不覆盖；
- 自动发现的覆盖层始终继承 tracked 默认。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import yaml

from src.common import config_layers, config_lifecycle, config_version, paths

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIGS = REPO_ROOT / "configs"


def _runtime_paths(tmp_path: Path) -> paths.RuntimePaths:
    tracked = tmp_path / "configs"
    tracked.mkdir()
    for name in ("image.local.yaml.example", "speech.local.yaml.example"):
        shutil.copy2(CONFIGS / name, tracked / name)
    soul_template = tracked / "soul.example"
    soul_template.mkdir()
    for item in (CONFIGS / "soul.example").glob("*.md"):
        shutil.copy2(item, soul_template / item.name)
    return paths.RuntimePaths(
        profile="test",
        data_root=tmp_path / "data",
        log_dir=tmp_path / "logs",
        local_config_dir=tmp_path / "local",
        env_file=tmp_path / ".env",
        tracked_config_dir=tracked,
    )


def test_all_tracked_defaults_pass_version_check(tmp_path):
    rows = config_lifecycle.status(CONFIGS, tmp_path / "local")
    tracked = [row for row in rows if row.layer == "tracked"]

    assert {row.family for row in tracked} == set(config_version.MANAGED_FAMILIES)
    assert all(row.state == config_lifecycle.OK for row in tracked), [
        (row.family, row.state, row.version) for row in tracked
    ]
    assert config_lifecycle.check_exit_code(tracked) == 0


def test_init_only_creates_overlays_with_templates(tmp_path):
    rp = _runtime_paths(tmp_path)
    logs: list[str] = []

    assert config_lifecycle.init(rp, soul=True, out=logs.append) == 0

    assert (rp.local_config_dir / "speech.local.yaml").is_file()
    assert (rp.local_config_dir / "image.local.yaml").is_file()
    assert not (rp.local_config_dir / "models.local.yaml").exists()
    assert not (rp.local_config_dir / "backup.local.yaml").exists()

    speech = yaml.safe_load(
        (rp.local_config_dir / "speech.local.yaml").read_text(encoding="utf-8")
    )
    image = yaml.safe_load(
        (rp.local_config_dir / "image.local.yaml").read_text(encoding="utf-8")
    )
    assert config_version.doc_version(speech) == 1
    assert config_version.doc_version(image) == 1

    assert sorted(
        path.name for path in (rp.data_root / "soul").glob("*.md")
    ) == ["identity.md", "relationship.md", "values.md"]


def test_init_never_overwrites_existing_overlay(tmp_path):
    rp = _runtime_paths(tmp_path)
    assert config_lifecycle.init(rp, out=lambda _line: None) == 0
    target = rp.local_config_dir / "speech.local.yaml"
    target.write_text("# 用户自定义覆盖层\n", encoding="utf-8")

    assert config_lifecycle.init(rp, out=lambda _line: None) == 0

    assert target.read_text(encoding="utf-8") == "# 用户自定义覆盖层\n"


def test_soul_seed_only_fills_missing_and_preserves_edits(tmp_path):
    soul_dir = tmp_path / "soul"
    created = config_lifecycle.seed_soul(soul_dir, CONFIGS / "soul.example")

    assert created == ["identity.md", "relationship.md", "values.md"]
    identity = soul_dir / "identity.md"
    identity.write_text("用户改写过的身份", encoding="utf-8")
    (soul_dir / "values.md").unlink()

    second = config_lifecycle.seed_soul(soul_dir, CONFIGS / "soul.example")

    assert second == ["values.md"]
    assert identity.read_text(encoding="utf-8") == "用户改写过的身份"


def test_layered_overlay_inherits_tracked_defaults():
    tracked = {
        "config_version": 1,
        "providers": {
            "openai": {"base_url": "https://api.openai.com/v1", "api_key": "${OPENAI_API_KEY}"},
        },
        "roles": {
            "chat": "openai/gpt-4o",
            "task_runner": "openai/gpt-4o-mini",
        },
    }
    local = {
        "config_version": 1,
        "providers": {
            "openai": {"deleted": True},
            "local": {"base_url": "http://127.0.0.1:11434/v1", "api_key": "local-noop"},
        },
        "roles": {"chat": "local/qwen"},
    }

    merged, mode = config_layers.compose("models", tracked, local)

    assert mode == config_layers.LAYERED
    assert merged["roles"] == {"chat": "local/qwen", "task_runner": "openai/gpt-4o-mini"}
    assert "openai" not in merged["providers"]
    assert merged["providers"]["local"]["api_key"] == "local-noop"


def test_backup_directories_are_excluded_from_git_and_docker():
    """日常镜像与导出目录含用户数据，不得进入 Git 或 Docker 构建上下文。"""
    root = CONFIGS.parent
    git = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    docker = (root / ".dockerignore").read_text(encoding="utf-8").splitlines()
    mirror = yaml.safe_load(
        (CONFIGS / "backup.yaml").read_text(encoding="utf-8")
    )["backup"]["local_dir"].strip("/")

    for name in (mirror, "backup"):
        assert f"/{name}/" in git, f".gitignore 缺 /{name}/"
        assert name in docker, f".dockerignore 缺 {name}"
