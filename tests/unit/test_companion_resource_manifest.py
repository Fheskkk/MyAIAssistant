from __future__ import annotations

import hashlib
import json
from pathlib import Path

from src.brand.store import BrandStore
from src.companion.avatar_store import AvatarStore
from src.companion.resource_manifest import build_resource_manifest


def _avatar(root: Path, avatar_id: str = "testavatar") -> Path:
    directory = root / "avatars" / avatar_id
    directory.mkdir(parents=True)
    (directory / "avatar.json").write_text(json.dumps({
        "id": avatar_id,
        "display_name": "测试形象",
        "model_entry": "model.model3.json",
        "canvas": {"scale": 1, "x": 0, "y": 0},
        "params": {},
        "states": {},
        "emotions": {},
        "hit_areas": [],
    }), encoding="utf-8")
    (directory / "model.model3.json").write_text(json.dumps({
        "FileReferences": {
            "Moc": "model.moc3",
            "Textures": ["texture.png"],
            "Physics": "physics.json",
            "Motions": {"Idle": [{"File": "motions/idle.motion3.json"}]},
        }
    }), encoding="utf-8")
    (directory / "model.moc3").write_bytes(b"moc")
    (directory / "texture.png").write_bytes(b"texture-v1")
    (directory / "physics.json").write_bytes(b"{}")
    (directory / "motions").mkdir()
    (directory / "motions/idle.motion3.json").write_bytes(b"{}")
    (directory / "evil.json").write_bytes(b"{}")
    return directory


def test_manifest_discovers_all_model_references_and_hash_changes(tmp_path: Path):
    directory = _avatar(tmp_path)
    static = tmp_path / "dist"
    static.mkdir()
    (static / "brand.json").write_text("{}", encoding="utf-8")
    (static / "live2d").mkdir()
    (static / "live2d/live2dcubismcore.min.js").write_bytes(b"core")

    payload = build_resource_manifest(
        avatar_store=AvatarStore(tmp_path / "avatars"),
        static_root=static,
        brand_store=None,
        server_id="server-test",
    )
    resources = {row["path"]: row for row in payload["resources"]}
    prefix = "companion/avatars/testavatar/files/"
    assert prefix + "model.model3.json" in resources
    assert prefix + "model.moc3" in resources
    assert prefix + "texture.png" in resources
    assert prefix + "physics.json" in resources
    assert prefix + "motions/idle.motion3.json" in resources
    assert "live2d/live2dcubismcore.min.js" in resources
    (static / "日和-头像.png").write_bytes(b"avatar-hiyori")
    (static / "自定义-头像.png").write_bytes(b"avatar-custom")
    branded = build_resource_manifest(
        avatar_store=AvatarStore(tmp_path / "avatars"),
        static_root=static, brand_store=None, server_id="server-test",
    )
    brand_paths = {row["path"] for row in branded["resources"]}
    assert "日和-头像.png" in brand_paths
    assert "自定义-头像.png" in brand_paths
    assert resources[prefix + "texture.png"]["sha256"] == hashlib.sha256(b"texture-v1").hexdigest()
    assert all(str(tmp_path) not in row["path"] for row in payload["resources"])
    assert all(".." not in Path(row["path"]).parts for row in payload["resources"])

    (directory / "texture.png").write_bytes(b"texture-v2")
    changed = build_resource_manifest(
        avatar_store=AvatarStore(tmp_path / "avatars"), static_root=static,
        brand_store=None, server_id="server-test",
    )
    changed_rows = {row["path"]: row for row in changed["resources"]}
    assert changed_rows[prefix + "texture.png"]["sha256"] == hashlib.sha256(b"texture-v2").hexdigest()


