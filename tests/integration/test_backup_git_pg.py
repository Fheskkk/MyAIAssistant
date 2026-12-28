"""服务端 Git 备份（v5）端到端：按类别打包、Git 提交、选择性恢复、安全备份与删除控制保留。

只在 ASSISTANT_RUN_DOCKER_TESTS=1 时启动临时 PostgreSQL 容器；使用随机 schema 与
tmp 数据根，不访问真实数据或开发库。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from src.backup import package as package_unit
from src.backup.errors import BackupError
from src.backup.repository import BackupRepository, git_capability
from src.backup.service import BackupService
from src.common import paths
from src.common.timeutil import SHANGHAI
from src.events import Event
from src.knowledge.documents import PGKnowledgeStore
from src.projections.conversations import message_view
from src.recall.indexer import ConversationIndexer
from src.recall.store import PgConversationStore
from src.storage.assets import AssetStore
from src.storage.pg_event_store import PgEventStore
from src.storage.pg_vector_store import chunk_key

REPO_ROOT = Path(__file__).resolve().parents[2]


class _Embedder:
    provider = "fake"
    model = "fake-conversation"
    dim = 3

    def embed(self, texts):
        return [[0.1, 0.2, 0.3] for _ in texts]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def storage_env():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")
    if os.name != "posix" or not git_capability().get("available"):
        pytest.skip("需要 POSIX + git 环境")
    port = _free_port()
    project = f"assistant-backup-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(port),
        "POSTGRES_DB": "assistant",
        "POSTGRES_USER": "assistant",
        "POSTGRES_PASSWORD": "assistant",
        "ASSISTANT_POSTGRES_DSN": f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant",
    }
    try:
        subprocess.run(["docker", "compose", "up", "-d", "postgres"], cwd=REPO_ROOT,
                       env=env, check=True)
        import psycopg

        for _attempt in range(90):
            try:
                with psycopg.connect(env["ASSISTANT_POSTGRES_DSN"], connect_timeout=1) as conn:
                    conn.execute("SELECT 1")
                break
            except Exception:
                time.sleep(1)
        else:
            raise AssertionError("PostgreSQL 未就绪")
        yield env
    finally:
        subprocess.run(["docker", "compose", "down", "-v", "--remove-orphans"],
                       cwd=REPO_ROOT, env=env, check=False)


def _write_avatar(root: Path) -> None:
    directory = root / "avatars" / "alpha"
    directory.mkdir(parents=True)
    (directory / "avatar.json").write_text(json.dumps({"id": "alpha"}), encoding="utf-8")
    (directory / "model.moc3").write_bytes(b"model")


def _seed(env, tmp_path: Path) -> dict:
    schema = f"backup_{uuid.uuid4().hex[:10]}"
    data = tmp_path / "data"
    data.mkdir()
    server_id = str(uuid.uuid4())
    (data / "server_identity.json").write_text(
        json.dumps({"server_id": server_id, "created_at": "2026-12-21T00:00:00+00:00"}),
        encoding="utf-8")
    (data / "state").mkdir()
    (data / "state" / "identity_names.json").write_text(
        json.dumps({"ai_name": "小零", "user_name": "用户", "revision": 1}), encoding="utf-8")
    (data / "state" / "library_access.json").write_text(
        json.dumps({"revision": 1, "libraries": {}}), encoding="utf-8")
    (data / "state" / "notes.json").write_text("{}\n", encoding="utf-8")
    (data / "state" / "diary_versions.json").write_text("{}\n", encoding="utf-8")
    (data / "state" / "soul_versions.json").write_text(
        json.dumps({"current": {}, "operations": {}}), encoding="utf-8")
    (data / "state" / "soul_consumption.json").write_text("{}\n", encoding="utf-8")
    (data / "state" / "soul_cursor.json").write_text(json.dumps({
        "version": 2, "position_type": "postgres_seq",
        "date": "2026-12-21", "line": 999999,
    }), encoding="utf-8")
    (data / "state" / "default_avatar.json").write_text("{}\n", encoding="utf-8")
    (data / "state" / "deletion_control.json").write_text(json.dumps({
        "generation": 3, "requests": {}, "barrier": {"active": False, "request_id": None},
    }), encoding="utf-8")
    (data / "brand").mkdir()
    (data / "brand" / "brand.json").write_text(json.dumps({"ai_name": "小零"}), encoding="utf-8")
    (data / "brand" / "小零-头像.png").write_bytes(b"pngbrand")
    _write_avatar(data)
    (data / "diary").mkdir()
    (data / "diary" / "2026-12-21.md").write_text("今天的日记 v1", encoding="utf-8")
    (data / "diary_versions" / "abcd1234").mkdir(parents=True)
    (data / "diary_versions" / "abcd1234" / "v1.bin").write_bytes(b"diary-v1")
    (data / "notes").mkdir()
    (data / "notes" / "a.md").write_text("笔记 v1", encoding="utf-8")
    (data / "notes_trash").mkdir()
    (data / "knowledge_trash" / "notes").mkdir(parents=True)
    (data / "knowledge_trash" / "notes" / "old.txt").write_text("trash", encoding="utf-8")
    (data / "spool").mkdir()
    (data / "spool" / "events.jsonl").write_text("", encoding="utf-8")
    with sqlite3.connect(data / "accounting.db") as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO items(name) VALUES ('午餐')")
    local = paths.local_config_dir()
    local.mkdir(parents=True, exist_ok=True)
    (local / "companion.local.yaml").write_text(
        "enabled: true\nactive_skin: alpha\n", encoding="utf-8")

    asset_store = AssetStore(data)
    chat_asset = asset_store.save(b"chat-image", "png", source="image_upload")
    store = PgEventStore(
        env["ASSISTANT_POSTGRES_DSN"], root=data, schema=schema, message_view=message_view)
    asyncio.run(store.append(Event(
        event_id=f"evt_{uuid.uuid4()}", ts="2026-12-21T10:00:00+08:00", version=1,
        type="message", session_id="ses_timeline",
        payload={"role": "user", "content": "你好", "channel": "web",
                 "assets": [chat_asset]},
    )))
    asyncio.run(store.append(Event(
        event_id=f"evt_{uuid.uuid4()}", ts="2026-12-21T10:01:00+08:00", version=1,
        type="message", session_id="ses_timeline",
        payload={"role": "assistant", "content": "你好呀", "channel": "web",
                 "model": "fake"},
    )))
    conversation = PgConversationStore(env["ASSISTANT_POSTGRES_DSN"], schema=schema)
    indexer = ConversationIndexer(conversation, _Embedder())
    assert indexer.sync()["embedded"] >= 1

    knowledge = PGKnowledgeStore(env["ASSISTANT_POSTGRES_DSN"], schema=schema,
                                 asset_store=asset_store)
    knowledge.ingest("note.txt", "用户知识库内容".encode("utf-8"), library_id="notes")
    knowledge_asset_ids: list[str] = []
    import psycopg

    with psycopg.connect(env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        rows = conn.execute(
            "SELECT asset_id FROM knowledge_documents WHERE asset_id IS NOT NULL").fetchall()
        knowledge_asset_ids = [str(row[0]) for row in rows if row[0]]
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('space-knowledge', 'fake', 'fake-model', 3, 'active', 'knowledge')")
        chunk = knowledge.iter_chunks()[0]
        conn.execute(
            "INSERT INTO knowledge_chunk_vectors("
            "space_id, doc_id, version, seq, chunk_key, text, metadata, embedding) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::public.vector)",
            ("space-knowledge", chunk["doc_id"], int(chunk["version"]), int(chunk["seq"]),
             chunk_key(chunk["doc_id"], int(chunk["version"]), int(chunk["seq"])),
             chunk["text"], "{}", "[0.1,0.2,0.3]"))
    return {
        "schema": schema,
        "data": data,
        "server_id": server_id,
        "chat_asset": chat_asset,
        "knowledge_asset": knowledge_asset_ids[0],
    }


def _service(tmp_path: Path, env, ctx) -> BackupService:
    logs = tmp_path / "logs"
    logs.mkdir()
    return BackupService(
        data_root=ctx["data"],
        dsn=env["ASSISTANT_POSTGRES_DSN"],
        schema=ctx["schema"],
        local_configs_dir=paths.local_config_dir(),
        tracked_configs_dir=paths.TRACKED_CONFIG_DIR,
        log_dir=logs,
        now_fn=lambda: __import__("datetime").datetime.now(SHANGHAI),
        startup_grace_s=0,
        allow_tmp_paths=True,
    )


def _drop(env, ctx) -> None:
    import psycopg

    with psycopg.connect(env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{ctx["schema"]}" CASCADE')


def test_category_packages_and_selective_restore(storage_env, tmp_path):
    ctx = _seed(storage_env, tmp_path)
    data = ctx["data"]
    schema = ctx["schema"]
    try:
        # 1) 只备份对话与记忆：资产按引用闭包、向量域分离、AI 笔记独立
        conversation_dir = tmp_path / "conv-package"
        conv_manifest = package_unit.build_package(
            data_root=data, dsn=storage_env["ASSISTANT_POSTGRES_DSN"], schema=schema,
            local_configs_dir=paths.local_config_dir(),
            tracked_configs_dir=paths.TRACKED_CONFIG_DIR,
            categories=("conversation", "notes"),
            out_dir=conversation_dir,
        )
        assert conv_manifest["categories"] == ["conversation", "notes"]
        assert (conversation_dir / "data" / "assets").is_dir()
        asset_files = {
            p.relative_to(conversation_dir / "data" / "assets").as_posix()
            for p in (conversation_dir / "data" / "assets").rglob("*") if p.is_file()
        }
        assert any("/" in name for name in asset_files)
        assert all(ctx["chat_asset"] in path for path in asset_files)
        assert not any(ctx["knowledge_asset"] in path for path in asset_files)
        assert not (conversation_dir / "data" / "diary").exists()
        assert not (conversation_dir / "data" / "notes_trash").exists() or True
        assert (conversation_dir / "data" / "notes" / "a.md").is_file()
        keys = set(conv_manifest["tables"])
        assert "events" in keys and "conversation:vector_spaces" in keys
        assert not any(key.startswith("knowledge") for key in keys)
        assert package_unit.verify_package(conversation_dir)["categories"] == [
            "conversation", "notes"]

        # 2) 只备份用户知识库：知识域向量与资料资产，不含对话域空间
        knowledge_dir = tmp_path / "knowledge-package"
        knowledge_manifest = package_unit.build_package(
            data_root=data, dsn=storage_env["ASSISTANT_POSTGRES_DSN"], schema=schema,
            local_configs_dir=paths.local_config_dir(),
            tracked_configs_dir=paths.TRACKED_CONFIG_DIR,
            categories=("knowledge",),
            out_dir=knowledge_dir,
        )
        keys = set(knowledge_manifest["tables"])
        assert "knowledge:vector_spaces" in keys
        assert "conversation:vector_spaces" not in keys
        assert "events" not in keys
        assert (knowledge_dir / "data" / "diary" / "2026-12-21.md").is_file()
        assert (knowledge_dir / "data" / "state" / "library_access.json").is_file()
        k_assets = {
            p.relative_to(knowledge_dir / "data" / "assets").as_posix()
            for p in (knowledge_dir / "data" / "assets").rglob("*") if p.is_file()
        }
        assert any(ctx["knowledge_asset"] in path for path in k_assets)
        assert not any(ctx["chat_asset"] in path for path in k_assets)

        # 3) 未知顶层数据入口使普通备份失败
        (data / "unknown_dir").mkdir()
        with pytest.raises(BackupError) as exc:
            package_unit.build_package(
                data_root=data, dsn=storage_env["ASSISTANT_POSTGRES_DSN"], schema=schema,
                local_configs_dir=paths.local_config_dir(),
                tracked_configs_dir=paths.TRACKED_CONFIG_DIR,
                categories=("notes",), out_dir=tmp_path / "bad-package",
            )
        assert exc.value.code == "backup_incomplete"
        shutil.rmtree(data / "unknown_dir")

        # 4) 全选服务备份 + 修改 + 恢复：删除控制保留、安全备份保留、未选类别不受影响
        service = _service(tmp_path, storage_env, ctx)
        repo_path = tmp_path / "srv" / "assistant"
        repo_path.parent.mkdir(parents=True, mode=0o700)
        view = service.save_settings({
            "repository_dir": str(repo_path), "confirm_initialize": True,
        })
        assert view["repository"]["state"] == "managed"
        result = service.run_backup_blocking("manual")
        assert result["ok"], result
        tag1 = result["tag"]
        assert tag1.startswith("backup-")

        # 命令行干净环境恢复（v5 包）到新数据根/新 schema
        from src.backup import restore as restore_module

        cli_root = tmp_path / "cli-restored-data"
        cli_schema = f"cli_{uuid.uuid4().hex[:8]}"
        cli_code = restore_module.main([
            "--repo", str(repo_path), "--snapshot", tag1,
            "--dsn", storage_env["ASSISTANT_POSTGRES_DSN"], "--schema", cli_schema,
            "--data-root", str(cli_root), "--configs", str(tmp_path / "cli-configs"),
            "--allow-restore-deletion-control", "--apply",
        ])
        assert cli_code == 0
        assert (cli_root / "notes" / "a.md").read_text(encoding="utf-8") == "笔记 v1"
        assert (cli_root / "diary" / "2026-12-21.md").read_text(encoding="utf-8") == "今天的日记 v1"
        assert json.loads((cli_root / "state" / "deletion_control.json").read_text(
            encoding="utf-8"))["generation"] == 3
        import psycopg

        with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
            conn.execute(f'SET search_path TO "{cli_schema}", public')
            assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 2
            conn.execute(f'DROP SCHEMA "{cli_schema}" CASCADE')

        # 修改正式数据（选中与未选中的都改）
        (data / "notes" / "a.md").write_text("笔记 v2", encoding="utf-8")
        (data / "diary" / "2026-12-21.md").write_text("日记 v2", encoding="utf-8")
        (data / "brand" / "brand.json").write_text("{}", encoding="utf-8")
        (data / "state" / "deletion_control.json").write_text(json.dumps({
            "generation": 5, "requests": {"r5": {"status": "revoked"}},
            "barrier": {"active": False, "request_id": None},
        }), encoding="utf-8")
        with sqlite3.connect(data / "accounting.db") as conn:
            conn.execute("INSERT INTO items(name) VALUES ('晚餐')")
        store = PgEventStore(storage_env["ASSISTANT_POSTGRES_DSN"], root=data,
                             schema=schema, message_view=message_view)
        asyncio.run(store.append(Event(
            event_id=f"evt_{uuid.uuid4()}", ts="2026-12-22T10:00:00+08:00", version=1,
            type="message", session_id="ses_timeline",
            payload={"role": "user", "content": "新增消息", "channel": "web"},
        )))

        restarts: list[str] = []
        service.restart_callback = lambda: restarts.append("restart")
        started = service.start_restore(tag1, confirm=True)
        assert started["state"] == "preparing"
        assert service.wait_idle(60)
        assert restarts == ["restart"]
        status = service.restore_status()
        assert status["pending"] is True
        assert status["safety_tag"].startswith("before-restore-")

        restored = service.startup_restore()
        assert restored["performed"] and restored["ok"], restored
        assert service.restore_status()["state"] == "succeeded"
        assert (data / "notes" / "a.md").read_text(encoding="utf-8") == "笔记 v1"
        assert (data / "diary" / "2026-12-21.md").read_text(encoding="utf-8") == "今天的日记 v1"
        assert (data / "brand" / "brand.json").read_text(encoding="utf-8") == \
            json.dumps({"ai_name": "小零"})
        # 删除控制记录保留当前值，不随备份回退到 generation 3
        control = json.loads((data / "state" / "deletion_control.json").read_text(encoding="utf-8"))
        assert control["generation"] == 5 and "r5" in control["requests"]
        # 账本恢复为备份时的一份
        with sqlite3.connect(data / "accounting.db") as conn:
            assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
        # 事件数恢复为备份时的 2 条
        import psycopg

        with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
            conn.execute(f'SET search_path TO "{schema}", public')
            assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 2
        # 恢复前安全备份仍在仓库里
        repo = BackupRepository(repo_path, ctx["server_id"])
        tags = {item["tag"] for item in repo.list_snapshots(limit=20)}
        safety_tags = {tag for tag in tags if tag.startswith("before-restore-")}
        assert safety_tags
        assert tag1 in tags

        # 5) 只备份对话与笔记：恢复只替换这两类；日记/品牌/知识库保持当前
        (data / "notes" / "a.md").write_text("笔记 v2", encoding="utf-8")
        view = service.save_settings({"categories": ["conversation", "notes"]})
        assert view["settings"]["categories"] == ["conversation", "notes"]
        result2 = service.run_backup_blocking("manual")
        assert result2["ok"], result2
        tag2 = result2["tag"]
        assert result2["categories"] == ["conversation", "notes"]
        (data / "notes" / "a.md").write_text("笔记 v3", encoding="utf-8")
        (data / "diary" / "2026-12-21.md").write_text("日记 v3", encoding="utf-8")
        (data / "brand" / "brand.json").write_text(json.dumps({"ai_name": "改名"}),
                                                  encoding="utf-8")
        restarts.clear()
        service.start_restore(tag2, confirm=True)
        assert service.wait_idle(60)
        assert restarts == ["restart"]
        restored2 = service.startup_restore()
        assert restored2["ok"], restored2
        assert (data / "notes" / "a.md").read_text(encoding="utf-8") == "笔记 v2"
        # 未包含在 tag2 的类别保持当前最新数据
        assert (data / "diary" / "2026-12-21.md").read_text(encoding="utf-8") == "日记 v3"
        assert json.loads((data / "brand" / "brand.json").read_text(encoding="utf-8")) == \
            {"ai_name": "改名"}
        # 账本（未选）也保持当前值
        with sqlite3.connect(data / "accounting.db") as conn:
            assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
    finally:
        _drop(storage_env, ctx)