"""Live2D 形象 ZIP 导入 / 导出 / 删除行为基线。

冻结的契约：
- ZIP 只接受单一根（扁平根或单层包裹目录），拒绝多根/多 avatar.json/
  多模型入口歧义、路径逃逸、绝对/反斜杠/盘符条目、符号链接条目；
- 文件数、解压总大小、压缩比超限拒绝；损坏 ZIP 拒绝；
- 先解压到 avatars 根下的隐藏临时目录，用 AvatarStore 既有 manifest 规则
  校验，再原子发布为 ``avatars/<id>``；任何失败/中断都不留扫描可见的半成品；
- 导入永不自动切换当前形象（active_skin 逐字节不变）；
- 导出完整目录（确定性顺序、跳过隐藏文件/符号链接），导出 ZIP 可再次导入；
- 当前活动形象不可删除；非活动目录可删除；未知 id 不可删除。
"""

from __future__ import annotations

import io
import json
import random
import textwrap
import zipfile
from pathlib import Path

import pytest

from src.companion import avatar_import
from src.companion.avatar_import import (
    AvatarArchiveError,
    AvatarDuplicateError,
    AvatarInUseError,
    AvatarLimitError,
    delete_avatar,
    export_avatar_zip,
    import_avatar_zip,
)
from src.companion.avatar_store import (
    AvatarManifestError,
    AvatarNotFoundError,
    AvatarStore,
)


def _manifest(avatar_id: str = "alpha", **overrides) -> dict:
    payload = {
        "id": avatar_id,
        "display_name": f"形象 {avatar_id}",
        "model_entry": "index.model3.json",
        "canvas": {"scale": 1.0, "x": 0, "y": 0},
        "params": {"mouth_open": "ParamMouthOpenY"},
        "states": {"idle": {"group": "Idle", "index": 0}},
        "emotions": {},
        "hit_areas": ["head"],
    }
    payload.update(overrides)
    return payload


MODEL_DOC = {
    "Version": 3,
    "FileReferences": {
        "Moc": "model.moc3",
        "Textures": ["textures/texture_00.png"],
        "Motions": {"Idle": [{"File": "motions/idle.motion3.json"}]},
    },
}


def _binary(size: int, seed: int = 0) -> bytes:
    """不可压缩的确定性字节（避免正常夹具误触压缩比闸门）。"""
    rng = random.Random(seed)
    return bytes(rng.randrange(256) for _ in range(size))


def _avatar_entries(
    prefix: str = "",
    *,
    avatar_id: str = "alpha",
    manifest: dict | None = None,
    model_doc: dict | None = MODEL_DOC,
) -> dict[str, bytes]:
    base = f"{prefix}/" if prefix else ""
    entries = {
        f"{base}avatar.json": json.dumps(
            manifest if manifest is not None else _manifest(avatar_id),
            ensure_ascii=False,
        ).encode("utf-8"),
        f"{base}model.moc3": _binary(512, seed=1),
        f"{base}textures/texture_00.png": _binary(1024, seed=2),
        f"{base}motions/idle.motion3.json": json.dumps({"Version": 3}).encode("utf-8"),
    }
    if model_doc is not None:
        entries[f"{base}index.model3.json"] = json.dumps(model_doc).encode("utf-8")
    return entries


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _write_configs(tmp_path, *, enabled=True, active="") -> Path:
    configs = tmp_path / "configs"
    configs.mkdir(exist_ok=True)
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


def _store(tmp_path, *, active="") -> tuple[AvatarStore, Path]:
    root = tmp_path / "avatars"
    root.mkdir(exist_ok=True)
    configs = _write_configs(tmp_path, active=active)
    return AvatarStore(root, configs_dir=configs), configs


def _leftovers(root) -> list[str]:
    return sorted(path.name for path in root.iterdir() if path.name.startswith("."))


# ---------------------------------------------------------------- 正常导入


def test_import_flat_zip_publishes_complete_directory(tmp_path):
    store, _configs = _store(tmp_path)

    entry = import_avatar_zip(store, _zip_bytes(_avatar_entries()))

    assert entry.id == "alpha"
    alpha = store.root / "alpha"
    assert (alpha / "avatar.json").is_file()
    assert (alpha / "index.model3.json").is_file()
    assert (alpha / "textures" / "texture_00.png").read_bytes() == _binary(1024, seed=2)
    assert [row.id for row in store.scan()] == ["alpha"]
    assert store.descriptor("alpha")["model_url"] == "/companion/avatars/alpha/files/"
    assert _leftovers(store.root) == []


