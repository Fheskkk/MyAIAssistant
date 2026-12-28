"""联合备份 → 删除合成环境 → 恢复 → 对账。

只使用随机 PostgreSQL schema、临时资产目录与合成形象；不访问真实 data/。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from src.events import Event
from src.knowledge.backup_check import verify_knowledge
from src.knowledge.documents import PGKnowledgeStore
from src.projections.conversations import message_view
from src.recall.indexer import ConversationIndexer
from src.recall.store import PgConversationStore
from src.storage.joint_backup import (
    BACKUP_FORMAT,
    BackupIntegrityError,
    create_backup,
    restore_backup,
    restore_postgres,
    verify_backup,
)
from src.storage.assets import AssetStore
from src.storage.pg_event_store import PgEventStore
from src.storage.pg_vector_store import chunk_key

REPO_ROOT = Path(__file__).resolve().parents[2]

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
KNOWLEDGE_TEXT = "量子纠缠是一种物理现象，描述两个粒子之间的关联。"
CONVERSATION_TABLES = (
    "conversation_chunks", "conversation_chunk_vectors", "conversation_vector_rejects",
    "conversation_index_state",
)
class _ConversationEmbedder:
    provider = "fake"
    model = "fake-conversation"
    dim = 3

    def embed(self, texts):
        return [[0.1, 0.2, 0.3] for _ in texts]


class _RejectingEmbedder:
    """只用来登记第二个对话向量空间（它拒收了唯一的 chunk）；从不被调用。"""

    provider = "fake"
    model = "fake-rejecting"
    dim = 3

    def embed(self, texts):
        raise AssertionError("不应被调用")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def storage_env():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")
    port = _free_port()
    project = f"assistant-task19-{uuid.uuid4().hex[:8]}"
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
        subprocess.run(["docker", "compose", "up", "-d", "postgres"], cwd=REPO_ROOT, env=env, check=True)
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
        subprocess.run(
            ["docker", "compose", "down", "-v", "--remove-orphans"],
            cwd=REPO_ROOT, env=env, check=False,
        )


def _write_avatar(root: Path) -> None:
    directory = root / "avatars" / "alpha"
    directory.mkdir(parents=True)
    (directory / "avatar.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
    (directory / "index.model3.json").write_text(json.dumps(MODEL_DOC), encoding="utf-8")
    for rel in ("model.moc3", "textures/texture_00.png", "motions/idle.motion3.json"):
        target = directory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fixture")


def _write_configs(root: Path) -> Path:
    configs = root / "configs"
    configs.mkdir()
    (configs / "models.yaml").write_text("config_version: 1\nproviders: {}\n", encoding="utf-8")
    (configs / "models.local.yaml").write_text(
        "providers:\n  secret: api_key: literal-secret-value\n", encoding="utf-8"
    )
    (configs / ".env").write_text("ASSISTANT_API_TOKEN=literal-secret-value\n", encoding="utf-8")
    (configs / "companion.yaml").write_text(
        "config_version: 1\nenabled: true\nactive_skin: \"\"\n",
        encoding="utf-8",
    )
    return configs


def _seed(env, tmp_path: Path) -> dict:
    schema = f"task19_{uuid.uuid4().hex[:10]}"
    data_root = tmp_path / "data"
    data_root.mkdir()
    configs = _write_configs(tmp_path)
    _write_avatar(data_root)
    (data_root / "server_identity.json").write_text(
        json.dumps({"server_id": str(uuid.uuid4()), "created_at": "2026-11-24T00:00:00+00:00"}),
        encoding="utf-8",
    )
    (data_root / "soul").mkdir()
    (data_root / "soul" / "identity.md").write_text("名字：小桃\n", encoding="utf-8")
    # 灵魂历史正文与日记证据快照：各一个文件，随 data_dirs/ 一并备份与恢复。
    (data_root / "soul_versions").mkdir()
    (data_root / "soul_versions" / "soul-fixture.txt").write_text("灵魂历史正文\n", encoding="utf-8")
    (data_root / "diary_versions" / "abcd1234").mkdir(parents=True)
    (data_root / "diary_versions" / "abcd1234" / "v1.bin").write_bytes(b"\x00diary-snapshot")
    # AI 笔记回收站：随 data_dirs/ 一并备份与恢复。
    trash_record = data_root / "notes_trash" / "20261221T000000Z-aaaaaaaa"
    (trash_record / "payload" / "周报").mkdir(parents=True)
    (trash_record / "meta.json").write_text(json.dumps({
        "schema_version": 1, "kind": "delete", "original_path": "周报",
        "deleted_at": "2026-12-21T00:00:00+00:00", "files": 1, "bytes": 1,
    }, ensure_ascii=False), encoding="utf-8")
    (trash_record / "payload" / "周报" / "a.md").write_text("A", encoding="utf-8")

    from src.companion.avatar_store import AvatarStore

    AvatarStore(data_root / "avatars", configs).set_active("alpha")

    asset_store = AssetStore(data_root)
    asset_id = asset_store.save(b"\x89PNG\r\n\x1a\nfixture", "png")

    event_store = PgEventStore(
        env["ASSISTANT_POSTGRES_DSN"], root=data_root, schema=schema,
        message_view=message_view)
    asyncio.run(event_store.append(Event(
        event_id=f"evt_{uuid.uuid4()}",
        ts="2026-11-24T10:00:00+08:00",
        version=1,
        type="message",
        session_id="ses_task19",
        payload={"role": "user", "content": "你好", "channel": "web"},
    )))
    asyncio.run(event_store.append(Event(
        event_id=f"evt_{uuid.uuid4()}",
        ts="2026-11-24T10:01:00+08:00",
        version=1,
        type="soul_rewritten",
        session_id=None,
        payload={"file": "identity.md", "section": "s", "change_summary": "合成更新", "model": "fake"},
    )))

    # 对话原文库：一条消息 → 一个 chunk + 一条向量 + 位点（派生索引也在联合备份范围内）
    conversation_store = PgConversationStore(env["ASSISTANT_POSTGRES_DSN"], schema=schema)
    indexer = ConversationIndexer(conversation_store, _ConversationEmbedder())
    assert indexer.sync()["embedded"] == 1
    # 另一个对话空间拒收了这个 chunk：拒收记录（只有错误码，没有正文）同样在联合备份范围内
    rejecting_space = conversation_store.ensure_space(_RejectingEmbedder())
    first_event = conversation_store.fetch_messages_after(0, 1)[0][1].event_id
    assert conversation_store.reject_chunks(rejecting_space, [(first_event, 0, "request_invalid")]) == 1

    knowledge = PGKnowledgeStore(
        env["ASSISTANT_POSTGRES_DSN"], schema=schema, asset_store=asset_store
    )
    knowledge.ingest("note.txt", KNOWLEDGE_TEXT.encode("utf-8"), library_id="notes")
    chunks = knowledge.iter_chunks()
    assert chunks
    chunk = chunks[0]

    import psycopg

    with psycopg.connect(env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        # 资料所属的自建库（default 已退役，删进回收站要求库行真实存在）
        conn.execute(
            """
            INSERT INTO knowledge_libraries(
                library_id, name, description, type, source_kind
            ) VALUES ('notes', '笔记', '', 'text', 'upload')
            """
        )
        conn.execute(
            """
            INSERT INTO vector_spaces(space_id, provider, model, dimensions, status)
            VALUES ('space-task19', 'fake', 'fake-model', 3, 'active')
            """
        )
        conn.execute(
            """
            INSERT INTO knowledge_chunk_vectors(
                space_id, doc_id, version, seq, chunk_key, text, metadata, embedding
            ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::public.vector)
            """,
            (
                "space-task19", chunk["doc_id"], int(chunk["version"]), int(chunk["seq"]),
                chunk_key(chunk["doc_id"], int(chunk["version"]), int(chunk["seq"])),
                chunk["text"], json.dumps({"source": "knowledge"}), "[0.1,0.2,0.3]",
            ),
        )
        conn.execute(
            """
            INSERT INTO background_tasks(
                task_id, session_id, title, instruction, state, progress,
                delivery_state, idempotency_key
            ) VALUES ('tsk_task19', 'ses_task19', '合成任务', '仅测试',
                      'succeeded', 'done', 'delivered', 'idem-task19')
            """
        )

    return {
        "schema": schema,
        "data_root": data_root,
        "configs": configs,
        "asset_id": asset_id,
        "doc_id": chunk["doc_id"],
        "session_id": "ses_task19",
        "conversation_space": indexer.space_id,
        "rejecting_space": rejecting_space,
    }


def _drop_environment(env, ctx) -> None:
    import psycopg

    with psycopg.connect(env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{ctx["schema"]}" CASCADE')
    shutil.rmtree(ctx["data_root"], ignore_errors=True)


def test_joint_backup_restore_clean_environment(storage_env, tmp_path):
    ctx = _seed(storage_env, tmp_path)
    backup = tmp_path / "backup"
    manifest = create_backup(
        data_root=ctx["data_root"],
        out_dir=backup,
        dsn=storage_env["ASSISTANT_POSTGRES_DSN"],
        schema=ctx["schema"],
        configs_dir=ctx["configs"],
    )

    assert manifest["format"] == BACKUP_FORMAT
    assert manifest["pg"]["schema_versions"]
    assert {name: manifest["pg"]["tables"][name]["rows"] for name in CONVERSATION_TABLES} == {
        "conversation_chunks": 1, "conversation_chunk_vectors": 1,
        "conversation_vector_rejects": 1, "conversation_index_state": 1}
    assert "is_default" in manifest["pg"]["tables"]["vector_spaces"]["columns"]
    assert manifest["filesystem"]["objects"] == 2  # 图片资产 + 知识原件
    assert manifest["avatars"]["active_id"] == "alpha"
    assert manifest["identity"]["server_id"]
    assert (backup / "identity" / "server_identity.json").is_file()
    assert (backup / "avatars" / "alpha" / "avatar.json").is_file()
    assert "models.local.yaml" not in manifest["configs"]["files"]
    assert ".env" not in manifest["configs"]["files"]
    serialized = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in backup.rglob("*") if path.is_file()
    )
    assert "literal-secret-value" not in serialized
    verify_backup(backup)

    _drop_environment(storage_env, ctx)
    restored_root = tmp_path / "restored"
    restored_configs = tmp_path / "restored-configs"
    report = restore_backup(
        backup_dir=backup,
        data_root=restored_root,
        dsn=storage_env["ASSISTANT_POSTGRES_DSN"],
        schema=ctx["schema"],
        configs_dir=restored_configs,
        marker_path=restored_root / "restore-complete.json",
        knowledge_check=verify_knowledge,
    )

    assert report["ok"] is True, report
    assert (restored_root / "restore-complete.json").is_file()
    assert (restored_root / "soul" / "identity.md").is_file()
    assert (restored_root / "soul_versions" / "soul-fixture.txt").read_text(
        encoding="utf-8") == "灵魂历史正文\n"
    assert (restored_root / "diary_versions" / "abcd1234" / "v1.bin").read_bytes() == b"\x00diary-snapshot"
    assert (restored_root / "notes_trash" / "20261221T000000Z-aaaaaaaa" / "payload"
            / "周报" / "a.md").read_text(encoding="utf-8") == "A"
    assert (restored_configs / "models.yaml").is_file()
    assert not (restored_configs / "models.local.yaml").exists()

    import psycopg

    with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'SET search_path TO "{ctx["schema"]}"')
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM background_tasks").fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM knowledge_documents WHERE asset_id IS NOT NULL"
        ).fetchone()[0] == 1
        # 恢复后自愈：知识域唯一 active 空间被补为默认空间（is_default 列随备份恢复）
        assert conn.execute(
            "SELECT is_default FROM vector_spaces "
            "WHERE space_id = 'space-task19' AND domain = 'knowledge'"
        ).fetchone()[0] is True

    # 对话原文库随联合备份一起恢复：chunk、向量（含 pgvector 文本形态）与位点都回来
    conversation = PgConversationStore(storage_env["ASSISTANT_POSTGRES_DSN"], schema=ctx["schema"])
    stats = conversation.stats(ctx["conversation_space"])
    assert (stats["messages"], stats["chunks"], stats["vectors"], stats["missing_vectors"]) == (
        1, 1, 1, 0)
    assert stats["cursor"] == stats["latest_message_seq"] > 0
    assert conversation.message_chunks(conversation.fetch_messages_after(0, 1)[0][1].event_id) == [
        "你好"]
    hits = conversation.vector_search(ctx["conversation_space"], [0.1, 0.2, 0.3], 3)
    assert len(hits) == 1 and hits[0].similarity > 0.999
    rejected = conversation.stats(ctx["rejecting_space"])  # 拒收记录也回来了：不会再被当作缺向量重试
    assert (rejected["chunks"], rejected["vectors"], rejected["rejected_vectors"],
            rejected["missing_vectors"]) == (1, 0, 1, 0)
    assert conversation.chunks_missing_vectors(ctx["rejecting_space"], 10) == []

    knowledge = PGKnowledgeStore(
        storage_env["ASSISTANT_POSTGRES_DSN"], schema=ctx["schema"]
    )
    assert knowledge.iter_chunks()
    from src.companion.avatar_store import AvatarStore

    avatars = AvatarStore(restored_root / "avatars", restored_configs)
    assert avatars.active_id() == "alpha"
    assert {entry.id for entry in avatars.scan()} == {"alpha"}

    assert AssetStore(restored_root).load(ctx["asset_id"]) == (
        b"\x89PNG\r\n\x1a\nfixture", "png")

    from src.storage import health as storage_health

    health = storage_health.collect({
        **storage_env,
        "ASSISTANT_EVENT_STORE": "postgres",
        "ASSISTANT_ASSET_STORE": "filesystem",
        "ASSISTANT_POSTGRES_SCHEMA": ctx["schema"],
    })
    assert health["projection"]["status"] == "ok"
    assert health["assets"]["status"] == "ok"


def test_joint_backup_restore_keeps_knowledge_trash_and_restorable(storage_env, tmp_path):
    """联合备份必须包含 knowledge_trash 原件与回收条目，恢复后仍能恢复该资料。"""
    from src.knowledge.trash import TrashService, TrashStore

    ctx = _seed(storage_env, tmp_path)
    dsn = storage_env["ASSISTANT_POSTGRES_DSN"]
    assets = AssetStore(ctx["data_root"])
    store = PGKnowledgeStore(dsn, schema=ctx["schema"], asset_store=assets)
    doc_id = ctx["doc_id"]
    doc = store.get(doc_id)
    assert doc is not None
    trashed_asset = str(doc["asset_id"] or "")
    trash = TrashService(
        TrashStore(dsn, schema=ctx["schema"]), asset_store=assets,
        data_root=ctx["data_root"])
    trash.trash_document(doc_id)
    assert (ctx["data_root"] / "knowledge_trash" / "notes" / "note.txt").is_file()
    assert assets.find(trashed_asset) is None

    backup = tmp_path / "trash-backup"
    manifest = create_backup(
        data_root=ctx["data_root"], out_dir=backup, dsn=dsn,
        schema=ctx["schema"], configs_dir=ctx["configs"])
    assert "knowledge_trash" in manifest["data_dirs"]["dirs"]
    assert manifest["pg"]["tables"]["knowledge_trash_items"]["rows"] == 1
    assert manifest["pg"]["tables"]["knowledge_trash_files"]["rows"] == 1
    assert (backup / "data_dirs" / "knowledge_trash" / "notes" / "note.txt").is_file()

    _drop_environment(storage_env, ctx)
    restored_root = tmp_path / "trash-restored"
    restored_configs = tmp_path / "trash-restored-configs"
    report = restore_backup(
        backup_dir=backup, data_root=restored_root, dsn=dsn,
        schema=ctx["schema"], configs_dir=restored_configs,
        marker_path=restored_root / "restore-complete.json",
        knowledge_check=verify_knowledge)
    assert report["ok"] is True, report
    trash_file = restored_root / "knowledge_trash" / "notes" / "note.txt"
    assert trash_file.read_bytes() == KNOWLEDGE_TEXT.encode("utf-8")

    restored_assets = AssetStore(restored_root)
    restored_store = PGKnowledgeStore(dsn, schema=ctx["schema"],
                                      asset_store=restored_assets)
    restored_trash = TrashService(
        TrashStore(dsn, schema=ctx["schema"]), asset_store=restored_assets,
        data_root=restored_root)
    page = restored_trash.list_items()
    assert page["count"] == 1 and page["items"][0]["doc_id"] == doc_id
    assert restored_store.get(doc_id) is None
    restored = restored_trash.restore_document(doc_id)
    assert restored["restored"] is True
    assert restored_store.get(doc_id) is not None
    assert restored_assets.load(trashed_asset) == (
        KNOWLEDGE_TEXT.encode("utf-8"), "txt")


def test_online_backup_snapshot_survives_a_concurrent_index_reset(storage_env, tmp_path, monkeypatch):
    """在线备份期间对话索引被重建（reset）：快照里的 chunk、向量、拒收记录和位点仍是同一时刻的视图。"""
    from src.storage import joint_backup

    ctx = _seed(storage_env, tmp_path)
    dsn = storage_env["ASSISTANT_POSTGRES_DSN"]
    conversation = PgConversationStore(dsn, schema=ctx["schema"])
    original = joint_backup.sha256_file
    resets = []

    def reset_after_events_csv(path):
        digest = original(path)
        if not resets and Path(path).name == "events.csv":
            resets.append(path)
            conversation.reset()  # 另一个会话的重建在备份快照建立之后提交
        return digest

    monkeypatch.setattr(joint_backup, "sha256_file", reset_after_events_csv)
    out = tmp_path / "online-backup"
    summary = joint_backup.dump_postgres(dsn, ctx["schema"], out)
    monkeypatch.setattr(joint_backup, "sha256_file", original)

    assert resets and conversation.stats(ctx["conversation_space"])["chunks"] == 0  # 重建确实发生在备份期间
    assert {name: summary["tables"][name]["rows"] for name in CONVERSATION_TABLES} == {
        "conversation_chunks": 1, "conversation_chunk_vectors": 1,
        "conversation_vector_rejects": 1, "conversation_index_state": 1}

    joint_backup.restore_postgres(dsn, ctx["schema"], out, {"pg": summary})
    stats = conversation.stats(ctx["conversation_space"])
    assert (stats["chunks"], stats["vectors"]) == (1, 1)
    assert stats["cursor"] == stats["latest_message_seq"] > 0
    assert ConversationIndexer(conversation).sync(embed=False)["processed_messages"] == 0  # 位点与 chunk 一致
    assert conversation.stats(ctx["rejecting_space"])["rejected_vectors"] == 1


def test_restore_postgres_still_requires_conversation_tables_declared_by_manifest(
        storage_env, tmp_path):
    ctx = _seed(storage_env, tmp_path)
    backup = tmp_path / "backup"
    create_backup(
        data_root=ctx["data_root"], out_dir=backup, dsn=storage_env["ASSISTANT_POSTGRES_DSN"],
        schema=ctx["schema"], configs_dir=ctx["configs"],
    )
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    (backup / "postgres" / "tables" / "conversation_chunks.csv").unlink()

    with pytest.raises(BackupIntegrityError):  # 新备份的 manifest 声明了该表，缺 CSV 不能静默当空表
        restore_postgres(storage_env["ASSISTANT_POSTGRES_DSN"], ctx["schema"], backup, manifest)

def test_restore_old_backup_without_020_replays_data_migration(storage_env, tmp_path):
    """旧备份 schema_versions 早于 020：COPY 回旧 session scope 数据后必须重放 020 归一。"""
    import psycopg

    ctx = _seed(storage_env, tmp_path)
    dsn = storage_env["ASSISTANT_POSTGRES_DSN"]
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{ctx["schema"]}", public')
        conn.execute(
            "INSERT INTO knowledge_documents(doc_id, filename, ext, size, sha256,"
            " status, library_id, scope, session_id, mode)"
            " VALUES ('kdoc_old_session', 'old-session.txt', 'txt', 6, 'sha_old_session',"
            " 'ready', 'notes', 'session', 's_old_session', 'indexed')"
        )
        conn.execute(
            "INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count)"
            " VALUES ('kdoc_old_session', 1, '旧会话临时资料', 1)"
        )
        conn.execute(
            "INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata, chunk_id)"
            " VALUES ('kdoc_old_session', 1, 0, '旧会话临时资料',"
            " '{\"scope\": \"session:s_old_session\", \"session_id\": \"s_old_session\"}'::jsonb,"
            " 'kdoc_old_session#0')"
        )
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vsp_old_backup', 'fake', 'fake-3', 3, 'active', 'knowledge') "
            "ON CONFLICT (space_id) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO knowledge_chunk_vectors("
            "space_id, doc_id, version, seq, chunk_key, text, metadata, embedding"
            ") VALUES ('vsp_old_backup', 'kdoc_old_session', 1, 0, 'kdoc_old_session#0:0',"
            " '旧会话临时资料',"
            " '{\"scope\": \"session:s_old_session\", \"session_id\": \"s_old_session\"}'::jsonb,"
            " (SELECT array_fill(0.1, ARRAY[3])::vector))"
        )

    backup = tmp_path / "old-backup"
    manifest = create_backup(
        data_root=ctx["data_root"],
        out_dir=backup,
        dsn=dsn,
        schema=ctx["schema"],
        configs_dir=ctx["configs"],
    )
    version_021 = "021_knowledge_session_scope_merge.sql"
    assert version_021 in manifest["pg"]["schema_versions"]
    # 模拟升级前产生的旧备份：备份数据保留 session scope，schema 版本清单里没有 020
    old_manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    old_manifest["pg"]["schema_versions"] = [
        name for name in old_manifest["pg"]["schema_versions"] if name != version_021
    ]
    (backup / "manifest.json").write_text(
        json.dumps(old_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    _drop_environment(storage_env, ctx)
    restored_root = tmp_path / "restored-old"
    report = restore_backup(
        backup_dir=backup,
        data_root=restored_root,
        dsn=dsn,
        schema=ctx["schema"],
        configs_dir=tmp_path / "restored-old-configs",
        marker_path=restored_root / "restore-complete.json",
        knowledge_check=verify_knowledge,
    )

    assert report["ok"] is True, report
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{ctx["schema"]}"')
        row = conn.execute(
            "SELECT scope, session_id FROM knowledge_documents WHERE doc_id = 'kdoc_old_session'"
        ).fetchone()
        chunk_meta = conn.execute(
            "SELECT metadata FROM knowledge_chunks WHERE doc_id = 'kdoc_old_session'"
        ).fetchone()[0]
        vector_meta = conn.execute(
            "SELECT metadata FROM knowledge_chunk_vectors "
            "WHERE space_id = 'vsp_old_backup' AND doc_id = 'kdoc_old_session'"
        ).fetchone()[0]
    assert row == ("permanent", None)
    assert chunk_meta.get("scope") == "permanent" and "session_id" not in chunk_meta
    assert vector_meta.get("scope") == "permanent" and "session_id" not in vector_meta

def test_restore_postgres_old_backup_without_is_default_self_heals(
        storage_env, tmp_path):
    """旧备份包缺 vector_spaces.is_default（旧 schema）：恢复后自愈补默认空间。"""
    import csv

    source_root = tmp_path / "source"
    source_root.mkdir()
    ctx = _seed(storage_env, source_root)
    backup = tmp_path / "backup"
    manifest = create_backup(
        data_root=ctx["data_root"],
        out_dir=backup,
        dsn=storage_env["ASSISTANT_POSTGRES_DSN"],
        schema=ctx["schema"],
        configs_dir=ctx["configs"],
    )

    # 把备份改成「旧版本产物」：去掉 is_default 列与 020 迁移版本记录
    csv_path = backup / "postgres" / "tables" / "vector_spaces.csv"
    # COPY CSV 默认不带表头：列顺序以 manifest 的列清单为准（SELECT * 顺序）
    columns = list(manifest["pg"]["tables"]["vector_spaces"]["columns"])
    column = columns.index("is_default")
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    stripped = [[cell for index, cell in enumerate(row) if index != column]
                for row in rows]
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(stripped)
    manifest["pg"]["tables"]["vector_spaces"]["columns"] = [
        name for name in columns if name != "is_default"
    ]
    manifest["pg"]["schema_versions"] = [
        version for version in manifest["pg"]["schema_versions"]
        if version != "020_embedding_space_default.sql"
    ]
    (backup / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _drop_environment(storage_env, ctx)
    restore_postgres(
        storage_env["ASSISTANT_POSTGRES_DSN"], ctx["schema"], backup, manifest)

    import psycopg

    from src.storage.pg_vector_store import load_active_space

    with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'SET search_path TO "{ctx["schema"]}", public')
        row = conn.execute(
            "SELECT is_default FROM vector_spaces WHERE space_id = 'space-task19'"
        ).fetchone()
        defaults = conn.execute(
            "SELECT count(*) FROM vector_spaces "
            "WHERE domain = 'knowledge' AND is_default"
        ).fetchone()[0]
    assert row is not None and row[0] is True
    assert defaults == 1
    active = load_active_space(
        storage_env["ASSISTANT_POSTGRES_DSN"], schema=ctx["schema"])
    assert active is not None and active["space_id"] == "space-task19"
