"""官方样例包结构适配：多顶层根选择、生成 avatar.json、用户上传规则不放宽。"""

from __future__ import annotations

import asyncio
import json

import pytest

from src.companion.avatar_import import (
    AvatarArchiveError,
    AvatarManifestPreset,
    import_avatar_zip,
)
from src.companion.avatar_store import AvatarStore
from src.companion.default_avatar import DefaultAvatarService
from tests.default_avatar_support import (
    FakeHTTPServer,
    official_sample_zip,
    write_companion_configs,
)

PRESET = AvatarManifestPreset(
    archive_root="hiyori_free",
    avatar_id="hiyori",
    display_name="日和",
    model_entry="runtime/hiyori_free_t08.model3.json",
    license="Live2D Sample License",
    author="Live2D Inc.",
    source_url="https://www.live2d.com/en/learn/sample/momose-hiyori/",
    version="hiyori_free_t08",
)


def test_preset_selects_one_root_and_generates_manifest(tmp_path):
    root = tmp_path / "avatars"
    store = AvatarStore(root)

    entry = import_avatar_zip(store, official_sample_zip(), preset=PRESET)

    assert entry.id == "hiyori"
    directory = root / "hiyori"
    assert (directory / "runtime" / "hiyori_free_t08.model3.json").is_file()
    assert (directory / "runtime" / "hiyori_free_t08.2048" / "texture_00.png").is_file()
    assert not (directory / "hiyori_pro").exists()
    assert not (directory / "hiyori_free").exists()
    manifest = json.loads((directory / "avatar.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "hiyori"
    assert manifest["display_name"] == "日和"
    assert manifest["model_entry"] == "runtime/hiyori_free_t08.model3.json"
    assert manifest["license"] == "Live2D Sample License"
    assert manifest["author"] == "Live2D Inc."
    assert manifest["source_url"].startswith("https://www.live2d.com/")
    assert manifest["source"]["type"] == "live2d_sample"
    assert manifest["source"]["archive_root"] == "hiyori_free"


def test_preset_writes_scanned_capabilities(tmp_path):
    """预设路径（内置日和）生成后立即扫描模型并写入能力清单。"""
    root = tmp_path / "avatars"
    store = AvatarStore(root)

    entry = import_avatar_zip(store, official_sample_zip(), preset=PRESET)

    manifest = json.loads((root / "hiyori" / "avatar.json").read_text(encoding="utf-8"))
    assert manifest["emotions"] == {}  # 旧断言不回退：表情映射仍为空
    ids = [item["id"] for item in manifest["capabilities"]]
    assert ids == ["motion:Idle:0"]
    assert manifest["capabilities"][0]["source"] == "model3"
    assert manifest["source"]["scan"]["generator"] == "live2d-scan/1"
    assert manifest["source"]["scan"]["model_entry_sha256"]
    assert entry.profile.capabilities[0]["id"] == "motion:Idle:0"


def test_preset_missing_root_is_rejected_without_publish(tmp_path):
    root = tmp_path / "avatars"
    store = AvatarStore(root)
    bad = AvatarManifestPreset(
        archive_root="not-there",
        avatar_id="hiyori",
        display_name="日和",
        model_entry="runtime/hiyori_free_t08.model3.json",
    )
    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, official_sample_zip(), preset=bad)
    assert not (root / "hiyori").exists()
    assert list(root.glob(".import-*")) == []


def test_manual_upload_still_rejects_multi_root_generated_style_zip(tmp_path):
    """用户手动上传不放宽：官方多根包没有 avatar.json 时仍按原规则拒绝。"""
    root = tmp_path / "avatars"
    store = AvatarStore(root)
    with pytest.raises(AvatarArchiveError):
        import_avatar_zip(store, official_sample_zip())
    assert not (root / "hiyori").exists()


def test_official_package_hash_mismatch_is_rejected_without_publish(tmp_path):
    payload = official_sample_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path,
            server_url=server.url,
            payload=payload,
            digest="0" * 64,
            archive_root="hiyori_free",
            model_entry="runtime/hiyori_free_t08.model3.json",
        )
        service = DefaultAvatarService(
            avatar_store=AvatarStore(tmp_path / "avatars", configs_dir=configs),
            data_root=tmp_path,
            configs_dir=configs,
            sleep=asyncio.sleep,
            max_attempts=1,
        )

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "failed"
    assert final["error"]["code"] == "checksum_mismatch"
    assert not (tmp_path / "avatars" / "hiyori").exists()
    assert list((tmp_path / "avatars").glob(".default-avatar-*")) == []


def test_service_downloads_official_structure_and_auto_activates(tmp_path):
    payload = official_sample_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path,
            server_url=server.url,
            payload=payload,
            archive_root="hiyori_free",
            model_entry="runtime/hiyori_free_t08.model3.json",
        )
        service = DefaultAvatarService(
            avatar_store=AvatarStore(tmp_path / "avatars", configs_dir=configs),
            data_root=tmp_path,
            configs_dir=configs,
            sleep=asyncio.sleep,
            random_uniform=lambda _a, _b: 0.0,
        )

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert final["auto_activated"] is True
    directory = tmp_path / "avatars" / "hiyori"
    manifest = json.loads((directory / "avatar.json").read_text(encoding="utf-8"))
    assert manifest["model_entry"] == "runtime/hiyori_free_t08.model3.json"
    assert manifest["license"].startswith("Live2D")
    license_text = (directory / "LICENSE.txt").read_text(encoding="utf-8")
    assert "This content uses sample data owned and copyrighted by Live2D Inc." in license_text
    assert service.store.active_id() == "hiyori"
    assert server.hits == 1
