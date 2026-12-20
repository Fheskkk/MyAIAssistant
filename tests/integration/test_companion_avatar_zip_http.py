"""Live2D 形象 ZIP HTTP 面（导入 / 导出 / 删除）。

使用 tmp 合成 avatars 目录与隔离 configs 目录，不读写真实 data/ 或
configs/*.local.yaml；不写 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import io
import json
import random
import textwrap
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.companion.skins import load_companion

MANIFEST = {
    "id": "alpha",
    "display_name": "阿尔法",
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


def _binary(size: int, seed: int = 0) -> bytes:
    rng = random.Random(seed)
    return bytes(rng.randrange(256) for _ in range(size))


def _avatar_zip_bytes(avatar_id: str = "alpha", *, prefix: str = "") -> bytes:
    base = f"{prefix}/" if prefix else ""
    entries = {
        f"{base}avatar.json": json.dumps(
            {**MANIFEST, "id": avatar_id, "display_name": f"形象 {avatar_id}"},
            ensure_ascii=False,
        ).encode("utf-8"),
        f"{base}index.model3.json": json.dumps(MODEL_DOC).encode("utf-8"),
        f"{base}model.moc3": _binary(256, seed=1),
        f"{base}textures/texture_00.png": _binary(512, seed=2),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _write_configs(tmp_path, *, enabled=True, active=""):
    configs = tmp_path / "configs"
    configs.mkdir(parents=True, exist_ok=True)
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


def _build(tmp_path, *, avatars_root=None, configs=None):
    root = avatars_root or (tmp_path / "avatars")
    root.mkdir(parents=True, exist_ok=True)
    configs = configs or _write_configs(tmp_path)
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path),
        asyncio.Queue(),
        avatars_root=root,
        companion_configs_dir=configs,
    )
    adapter.companion_config = load_companion(configs)
    return adapter, root, configs


def _import(client, data: bytes, name: str = "alpha.zip", headers=None):
    return client.post(
        "/companion/avatars/import",
        files={"file": (name, data, "application/zip")},
        headers=headers,
    )


def _leftovers(root) -> list[str]:
    return sorted(path.name for path in root.iterdir() if path.name.startswith("."))


# ---------------------------------------------------------------- 导入


def test_import_zip_creates_avatar_without_activating(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    assert client.post("/companion/avatars/alpha/activate").status_code == 404

    response = _import(client, _avatar_zip_bytes("beta"))

    assert response.status_code == 201
    body = response.json()
    assert body["avatar"]["id"] == "beta"
    assert body["avatar"]["active"] is False
    assert body["active_avatar_id"] == ""
    assert [row["id"] for row in client.get("/companion/avatars").json()["avatars"]] == [
        "beta"
    ]
    assert _leftovers(root) == []


def test_import_zip_keeps_current_avatar_active(tmp_path):
    adapter, root, configs = _build(tmp_path)
    client = TestClient(adapter.app)
    assert _import(client, _avatar_zip_bytes("alpha")).status_code == 201
    assert client.post("/companion/avatars/alpha/activate").status_code == 200

    assert _import(client, _avatar_zip_bytes("beta")).status_code == 201

    listing = client.get("/companion/avatars").json()
    assert listing["active_avatar_id"] == "alpha"
    assert client.get("/companion/config").json()["id"] == "alpha"
    saved = (configs / "companion.local.yaml").read_text(encoding="utf-8")
    assert 'active_skin: alpha' in saved
    assert _leftovers(root) == []


def test_import_duplicate_returns_409(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    assert _import(client, _avatar_zip_bytes()).status_code == 201

    duplicate = _import(client, _avatar_zip_bytes())

    assert duplicate.status_code == 409
    assert duplicate.json()["error"] == "avatar_exists"
    assert [row["id"] for row in client.get("/companion/avatars").json()["avatars"]] == [
        "alpha"
    ]
    assert _leftovers(root) == []


@pytest.mark.parametrize(
    "payload",
    [b"not a zip", b"PK\x03\x04broken"],
)
def test_import_invalid_zip_returns_400(tmp_path, payload):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)

    response = _import(client, payload)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_avatar_archive"
    assert client.get("/companion/avatars").json()["avatars"] == []
    assert list(root.iterdir()) == []


def test_import_missing_file_field_returns_400(tmp_path):
    adapter, _root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)

    response = client.post("/companion/avatars/import")

    assert response.status_code == 400


def test_import_traversal_zip_returns_400_without_partial_dir(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    base = _avatar_zip_bytes()
    buffer = io.BytesIO(base)
    with zipfile.ZipFile(buffer, "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("../escape.txt", b"evil")

    response = _import(client, buffer.getvalue())

    assert response.status_code == 400
    assert not (tmp_path / "escape.txt").exists()
    assert list(root.iterdir()) == []
    assert _leftovers(root) == []


def test_import_missing_model_reference_returns_400(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    broken_model = {"Version": 3, "FileReferences": {"Textures": ["missing.png"]}}
    entries = {
        "avatar.json": json.dumps(MANIFEST, ensure_ascii=False).encode("utf-8"),
        "index.model3.json": json.dumps(broken_model).encode("utf-8"),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)

    response = _import(client, buffer.getvalue())

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_avatar_manifest"
    assert list(root.iterdir()) == []


# ---------------------------------------------------------------- 导出


def test_export_returns_zip_and_reimports(tmp_path):
    adapter, _root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    assert _import(client, _avatar_zip_bytes("alpha", prefix="pack")).status_code == 201

    exported = client.get("/companion/avatars/alpha/export")

    assert exported.status_code == 200
    assert exported.headers["content-type"] == "application/zip"
    assert "attachment" in exported.headers["content-disposition"]
    assert "alpha.zip" in exported.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        names = archive.namelist()
    assert "avatar.json" in names
    assert "textures/texture_00.png" in names

    other_root = tmp_path / "other-avatars"
    other_adapter, _other, _other_configs = _build(
        tmp_path / "other", avatars_root=other_root
    )
    other_client = TestClient(other_adapter.app)
    reimported = _import(other_client, exported.content)
    assert reimported.status_code == 201
    assert reimported.json()["avatar"]["id"] == "alpha"


def test_export_unknown_returns_404(tmp_path):
    adapter, _root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)

    assert client.get("/companion/avatars/unknown/export").status_code == 404


# ---------------------------------------------------------------- 删除


def test_delete_active_avatar_returns_409(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    assert _import(client, _avatar_zip_bytes("alpha")).status_code == 201
    assert _import(client, _avatar_zip_bytes("beta")).status_code == 201
    assert client.post("/companion/avatars/alpha/activate").status_code == 200

    response = client.delete("/companion/avatars/alpha")

    assert response.status_code == 409
    assert response.json()["error"] == "avatar_in_use"
    assert "请先切换到其他形象或关闭虚拟形象" in response.json()["detail"]
    assert (root / "alpha" / "avatar.json").is_file()
    assert client.get("/companion/config").json()["id"] == "alpha"


def test_deactivate_then_delete_active_avatar_succeeds(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    assert _import(client, _avatar_zip_bytes("alpha")).status_code == 201
    assert client.post("/companion/avatars/alpha/activate").status_code == 200

    deactivated = client.post("/companion/avatars/deactivate")
    assert deactivated.status_code == 200
    assert deactivated.json()["active_avatar_id"] == ""
    assert client.get("/companion/config").status_code == 503

    deleted = client.delete("/companion/avatars/alpha")
    assert deleted.status_code == 200
    assert deleted.json()["active_avatar_id"] == ""
    assert not (root / "alpha").exists()
    assert client.get("/companion/avatars").json()["avatars"] == []


def test_delete_inactive_avatar_succeeds_and_unknown_404(tmp_path):
    adapter, root, _configs = _build(tmp_path)
    client = TestClient(adapter.app)
    assert _import(client, _avatar_zip_bytes("alpha")).status_code == 201
    assert _import(client, _avatar_zip_bytes("beta")).status_code == 201
    assert client.post("/companion/avatars/alpha/activate").status_code == 200

    deleted = client.delete("/companion/avatars/beta")

    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == "beta"
    assert not (root / "beta").exists()
    assert [row["id"] for row in client.get("/companion/avatars").json()["avatars"]] == [
        "alpha"
    ]
    assert client.delete("/companion/avatars/beta").status_code == 404
    assert _leftovers(root) == []


# ---------------------------------------------------------------- 认证 / 缺席


def test_avatar_zip_endpoints_require_token(tmp_path):
    adapter, _root, _configs = _build(tmp_path)
    adapter.api_token = "test-secret"
    client = TestClient(adapter.app)

    assert _import(client, _avatar_zip_bytes()).status_code == 401
    authorized = _import(
        client, _avatar_zip_bytes(), headers={"Authorization": "Bearer test-secret"}
    )
    assert authorized.status_code == 201
    assert client.get("/companion/avatars/alpha/export").status_code == 401
    assert client.delete("/companion/avatars/alpha").status_code == 401
    assert client.get(
        "/companion/avatars/alpha/export",
        headers={"Authorization": "Bearer test-secret"},
    ).status_code == 200


def test_avatar_zip_endpoints_are_absent_without_store(tmp_path):
    adapter = WebAdapter(SimpleNamespace(root=None), asyncio.Queue())
    client = TestClient(adapter.app)

    assert _import(client, _avatar_zip_bytes()).status_code == 503
    assert client.get("/companion/avatars/alpha/export").status_code == 503
    assert client.delete("/companion/avatars/alpha").status_code == 503
