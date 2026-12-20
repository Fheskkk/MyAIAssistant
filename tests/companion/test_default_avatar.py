"""初始形象后台下载：配置、状态持久化、退避、不覆盖与并发（本地假 HTTP）。"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from datetime import datetime, timedelta, timezone

import pytest

from src.common.config_lifecycle import semantic_problems
from src.companion.avatar_store import AvatarStore
from src.companion.default_avatar import (
    DefaultAvatarConfig,
    DefaultAvatarService,
    DefaultAvatarUnconfigured,
    load_default_avatar,
    parse_default_avatar,
    state_path,
)
from tests.default_avatar_support import (
    FakeHTTPServer,
    avatar_zip,
    sha256,
    write_avatar,
    write_companion_configs,
)


class FakeClock:
    def __init__(self) -> None:
        self.moment = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


def _service(tmp_path, configs, *, clock=None, delays=None, max_attempts=6):
    clock = clock or FakeClock()
    delays = delays if delays is not None else []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)
        clock.advance(seconds)
        await asyncio.sleep(0)

    return DefaultAvatarService(
        avatar_store=AvatarStore(tmp_path / "avatars", configs_dir=configs),
        data_root=tmp_path,
        configs_dir=configs,
        sleep=fake_sleep,
        random_uniform=lambda _a, _b: 0.0,
        now=clock.now,
        max_attempts=max_attempts,
    )


def test_success_downloads_imports_and_auto_activates(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def scenario():
            first = await service.ensure()
            assert first["status"] in ("idle", "downloading", "ready")
            final = await service.wait_idle(10)
            again = await service.ensure()
            return first, final, again, service

        first, final, again, service = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert final["reason"] == "downloaded_activated"
    assert final["auto_activated"] is True
    assert final["progress"] == {
        "downloaded_bytes": len(payload),
        "total_bytes": len(payload),
        "percent": 100.0,
    }
    assert service.store.active_id() == "hiyori"
    avatar_dir = tmp_path / "avatars" / "hiyori"
    assert (avatar_dir / "avatar.json").is_file()
    manifest = json.loads((avatar_dir / "avatar.json").read_text(encoding="utf-8"))
    assert manifest["license"].startswith("Live2D")
    assert manifest["author"] == "Live2D Inc."
    assert manifest["source_url"].startswith("https://www.live2d.com/")
    assert "许可" in (avatar_dir / "LICENSE.txt").read_text(encoding="utf-8")
    assert "sha256:" in (avatar_dir / "SOURCE.txt").read_text(encoding="utf-8")
    # 重复 ensure 不重复下载
    assert again["status"] == "ready"
    assert server.hits == 1
    # 不留隐藏半成品目录
    assert list((tmp_path / "avatars").glob(".default-avatar-*")) == []


def test_size_mismatch_retries_six_times_with_exponential_delays(tmp_path):
    payload = avatar_zip()
    delays: list[float] = []
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            size_bytes=len(payload) + 1,
        )
        service = _service(tmp_path, configs, delays=delays)

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "failed"
    assert final["attempts"] == 6
    assert final["retry_exhausted"] is True
    assert final["next_retry_at"] is None
    assert final["error"]["code"] == "size_mismatch"
    assert delays == [30.0, 60.0, 120.0, 240.0, 480.0]
    assert server.hits == 6
    assert not (tmp_path / "avatars" / "hiyori").exists()
    assert list((tmp_path / "avatars").glob(".default-avatar-*")) == []


def test_checksum_mismatch_does_not_publish(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            digest="0" * 64,
        )
        service = _service(tmp_path, configs, max_attempts=2)

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "failed"
    assert final["error"]["code"] == "checksum_mismatch"
    assert final["attempts"] == 2
    assert not (tmp_path / "avatars" / "hiyori").exists()


def test_http_failure_is_retried_and_capped(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload, status=500) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "failed"
    assert final["error"]["code"] == "http_status"
    assert final["attempts"] == 6
    assert server.hits == 6


def test_connection_refused_is_network_error(tmp_path):
    configs = write_companion_configs(
        tmp_path,
        server_url="http://127.0.0.1:9/avatar.zip",
        payload=b"x",
        size_bytes=1,
        digest="0" * 64,
    )
    service = _service(tmp_path, configs, max_attempts=1)

    async def scenario():
        await service.ensure()
        return await service.wait_idle(10)

    final = asyncio.run(scenario())
    assert final["status"] == "failed"
    assert final["error"]["code"] == "network_error"


def test_deleted_default_is_tombstoned_and_restore_does_not_auto_switch(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def first_run():
            await service.ensure()
            await service.wait_idle(10)
            service.store.clear_active()
            shutil.rmtree(tmp_path / "avatars" / "hiyori")
            return await service.mark_deleted("hiyori")

        deleted = asyncio.run(first_run())
        assert deleted["status"] == "skipped"
        assert deleted["removed_by_user"] is True
        assert deleted["reason"] == "deleted_by_user"
        assert server.hits == 1

        restarted = _service(tmp_path, configs)
        assert restarted.snapshot()["status"] == "skipped"
        assert restarted.snapshot()["removed_by_user"] is True

        async def after_restart():
            await restarted.ensure()
            assert restarted.snapshot()["status"] == "skipped"
            assert server.hits == 1  # 重启/ensure 不自动重下
            await restarted.retry()
            return await restarted.wait_idle(10)

        restored = asyncio.run(after_restart())

    assert restored["status"] == "ready"
    assert restored["reason"] == "downloaded_not_activated_manual_restore"
    assert restored["removed_by_user"] is False
    assert restored["auto_activated"] is False
    assert restarted.store.active_id() == ""
    assert server.hits == 2


def test_skip_persists_across_restart_and_blocks_ensure(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def first_run():
            skipped = await service.skip()
            ensured = await service.ensure()
            return skipped, ensured

        skipped, ensured = asyncio.run(first_run())
        assert skipped["status"] == "skipped"
        assert skipped["reason"] == "user_skipped"
        assert ensured["status"] == "skipped"
        assert server.hits == 0

        restarted = _service(tmp_path, configs)
        restored = restarted.snapshot()
        assert restored["status"] == "skipped"
        assert restored["skipped"] is True

        async def retry_after_restart():
            await restarted.ensure()
            assert restarted.snapshot()["status"] == "skipped"
            await restarted.retry()
            return await restarted.wait_idle(10)

        final = asyncio.run(retry_after_restart())
        assert final["status"] == "ready"
        assert server.hits == 1


def test_existing_same_id_is_ready_and_never_overwritten(tmp_path):
    root = tmp_path / "avatars"
    root.mkdir()
    write_avatar(root, "hiyori")
    marker = root / "hiyori" / "user-own.txt"
    marker.write_text("keep", encoding="utf-8")
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def scenario():
            await service.ensure()
            return service.snapshot()

        final = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert final["reason"] == "avatar_present"
    assert marker.read_text(encoding="utf-8") == "keep"
    assert server.hits == 0


def test_other_avatar_present_still_downloads_without_auto_switch(tmp_path):
    root = tmp_path / "avatars"
    root.mkdir()
    write_avatar(root, "other")
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert final["reason"] == "downloaded_other_avatar_present"
    assert final["auto_activated"] is False
    assert service.store.active_id() == ""
    assert (root / "hiyori" / "avatar.json").is_file()
    assert (root / "other" / "avatar.json").is_file()
    assert server.hits == 1


def test_active_skin_set_still_downloads_without_auto_switch(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            active_skin="other",
        )
        service = _service(tmp_path, configs)

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert final["reason"] == "downloaded_active_exists"
    assert final["auto_activated"] is False
    assert service.store.active_id() == "other"
    assert (tmp_path / "avatars" / "hiyori" / "avatar.json").is_file()
    assert server.hits == 1


def test_switching_avatar_during_download_never_auto_activates(tmp_path):
    payload = avatar_zip()
    gate = threading.Event()
    with FakeHTTPServer(payload, gate=gate) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)
        root = tmp_path / "avatars"

        async def scenario():
            await service.ensure()
            for _ in range(200):
                if server.hits:
                    break
                await asyncio.sleep(0.01)
            assert server.hits == 1
            write_avatar(root, "other")
            service.store.set_active("other")
            gate.set()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert final["reason"] == "downloaded_active_exists"
    assert final["auto_activated"] is False
    assert service.store.active_id() == "other"
    assert (root / "hiyori" / "avatar.json").is_file()


def test_concurrent_ensure_downloads_once(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload, delay=0.1) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def scenario():
            results = await asyncio.gather(*(service.ensure() for _ in range(5)))
            final = await service.wait_idle(10)
            return results, final

        _results, final = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert server.hits == 1


def test_skip_cancels_inflight_download_without_partial_avatar(tmp_path):
    payload = avatar_zip()
    gate = threading.Event()
    with FakeHTTPServer(payload, gate=gate) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs)

        async def scenario():
            await service.ensure()
            for _ in range(200):
                if server.hits:
                    break
                await asyncio.sleep(0.01)
            assert server.hits == 1
            skipped = await service.skip()
            gate.set()
            final = await service.wait_idle(10)
            return skipped, final

        skipped, final = asyncio.run(scenario())

    assert skipped["status"] == "skipped"
    assert final["status"] == "skipped"
    assert not (tmp_path / "avatars" / "hiyori").exists()
    assert list((tmp_path / "avatars").glob(".default-avatar-*")) == []


def test_restart_recovers_downloading_state_and_resumes(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        path = state_path(tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "status": "downloading",
                    "avatar_id": "hiyori",
                    "attempts": 2,
                    "downloaded_bytes": 10,
                    "total_bytes": len(payload),
                }
            ),
            encoding="utf-8",
        )
        service = _service(tmp_path, configs)
        restored = service.snapshot()
        assert restored["status"] == "failed"
        assert restored["error"]["code"] == "interrupted"
        assert restored["attempts"] == 2

        async def scenario():
            await service.ensure()
            return await service.wait_idle(10)

        final = asyncio.run(scenario())

    assert final["status"] == "ready"
    assert server.hits == 1


def test_retry_delay_is_exponential_and_capped(tmp_path):
    payload = avatar_zip()
    configs = write_companion_configs(
        tmp_path, server_url="http://127.0.0.1:9/avatar.zip", payload=payload
    )
    service = _service(tmp_path, configs)
    assert [service.retry_delay(n) for n in (1, 2, 3, 6)] == [
        30.0, 60.0, 120.0, 960.0
    ]
    assert service.retry_delay(20) == 86400.0

    jittered = DefaultAvatarService(
        avatar_store=AvatarStore(tmp_path / "avatars", configs_dir=configs),
        data_root=tmp_path,
        configs_dir=configs,
        random_uniform=lambda _a, _b: 1.0,
    )
    assert 30.0 <= jittered.retry_delay(1) < 60.0
    assert jittered.retry_delay(30) <= 86400.0


def test_unconfigured_retry_is_rejected(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload,
            default_enabled=False,
        )
        service = _service(tmp_path, configs)

        async def scenario():
            await service.ensure()
            with pytest.raises(DefaultAvatarUnconfigured):
                await service.retry()

        asyncio.run(scenario())
        assert service.snapshot()["status"] == "idle"
        assert service.snapshot()["reason"] == "disabled"

    assert server.hits == 0


def test_config_parsing_and_completeness(tmp_path):
    # 缺席 → None
    (tmp_path / "companion.yaml").write_text(
        "config_version: 1\nenabled: false\nactive_skin: \"\"\n", encoding="utf-8"
    )
    assert load_default_avatar(tmp_path) is None

    disabled = parse_default_avatar({"enabled": False, "id": "hiyori"})
    assert disabled.enabled is False
    assert disabled.problem is None

    incomplete = parse_default_avatar(
        {
            "enabled": True,
            "id": "hiyori",
            "display_name": "日和",
            "download_url": "http://example.com/avatar.zip",
            "size_bytes": 10,
            "sha256": "not-a-hash",
            "license": "",
            "source_url": "http://example.com/source",
        }
    )
    assert incomplete.ready is False
    for code in (
        "download_url_not_https",
        "sha256_missing",
        "license_missing",
        "source_url_not_https",
    ):
        assert code in incomplete.problem

    loopback = parse_default_avatar(
        {
            "enabled": True,
            "id": "hiyori",
            "display_name": "日和",
            "download_url": "http://127.0.0.1:8765/avatar.zip",
            "size_bytes": 10,
            "sha256": "a" * 64,
            "license": "Sample License",
            "source_url": "https://www.live2d.com/en/learn/sample/momose-hiyori/",
        }
    )
    assert loopback.ready is True


def test_local_overlay_merges_default_avatar_by_key(tmp_path):
    (tmp_path / "companion.yaml").write_text(
        "config_version: 1\n"
        "enabled: false\n"
        "active_skin: \"\"\n"
        "default_avatar:\n"
        "  enabled: false\n"
        "  id: hiyori\n"
        "  license: \"Sample License\"\n"
        "  source_url: \"https://www.live2d.com/en/learn/sample/momose-hiyori/\"\n",
        encoding="utf-8",
    )
    (tmp_path / "companion.local.yaml").write_text(
        "default_avatar:\n"
        "  enabled: true\n"
        "  download_url: \"http://127.0.0.1:8765/avatar.zip\"\n"
        "  size_bytes: 10\n"
        "  sha256: \"" + "a" * 64 + "\"\n"
        "  display_name: \"日和\"\n",
        encoding="utf-8",
    )
    config = load_default_avatar(tmp_path)
    assert config is not None
    assert config.enabled is True
    assert config.ready is True
    # 覆盖层没有重复声明许可/来源，逐键合并后仍保留 tracked 值
    assert config.license == "Sample License"
    assert config.source_url.startswith("https://www.live2d.com/")


def test_config_lifecycle_reports_enabled_but_incomplete():
    doc = {
        "enabled": False,
        "active_skin": "",
        "default_avatar": {
            "enabled": True,
            "id": "hiyori",
            "display_name": "",
            "download_url": "",
            "size_bytes": 0,
            "sha256": "",
            "license": "",
            "source_url": "",
        },
    }
    problems = semantic_problems("companion", doc, set(), secret_store=object())
    joined = "\n".join(problems)
    assert "display_name" in joined
    assert "download_url" in joined
    assert "size_bytes" in joined
    assert "sha256" in joined
    assert "license" in joined
    assert "source_url" in joined


def test_failed_manual_retry_resets_attempts(tmp_path):
    payload = avatar_zip()
    with FakeHTTPServer(payload, status=500) as server:
        configs = write_companion_configs(
            tmp_path, server_url=server.url, payload=payload
        )
        service = _service(tmp_path, configs, max_attempts=1)

        async def scenario():
            await service.ensure()
            failed = await service.wait_idle(10)
            await service.retry()
            return failed, await service.wait_idle(10)

        failed, retried = asyncio.run(scenario())

    assert failed["attempts"] == 1
    assert failed["retry_exhausted"] is True
    assert retried["attempts"] == 1
    assert server.hits == 2
