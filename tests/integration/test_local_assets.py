"""本地目录资产 + PostgreSQL 知识/事件/备份集成测试。

默认 skip；设置 ASSISTANT_RUN_DOCKER_TESTS=1 后使用真实 PostgreSQL。
所有 schema、数据根和故障对象均为合成临时值，不接触仓库 data/。
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from src.projections.conversations import message_view
from src.storage.assets import (
    AssetConflict,
    AssetStore,
    normalize_asset_relative_path,
)
from src.storage.pg_event_store import apply_migrations

REPO_ROOT = Path(__file__).resolve().parents[2]
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _dsn(port: int) -> str:
    return f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant"


@pytest.fixture(scope="module")
def postgres_dsn():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")
    port = _free_port()
    project = f"assistant-local-assets-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(port),
        "POSTGRES_DB": "assistant",
        "POSTGRES_USER": "assistant",
        "POSTGRES_PASSWORD": "assistant",
    }
    dsn = _dsn(port)
    try:
        subprocess.run(["docker", "compose", "up", "-d", "postgres"],
                       cwd=REPO_ROOT, env=env, check=True)
        import psycopg

        for _attempt in range(90):
            try:
                with psycopg.connect(dsn, connect_timeout=1) as conn:
                    conn.execute("SELECT 1")
                break
            except Exception:
                time.sleep(1)
        else:
            raise AssertionError("PostgreSQL 未就绪")
        yield dsn
    finally:
        subprocess.run(["docker", "compose", "down", "-v", "--remove-orphans"],
                       cwd=REPO_ROOT, env=env, check=False)


@pytest.fixture
def schema(postgres_dsn):
    name = f"local_assets_{uuid.uuid4().hex[:12]}"
    apply_migrations(postgres_dsn, name)
    yield name
    import psycopg

    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


@pytest.fixture
def store(schema, tmp_path):
    return AssetStore(tmp_path / "runtime")


def test_directory_rejects_cross_content_overwrite_and_unsafe_paths(store):
    ast_id = "ast_" + "1" * 32
    store.save(b"first-content", "txt", asset_id=ast_id)
    with pytest.raises(AssetConflict):
        store.save(b"different-content", "txt", asset_id=ast_id)

    for path in ("", "/etc/passwd", "../x.png", "image/../x.png",
                 "objects/aa/bb/not-a-sha.png", r"image\aa\bb\x.png"):
        with pytest.raises(ValueError):
            normalize_asset_relative_path(path)


@pytest.mark.skipif(os.name == "nt", reason="Windows 符号链接权限和语义单独验证")
def test_directory_rejects_symlink_escape(store, tmp_path):
    data = b"symlink-escape"
    ast_id = store.save(data, "txt")
    path = store.find(ast_id)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(data)
    path.unlink()
    try:
        path.symlink_to(outside)
    except OSError:
        pytest.skip("当前环境不允许创建符号链接")

    assert store.load(ast_id) is None


def test_filesystem_http_image_and_audio_roundtrip(store, postgres_dsn, schema, tmp_path):
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter
    from src.storage.pg_event_store import OutboxQueue, PgEventStore

    events = PgEventStore(
        postgres_dsn, root=tmp_path, schema=schema, message_view=message_view)

    class ASR:
        provider = "fake"
        model = "fake-asr"

        def transcribe(self, _data, *, format=None):
            return "语音内容"

    adapter = WebAdapter(
        events, OutboxQueue(events), assets_root=store.root, asset_store=store,
        asr_client=ASR(), chat_vision_probe=lambda: True,
    )
    client = TestClient(adapter.app)

    image_bytes = b"\x89PNG\r\n\x1a\nfilesystem-http"
    response = client.post(
        "/images", files={"file": ("chat.png", image_bytes, "image/png")},
        data={"session_id": "ses_local_image"},
    )
    assert response.status_code == 200, response.text
    image_id = response.json()["asset_id"]
    assert client.get(f"/assets/{image_id}").content == image_bytes

    audio = b"RIFF....WAVE"
    response = client.post(
        "/audio", files={"file": ("voice.wav", audio, "audio/wav")},
        data={"session_id": "ses_local_audio"},
    )
    assert response.status_code == 200, response.text
    audio_id = response.json()["asset_id"]
    assert client.get(f"/assets/{audio_id}").content == audio

    tts_id, persisted, _ms = asyncio.run(adapter._save_audio_asset(b"tts-audio", "wav"))
    assert persisted is True and tts_id
    assert store.load(tts_id) == (b"tts-audio", "wav")


def test_pg_knowledge_and_shared_assets_keep_reference_safety(store, postgres_dsn, schema):
    from src.events import Event
    from src.storage.pg_event_store import PgEventStore
    from src.knowledge.documents import PGKnowledgeStore

    knowledge = PGKnowledgeStore(postgres_dsn, schema=schema, asset_store=store)
    text = "相同正文用于验证多知识库共享物理对象与删除隔离。".encode("utf-8")
    first = knowledge.ingest("shared.md", text, library_id="alpha")
    second = knowledge.ingest("shared.md", text, library_id="beta")
    assert first["status"] == second["status"] == "ready"
    assert first["asset_id"] == second["asset_id"]
    asset_id = first["asset_id"]
    assert store.load(asset_id)[0].startswith(text)

    assert knowledge.delete(first["doc_id"]) is True
    assert store.load(asset_id) is not None

    event_knowledge = knowledge.ingest(
        "event-ref.md", "聊天事件共享资产引用测试正文。".encode("utf-8"),
        library_id="gamma")
    event_asset = event_knowledge["asset_id"]
    events = PgEventStore(
        postgres_dsn, root=store.root, schema=schema, message_view=message_view)
    asyncio.run(events.append(Event(
        event_id="evt_asset_reference", ts="2026-12-07T10:00:00+08:00",
        version=1, type="message", session_id="ses_asset_reference",
        payload={"role": "user", "content": "看图", "channel": "web",
                 "assets": [event_asset]},
    )))
    assert knowledge.delete(event_knowledge["doc_id"]) is True
    assert store.load(event_asset) is not None


def test_filesystem_joint_backup_restore_and_corruption_gate(
    store, postgres_dsn, schema, tmp_path
):
    from src.storage.joint_backup import create_backup, restore_backup

    data_root = store.root
    data_root.mkdir(parents=True, exist_ok=True)
    configs = data_root / "configs"
    configs.mkdir()
    (configs / "companion.yaml").write_text(
        "config_version: 1\nenabled: true\nactive_skin: \"\"\n",
        encoding="utf-8",
    )
    (data_root / "server_identity.json").write_text(
        '{"server_id": "srv-local-backup", "created_at": "2026-12-07T00:00:00+00:00"}',
        encoding="utf-8",
    )
    diary = data_root / "diary" / "2026-12-07.md"
    diary.parent.mkdir()
    diary.write_text("# 日记\n\n合成备份内容。", encoding="utf-8")
    asset_id = store.save(b"backup-local-asset", "txt")

    backup = tmp_path / "backup"
    manifest = create_backup(
        data_root=data_root, out_dir=backup, dsn=postgres_dsn,
        schema=schema, configs_dir=configs,
    )
    assert manifest["filesystem"]["objects"] == 1
    assert manifest["diary"]["files"] == 1
    assert "minio" not in manifest

    restored = tmp_path / "restored"
    restored_configs = tmp_path / "restored-configs"
    report = restore_backup(
        backup_dir=backup, data_root=restored, dsn=postgres_dsn,
        schema=schema, configs_dir=restored_configs,
        # 本测试只覆盖文件系统联合备份/恢复；知识域对账端口由恢复装配根注入。
        knowledge_check=lambda *_: {"status": "ok"},
    )
    assert report["ok"] is True, report
    assert (restored / "diary" / diary.name).read_text(encoding="utf-8") == diary.read_text(encoding="utf-8")
    assert AssetStore(restored).load(asset_id) == (b"backup-local-asset", "txt")
    assert (restored / "restore-complete.json").is_file()

    corrupted = tmp_path / "corrupted-backup"
    import shutil

    shutil.copytree(backup, corrupted)
    (corrupted / "diary" / diary.name).write_text("tampered", encoding="utf-8")
    failed_root = tmp_path / "failed-restore"
    with pytest.raises(Exception):
        restore_backup(
            backup_dir=corrupted, data_root=failed_root, dsn=postgres_dsn,
            schema=schema, configs_dir=tmp_path / "failed-configs",
        )
    assert not (failed_root / "restore-complete.json").exists()