def test_import_nested_single_root_zip(tmp_path):
    store, _configs = _store(tmp_path)

    entry = import_avatar_zip(store, _zip_bytes(_avatar_entries("Live2D-Export")))

    assert entry.id == "alpha"
    assert (store.root / "alpha" / "avatar.json").is_file()
    assert _leftovers(store.root) == []


def test_import_does_not_activate_or_touch_active_config(tmp_path):
    store, configs = _store(tmp_path, active="beta")
    import_avatar_zip(store, _zip_bytes(_avatar_entries(avatar_id="beta")))

    local = configs / "companion.local.yaml"
    store.set_active("beta")
    before = local.read_bytes()

    import_avatar_zip(store, _zip_bytes(_avatar_entries("", avatar_id="alpha")))

    assert store.active_id() == "beta"
    assert local.read_bytes() == before
    assert (store.root / "alpha").is_dir()
    assert [row.id for row in store.scan()] == ["alpha", "beta"]


def test_import_duplicate_rejects_and_keeps_original(tmp_path):
    store, _configs = _store(tmp_path)
    import_avatar_zip(store, _zip_bytes(_avatar_entries()))
    original = (store.root / "alpha" / "avatar.json").read_bytes()

    with pytest.raises(AvatarDuplicateError):
        import_avatar_zip(store, _zip_bytes(_avatar_entries(manifest=_manifest(display_name="新名字"))))

    assert (store.root / "alpha" / "avatar.json").read_bytes() == original
    assert _leftovers(store.root) == []


# ---------------------------------------------------------------- 结构歧义


def test_multiple_top_level_roots_are_rejected(tmp_path):
    store, _configs = _store(tmp_path)
    entries = _avatar_entries("alpha-dir")
    entries["other/readme.txt"] = b"noise"

    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert list(store.root.iterdir()) == []


def test_multiple_avatar_manifests_are_rejected(tmp_path):
    store, _configs = _store(tmp_path)
    entries = _avatar_entries()
    entries["nested/avatar.json"] = json.dumps(_manifest("nested")).encode("utf-8")

    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert list(store.root.iterdir()) == []


def test_multiple_root_model_entries_are_ambiguous(tmp_path):
    store, _configs = _store(tmp_path)
    entries = _avatar_entries()
    entries["second.model3.json"] = json.dumps(MODEL_DOC).encode("utf-8")

    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert list(store.root.iterdir()) == []


def test_missing_avatar_manifest_is_rejected(tmp_path):
    store, _configs = _store(tmp_path)
    entries = _avatar_entries()
    entries.pop("avatar.json")

    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert list(store.root.iterdir()) == []


def test_missing_model_entry_or_reference_is_rejected(tmp_path):
    store, _configs = _store(tmp_path)
    broken_model = {
        "Version": 3,
        "FileReferences": {"Textures": ["textures/missing.png"]},
    }

    with pytest.raises(AvatarManifestError):
        import_avatar_zip(
            store, _zip_bytes(_avatar_entries(model_doc=broken_model))
        )

    assert list(store.root.iterdir()) == []

    missing_entry = _avatar_entries()
    missing_entry.pop("index.model3.json")
    with pytest.raises(AvatarManifestError):
        import_avatar_zip(store, _zip_bytes(missing_entry))
    assert list(store.root.iterdir()) == []


# ---------------------------------------------------------------- 路径安全


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.txt",
        "alpha/../../evil.txt",
        "/tmp/evil.txt",
        "\\windows\\evil.txt",
        "C:/evil.txt",
    ],
)
def test_unsafe_archive_entry_paths_are_rejected(tmp_path, bad_name):
    store, _configs = _store(tmp_path)
    entries = _avatar_entries()
    entries[bad_name] = b"evil"

    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert not (tmp_path / "evil.txt").exists()
    assert list(store.root.iterdir()) == []


def test_symlink_archive_entry_is_rejected(tmp_path):
    store, _configs = _store(tmp_path)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in _avatar_entries().items():
            archive.writestr(name, payload)
        link = zipfile.ZipInfo("alpha/link")
        link.create_system = 3
        link.external_attr = (0o120777 << 16)
        archive.writestr(link, b"../outside")

    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, buffer.getvalue())

    assert list(store.root.iterdir()) == []


