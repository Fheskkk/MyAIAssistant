"""知识库实体化与图库的 PostgreSQL 集成测试（A9a）。

默认跳过；设置 ``ASSISTANT_RUN_DOCKER_TESTS=1`` 后启动临时 PostgreSQL（pgvector
镜像）。全部数据为合成 fixture，使用唯一 schema；不读取真实 ``data/`` 或
``configs/*.local.yaml``。未跑时在 ``A9a.status.txt`` 里记为「未跑（无 Docker）」。

覆盖：迁移 015 的表/种子/回填、库 CRUD 与软删除、图库入库→检索→最近删除→
恢复→清空、逐库重建只动自己的向量。
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.knowledge.catalog import LibraryError, LibraryService, LibraryStore
from src.knowledge.documents import PGKnowledgeStore
from src.knowledge.gallery import GalleryError, GalleryService, GalleryStore
from src.knowledge.lifecycle_events import EventSink, LifecycleEvents
from src.knowledge.retrieve_pg import PgKnowledgeRetriever
from src.knowledge.trash import TrashService, TrashStore
from src.storage.assets import AssetStore
from src.storage.pg_event_store import apply_migrations
from src.storage.pg_vector_store import PgVectorStore, VectorSpace

REPO_ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def postgres_dsn():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")
    port = _free_port()
    project = f"assistant-a9a-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(port),
        "POSTGRES_DB": "assistant",
        "POSTGRES_USER": "assistant",
        "POSTGRES_PASSWORD": "assistant",
    }
    dsn = f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant"
    try:
        subprocess.run(
            ["docker", "compose", "up", "-d", "postgres"],
            cwd=REPO_ROOT, env=env, check=True,
        )
        import psycopg

        for _attempt in range(90):
            try:
                with psycopg.connect(dsn, connect_timeout=1) as conn:
                    conn.execute("SELECT 1")
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise AssertionError("PostgreSQL 未就绪")
        yield dsn
    finally:
        subprocess.run(
            ["docker", "compose", "down", "-v", "--remove-orphans"],
            cwd=REPO_ROOT, env=env, check=False,
        )


class FakeEmbedder:
    """确定性 8 维向量（不联网、不依赖模型）。"""

    model = "fake-8"
    dim = 8

    def embed(self, texts):
        out = []
        for text in texts:
            vec = [0.0] * 8
            for index, char in enumerate(str(text)):
                vec[index % 8] += (ord(char) % 97) / 97.0
            norm = sum(item * item for item in vec) ** 0.5 or 1.0
            out.append([item / norm for item in vec])
        return out


@pytest.fixture
def schema(postgres_dsn):
    name = f"a9a_{uuid.uuid4().hex[:12]}"
    yield name
    import psycopg

    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


@pytest.fixture
def env(postgres_dsn, schema, tmp_path):
    data_root = tmp_path / "assets-data"
    assets = AssetStore(data_root)
    store = PGKnowledgeStore(postgres_dsn, schema=schema, asset_store=assets)
    library_store = LibraryStore(postgres_dsn, schema=schema)
    space = VectorSpace(
        provider="fake", model="fake-8", dimensions=8, metric="cosine",
        normalization="l2", preprocess_version="v1",
    )
    vector_store = PgVectorStore(postgres_dsn, schema=schema, space=space)
    embedder = FakeEmbedder()
    retriever = PgKnowledgeRetriever(
        store, vector_store=vector_store, embedder=embedder)
    access = _Access()
    event_sink = EventSink()
    event_emitter = LifecycleEvents(sink=event_sink)
    trash = TrashService(
        TrashStore(postgres_dsn, schema=schema),
        asset_store=assets, data_root=data_root, retention_days=30,
        library_access=access,
        reindex=lambda library_id: retriever.reindex(library_ids=[library_id]),
        events=event_emitter,
    )
    libraries = LibraryService(
        library_store,
        library_access=access,
        plans_provider=lambda: {},
        registry_provider=lambda: {},
        pg_library_ids=store.permanent_library_ids,
        embedding_view=lambda: {
            "space_id": vector_store.space_id, "provider": "fake",
            "model": "fake-8", "dimensions": 8, "status": "active",
        },
        reindex=lambda **kwargs: retriever.reindex(**kwargs),
        trash_service=trash,
        events=event_emitter,
    )
    libraries.ensure_ready()
    gallery = GalleryService(
        GalleryStore(postgres_dsn, schema=schema),
        libraries,
        asset_store=assets,
        reindex=lambda library_id: retriever.reindex(library_ids=[library_id]),
        trash_service=trash,
        events=event_emitter,
    )
    return {
        "store": store, "libraries": libraries, "gallery": gallery,
        "vector_store": vector_store, "retriever": retriever,
        "library_store": library_store, "schema": schema,
        "trash": trash, "assets": assets, "access": access,
        "data_root": data_root, "tmp_path": tmp_path,
        "event_sink": event_sink,
    }


class _Access:
    """授权面替身：与真实实现的「未授权 = 空集」语义一致（只记录写入）。"""

    def __init__(self) -> None:
        self.authorised: set[str] = set()
        self.writes: list = []

    def authorised_ids(self):
        return frozenset(self.authorised)

    def set_access(self, library_id, ai_access):
        self.writes.append((library_id, bool(ai_access)))
        if ai_access:
            self.authorised.add(library_id)
        else:
            self.authorised.discard(library_id)
        return {}


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _seed_backfill(env):
    """迁移后已有、但库表里没有的旧 library_id 必须被回填成库行。"""
    env["store"].ingest("旧资料.txt", "旧库正文".encode(), library_id="legacy_lib")
    return env["library_store"].backfill_from_documents()


def test_migration_seeds_builtins_and_backfills_legacy_libraries(env):
    assert _seed_backfill(env) == 1
    rows = {row["library_id"]: row for row in env["library_store"].rows()}
    # 迁移 024 后内置库只剩日记与图库，空 default 行已删。
    assert set(rows) == {"diary", "gallery", "legacy_lib"}
    assert rows["gallery"]["type"] == "image"
    assert rows["gallery"]["builtin"] == "gallery"
    assert rows["diary"]["source_kind"] == "diary"
    assert rows["legacy_lib"]["name"] == "legacy_lib"
    # 迁移 024 去掉两表 library_id 的列级 DEFAULT（漏传 library_id 不能再悄悄落 default）。
    with env["store"]._connect() as conn:
        for table in ("knowledge_documents", "knowledge_document_tombstones"):
            column = conn.execute(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s "
                "AND column_name = 'library_id'",
                (table,),
            ).fetchone()
            assert column is not None and column[0] is None, table


def _apply_migrations_except(postgres_dsn, schema, skipped):
    """手动跑 migrations/*.sql（跳过指定文件，且不登记它们），模拟迁移 024 之前的旧库。"""
    import psycopg

    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        for path in sorted((REPO_ROOT / "migrations").glob("*.sql")):
            if path.name in skipped:
                continue
            if path.name in ("005_pgvector.sql", "014_conversation_recall.sql"):
                conn.execute(f'SET search_path TO "{schema}", public')
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute(f'SET search_path TO "{schema}"')
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES (%s)", (path.name,))


def test_migration_024_removes_only_empty_default_and_drops_column_defaults(postgres_dsn):
    import psycopg
    from psycopg import errors as pg_errors

    schema = f"a9a_m024_{uuid.uuid4().hex[:10]}"
    sql = (REPO_ROOT / "migrations" / "024_remove_default_library.sql").read_text(
        encoding="utf-8")
    try:
        _apply_migrations_except(
            postgres_dsn, schema, {"024_remove_default_library.sql"})
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            assert conn.execute(
                "SELECT 1 FROM knowledge_libraries WHERE library_id = 'default'"
            ).fetchone() is not None
            conn.execute(sql)
            # 空 default 行被删；重复执行幂等。
            assert conn.execute(
                "SELECT 1 FROM knowledge_libraries WHERE library_id = 'default'"
            ).fetchone() is None
            conn.execute(sql)
            column = conn.execute(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = 'knowledge_documents' "
                "AND column_name = 'library_id'", (schema,)).fetchone()
            assert column is not None and column[0] is None
            # 原生 SQL 漏传 library_id 直接报非空约束错误，不再落 default。
            try:
                with conn.transaction():
                    conn.execute(
                        "INSERT INTO knowledge_documents("
                        "doc_id, filename, ext, size, sha256, status) "
                        "VALUES ('kdoc_nodef', 'a.md', 'md', 1, 'sha', 'ready')")
            except pg_errors.NotNullViolation:
                pass
            else:
                pytest.fail("漏传 library_id 应触发 NotNullViolation")
            # 有 default 文档（任意状态）时库行保留，文档一条不删。
            conn.execute(
                "INSERT INTO knowledge_libraries("
                "library_id, name, description, type, builtin, source_kind) "
                "VALUES ('default', '默认知识库', '', 'text', 'default', 'upload')")
            conn.execute(
                "INSERT INTO knowledge_documents("
                "doc_id, filename, ext, size, sha256, status, library_id) "
                "VALUES ('kdoc_def', 'a.md', 'md', 1, 'sha', 'failed', 'default')")
            conn.execute(sql)
            assert conn.execute(
                "SELECT 1 FROM knowledge_libraries WHERE library_id = 'default'"
            ).fetchone() is not None
            assert conn.execute(
                "SELECT count(*) FROM knowledge_documents "
                "WHERE library_id = 'default'").fetchone()[0] == 1
    finally:
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_replay_data_migrations_replays_024_when_backup_predates_it(postgres_dsn):
    from src.storage.pg_event_store import replay_data_migrations

    import psycopg

    schema = f"a9a_r024_{uuid.uuid4().hex[:10]}"
    try:
        _apply_migrations_except(
            postgres_dsn, schema, {"024_remove_default_library.sql"})
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            replayed = replay_data_migrations(conn, applied_versions={
                "021_knowledge_session_scope_merge.sql",
                "023_gallery_note_body.sql",
            })
            assert replayed == ["024_remove_default_library.sql"]
            assert conn.execute(
                "SELECT 1 FROM knowledge_libraries WHERE library_id = 'default'"
            ).fetchone() is None
            assert replay_data_migrations(conn, applied_versions={
                "021_knowledge_session_scope_merge.sql",
                "023_gallery_note_body.sql",
                "024_remove_default_library.sql",
            }) == []
    finally:
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_residual_default_row_and_docs_are_hidden_and_blocked_by_code(env):
    """即使库表残留 default 行与文档（如恢复旧备份），代码层也彻底屏蔽；
    文档清掉后 ensure_ready 会把空的 default 行删掉。"""
    import psycopg

    store = env["store"]
    libraries = env["libraries"]
    dsn, schema = store.dsn, env["schema"]

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(
            "INSERT INTO knowledge_libraries("
            "library_id, name, description, type, builtin, source_kind) "
            "VALUES ('default', '默认知识库', '', 'text', 'default', 'upload') "
            "ON CONFLICT (library_id) DO NOTHING")
        conn.execute(
            "INSERT INTO knowledge_documents("
            "doc_id, filename, ext, size, sha256, status, library_id) "
            "VALUES ('kdoc_resid', 'resid.md', 'md', 1, 'resid_sha', 'ready', 'default')")
    try:
        assert "default" not in [
            row["library_id"] for row in libraries.list_libraries()["libraries"]]
        with pytest.raises(LibraryError) as excinfo:
            libraries.get_library("default")
        assert excinfo.value.code == "library_not_found"
        assert "default" not in store.permanent_library_ids()
        # 有残留文档 → ensure_ready 保留库行，但读面依旧不可见。
        libraries.ensure_ready()
        assert env["library_store"].get("default") is not None
        assert "default" not in [
            row["library_id"] for row in libraries.list_libraries()["libraries"]]
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            conn.execute("DELETE FROM knowledge_documents WHERE doc_id = 'kdoc_resid'")
    report = libraries.ensure_ready()
    assert report["removed_default"] == 1
    assert env["library_store"].get("default") is None


def test_library_crud_trash_restore_and_purge(env):
    service = env["libraries"]
    created = service.create_library({"name": "周报", "type": "text"})
    library_id = created["library_id"]
    assert created["ai_access"] is False
    env["access"].set_access(library_id, True)

    renamed = service.update_library(library_id, {"name": "周报与复盘"})
    assert renamed["name"] == "周报与复盘"
    assert renamed["revision"] == 2

    # 删除 = 整库移入最近删除（可恢复）：库行归档、读面隐藏、写墓碑、关闭 AI 访问。
    deleted = service.delete_library(library_id, confirm=library_id)
    assert deleted["mode"] == "trash" and deleted["restorable"] is True
    assert deleted["trash"] is True and deleted["retention_days"] == 30
    assert deleted["item_type"] == "library"
    assert library_id not in [
        row["library_id"] for row in service.list_libraries()["libraries"]]
    with pytest.raises(LibraryError):
        service.get_library(library_id)
    assert env["library_store"].get(library_id)["status"] == "archived"
    assert library_id not in env["access"].authorised
    with env["store"]._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_library_tombstones WHERE library_id = %s",
            (library_id,),
        ).fetchone() is not None
    page = env["trash"].list_items(library_id=library_id)
    assert page["count"] == 1
    assert page["items"][0]["item_type"] == "library"
    assert page["items"][0]["filename"] == "周报与复盘"

    # 恢复整库：库名、说明、类型、AI 授权与资料回来，墓碑清除。
    restored = service.restore_library(library_id)
    assert restored["restored"] is True
    assert restored["library"]["name"] == "周报与复盘"
    assert restored["library"]["status"] == "active"
    assert restored["ai_access"] is True
    assert library_id in env["access"].authorised
    assert library_id in [
        row["library_id"] for row in service.list_libraries()["libraries"]]
    with env["store"]._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_library_tombstones WHERE library_id = %s",
            (library_id,),
        ).fetchone() is None

    # 再次删除后清空：库行/文档/原件彻底清理，墓碑保留。
    service.delete_library(library_id, confirm=library_id)
    purged = env["trash"].purge_trash(confirm="1", library_id=library_id)
    assert purged["purged"] == 1 and purged["libraries_removed"] == 1
    assert env["library_store"].get(library_id) is None
    with env["store"]._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_library_tombstones WHERE library_id = %s",
            (library_id,),
        ).fetchone() is not None


def test_library_restore_name_conflict_returns_409(env):
    service = env["libraries"]
    first = service.create_library({"name": "项目"})
    service.delete_library(first["library_id"], confirm=first["library_id"])
    second = service.create_library({"name": "项目"})  # 回收期可建同名新库
    assert second["library_id"] != first["library_id"]

    with pytest.raises(LibraryError) as excinfo:
        service.restore_library(first["library_id"])

    assert excinfo.value.code == "library_name_conflict"
    assert excinfo.value.status == 409
    # 数据仍在最近删除里，不丢。
    assert env["trash"].list_items(library_id=first["library_id"])["count"] == 1
    service.update_library(second["library_id"], {"name": "新项目"})
    restored = service.restore_library(first["library_id"])
    assert restored["restored"] is True


def test_builtin_library_is_protected(env):
    with pytest.raises(LibraryError) as excinfo:
        env["libraries"].delete_library("gallery", confirm="gallery")
    assert excinfo.value.code == "library_builtin_protected"


def test_gallery_ingest_search_trash_restore_and_purge(env):
    gallery = env["gallery"]
    assets = env["assets"]

    item = gallery.ingest_image("gallery", "IMG_0001.png", PNG, "png", note="青岛旅行", tags="海,旅行", width=1280, height=960)
    assert item["modality"] == "image"
    asset_id = item["asset_id"]
    assert asset_id.startswith("ast_")
    assert {tag["name"] for tag in item["tags"]} == {"海", "旅行"}

    hit = gallery.search("gallery", "青岛")
    assert hit["count"] == 1 and hit["items"][0]["match"] == "note"

    # 图库条目不出现在普通资料列表里（与日记同一规则）
    assert env["store"].list_documents() == []

    deleted = gallery.delete_item("gallery", item["doc_id"])
    assert deleted["retention_days"] == 30 and deleted["trash"] is True
    # 原件挪进统一回收目录 data/knowledge_trash/gallery/ 并保留原文件名
    trash_file = env["data_root"] / "knowledge_trash" / "gallery" / "IMG_0001.png"
    assert trash_file.read_bytes() == PNG
    assert assets.find(asset_id) is None
    assert gallery.list_items("gallery")["count"] == 0

    page = gallery.trash("gallery")
    assert [row["doc_id"] for row in page["items"]] == [item["doc_id"]]
    assert page["items"][0]["expires_at"]
    assert page["items"][0]["days_remaining"] >= 0

    restored = gallery.restore("gallery", item["doc_id"])
    assert restored["item"]["deleted_at"] is None
    assert assets.load(asset_id) == (PNG, "png")
    assert not trash_file.exists()
    with env["store"]._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_document_tombstones WHERE doc_id = %s",
            (item["doc_id"],),
        ).fetchone() is None

    gallery.delete_item("gallery", item["doc_id"])
    purged = gallery.purge_trash("gallery", confirm="1")
    assert purged["purged"] == 1 and purged["documents_removed"] == 1
    assert purged["bytes_freed"] == len(PNG)
    assert not trash_file.exists()
    assert assets.find(asset_id) is None
    with pytest.raises(GalleryError):
        gallery.get_item("gallery", item["doc_id"])
    # 清空后保留墓碑：重建索引/目录同步/旧备份对账不得复活。
    with env["store"]._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_document_tombstones WHERE doc_id = %s",
            (item["doc_id"],),
        ).fetchone() is not None
        assert conn.execute(
            "SELECT 1 FROM knowledge_documents WHERE doc_id = %s",
            (item["doc_id"],),
        ).fetchone() is None


def test_document_trash_restore_purge_and_shared_asset_safety(env):
    store = env["store"]
    assets = env["assets"]
    trash = env["trash"]
    service = env["libraries"]

    alpha = service.create_library({"name": "Alpha"})
    beta = service.create_library({"name": "Beta"})
    text = "共享原件用于验证多知识库引用保护。".encode("utf-8")
    first = store.ingest("shared.md", text, library_id=alpha["library_id"])
    second = store.ingest("shared.md", text, library_id=beta["library_id"])
    assert first["status"] == second["status"] == "ready"
    asset_id = first["asset_id"]
    assert second["asset_id"] == asset_id
    assert env["retriever"].reindex()["embedded"] >= 2
    env["retriever"].reindex()

    result = trash.trash_document(first["doc_id"])
    assert result["trash"] is True and result["item_type"] == "document"
    assert result["expires_at"].endswith("Z")

    # 共享资产：别的库仍在用 → 只复制进回收目录，原件留在 assets。
    assert assets.find(asset_id) is not None
    trash_dir = env["data_root"] / "knowledge_trash" / alpha["library_id"]
    assert (trash_dir / "shared.md").read_bytes() == text
    # 读面（列表/详情/检索/索引计数）不再返回回收站里的内容。
    assert first["doc_id"] not in [
        row["doc_id"] for row in store.page_documents(alpha["library_id"])["items"]]
    assert store.get(first["doc_id"]) is None
    assert all(row["doc_id"] != first["doc_id"] for row in store.iter_chunks())
    assert service.index_status(alpha["library_id"])["documents"] == 0
    with store._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_document_tombstones WHERE doc_id = %s",
            (first["doc_id"],),
        ).fetchone() is not None
        assert conn.execute(
            "SELECT count(*) FROM knowledge_chunk_vectors WHERE doc_id = %s",
            (first["doc_id"],),
        ).fetchone()[0] == 0

    page = trash.list_items(library_id=alpha["library_id"])
    assert [row["doc_id"] for row in page["items"]] == [first["doc_id"]]
    assert page["items"][0]["filename"] == "shared.md"
    assert page["items"][0]["days_remaining"] >= 29

    restored = trash.restore_document(first["doc_id"])
    assert restored["restored"] is True
    assert store.get(first["doc_id"]) is not None
    assert first["doc_id"] in [
        row["doc_id"] for row in store.page_documents(alpha["library_id"])["items"]]
    assert not (trash_dir / "shared.md").exists()
    # 恢复流程已按库触发补索引：切片回到检索读面，该文档向量重新存在。
    assert first["doc_id"] in {row["doc_id"] for row in store.iter_chunks()}
    report = env["retriever"].reindex(library_ids=[alpha["library_id"]])
    assert report["chunks"] >= 1 and report["existing"] >= 1

    # 清空：共享资产仍被 Beta 引用 → 原件保留；该文档彻底删除、墓碑保留。
    trash.trash_document(first["doc_id"])
    stats = trash.purge_trash(confirm="1", library_id=alpha["library_id"])
    assert stats["purged"] == 1 and stats["documents_removed"] == 1
    assert assets.find(asset_id) is not None
    assert store.get(second["doc_id"]) is not None
    with store._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_document_tombstones WHERE doc_id = %s",
            (first["doc_id"],),
        ).fetchone() is not None


def test_trash_tombstone_blocks_sync_and_explicit_reupload_restores(env):
    store = env["store"]
    trash = env["trash"]
    lib_id = env["libraries"].create_library({"name": "墓碑库", "type": "text"})["library_id"]

    first = store.ingest("note.txt", "唯一内容用于墓碑测试。".encode(), library_id=lib_id)
    doc_id = first["doc_id"]
    trash.trash_document(doc_id)

    # 自动写入路径（目录同步 / 集合 upsert）查墓碑：命中跳过，不复活。
    from src.knowledge.names import PERMANENT_COLLECTION
    from src.knowledge.pg_collections import PgKnowledgeCollections

    collections = PgKnowledgeCollections(store.dsn, schema=env["schema"])
    collections.add_documents(
        PERMANENT_COLLECTION,
        [f"{doc_id}#0"], ["唯一内容用于墓碑测试。"],
        [{"kb_id": doc_id, "filename": "note.txt", "library_id": lib_id,
          "path": "note.txt", "source": "ingest"}],
    )
    assert store.get(doc_id) is None  # 墓碑拦下自动写入，回收站里的资料不被复活

    # 显式重新上传同一内容 = 用户动作：先恢复回收站条目再按重复上传返回。
    again = store.ingest("note-again.txt", "唯一内容用于墓碑测试。".encode(),
                         library_id=lib_id)
    assert again["status"] == "ready" and again["duplicate"] is True
    assert again["doc_id"] == doc_id
    assert store.get(doc_id) is not None
    assert trash.list_items()["count"] == 0


def test_migrated_legacy_gallery_trash_is_seen_by_gallery_and_restorable(
        postgres_dsn, tmp_path):
    """迁移 018：旧图库 deleted_at 数据进入统一回收站，原图库界面仍能看到并恢复。"""
    import psycopg

    schema = f"a9a_legacy_{uuid.uuid4().hex[:10]}"
    old_asset = "ast_" + "a" * 32
    try:
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            conn.execute(f'SET search_path TO "{schema}"')
            for path in sorted((REPO_ROOT / "migrations").glob("*.sql")):
                if path.name == "018_knowledge_trash.sql":
                    continue
                if path.name in ("005_pgvector.sql", "014_conversation_recall.sql"):
                    conn.execute(f'SET search_path TO "{schema}", public')
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute(f'SET search_path TO "{schema}"')
                conn.execute(
                    "INSERT INTO schema_migrations(version) VALUES (%s)",
                    (path.name,))
            # 旧图库软删除行：文档 status='deleted'、gallery_items.deleted_at 非空。
            conn.execute(
                """
                INSERT INTO knowledge_documents(
                    doc_id, filename, content_type, ext, size, sha256, asset_id,
                    status, library_id, modality
                ) VALUES ('kdoc_old', 'old.png', NULL, 'png', 4, 'sha_old',
                          %s, 'deleted', 'gallery', 'image')
                """,
                (old_asset,),
            )
            conn.execute(
                """
                INSERT INTO knowledge_gallery_items(
                    doc_id, library_id, asset_id, title, deleted_at
                ) VALUES ('kdoc_old', 'gallery', %s, '旧照片',
                          now() - interval '2 days')
                """,
                (old_asset,),
            )
        apply_migrations(postgres_dsn, schema)
        apply_migrations(postgres_dsn, schema)  # 幂等：重复应用零变更
        # 不依赖 schema_migrations 跳过：直接重复执行 018 SQL 两遍仍幂等、无报错。
        migration_sql = (
            REPO_ROOT / "migrations" / "018_knowledge_trash.sql"
        ).read_text(encoding="utf-8")
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            for _ in range(2):
                conn.execute(migration_sql)

        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            rows = conn.execute(
                "SELECT item_type, library_id, doc_id, filename, deleted_at, expires_at "
                "FROM knowledge_trash_items"
            ).fetchall()
            assert len(rows) == 1
            assert rows[0][0] == "gallery" and rows[0][1] == "gallery"
            assert rows[0][2] == "kdoc_old" and rows[0][3] == "old.png"
            assert rows[0][4] is not None and rows[0][5] > rows[0][4]
            legacy = conn.execute(
                "SELECT deleted_at FROM knowledge_gallery_items WHERE doc_id = 'kdoc_old'"
            ).fetchone()
            assert legacy[0] is None  # 旧的软删除标记已清空，统一表是唯一回收来源
            tomb = conn.execute(
                "SELECT reason FROM knowledge_document_tombstones WHERE doc_id = 'kdoc_old'"
            ).fetchone()
            assert tomb is not None

        assets = AssetStore(tmp_path / "legacy-data")
        assets.save(b"\x89PNG\r\n\x1a\nold", "png", asset_id=old_asset)
        store = PGKnowledgeStore(postgres_dsn, schema=schema, asset_store=assets)
        library_store = LibraryStore(postgres_dsn, schema=schema)
        access = _Access()
        trash = TrashService(
            TrashStore(postgres_dsn, schema=schema), asset_store=assets,
            data_root=tmp_path / "legacy-data", library_access=access)
        libraries = LibraryService(
            library_store, library_access=access, plans_provider=lambda: {},
            registry_provider=lambda: {}, pg_library_ids=lambda: [],
            trash_service=trash)
        libraries.ensure_ready()
        gallery = GalleryService(
            GalleryStore(postgres_dsn, schema=schema), libraries,
            asset_store=assets, trash_service=trash)

        # 旧回收条目（无 files 行、原件还在 assets）也算共享资产引用：
        # 另一库文档删除时只复制不搬走，清空另一库也不物理清理该原件。
        shared_id = libraries.create_library({"name": "共享库", "type": "text"})["library_id"]
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            conn.execute(
                """
                INSERT INTO knowledge_documents(
                    doc_id, filename, content_type, ext, size, sha256, asset_id,
                    status, library_id, modality
                ) VALUES ('kdoc_other', 'copy.png', NULL, 'png', 4, 'sha_other',
                          %s, 'ready', %s, 'text')
                """,
                (old_asset, shared_id),
            )
        other_trashed = trash.trash_document("kdoc_other")
        assert other_trashed["library_id"] == shared_id
        assert assets.find(old_asset) is not None
        purged = trash.purge_trash(confirm="1", library_id=shared_id)
        assert purged["purged"] == 1
        assert assets.find(old_asset) is not None

        page = gallery.trash("gallery")
        assert [row["doc_id"] for row in page["items"]] == ["kdoc_old"]
        assert page["items"][0]["filename"] == "old.png"
        data, media_type = gallery.trash_thumbnail("gallery", "kdoc_old")
        assert data == b"\x89PNG\r\n\x1a\nold" and media_type == "image/png"
        restored = gallery.restore("gallery", "kdoc_old")
        assert restored["item"]["doc_id"] == "kdoc_old"
        assert assets.find(old_asset) is not None  # 旧数据原件一直在 assets，不丢
        with pytest.raises(GalleryError):
            gallery.restore("gallery", "kdoc_old")
    finally:
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_album_delete_only_unfiles_items(env):
    gallery = env["gallery"]
    album = gallery.create_album("gallery", {"name": "旅行"})["album"]
    item = gallery.ingest_image("gallery", "IMG_0002.png", PNG + b"2", "png", note="一只猫", album_id=album["album_id"])

    result = gallery.delete_album("gallery", album["album_id"])

    assert result["items_unfiled"] == 1
    assert gallery.get_item("gallery", item["doc_id"])["album_id"] is None


def test_gallery_unfiled_and_ranked_paginated_search(env):
    gallery = env["gallery"]
    album = gallery.create_album("gallery", {"name": "旅行"})["album"]
    base = PNG + b"search-"

    def add(name, marker, *, title, note="", tags="", album_id=None):
        return gallery.ingest_image("gallery", name, base + marker, "png", title=title, note=note, tags=tags, album_id=album_id)

    add("t.png", b"t", title="海")
    add("tag.png", b"tag", title="无题标签", tags="海")
    add("note.png", b"note", title="无题备注", note="海")
    add("海上.png", b"file", title="无题文件")
    add("none.png", b"none", title="无关", note="无关")
    filed = add("filed.png", b"filed", title="海", album_id=album["album_id"])

    first = gallery.search("gallery", "海", limit=2)
    assert first["total"] == 5
    assert [item["match"] for item in first["items"]] == ["title", "title"]
    second = gallery.search(
        "gallery", "海", limit=2, cursor=first["next_cursor"])
    assert [item["match"] for item in second["items"]] == ["tag", "note"]
    third = gallery.search(
        "gallery", "海", limit=2, cursor=second["next_cursor"])
    assert [item["match"] for item in third["items"]] == ["file"]
    assert third["next_cursor"] is None
    seen = [item["doc_id"] for item in first["items"] + second["items"] + third["items"]]
    assert len(seen) == len(set(seen)) == 5
    assert filed["doc_id"] in seen

    unfiled_page = gallery.list_items("gallery", unfiled=True, limit=2)
    unfiled_ids = [item["doc_id"] for item in unfiled_page["items"]]
    cursor = unfiled_page["next_cursor"]
    while cursor:
        page = gallery.list_items("gallery", unfiled=True, limit=2, cursor=cursor)
        unfiled_ids.extend(item["doc_id"] for item in page["items"])
        cursor = page["next_cursor"]
    assert len(unfiled_ids) == len(set(unfiled_ids)) == 5
    assert filed["doc_id"] not in unfiled_ids

    unfiled_hits = gallery.search("gallery", "海", unfiled=True, limit=10)
    assert unfiled_hits["total"] == 4
    assert filed["doc_id"] not in {item["doc_id"] for item in unfiled_hits["items"]}

    with pytest.raises(Exception) as conflict:
        gallery.search("gallery", "海", album_id=album["album_id"], unfiled=True)
    assert getattr(conflict.value, "code", "") == "invalid_filter"

    # 非法游标按第一页降级
    degraded = gallery.search("gallery", "海", limit=2, cursor="bad-cursor")
    assert [item["doc_id"] for item in degraded["items"]] == [
        item["doc_id"] for item in first["items"]]


def test_gallery_same_rank_cursor_order_and_match_field(env):
    """同分（rank=1 标题命中）跨页：created_at DESC, doc_id DESC 且不重不漏。"""
    gallery = env["gallery"]
    base = PNG + b"same-rank-"
    items = []
    for index in range(5):
        item = gallery.ingest_image("gallery", f"same{index}.png", base + str(index).encode(), "png", note="默认画面", title=f"共同{index}")
        items.append(item)
    stamps = {
        0: "2026-12-12T00:00:00+00:00",
        1: "2026-12-12T00:00:00+00:00",
        2: "2026-12-13T00:00:00+00:00",
        3: "2026-12-12T00:00:00+00:00",
        4: "2026-12-11T00:00:00+00:00",
    }
    import psycopg

    with psycopg.connect(gallery._store.dsn) as conn:
        conn.execute(f'SET search_path TO "{env["schema"]}"')
        for index, item in enumerate(items):
            conn.execute(
                "UPDATE knowledge_gallery_items SET created_at = %s WHERE doc_id = %s",
                (stamps[index], item["doc_id"]),
            )
    expected = sorted(
        ((stamps[index], item["doc_id"]) for index, item in enumerate(items)),
        reverse=True,
    )
    expected_ids = [doc_id for _stamp, doc_id in expected]

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        page = gallery.search("gallery", "共同", limit=1, cursor=cursor)
        assert page["total"] == 5
        assert page["count"] == 1
        assert page["items"][0]["match"] == "title"
        seen.extend(item["doc_id"] for item in page["items"])
        cursor = page["next_cursor"]
        pages += 1
        if cursor is None:
            break
        assert pages <= 6

    assert pages == 5
    assert seen == expected_ids
    assert len(set(seen)) == 5

    # base64 可解码但时间/rank 非法的游标都降级第一页
    from src.common.cursor import encode_cursor

    bad_time = encode_cursor("not-a-timestamp", "1:kdoc_x")
    bad_rank = encode_cursor("2026-12-12T00:00:00+00:00", "7:kdoc_x")
    bad_rank_six = encode_cursor("2026-12-12T00:00:00+00:00", "6:kdoc_x")
    first_page = gallery.search("gallery", "共同", limit=1)
    for cursor_value in (bad_time, bad_rank, bad_rank_six, "bad-cursor"):
        degraded = gallery.search("gallery", "共同", limit=1, cursor=cursor_value)
        assert [item["doc_id"] for item in degraded["items"]] == [
            item["doc_id"] for item in first_page["items"]]


def test_gallery_search_escapes_like_wildcards(env):
    gallery = env["gallery"]
    base = PNG + b"escape-"

    def add(name, marker, title, note=""):
        return gallery.ingest_image("gallery", name, base + marker, "png", title=title, note=note)

    pct = add("pct.png", b"pct", "折扣50%", "含百分号")
    under = add("under.png", b"under", "IMG_2024")
    add("underx.png", b"underx", "IMGx2024")
    slash = add("slash.png", b"slash", "a\\b")
    bang = add("bang.png", b"bang", "wow!")
    add("plain.png", b"plain", "普通图片")

    pct_hits = gallery.search("gallery", "%")
    assert pct_hits["total"] == 1
    assert [i["doc_id"] for i in pct_hits["items"]] == [pct["doc_id"]]
    assert pct_hits["items"][0]["match"] == "title"

    under_hits = gallery.search("gallery", "_")
    assert under_hits["total"] == 1
    assert [i["doc_id"] for i in under_hits["items"]] == [under["doc_id"]]
    exact = gallery.search("gallery", "IMG_2024")
    assert [i["doc_id"] for i in exact["items"]] == [under["doc_id"]]

    slash_hits = gallery.search("gallery", "\\")
    assert [i["doc_id"] for i in slash_hits["items"]] == [slash["doc_id"]]
    bang_hits = gallery.search("gallery", "!")
    assert [i["doc_id"] for i in bang_hits["items"]] == [bang["doc_id"]]

    # 列表 q 与搜索共用同一转义
    list_pct = gallery.list_items("gallery", query="%")
    assert [i["doc_id"] for i in list_pct["items"]] == [pct["doc_id"]]


def test_gallery_max_limit_pagination_and_bad_timestamp_cursor(env):
    gallery = env["gallery"]
    import psycopg

    with psycopg.connect(gallery._store.dsn) as conn:
        conn.execute(f'SET search_path TO "{env["schema"]}"')
        conn.execute(
            """
            INSERT INTO knowledge_documents(
                doc_id, filename, ext, size, sha256, asset_id, status,
                library_id, modality
            )
            SELECT 'kdoc_many_' || lpad(i::text, 3, '0'),
                   'f' || i || '.png', 'png', 1, md5('sha' || i),
                   'ast_' || md5('ast' || i), 'ready', 'gallery', 'image'
            FROM generate_series(1, 205) AS i
            """
        )
        conn.execute(
            """
            INSERT INTO knowledge_gallery_items(
                doc_id, library_id, asset_id, title, note
            )
            SELECT doc_id, 'gallery', asset_id,
                   '海' || substring(doc_id from 11), ''
            FROM knowledge_documents WHERE doc_id LIKE 'kdoc_many_%'
            """
        )

    first = gallery.list_items("gallery", limit=200)
    assert first["count"] == 200 and first["next_cursor"]
    second = gallery.list_items("gallery", limit=200, cursor=first["next_cursor"])
    assert second["count"] == 5 and second["next_cursor"] is None
    seen_list = [item["doc_id"] for item in first["items"] + second["items"]]
    assert len(seen_list) == len(set(seen_list)) == 205

    s1 = gallery.search("gallery", "海", limit=100)
    assert s1["count"] == 100 and s1["total"] == 205 and s1["next_cursor"]
    s2 = gallery.search("gallery", "海", limit=100, cursor=s1["next_cursor"])
    assert s2["count"] == 100 and s2["next_cursor"]
    s3 = gallery.search("gallery", "海", limit=100, cursor=s2["next_cursor"])
    assert s3["count"] == 5 and s3["next_cursor"] is None
    seen_search = [
        item["doc_id"] for page in (s1, s2, s3) for item in page["items"]]
    assert len(seen_search) == len(set(seen_search)) == 205
    assert all(item["match"] == "title" for page in (s1, s2, s3)
               for item in page["items"])

    from src.common.cursor import encode_cursor

    bad_time = encode_cursor("not-a-timestamp", "1:kdoc_x")
    assert bad_time
    first_list = gallery.list_items("gallery", limit=2)
    degraded_list = gallery.list_items("gallery", limit=2, cursor=bad_time)
    assert [i["doc_id"] for i in degraded_list["items"]] == [
        i["doc_id"] for i in first_list["items"]]
    first_search = gallery.search("gallery", "海", limit=2)
    degraded_search = gallery.search("gallery", "海", limit=2, cursor=bad_time)
    assert [i["doc_id"] for i in degraded_search["items"]] == [
        i["doc_id"] for i in first_search["items"]]

    # Python 接受、PostgreSQL timestamptz 原本不认的格式先归一化再进 SQL，不触发 503
    for raw_ts in ("2026-W01-1", "20261221T000000", "2026-12-21T00:00:00,5"):
        list_cursor = encode_cursor(raw_ts, "kdoc_x")
        search_cursor = encode_cursor(raw_ts, "1:kdoc_x")
        assert isinstance(
            gallery.list_items("gallery", limit=2, cursor=list_cursor)["items"], list)
        assert isinstance(
            gallery.search("gallery", "海", limit=2, cursor=search_cursor)["items"], list)


def test_rebuild_only_touches_its_own_library(env):
    service = env["libraries"]
    store = env["store"]
    notes = service.create_library({"name": "笔记", "type": "text"})
    other = service.create_library({"name": "其它", "type": "text"})
    store.ingest("笔记.txt", "笔记正文".encode(), library_id=notes["library_id"])
    store.ingest("其它.txt", "其它正文".encode(), library_id=other["library_id"])
    env["retriever"].reindex()  # 先把两库都嵌上

    before = service.index_status(other["library_id"])
    job = service.run_job(service.rebuild(notes["library_id"], "full"))
    after = service.index_status(other["library_id"])

    assert job["state"] == "ready"
    assert after["vectors"] == before["vectors"]
    assert service.index_status(notes["library_id"])["state"] == "ready"


def test_library_trash_restore_with_documents_files_and_purge(env):
    """真实 PG + 文件：整库删除/恢复/清空（原件进回收目录、恢复挪回、清空释放）。"""
    service = env["libraries"]
    store = env["store"]
    assets = env["assets"]
    trash = env["trash"]
    access = env["access"]

    created = service.create_library({"name": "资料库"})
    lib_id = created["library_id"]
    access.set_access(lib_id, True)
    first_text = "资料库第一份正文内容。".encode("utf-8")
    second_text = "资料库第二份正文内容。".encode("utf-8")
    first = store.ingest("a.md", first_text, library_id=lib_id)
    second = store.ingest("b.md", second_text, library_id=lib_id)
    assert first["status"] == second["status"] == "ready"
    asset_ids = [first["asset_id"], second["asset_id"]]
    trash_dir = env["data_root"] / "knowledge_trash" / lib_id

    deleted = service.delete_library(lib_id, confirm=lib_id)

    assert deleted["mode"] == "trash" and deleted["restorable"] is True
    assert deleted["document_count"] == 2 and deleted["item_type"] == "library"
    assert sorted(path.name for path in trash_dir.iterdir()) == ["a.md", "b.md"]
    assert (trash_dir / "a.md").read_bytes() == first_text
    assert (trash_dir / "b.md").read_bytes() == second_text
    for asset_id in asset_ids:
        assert assets.find(asset_id) is None
    assert store.get(first["doc_id"]) is None
    assert store.list_documents(lib_id) == []
    assert env["library_store"].get(lib_id)["status"] == "archived"
    assert lib_id not in access.authorised
    page = trash.list_items(library_id=lib_id)
    assert page["count"] == 1 and page["items"][0]["item_type"] == "library"
    assert page["items"][0]["document_count"] == 2

    restored = service.restore_library(lib_id)

    assert restored["restored"] is True and restored["ai_access"] is True
    assert restored["documents_restored"] == 2
    assert lib_id in access.authorised
    assert not trash_dir.exists() or not any(trash_dir.iterdir())
    for asset_id in asset_ids:
        assert assets.find(asset_id) is not None
    assert store.get(first["doc_id"]) is not None
    assert {row["doc_id"] for row in store.list_documents(lib_id)} == {
        first["doc_id"], second["doc_id"]}

    # 再次删除并清空：库行、文档/切片/向量与回收原件都清理，墓碑保留。
    service.delete_library(lib_id, confirm=lib_id)
    purged = trash.purge_trash(confirm="1", library_id=lib_id)

    assert purged["purged"] == 1 and purged["libraries_removed"] == 1
    assert purged["documents_removed"] == 2 and purged["files_removed"] == 2
    assert purged["bytes_freed"] == len(first_text) + len(second_text)
    assert purged["cleanup_failed"] == 0
    assert env["library_store"].get(lib_id) is None
    for doc_id in (first["doc_id"], second["doc_id"]):
        assert store.get(doc_id) is None
    for asset_id in asset_ids:
        assert assets.find(asset_id) is None
    assert not trash_dir.exists() or not any(trash_dir.iterdir())
    with store._connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM knowledge_documents WHERE library_id = %s",
            (lib_id,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT 1 FROM knowledge_library_tombstones WHERE library_id = %s",
            (lib_id,),
        ).fetchone() is not None
        assert conn.execute(
            "SELECT count(*) FROM knowledge_document_tombstones WHERE library_id = %s",
            (lib_id,),
        ).fetchone()[0] == 2


def test_library_trash_absorbs_pretrashed_document_without_duplicate_files(env):
    """整库回收吸收库内已在回收站的单文档条目：文件清单不重复、恢复时原件都回来。"""
    service = env["libraries"]
    store = env["store"]
    assets = env["assets"]
    trash = env["trash"]

    created = service.create_library({"name": "先删一份"})
    lib_id = created["library_id"]
    first = store.ingest("one.md", "第一份先删的正文。".encode(), library_id=lib_id)
    second = store.ingest("two.md", "第二份后删的正文。".encode(), library_id=lib_id)
    trash.trash_document(first["doc_id"])

    service.delete_library(lib_id, confirm=lib_id)

    page = trash.list_items(library_id=lib_id)
    assert page["count"] == 1 and page["items"][0]["item_type"] == "library"
    files = trash._store.trash_files(page["items"][0]["trash_id"])
    assert sorted(row["trash_path"] for row in files) == ["one.md", "two.md"]
    assert len(files) == 2  # 不因事务外快照重复记录同一原件
    restored = service.restore_library(lib_id)
    assert restored["restored"] is True
    assert store.get(first["doc_id"]) is not None
    assert store.get(second["doc_id"]) is not None
    assert assets.find(first["asset_id"]) is not None
    assert assets.find(second["asset_id"]) is not None


def test_library_trash_pretrashed_shared_asset_not_recopied(env):
    """共享资产预删文档整库回收：只保留一条 files 行，不重复复制 orig (2).md。"""
    service = env["libraries"]
    store = env["store"]
    assets = env["assets"]
    trash = env["trash"]

    lib_id = service.create_library({"name": "共享库"})["library_id"]
    other_id = service.create_library({"name": "外部库"})["library_id"]
    text = "共享资产预删测试正文。".encode("utf-8")
    pre = store.ingest("orig.md", text, library_id=lib_id)
    external = store.ingest("orig.md", text, library_id=other_id)
    fresh = store.ingest("fresh.md", b"fresh body", library_id=lib_id)
    assert pre["asset_id"] == external["asset_id"]

    trash.trash_document(pre["doc_id"])
    trash_dir = env["data_root"] / "knowledge_trash" / lib_id
    assert sorted(path.name for path in trash_dir.iterdir()) == ["orig.md"]
    assert assets.find(pre["asset_id"]) is not None

    service.delete_library(lib_id, confirm=lib_id)

    page = trash.list_items(library_id=lib_id)
    assert page["count"] == 1 and page["items"][0]["item_type"] == "library"
    files = trash._store.trash_files(page["items"][0]["trash_id"])
    assert sorted(row["trash_path"] for row in files) == ["fresh.md", "orig.md"]
    assert len(files) == 2
    assert not (trash_dir / "orig (2).md").exists()
    assert assets.find(pre["asset_id"]) is not None

    restored = service.restore_library(lib_id)
    assert restored["restored"] is True
    assert store.get(pre["doc_id"]) is not None
    assert store.get(fresh["doc_id"]) is not None
    assert assets.find(pre["asset_id"]) is not None
    assert assets.find(fresh["asset_id"]) is not None
    assert assets.find(external["asset_id"]) is not None


def test_trash_library_transaction_merges_existing_items_without_service_snapshot(env):
    """事务内吸收并发/已存在的单文档回收条目与状态（模拟调用方快照过期）。"""
    service = env["libraries"]
    store = env["store"]
    trash = env["trash"]

    created = service.create_library({"name": "事务库"})
    lib_id = created["library_id"]
    first = store.ingest("old.md", "事务内合并第一份。".encode(), library_id=lib_id)
    second = store.ingest("new.md", "事务内合并第二份。".encode(), library_id=lib_id)
    trash.trash_document(first["doc_id"])
    now = datetime.now(timezone.utc)

    # 调用方（模拟事务外快照过期的服务）只带第二份的状态与空文件清单，
    # 事务内必须合并已存在的第一份条目、文件行与原始状态。
    TrashStore(store.dsn, schema=env["schema"]).trash_library(
        lib_id, trash_id="tr_tx_merge", filename="事务库", size=0,
        deleted_at=now, expires_at=now + timedelta(days=30),
        metadata={"library_name": "事务库",
                  "doc_statuses": {second["doc_id"]: "ready"}},
        files=[],
    )

    page = trash.list_items(library_id=lib_id)
    assert page["count"] == 1 and page["items"][0]["trash_id"] == "tr_tx_merge"
    files = trash._store.trash_files("tr_tx_merge")
    assert [row["doc_id"] for row in files] == [first["doc_id"]]
    assert files[0]["trash_path"] == "old.md"
    item_meta = trash._store.trash_item("tr_tx_merge")["metadata"]
    assert item_meta["doc_statuses"] == {
        first["doc_id"]: "ready", second["doc_id"]: "ready"}
    assert item_meta["document_count"] == 2
    assert store.get(first["doc_id"]) is None
    assert store.get(second["doc_id"]) is None


def test_library_trash_restore_purge_emit_lifecycle_events_once_in_order(env):
    """真实 PG + TrashService：整库回收/恢复/清空的生命周期事件与顺序（无重复）。"""
    service = env["libraries"]
    store = env["store"]
    trash = env["trash"]
    sink = env["event_sink"]

    created = service.create_library({"name": "事件库", "description": "事件说明"})
    lib_id = created["library_id"]
    doc = store.ingest("a.md", "事件库正文内容。".encode(), library_id=lib_id)
    assert doc["status"] == "ready"

    sink.events.clear()
    service.delete_library(lib_id, confirm=lib_id)
    assert sink.types() == [
        "knowledge_document_removed", "knowledge_library_deleted"]
    removed, deleted = sink.events[-2], sink.events[-1]
    assert removed.payload["library_id"] == lib_id
    assert removed.payload["doc_id"] == doc["doc_id"]
    assert removed.payload["reason"] == "library_trashed"
    assert deleted.payload == {
        "library_id": lib_id, "mode": "trash", "documents_removed": 1}

    sink.events.clear()
    service.restore_library(lib_id)
    assert sink.types() == [
        "knowledge_document_added", "knowledge_library_created"]
    added, restored = sink.events[-2], sink.events[-1]
    assert added.payload["library_id"] == lib_id
    assert added.payload["doc_id"] == doc["doc_id"]
    assert added.payload["sha256"] == doc["sha256"]
    assert added.payload["modality"] == "text"
    assert added.payload["source"] == "upload"
    assert added.payload["filename"] == "a.md"
    assert added.payload["asset_id"] == doc["asset_id"]
    assert added.payload["restored"] is True
    assert restored.payload["library_id"] == lib_id
    assert restored.payload["name"] == "事件库"
    assert restored.payload["type"] == "text"
    assert restored.payload["description"] == "事件说明"
    assert restored.payload["builtin"] is None
    assert restored.payload["restored"] is True

    service.delete_library(lib_id, confirm=lib_id)
    sink.events.clear()
    stats = trash.purge_trash(confirm="1", library_id=lib_id)
    assert stats["purged"] == 1
    assert sink.types() == [
        "knowledge_document_removed", "knowledge_library_deleted"]
    removed, terminal = sink.events[-2], sink.events[-1]
    assert removed.payload["library_id"] == lib_id
    assert removed.payload["doc_id"] == doc["doc_id"]
    assert removed.payload["reason"] == "trash_purged"
    assert removed.payload["asset_disposition"] in ("purged", "none")
    assert terminal.payload == {
        "library_id": lib_id, "mode": "hard", "documents_removed": 1}


def test_unified_document_trash_restore_purge_events_with_real_pg(env):
    """真实 PG + 统一回收站：资料移入/恢复/永久清空事件交给 TrashService 落账。"""
    store = env["store"]
    trash = env["trash"]
    sink = env["event_sink"]
    lib_id = env["libraries"].create_library({"name": "事件库二", "type": "text"})["library_id"]
    doc = store.ingest("note.md", "统一回收站事件正文。".encode(),
                       library_id=lib_id)
    assert doc["status"] == "ready"

    sink.events.clear()
    trash.trash_document(doc["doc_id"])
    assert sink.types() == ["knowledge_document_removed"]
    removed = sink.events[-1].payload
    assert removed == {
        "library_id": lib_id, "doc_id": doc["doc_id"],
        "reason": "document_trashed", "asset_disposition": "trashed",
    }

    sink.events.clear()
    trash.restore_document(doc["doc_id"])
    assert sink.types() == ["knowledge_document_added"]
    added = sink.events[-1].payload
    assert added["library_id"] == lib_id
    assert added["doc_id"] == doc["doc_id"]
    assert added["filename"] == "note.md"
    assert added["source"] == "upload"
    assert added["modality"] == "text"
    assert added["restored"] is True

    trash.trash_document(doc["doc_id"])
    sink.events.clear()
    trash.purge_trash(confirm="1", library_id=lib_id)
    assert sink.types() == ["knowledge_document_removed"]
    purged = sink.events[-1].payload
    assert purged["doc_id"] == doc["doc_id"]
    assert purged["reason"] == "trash_purged"
    assert purged["asset_disposition"] in ("purged", "none")


def test_gallery_trash_restore_purge_emit_lifecycle_events_once(env):
    """真实 PG + 图库包装器：统一回收站事件只由 TrashService 落账一次。"""
    gallery = env["gallery"]
    sink = env["event_sink"]
    item = gallery.ingest_image("gallery", "pics/cat.png", PNG, "png", note="一只猫", title="猫")

    sink.events.clear()
    gallery.delete_item("gallery", item["doc_id"])
    assert sink.types() == ["knowledge_document_removed"]
    removed = sink.events[-1].payload
    assert removed == {
        "library_id": "gallery", "doc_id": item["doc_id"],
        "reason": "gallery_trashed", "asset_disposition": "trashed",
    }

    sink.events.clear()
    gallery.restore("gallery", item["doc_id"])
    assert sink.types() == ["knowledge_document_added"]
    added = sink.events[-1].payload
    assert added["library_id"] == "gallery"
    assert added["doc_id"] == item["doc_id"]
    assert added["modality"] == "image"
    assert added["source"] == "gallery"
    assert added["filename"] == "cat.png"
    assert added["asset_id"] == item["asset_id"]
    assert added["restored"] is True

    gallery.delete_item("gallery", item["doc_id"])
    sink.events.clear()
    gallery.purge_trash("gallery", confirm="1")
    assert sink.types() == ["knowledge_document_removed"]
    purged = sink.events[-1].payload
    assert purged["library_id"] == "gallery"
    assert purged["doc_id"] == item["doc_id"]
    assert purged["reason"] == "trash_purged"
    assert purged["asset_disposition"] in ("purged", "none")


def test_gallery_note_vectors_metadata_and_chunking_in_pg(env):
    """真实 PG：向量由备注文字算出且带归属元数据；空备注 0 向量；改备注换向量；长备注不拆成多张图。"""
    import psycopg

    gallery = env["gallery"]
    dsn = env["store"].dsn
    schema = env["schema"]

    # 1) 无备注：原件与条目入库，但正文为空、0 切片、0 向量，可按标题搜到
    empty_item = gallery.ingest_image(
        "gallery", "plain.png", PNG + b"plain", "png", note="", title="无名照")
    assert "caption_preview" not in empty_item and "caption_pending" not in empty_item
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                "SELECT count(*) FROM knowledge_chunk_vectors WHERE doc_id = %s",
                (empty_item["doc_id"],))
            assert cur.fetchone()[0] == 0
    assert gallery.search("gallery", "无名照")["count"] == 1

    # 2) 有备注：向量表 text 就是备注文字，metadata 带 doc_id/asset_id
    item = gallery.ingest_image(
        "gallery", "aurora.png", PNG + b"aurora", "png", note="绿色极光在雪原上空", title="极光")
    doc_id = item["doc_id"]
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                "SELECT text, metadata FROM knowledge_chunk_vectors WHERE doc_id = %s",
                (doc_id,))
            rows = cur.fetchall()
    assert rows and all(row[0] == "绿色极光在雪原上空" for row in rows)
    assert all(row[1].get("asset_id") == item["asset_id"] for row in rows)
    assert all(row[1].get("doc_id") == doc_id for row in rows)

    # 3) 改备注：版本变 2，旧备注向量全部清除，只剩新版本向量
    updated = gallery.update_item("gallery", doc_id, {"note": "粉色晚霞下的海岸"})
    assert updated["note"] == "粉色晚霞下的海岸"
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                "SELECT DISTINCT version, text FROM knowledge_chunk_vectors WHERE doc_id = %s",
                (doc_id,))
            vrows = cur.fetchall()
    assert vrows == [(2, "粉色晚霞下的海岸")]
    assert gallery.search("gallery", "雪原上空")["count"] == 0  # 旧备注里的词不再命中备注
    title_only = gallery.search("gallery", "极光")  # 标题仍叫极光，应命中 title 而非旧备注
    assert all(row["match"] == "title" for row in title_only["items"])
    assert gallery.search("gallery", "晚霞")["items"][0]["match"] == "note"

    # 4) 很长的备注（超 embedding 单次友好长度）：多条向量共享同一个 doc_id / asset_id
    long_note = "这是一段关于家庭聚会的详细记录。" * 160 + "\n\n结尾关键词：老槐树合影"
    long_item = gallery.ingest_image(
        "gallery", "long_family.png", PNG + b"longfam", "png", note=long_note, title="聚会")
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                "SELECT seq, text, metadata FROM knowledge_chunk_vectors WHERE doc_id = %s ORDER BY seq",
                (long_item["doc_id"],))
            lrows = cur.fetchall()
            cur.execute(
                "SELECT count(*) FROM knowledge_gallery_items WHERE asset_id = %s",
                (long_item["asset_id"],))
            assert cur.fetchone()[0] == 1  # 图库主表只有一张图，不会因切块变多张
    assert len(lrows) > 1
    assert all(len(r[1]) <= 1200 for r in lrows)
    assert all(r[2].get("doc_id") == long_item["doc_id"] for r in lrows)
    assert all(r[2].get("asset_id") == long_item["asset_id"] for r in lrows)
    # 语义检索命中后仍定位回同一个 doc_id
    hits = env["retriever"].retrieve("老槐树合影", k=5, library_ids=["gallery"])
    hit_docs = {getattr(h, "metadata", {}).get("doc_id") for h in hits}
    assert long_item["doc_id"] in hit_docs


def test_gallery_set_note_and_ai_scope_sql_in_pg(env):
    """真实 PG 下验证 set_note 行锁 SQL、AI 列表跨库/过滤 SQL 与库授权约束可用。"""
    gallery = env["gallery"]
    a = gallery.ingest_image("gallery", "a.png", PNG + b"sa", "png", note="", title="空备注图")
    b = gallery.ingest_image("gallery", "b.png", PNG + b"sb", "png", note="已有备注", title="有备注图")

    # 未授权库：列表显式指定拒绝、写备注拒绝
    with pytest.raises(GalleryError) as exc:
        gallery.list_for_ai(authorised_ids=set(), library_id="gallery")
    assert exc.value.code == "forbidden"
    with pytest.raises(GalleryError) as exc2:
        gallery.resolve_note_target_for_ai(authorised_ids=set(), doc_id=a["doc_id"])
    assert exc2.value.code == "forbidden"

    # 已授权：has_note=False 找出无备注图（没有任何向量也能列出）
    page = gallery.list_for_ai(authorised_ids={"gallery"}, has_note=False)
    assert page["total"] == 1 and page["items"][0]["doc_id"] == a["doc_id"]

    target = gallery.resolve_note_target_for_ai(
        authorised_ids={"gallery"}, asset_id=a["asset_id"])
    assert target["doc_id"] == a["doc_id"]
    item, wrote = gallery.set_note(
        "gallery", target["doc_id"], "AI 写的备注", only_if_empty=True)
    assert wrote is True and item["note"] == "AI 写的备注"
    item, wrote = gallery.set_note(
        "gallery", target["doc_id"], "别覆盖", only_if_empty=True)
    assert wrote is False and item["note"] == "AI 写的备注"
    item, wrote = gallery.set_note(
        "gallery", target["doc_id"], "追加一句", mode="append")
    assert wrote is True and item["note"] == "AI 写的备注\n\n追加一句"

    noted = gallery.list_for_ai(authorised_ids={"gallery"}, has_note=True)
    assert {i["doc_id"] for i in noted["items"]} == {a["doc_id"], b["doc_id"]}

    # 只存在于资产库、不在图库的 asset_id 定位：拒绝且不新建图库条目
    with pytest.raises(GalleryError) as exc3:
        gallery.resolve_note_target_for_ai(
            authorised_ids={"gallery"}, asset_id="ast_not_in_gallery")
    assert exc3.value.code == "item_not_found"


def test_migration_023_and_reconcile_note_index_in_pg(env):
    """真实 PG：023 SQL（含真实警告标记剥离）+ 启动对齐把旧描述归一到备注且幂等，重放机制只跑一次。"""
    import psycopg

    from src.common.guardmark import _GUARD_WARNING_MARK
    from src.storage.pg_event_store import _DATA_MIGRATIONS, replay_data_migrations

    assert "023_gallery_note_body.sql" in _DATA_MIGRATIONS

    gallery = env["gallery"]
    dsn = env["store"].dsn
    schema = env["schema"]

    # 造 4 种旧数据状态：已有手写备注 / 备注空有旧描述 / 备注空只有占位词 / 带警告行旧描述
    keep = gallery.ingest_image("gallery", "keep.png", PNG + b"k1", "png", note="我的手写备注")
    fill = gallery.ingest_image("gallery", "fill.png", PNG + b"k2", "png", note="占位")
    empty = gallery.ingest_image("gallery", "empty.png", PNG + b"k3", "png", note="占位")
    marked = gallery.ingest_image("gallery", "mark.png", PNG + b"k4", "png", note="占位")

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        for doc_id, old_text, new_note in (
            (keep["doc_id"], "旧描述：猫在桌上", "我的手写备注"),
            (fill["doc_id"], "旧描述：雪山日出", ""),
            (empty["doc_id"], "（图片）", ""),
            (marked["doc_id"], f"{_GUARD_WARNING_MARK}\n带警告的旧描述：海边灯塔", ""),
        ):
            conn.execute(
                "UPDATE knowledge_gallery_items SET note = %s WHERE doc_id = %s",
                (new_note, doc_id))
            conn.execute(
                "UPDATE knowledge_document_versions SET text = %s WHERE doc_id = %s AND version = 1",
                (old_text, doc_id))

    # 模拟恢复不含 023 的旧备份：replay_data_migrations 第一次执行 023，第二次按记录跳过
    prior = {name for name in _DATA_MIGRATIONS if name != "023_gallery_note_body.sql"}
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        replayed = replay_data_migrations(conn, applied_versions=prior)
        assert "023_gallery_note_body.sql" in replayed
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        again = replay_data_migrations(
            conn, applied_versions=prior | {"023_gallery_note_body.sql"})
        assert again == []

    report = gallery.reconcile_note_index()
    assert report["failed"] == 0 and report["rebuilt"] >= 2

    assert gallery.get_item("gallery", keep["doc_id"])["note"] == "我的手写备注"
    assert gallery.get_item("gallery", fill["doc_id"])["note"] == "旧描述：雪山日出"
    assert gallery.get_item("gallery", empty["doc_id"])["note"] == ""
    assert gallery.get_item("gallery", marked["doc_id"])["note"] == "带警告的旧描述：海边灯塔"

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        for doc_id in (keep["doc_id"], fill["doc_id"], empty["doc_id"], marked["doc_id"]):
            note = conn.execute(
                "SELECT note FROM knowledge_gallery_items WHERE doc_id = %s",
                (doc_id,)).fetchone()[0]
            latest_text = conn.execute(
                "SELECT text FROM knowledge_document_versions v WHERE doc_id = %s "
                "ORDER BY version DESC LIMIT 1", (doc_id,)).fetchone()[0]
            assert latest_text == note
        vec_texts = [
            r[0] for r in conn.execute(
                "SELECT text FROM knowledge_chunk_vectors WHERE doc_id = %s",
                (empty["doc_id"],)).fetchall()
        ]
        assert vec_texts == []
        keep_texts = [
            r[0] for r in conn.execute(
                "SELECT text FROM knowledge_chunk_vectors WHERE doc_id = %s",
                (keep["doc_id"],)).fetchall()
        ]
        assert keep_texts and all("猫在桌上" not in t for t in keep_texts)

    # 幂等：再跑一次对齐不新增版本、不改数据
    with psycopg.connect(dsn) as conn:
        max_ver_before = conn.execute(
            f'SELECT max(version) FROM "{schema}".knowledge_document_versions').fetchone()[0]
    second = gallery.reconcile_note_index()
    assert second["rebuilt"] == 0
    with psycopg.connect(dsn) as conn:
        max_ver_after = conn.execute(
            f'SELECT max(version) FROM "{schema}".knowledge_document_versions').fetchone()[0]
    assert max_ver_after == max_ver_before


def test_gallery_reupload_after_trash_auto_restores_like_documents(env):
    """与普通资料一致：图库照片删进最近删除后重传同一文件，自动恢复并保留原元数据，不另建副本。"""
    import psycopg

    gallery = env["gallery"]
    trash = env["trash"]
    assets = env["assets"]
    dsn = env["store"].dsn
    schema = env["schema"]
    raw = PNG + b"reupload-restore-real-pg"

    album_id = gallery.create_album("gallery", {"name": "重传恢复相册"})["album"]["album_id"]
    first = gallery.ingest_image("gallery", "sunset.png", raw, "png", title="夕阳", note="夏季度假", album_id=album_id, tags=["海边"])
    assert first["duplicate"] is False
    doc_id = first["doc_id"]

    gallery.delete_item("gallery", doc_id)
    assert gallery.list_items("gallery")["count"] == 0
    assert trash.list_items(library_id="gallery")["count"] == 1

    # 重传同一内容（换文件名、带新表单值）：自动恢复回图库，保留原相册/备注/标签/描述
    again = gallery.ingest_image("gallery", "renamed.png", raw, "png", note="新备注", tags=["别的"])
    assert again["duplicate"] is True
    assert again["doc_id"] == doc_id
    assert again["album_id"] == album_id
    assert again["note"] == "夏季度假"
    assert "海边" in [t["name"] for t in again["tags"]]
    assert "别的" not in [t["name"] for t in again["tags"]]
    assert gallery.list_items("gallery")["count"] == 1
    assert trash.list_items(library_id="gallery")["count"] == 0
    assert assets.load(again["asset_id"])[0] == raw

    # 墓碑已清、向量补嵌触发后切片仍在可检索读面
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                "SELECT count(*) FROM knowledge_document_tombstones WHERE doc_id = %s",
                (doc_id,))
            assert cur.fetchone()[0] == 0
    assert doc_id in {row["doc_id"] for row in env["store"].iter_chunks()}

    # 已在正常图库时再传 → 明确 409 item_exists
    with pytest.raises(GalleryError) as excinfo:
        gallery.ingest_image("gallery", "sunset.png", raw, "png", note="海边的夕阳")
    assert excinfo.value.code == "item_exists" and excinfo.value.status == 409

    # 再次删进回收站且已过期：重传不报错，按新内容正常入库
    gallery.delete_item("gallery", doc_id)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                "UPDATE knowledge_trash_items SET expires_at = now() - interval '1 day' "
                "WHERE doc_id = %s", (doc_id,))
    fresh = gallery.ingest_image("gallery", "sunset.png", raw, "png", note="海边的夕阳")
    assert fresh["duplicate"] is False
    assert fresh["doc_id"] == doc_id
    assert gallery.list_items("gallery")["count"] == 1
    assert trash.list_items(library_id="gallery")["count"] == 0
