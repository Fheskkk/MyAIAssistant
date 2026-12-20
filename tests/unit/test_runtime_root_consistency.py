"""运行根一致性回归：应用自身写入的覆盖层必须落在当前运行根。

覆盖独立验收 P1：
- 新装默认运行根下，形象激活写 companion.local.yaml 应落运行根，不落代码目录；
- 写完不改变 legacy 判定 / runtime_dir（路径不翻转）；
- 形象激活 → 绑定模型 → 重启装载，配置仍在；
- init --all 后 check 能看到运行根覆盖层；
- legacy_layout_present 不被 configs/*.local.yaml 单独触发。
"""

from __future__ import annotations

import json
import textwrap

import yaml

from src.common import config_lifecycle, config_sources, paths
from src.companion import skins as companion_skins
from src.companion.avatar_store import AvatarStore
from src.llm import providers as llm_providers
from src.llm import setup as setup_unit

MANIFEST = {
    "id": "alpha",
    "display_name": "阿尔法",
    "model_dir": "alpha",
    "model_entry": "index.model3.json",
    "canvas": {"scale": 0.9, "x": 0, "y": 0},
    "params": {"angle_x": "ParamAngleX", "mouth_open": "ParamMouthOpenY"},
    "states": {"idle": {"group": "Idle", "index": 0}},
    "emotions": {"joy": "exp_joy"},
    "hit_areas": ["head"],
}
MODEL_DOC = {
    "Version": 3,
    "FileReferences": {
        "Moc": "model.moc3",
        "Textures": ["textures/texture_00.png"],
        "Motions": {"Idle": [{"File": "motions/idle.motion3.json"}]},
    },
}


def _write_avatar(root) -> None:
    directory = root / "alpha"
    directory.mkdir(parents=True)
    (directory / "avatar.json").write_text(
        json.dumps(MANIFEST, ensure_ascii=False), encoding="utf-8")
    (directory / "index.model3.json").write_text(
        json.dumps(MODEL_DOC), encoding="utf-8")
    for rel in ("model.moc3", "textures/texture_00.png", "motions/idle.motion3.json"):
        target = directory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fixture")


