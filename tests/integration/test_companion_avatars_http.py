"""目录型 Live2D 形象 HTTP 面（列表 / 预览 / 切换 / 受控文件）。

使用 tmp 合成 avatars 目录与隔离 configs 目录，不读写真实 data/ 或
configs/*.local.yaml；不写 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import json
import textwrap
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.companion.skins import load_companion

MANIFEST = {
    "id": "alpha",
    "display_name": "阿尔法",
    "model_dir": "alpha",
    "model_entry": "index.model3.json",
    "canvas": {"scale": 1.0, "x": 0, "y": 0},
    "params": {"mouth_open": "ParamMouthOpenY"},
    "states": {"idle": {"group": "Idle", "index": 0}},
    "emotions": {},
    "hit_areas": ["head"],
}

MODEL_DOC = {
    "Version": 3,
    "FileReferences": {
        "Moc": "model.moc3",
        "Textures": ["textures/texture_00.png"],
    },
}


def _write_avatar(root, avatar_id, manifest=None, model_doc=MODEL_DOC):
    directory = root / avatar_id
    directory.mkdir(parents=True)
    payload = dict(manifest or {**MANIFEST, "id": avatar_id})
    (directory / "avatar.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    if model_doc is not None:
        (directory / "index.model3.json").write_text(
            json.dumps(model_doc), encoding="utf-8"
        )
    (directory / "model.moc3").write_bytes(b"moc")
    (directory / "textures").mkdir()
    (directory / "textures" / "texture_00.png").write_bytes(b"png")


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


def _build(tmp_path):
    root = tmp_path / "avatars"
    root.mkdir(exist_ok=True)
    configs = _write_configs(tmp_path)
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path),
        asyncio.Queue(),
        avatars_root=root,
        companion_configs_dir=configs,
    )
    adapter.companion_config = load_companion(configs)
    return adapter, root, configs


def test_avatar_list_and_descriptor(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    _write_avatar(
        root, "beta", manifest={**MANIFEST, "id": "beta", "display_name": "贝塔"}
    )
    client = TestClient(adapter.app)

    listing = client.get("/companion/avatars")
    assert listing.status_code == 200
    body = listing.json()
    assert body["active_avatar_id"] == ""
    assert [row["id"] for row in body["avatars"]] == ["alpha", "beta"]
    assert body["avatars"][0]["display_name"] == "阿尔法"

    preview = client.get("/companion/avatars/alpha")
    assert preview.status_code == 200
    descriptor = preview.json()
    assert descriptor["id"] == "alpha"
    assert descriptor["model_url"] == "/companion/avatars/alpha/files/"
    assert descriptor["display_name"] == "阿尔法"

    assert client.get("/companion/avatars/unknown").status_code == 404


def test_invalid_manifest_returns_400_and_list_ignores_it(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    _write_avatar(root, "broken", manifest={**MANIFEST, "id": "broken"})
    (root / "broken" / "avatar.json").write_text("{not json", encoding="utf-8")
    client = TestClient(adapter.app)

    assert [row["id"] for row in client.get("/companion/avatars").json()["avatars"]] == ["alpha"]
    response = client.get("/companion/avatars/broken")
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_avatar_manifest"


def test_files_are_served_only_from_avatar_directory(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    client = TestClient(adapter.app)

    hit = client.get("/companion/avatars/alpha/files/textures/texture_00.png")
    assert hit.status_code == 200
    assert hit.content == b"png"

    assert client.get("/companion/avatars/alpha/files/missing.png").status_code == 404
    assert (
        client.get("/companion/avatars/alpha/files/..%2F..%2Fsecret.txt").status_code
        == 404
    )
    assert client.get("/companion/avatars/alpha/files/%2Fetc%2Fpasswd").status_code == 404
    assert client.get("/companion/avatars/unknown/files/model.moc3").status_code == 404


def test_activate_switches_descriptor_and_restart_restores(tmp_path):
    adapter, root, configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    _write_avatar(
        root, "beta", manifest={**MANIFEST, "id": "beta", "display_name": "贝塔"}
    )
    client = TestClient(adapter.app)
    assert client.get("/companion/config").status_code == 503

    response = client.post("/companion/avatars/beta/activate")
    assert response.status_code == 200
    body = response.json()
    assert body["active_avatar_id"] == "beta"
    assert body["descriptor"]["id"] == "beta"

    saved = yaml.safe_load((configs / "companion.local.yaml").read_text(encoding="utf-8"))
    assert saved["active_skin"] == "beta"

    current = client.get("/companion/config")
    assert current.status_code == 200
    assert current.json()["id"] == "beta"
    assert current.json()["model_url"] == "/companion/avatars/beta/files/"

    restarted = WebAdapter(
        SimpleNamespace(root=tmp_path),
        asyncio.Queue(),
        avatars_root=root,
        companion_configs_dir=configs,
    )
    restarted.companion_config = load_companion(configs)
    assert TestClient(restarted.app).get("/companion/config").json()["id"] == "beta"


def test_switch_failure_keeps_old_avatar(tmp_path, monkeypatch):
    adapter, root, configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    _write_avatar(root, "beta", manifest={**MANIFEST, "id": "beta"})
    client = TestClient(adapter.app)
    assert client.post("/companion/avatars/alpha/activate").status_code == 200
    before = (configs / "companion.local.yaml").read_bytes()

    assert client.post("/companion/avatars/unknown/activate").status_code == 404
    assert (configs / "companion.local.yaml").read_bytes() == before
    assert client.get("/companion/config").json()["id"] == "alpha"

    def _fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(
        "src.companion.avatar_store._config_io.write_yaml_doc", _fail
    )
    failed = client.post("/companion/avatars/beta/activate")
    assert failed.status_code == 409
    assert failed.json()["error"] == "avatar_switch_failed"
    assert (configs / "companion.local.yaml").read_bytes() == before
    assert client.get("/companion/config").json()["id"] == "alpha"


def test_avatar_files_are_static_exempt_but_list_requires_token(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    adapter.api_token = "test-secret"
    client = TestClient(adapter.app)

    # Live2D 渲染库直接 fetch 模型文件，不带 Authorization → 静态文件面豁免
    assert (
        client.get("/companion/avatars/alpha/files/model.moc3").status_code == 200
    )
    # 管理面（列表/预览/切换）仍受 Bearer 认证保护
    assert client.get("/companion/avatars").status_code == 401
    assert client.get("/companion/avatars/alpha").status_code == 401


def test_resource_manifest_is_authenticated_and_has_no_absolute_paths(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    adapter.api_token = "test-secret"
    client = TestClient(adapter.app)

    assert client.get("/companion/resources/manifest").status_code == 401
    response = client.get(
        "/companion/resources/manifest",
        headers={"Authorization": "Bearer test-secret"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["server_id"]
    assert body["version"] == 1
    assert body["resources"]
    assert all(str(tmp_path) not in row["path"] for row in body["resources"])
    assert any(
        row["path"] == "companion/avatars/alpha/files/textures/texture_00.png"
        and row["avatar_id"] == "alpha"
        and len(row["sha256"]) == 64
        for row in body["resources"]
    )


def test_active_skin_without_directory_is_declared_absent(tmp_path):
    """本机覆盖层里选中的形象 id（如 hiyori，还带着残留的 skins 表）没有对应的
    avatars/<id>/ 目录时：服务正常启动，/companion/config 与「没选形象」一样返回
    503 声明式缺席，形象列表里没有它，不抛异常。"""
    root = tmp_path / "avatars"
    root.mkdir()
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "companion.yaml").write_text(
        "config_version: 1\nenabled: false\nactive_skin: \"\"\n", encoding="utf-8"
    )
    (configs / "companion.local.yaml").write_text(
        textwrap.dedent(
            """\
            enabled: true
            active_skin: hiyori
            skins:
              hiyori:
                id: hiyori
                display_name: "日和"
                model_dir: "hiyori"
                model_entry: "Hiyori.model3.json"
                canvas: {scale: 0.08, x: 20, y: 0}
                params: {angle_x: ParamAngleX}
                states: {idle: {group: Idle, index: 0}}
                emotions: {}
                hit_areas: [Body]
            """
        ),
        encoding="utf-8",
    )
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path),
        asyncio.Queue(),
        avatars_root=root,
        companion_configs_dir=configs,
    )
    adapter.companion_config = load_companion(configs)
    client = TestClient(adapter.app)

    absent = client.get("/companion/config")
    assert absent.status_code == 503
    body = absent.json()
    assert body["error"] == "companion_disabled" and body["detail"]

    listing = client.get("/companion/avatars")
    assert listing.status_code == 200
    assert listing.json()["avatars"] == []
    assert client.get("/companion/avatars/hiyori").status_code == 404


def test_avatar_switch_notifies_tool_reregistration_hook(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    _write_avatar(root, "alpha")
    calls: list[str] = []
    adapter.avatar_changed_hook = lambda: calls.append("changed")
    client = TestClient(adapter.app)

    assert client.post("/companion/avatars/alpha/activate").status_code == 200
    assert client.post("/companion/avatars/deactivate").status_code == 200

    assert calls == ["changed", "changed"]


def test_avatar_switch_survives_broken_notification_hook(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    _write_avatar(root, "alpha")

    def _boom() -> None:
        raise RuntimeError("hook exploded")

    adapter.avatar_changed_hook = _boom
    client = TestClient(adapter.app)

    response = client.post("/companion/avatars/alpha/activate")

    assert response.status_code == 200
    assert response.json()["active_avatar_id"] == "alpha"