def test_manifest_includes_persistent_brand_avatars_and_tracks_replacement(tmp_path: Path):
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "zero-头像.png").write_bytes(b"\x89PNG\r\n\x1a\nDEFAULT")
    (templates / "用户-头像.png").write_bytes(b"\x89PNG\r\n\x1a\nUSER")
    store = BrandStore(tmp_path / "brand", defaults_dir=templates)
    store.ensure({})

    payload = build_resource_manifest(
        avatar_store=None, static_root=None, brand_store=store, server_id="server-test",
    )
    rows = {row["path"]: row for row in payload["resources"]}
    assert rows["brand.json"]["kind"] == "brand"
    assert rows["zero-头像.png"]["kind"] == "avatar"
    assert rows["用户-头像.png"]["sha256"] == hashlib.sha256(b"\x89PNG\r\n\x1a\nUSER").hexdigest()

    store.save_avatar("ai", b"\x89PNG\r\n\x1a\nUPLOADED", {})
    updated = build_resource_manifest(
        avatar_store=None, static_root=None, brand_store=store, server_id="server-test",
    )
    updated_rows = {row["path"]: row for row in updated["resources"]}
    assert updated_rows["zero-头像.png"]["sha256"] == hashlib.sha256(
        b"\x89PNG\r\n\x1a\nUPLOADED"
    ).hexdigest()


def test_manifest_resolves_references_relative_to_entry_directory(tmp_path: Path):
    directory = _avatar(tmp_path)
    nested = directory / "runtime"
    nested.mkdir()
    (nested / "model.model3.json").write_text(json.dumps({
        "FileReferences": {"Moc": "model.moc3", "Textures": ["texture.png"]}
    }), encoding="utf-8")
    (nested / "model.moc3").write_bytes(b"nested-moc")
    (nested / "texture.png").write_bytes(b"nested-texture")
    raw = json.loads((directory / "avatar.json").read_text(encoding="utf-8"))
    raw["model_entry"] = "runtime/model.model3.json"
    (directory / "avatar.json").write_text(json.dumps(raw), encoding="utf-8")

    payload = build_resource_manifest(
        avatar_store=AvatarStore(tmp_path / "avatars"), static_root=None,
        brand_store=None, server_id="server-test",
    )
    paths = {row["path"] for row in payload["resources"]}
    prefix = "companion/avatars/testavatar/files/runtime/"
    assert prefix + "model.model3.json" in paths
    assert prefix + "model.moc3" in paths
    assert prefix + "texture.png" in paths


def test_manifest_normalizes_vts_runtime_parent_references(tmp_path: Path):
    directory = _avatar(tmp_path)
    runtime = directory / "runtime"
    runtime.mkdir()
    (runtime / "model3.json").write_text(json.dumps({
        "FileReferences": {
            "Moc": "../model.moc3",
            "Textures": ["../texture.png"],
            "Expressions": [{"Name": "vts:a", "File": "../Exp3/a.exp3.json"}],
        }
    }), encoding="utf-8")
    (directory / "Exp3").mkdir()
    (directory / "Exp3/a.exp3.json").write_bytes(b"{}")
    raw = json.loads((directory / "avatar.json").read_text(encoding="utf-8"))
    raw["source"] = {"type": "vts"}
    raw["model_entry"] = "runtime/model3.json"
    (directory / "avatar.json").write_text(json.dumps(raw), encoding="utf-8")

    payload = build_resource_manifest(
        avatar_store=AvatarStore(tmp_path / "avatars"), static_root=None,
        brand_store=None, server_id="server-test",
    )
    paths = {row["path"]: row for row in payload["resources"]}
    prefix = "companion/avatars/testavatar/files/"
    assert prefix + "runtime/model3.json" in paths
    assert prefix + "model.moc3" in paths
    assert prefix + "texture.png" in paths
    assert prefix + "Exp3/a.exp3.json" in paths
    assert all(".." not in Path(path).parts for path in paths)
    assert paths[prefix + "model.moc3"]["url"].endswith("/model.moc3")


def test_manifest_excludes_escape_reference(tmp_path: Path):
    directory = _avatar(tmp_path)
    doc = json.loads((directory / "model.model3.json").read_text())
    doc["FileReferences"]["Textures"] = ["../outside.png"]
    (directory / "model.model3.json").write_text(json.dumps(doc))
    (tmp_path / "outside.png").write_bytes(b"outside")

    payload = build_resource_manifest(
        avatar_store=AvatarStore(tmp_path / "avatars"), static_root=None,
        brand_store=None, server_id="server-test",
    )
    paths = [row["path"] for row in payload["resources"]]
    assert not any("outside.png" in path for path in paths)
    assert not any(".." in path for path in paths)