def _fresh_install(monkeypatch, tmp_path):
    """模拟全新 dev 安装：无旧部署痕迹、无显式路径、无仓库 .runtime。"""
    monkeypatch.setattr(paths, "legacy_layout_present", lambda: False)
    monkeypatch.setattr(paths, "_repo_config_overlays_present", lambda: False)
    monkeypatch.setattr(paths, "DEV_RUNTIME_DIR", tmp_path / "repo" / ".runtime")
    for name in (
        "ASSISTANT_DATA_DIR", "ASSISTANT_LOG_DIR", "ASSISTANT_LOCAL_CONFIG_DIR",
        "ASSISTANT_ENV_FILE", "ASSISTANT_RUNTIME_DIR", "ASSISTANT_MODELS_YAML",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ASSISTANT_PROFILE", "dev")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    return tmp_path / "xdg" / paths.APP_DIR_NAME


def test_default_runtime_root_is_used_for_every_overlay(monkeypatch, tmp_path):
    root = _fresh_install(monkeypatch, tmp_path)

    assert paths.local_config_explicit() is True
    assert paths.local_config_dir() == root / "configs"
    assert config_sources.models().local == root / "configs" / "models.local.yaml"
    assert config_sources.companion().local == (
        root / "configs" / "companion.local.yaml")


def test_avatar_activation_writes_runtime_root_and_does_not_flip_paths(
        monkeypatch, tmp_path):
    root = _fresh_install(monkeypatch, tmp_path)
    repo_configs = tmp_path / "repo" / "configs"
    repo_configs.mkdir(parents=True)
    (repo_configs / "companion.yaml").write_text(
        "config_version: 1\nenabled: true\n", encoding="utf-8")
    # 装载器缺省 tracked 指向「代码目录」替身，确保不会污染真实仓库
    monkeypatch.setattr(companion_skins, "_DEFAULT_CONFIG_DIR", repo_configs)

    avatars = tmp_path / "data" / "avatars"
    _write_avatar(avatars)
    store = AvatarStore(avatars)  # configs_dir=None = 运行时缺省口径

    before = paths.runtime_dir()
    store.set_active("alpha")
    after = paths.runtime_dir()

    runtime_overlay = root / "configs" / "companion.local.yaml"
    assert runtime_overlay.is_file()
    assert yaml.safe_load(runtime_overlay.read_text(encoding="utf-8"))["active_skin"] == "alpha"
    # 代码目录没有被写脏，且候选旧部署信号没有被创建
    assert not (repo_configs / "companion.local.yaml").exists()
    assert paths.legacy_layout_present() is False
    # 运行中路径不翻转（P1 的直接症状）
    assert before == after == root
    # 模拟重启：新装载器仍从运行根读到当前形象
    assert companion_skins.load_companion()["active_skin"] == "alpha"


def test_avatar_then_model_binding_survives_restart(monkeypatch, tmp_path):
    root = _fresh_install(monkeypatch, tmp_path)
    repo_configs = tmp_path / "repo" / "configs"
    repo_configs.mkdir(parents=True)
    (repo_configs / "companion.yaml").write_text(
        "config_version: 1\nenabled: true\n", encoding="utf-8")
    monkeypatch.setattr(companion_skins, "_DEFAULT_CONFIG_DIR", repo_configs)
    avatars = tmp_path / "data" / "avatars"
    _write_avatar(avatars)
    AvatarStore(avatars).set_active("alpha")

    # 管理面/设置页写模型绑定 = 写运行根覆盖层（此处直接落同一路径）
    overlay = root / "configs" / "models.local.yaml"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(
        textwrap.dedent(
            """\
            config_version: 1
            providers:
              qamock:
                base_url: http://127.0.0.1:9/v1
                api_key: local-noop
            roles:
              chat: qamock/qamock-chat
              embedding: qamock/qamock-embed
            """
        ),
        encoding="utf-8",
    )

    # 模拟重启后的装载面（不经过任何进程内缓存）
    config = llm_providers.load_role_config(role="chat")
    status = setup_unit.build_setup_status()

    assert config.provider == "qamock"
    assert config.model == "qamock-chat"
    assert status["ready"] is True
    assert paths.runtime_dir() == root
    assert not (repo_configs / "models.local.yaml").exists()
    assert not (repo_configs / "companion.local.yaml").exists()


def test_legacy_layout_ignores_repo_config_overlays(monkeypatch, tmp_path):
    fake_repo = tmp_path / "repo"
    configs = fake_repo / "configs"
    configs.mkdir(parents=True)
    (configs / "companion.local.yaml").write_text(
        "config_version: 1\nactive_skin: alpha\n", encoding="utf-8")
    monkeypatch.setattr(paths, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(paths, "DEFAULT_DATA_ROOT", fake_repo / "data")
    monkeypatch.setattr(paths, "DEFAULT_ENV_FILE", fake_repo / ".env")
    monkeypatch.setattr(paths, "TRACKED_CONFIG_DIR", configs)
    monkeypatch.setattr(paths, "DEV_RUNTIME_DIR", fake_repo / ".runtime")

    assert paths.legacy_layout_present() is False

    (fake_repo / "data").mkdir()
    assert paths.legacy_layout_present() is True


def test_init_all_then_check_sees_runtime_overlay(monkeypatch, tmp_path):
    _fresh_install(monkeypatch, tmp_path)
    env = {
        "ASSISTANT_PROFILE": "dev",
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
    }
    runtime = paths.resolve(env)

    assert config_lifecycle.init(
        runtime, env=True, soul=True, mark_profile=True,
        out=lambda _line: None) == 0
    overlay = runtime.local_config_dir / "models.local.yaml"
    assert overlay.is_file()

    lines: list[str] = []
    code = config_lifecycle.main(["check"], environ=env, out=lines.append)

    assert code in (0, 1)  # 模板密钥留空 → 语义待处理，不是路径错误
    assert any(
        line.startswith("models") and " local " in line and " ok " in line
        for line in lines), "\n".join(lines)
    assert any(
        line.startswith("models") and "生效来源=" in line and "local" in line
        for line in lines), "\n".join(lines)