@pytest.mark.parametrize(
    "reference",
    [
        "/etc/passwd",
        "../outside.png",
        "https://example.invalid/texture.png",
        "file:///tmp/texture.png",
    ],
)
def test_remote_or_unsafe_model_references_are_rejected(tmp_path, reference):
    store, _configs = _store(tmp_path)
    model = json.loads(json.dumps(MODEL_DOC))
    model["FileReferences"]["Textures"] = [reference]

    with pytest.raises(AvatarManifestError):
        import_avatar_zip(store, _zip_bytes(_avatar_entries(model_doc=model)))

    assert list(store.root.iterdir()) == []


def test_non_zip_payload_is_rejected(tmp_path):
    store, _configs = _store(tmp_path)

    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, b"not a zip at all")

    assert list(store.root.iterdir()) == []


# ---------------------------------------------------------------- 限额


def test_file_count_limit(tmp_path, monkeypatch):
    store, _configs = _store(tmp_path)
    entries = _avatar_entries()
    for index in range(4):
        entries[f"extras/part-{index}.bin"] = b"x"
    monkeypatch.setattr(avatar_import, "MAX_FILES", 5)

    with pytest.raises(AvatarLimitError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert list(store.root.iterdir()) == []


def test_total_size_limit(tmp_path, monkeypatch):
    store, _configs = _store(tmp_path)
    monkeypatch.setattr(avatar_import, "MAX_TOTAL_BYTES", 1024)

    with pytest.raises(AvatarLimitError):
        import_avatar_zip(store, _zip_bytes(_avatar_entries()))

    assert list(store.root.iterdir()) == []


def test_compression_ratio_limit(tmp_path, monkeypatch):
    store, _configs = _store(tmp_path)
    entries = _avatar_entries()
    entries["textures/bomb.png"] = b"\x00" * (256 * 1024)
    monkeypatch.setattr(avatar_import, "COMPRESSION_RATIO_MIN_BYTES", 0)
    monkeypatch.setattr(avatar_import, "MAX_COMPRESSION_RATIO", 5)

    with pytest.raises(AvatarLimitError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert list(store.root.iterdir()) == []


# ---------------------------------------------------------------- 原子性


def test_publish_failure_leaves_no_partial_directory(tmp_path, monkeypatch):
    store, _configs = _store(tmp_path)

    def _fail(*_args, **_kwargs):
        raise OSError("rename failed")

    monkeypatch.setattr(avatar_import, "_publish_directory", _fail)

    with pytest.raises(OSError):
        import_avatar_zip(store, _zip_bytes(_avatar_entries()))

    assert list(store.root.iterdir()) == []
    assert _leftovers(store.root) == []


def test_manifest_validation_failure_leaves_no_partial_directory(tmp_path):
    store, _configs = _store(tmp_path)
    broken = _manifest()
    broken.pop("display_name")
    entries = _avatar_entries(manifest=broken)

    with pytest.raises(AvatarManifestError):
        import_avatar_zip(store, _zip_bytes(entries))

    assert list(store.root.iterdir()) == []
    assert _leftovers(store.root) == []


# ---------------------------------------------------------------- 导出


def test_export_contains_complete_directory_without_hidden_files(tmp_path):
    store, _configs = _store(tmp_path)
    import_avatar_zip(store, _zip_bytes(_avatar_entries("pack")))
    alpha = store.root / "alpha"
    (alpha / ".env").write_text("SECRET=1", encoding="utf-8")
    (alpha / ".hidden").mkdir()

    filename, data = export_avatar_zip(store, "alpha")

    assert filename == "alpha.zip"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert "avatar.json" in names
        assert "index.model3.json" in names
        assert "textures/texture_00.png" in names
        assert "motions/idle.motion3.json" in names
        assert not any(name.startswith(".") for name in names)
        assert ".env" not in names


def test_export_then_reimport_roundtrip(tmp_path):
    store, configs = _store(tmp_path, active="alpha")
    import_avatar_zip(store, _zip_bytes(_avatar_entries("exported")))
    store.set_active("alpha")
    _filename, data = export_avatar_zip(store, "alpha")

    other_root = tmp_path / "other-avatars"
    other_root.mkdir()
    other_store = AvatarStore(other_root, configs_dir=configs)
    entry = import_avatar_zip(other_store, data)

    assert entry.id == "alpha"
    assert (
        (other_store.root / "alpha" / "textures" / "texture_00.png").read_bytes()
        == (store.root / "alpha" / "textures" / "texture_00.png").read_bytes()
    )
    assert other_store.active_id() == "alpha"  # 同一 configs 目录的既有选择保持不变


def test_export_unknown_avatar_is_not_found(tmp_path):
    store, _configs = _store(tmp_path)

    with pytest.raises(AvatarNotFoundError):
        export_avatar_zip(store, "unknown")


# ---------------------------------------------------------------- 删除


def test_delete_active_avatar_is_rejected(tmp_path):
    store, _configs = _store(tmp_path)
    import_avatar_zip(store, _zip_bytes(_avatar_entries("", avatar_id="alpha")))
    store.set_active("alpha")

    with pytest.raises(AvatarInUseError):
        delete_avatar(store, "alpha")

    assert (store.root / "alpha" / "avatar.json").is_file()
    assert store.active_id() == "alpha"
    assert _leftovers(store.root) == []


def test_delete_inactive_avatar_succeeds(tmp_path):
    store, _configs = _store(tmp_path)
    import_avatar_zip(store, _zip_bytes(_avatar_entries("", avatar_id="alpha")))
    import_avatar_zip(store, _zip_bytes(_avatar_entries("", avatar_id="beta")))
    store.set_active("alpha")

    delete_avatar(store, "beta")

    assert not (store.root / "beta").exists()
    assert store.active_id() == "alpha"
    assert [row.id for row in store.scan()] == ["alpha"]
    assert _leftovers(store.root) == []


def test_delete_unknown_or_unsafe_id_is_not_found(tmp_path):
    store, _configs = _store(tmp_path)
    import_avatar_zip(store, _zip_bytes(_avatar_entries()))

    for bad in ("unknown", "../alpha", "..", "", "bad name"):
        with pytest.raises(AvatarNotFoundError):
            delete_avatar(store, bad)

    assert (store.root / "alpha").is_dir()


# ---------------------------------------------------------------- 能力清单补写


def _capability_model() -> tuple[dict, dict[str, bytes]]:
    model = {
        "Version": 3,
        "FileReferences": {
            "Moc": "model.moc3",
            "Textures": ["textures/texture_00.png"],
            "Motions": {"Idle": [{"File": "motions/idle.motion3.json"}]},
            "Expressions": [{"Name": "微笑", "File": "expressions/smile.exp3.json"}],
        },
    }
    files = {
        "motions/idle.motion3.json": json.dumps(
            {"Version": 3, "Meta": {"Duration": 2.0, "Loop": True}}
        ).encode("utf-8"),
        "expressions/smile.exp3.json": json.dumps(
            {"Parameters": [{"Id": "ParamMouthForm", "Value": 1, "Blend": "Add"}]}
        ).encode("utf-8"),
    }
    return model, files


def test_user_zip_without_capabilities_is_scanned_and_written(tmp_path):
    store, _configs = _store(tmp_path)
    model, files = _capability_model()
    entries = _avatar_entries("alpha", model_doc=model)
    entries.update({f"alpha/{name}": payload for name, payload in files.items()})

    entry = import_avatar_zip(store, _zip_bytes(entries))

    stored = json.loads(
        (store.root / "alpha" / "avatar.json").read_text(encoding="utf-8")
    )
    assert [item["id"] for item in stored["capabilities"]] == [
        "exp:微笑", "motion:Idle:0",
    ]
    assert stored["source"]["scan"]["generator"] == "live2d-scan/1"
    assert [item["id"] for item in entry.profile.capabilities] == [
        "exp:微笑", "motion:Idle:0",
    ]


def test_author_capabilities_are_never_overwritten(tmp_path):
    store, _configs = _store(tmp_path)
    model, files = _capability_model()
    author = [
        {"id": "manual:wave", "kind": "action", "name": "挥手",
         "group": "X", "index": 0, "supported": True},
    ]
    manifest = _manifest("alpha", capabilities=author)
    entries = _avatar_entries("alpha", manifest=manifest, model_doc=model)
    entries.update({f"alpha/{name}": payload for name, payload in files.items()})

    entry = import_avatar_zip(store, _zip_bytes(entries))

    stored = json.loads(
        (store.root / "alpha" / "avatar.json").read_text(encoding="utf-8")
    )
    assert stored["capabilities"] == author
    assert "scan" not in stored.get("source", {})
    assert entry.profile.capabilities == author
