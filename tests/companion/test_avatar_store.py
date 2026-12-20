"""目录型 Live2D 形象注册表（AvatarStore）行为基线。

冻结的契约：
- ``avatars/<avatar_id>/avatar.json`` 是唯一注册权威；``avatar.json`` 复用
  SkinProfile 全键语义，目录名必须与 manifest.id 一致；
- 完整目录可扫描并产出与既有 descriptor 同形的预览描述符；
- 非法 manifest / 缺失模型入口或引用 / 绝对或远程引用 / 目录逃逸 /
  重复 id / 映射不一致均被拒绝，列表忽略坏目录不炸；
- 切换成功才写 ``active_skin``（原子覆盖层），失败保留旧形象；新实例可恢复。
"""

from __future__ import annotations

import json
import textwrap

import pytest
import yaml

from src.companion.avatar_store import (
    AvatarManifestError,
    AvatarNotFoundError,
    AvatarStore,
    AvatarSwitchError,
)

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


def _write_configs(tmp_path, *, enabled=True, active=""):
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "companion.yaml").write_text(
        textwrap.dedent(
            f"""\
            config_version: 1
            enabled: {str(enabled).lower()}
            active_skin: "{active}"
            """
        ),
        encoding="utf-8",
    )
    return configs


def _write_avatar(
    root,
    avatar_id="alpha",
    *,
    manifest: dict | None = None,
    model_doc: dict | None = MODEL_DOC,
    files: tuple[str, ...] = (
        "model.moc3",
        "textures/texture_00.png",
        "motions/idle.motion3.json",
    ),
):
    directory = root / avatar_id
    directory.mkdir(parents=True)
    payload = dict(manifest if manifest is not None else {**MANIFEST, "id": avatar_id})
    (directory / "avatar.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    if model_doc is not None:
        (directory / "index.model3.json").write_text(
            json.dumps(model_doc), encoding="utf-8"
        )
    for rel in files:
        target = directory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fixture")
    return directory


def test_scan_complete_directory_and_descriptor(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    _write_avatar(root, "beta", manifest={**MANIFEST, "id": "beta", "display_name": "贝塔"})
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    entries = store.scan()

    assert [entry.profile.id for entry in entries] == ["alpha", "beta"]
    descriptor = store.descriptor("alpha")
    assert descriptor["id"] == "alpha"
    assert descriptor["display_name"] == "阿尔法"
    assert descriptor["model_entry"] == "index.model3.json"
    assert descriptor["canvas"]["scale"] == 0.9
    assert descriptor["params"]["mouth_open"] == "ParamMouthOpenY"
    assert descriptor["states"]["idle"]["group"] == "Idle"
    assert descriptor["emotions"]["joy"] == "exp_joy"
    assert descriptor["hit_areas"] == ["head"]
    assert descriptor["model_url"] == "/companion/avatars/alpha/files/"


def test_descriptor_exposes_safe_optional_portrait_url(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(
        root,
        "alpha",
        manifest={**MANIFEST, "avatar": "portrait.png"},
        files=(
            "portrait.png", "model.moc3", "textures/texture_00.png",
            "motions/idle.motion3.json",
        ),
    )
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    descriptor = store.descriptor("alpha")

    assert descriptor["avatar_url"] == "/companion/avatars/alpha/files/portrait.png"


def test_descriptor_omits_missing_or_unsafe_portrait_without_rejecting_model(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(
        root,
        "alpha",
        manifest={**MANIFEST, "avatar": "../outside.png"},
    )
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    descriptor = store.descriptor("alpha")

    assert "avatar_url" not in descriptor


def test_hidden_drawables_is_optional_and_scoped_to_avatar(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(
        root,
        "alpha",
        manifest={**MANIFEST, "hidden_drawables": ["ArtMesh340"]},
    )
    _write_avatar(root, "beta", manifest={**MANIFEST, "id": "beta"})
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert store.descriptor("alpha")["hidden_drawables"] == ["ArtMesh340"]
    assert store.descriptor("beta")["hidden_drawables"] == []


def test_duplicate_or_malformed_capabilities_are_rejected(tmp_path):
    root = tmp_path / "avatars"
    capability = {
        "id": "vts:act", "kind": "action", "name": "动作", "group": "Actions", "index": 0,
    }
    _write_avatar(root, "alpha", manifest={
        **MANIFEST,
        "capabilities": [capability, dict(capability)],
    })
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    with pytest.raises(AvatarManifestError, match="重复"):
        store.get("alpha")


def test_invalid_manifest_is_ignored_in_list_and_rejected_on_get(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    _write_avatar(root, "broken", manifest={**MANIFEST, "id": "broken", "display_name": "坏"})
    (root / "broken" / "avatar.json").write_text("{not json", encoding="utf-8")
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert [entry.profile.id for entry in store.scan()] == ["alpha"]
    with pytest.raises(AvatarManifestError):
        store.get("broken")


@pytest.mark.parametrize(
    "reference",
    [
        "/etc/passwd",
        "../outside.png",
        "https://example.invalid/texture.png",
        "file:///tmp/texture.png",
    ],
)
def test_unsafe_or_remote_reference_is_rejected(tmp_path, reference):
    root = tmp_path / "avatars"
    model = json.loads(json.dumps(MODEL_DOC))
    model["FileReferences"]["Textures"] = [reference]
    _write_avatar(root, "alpha", model_doc=model)
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert store.scan() == []
    with pytest.raises(AvatarManifestError):
        store.get("alpha")


def test_manifest_id_must_match_directory_name(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "hiyori", manifest={**MANIFEST, "id": "other"})
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert store.scan() == []
    with pytest.raises(AvatarManifestError):
        store.get("hiyori")


def test_duplicate_manifest_id_is_rejected(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    alias = root / "alias"
    try:
        alias.symlink_to(root / "alpha", target_is_directory=True)
    except OSError as exc:  # pragma: no cover - 文件系统不支持符号链接
        pytest.skip(f"当前文件系统不支持符号链接：{exc}")
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert store.scan() == []
    with pytest.raises(AvatarManifestError):
        store.get("alpha")


def test_unsafe_directory_name_is_ignored(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    bad = root / "bad name"
    bad.mkdir()
    (bad / "avatar.json").write_text(
        json.dumps({**MANIFEST, "id": "bad name"}), encoding="utf-8"
    )
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert [entry.profile.id for entry in store.scan()] == ["alpha"]


def test_active_skin_without_directory_is_not_a_registered_avatar(tmp_path):
    """配置里选中的 id 没有 avatars/<id>/ 目录（例如目录被删、手改了配置）时：
    列表里没有它，取预览得到「未注册」，不会冒出凭空的形象；配置里的选中值照实返回。"""
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path, active="hiyori"))

    assert [entry.id for entry in store.scan()] == ["alpha"]
    assert store.active_id() == "hiyori"
    assert store.get("hiyori") is None
    with pytest.raises(AvatarNotFoundError):
        store.descriptor("hiyori")


@pytest.mark.parametrize("missing_key", ["hit_areas", "model_entry"])
def test_manifest_missing_required_key_is_ignored_in_list_and_rejected_on_get(
    tmp_path, missing_key
):
    """手放或导入的形象 avatar.json 缺必填键时被拒绝并点名缺的键，不会半残显示；
    其他完整的形象不受连累。"""
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    incomplete = {key: value for key, value in MANIFEST.items() if key != missing_key}
    _write_avatar(root, "broken", manifest={**incomplete, "id": "broken"})
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert [entry.id for entry in store.scan()] == ["alpha"]
    with pytest.raises(AvatarManifestError, match=missing_key):
        store.get("broken")


def test_set_active_persists_and_new_store_restores(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    _write_avatar(root, "beta", manifest={**MANIFEST, "id": "beta", "display_name": "贝塔"})
    configs = _write_configs(tmp_path)
    store = AvatarStore(root, configs_dir=configs)

    store.set_active("beta")

    local = configs / "companion.local.yaml"
    saved = yaml.safe_load(local.read_text(encoding="utf-8"))
    assert saved["active_skin"] == "beta"
    assert store.active_id() == "beta"
    reopened = AvatarStore(root, configs_dir=configs)
    assert reopened.active_id() == "beta"
    assert reopened.descriptor("beta")["id"] == "beta"


def test_set_active_invalid_target_keeps_old_file_and_avatar(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    _write_avatar(root, "broken", manifest={**MANIFEST, "id": "broken"})
    (root / "broken" / "avatar.json").write_text("{not json", encoding="utf-8")
    configs = _write_configs(tmp_path)
    store = AvatarStore(root, configs_dir=configs)
    store.set_active("alpha")
    before = (configs / "companion.local.yaml").read_bytes()

    with pytest.raises(AvatarManifestError):
        store.set_active("broken")
    with pytest.raises(AvatarNotFoundError):
        store.set_active("unknown")

    assert (configs / "companion.local.yaml").read_bytes() == before
    assert store.active_id() == "alpha"


def test_set_active_write_failure_keeps_old_file(tmp_path, monkeypatch):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    _write_avatar(root, "beta", manifest={**MANIFEST, "id": "beta"})
    configs = _write_configs(tmp_path)
    store = AvatarStore(root, configs_dir=configs)
    store.set_active("alpha")
    before = (configs / "companion.local.yaml").read_bytes()

    def _fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(
        "src.companion.avatar_store._config_io.write_yaml_doc", _fail
    )

    with pytest.raises(AvatarSwitchError):
        store.set_active("beta")

    assert (configs / "companion.local.yaml").read_bytes() == before
    assert store.active_id() == "alpha"


def test_resolve_file_stays_inside_avatar_directory(tmp_path):
    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert store.resolve_file("alpha", "textures/texture_00.png").is_file()
    with pytest.raises(AvatarManifestError):
        store.resolve_file("alpha", "../outside.txt")
    with pytest.raises(AvatarManifestError):
        store.resolve_file("alpha", "/etc/passwd")
    with pytest.raises(AvatarNotFoundError):
        store.resolve_file("alpha", "textures/missing.png")


# ---------------------------------------------------------------- 能力清单补扫


def test_descriptor_scans_capabilities_in_memory_without_writing(tmp_path):
    root = tmp_path / "avatars"
    directory = _write_avatar(root, "alpha")
    before = (directory / "avatar.json").read_bytes()
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    descriptor = store.descriptor("alpha")

    assert [item["id"] for item in descriptor["capabilities"]] == ["motion:Idle:0"]
    assert descriptor["capabilities"][0]["kind"] == "action"
    # 加载期补扫只在内存：磁盘文件逐字节不变（GET 无写副作用）
    assert (directory / "avatar.json").read_bytes() == before


def test_manifest_capabilities_are_trusted_without_scan(tmp_path):
    root = tmp_path / "avatars"
    author = [
        {"id": "manual:wave", "kind": "action", "name": "挥手",
         "group": "X", "index": 0, "supported": True},
    ]
    _write_avatar(
        root, "alpha", manifest={**MANIFEST, "id": "alpha", "capabilities": author}
    )
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    assert store.descriptor("alpha")["capabilities"] == author


def test_scan_failure_does_not_block_loading(tmp_path, monkeypatch):
    from src.companion import capabilities as capability_unit

    root = tmp_path / "avatars"
    _write_avatar(root, "alpha")
    store = AvatarStore(root, configs_dir=_write_configs(tmp_path))

    def _boom(*_args, **_kwargs):
        raise RuntimeError("scan exploded")

    monkeypatch.setattr(capability_unit, "scan_live2d", _boom)

    entry = store.get("alpha")

    assert entry is not None
    assert entry.profile.capabilities == []
    assert store.descriptor("alpha")["id"] == "alpha"
