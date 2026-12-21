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
    trash = TrashService(
        TrashStore(postgres_dsn, schema=schema),
        asset_store=assets, data_root=data_root, retention_days=30,
        library_access=access,
        reindex=lambda library_id: retriever.reindex(library_ids=[library_id]),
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
    )
    libraries.ensure_ready()
    gallery = GalleryService(
        GalleryStore(postgres_dsn, schema=schema),
        libraries,
        asset_store=assets,
        reindex=lambda library_id: retriever.reindex(library_ids=[library_id]),
        trash_service=trash,
    )
    return {
        "store": store, "libraries": libraries, "gallery": gallery,
        "vector_store": vector_store, "retriever": retriever,
        "library_store": library_store, "schema": schema,
        "trash": trash, "assets": assets, "access": access,
        "data_root": data_root, "tmp_path": tmp_path,
    }


class _Access:
    """授权面替身：与真实实现的「未授权 = 空集」语义一致（只记录写入）。"""

    def __init__(self) -> None:
        self.authorised: set[str] = {"default"}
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
    assert set(rows) >= {"default", "diary", "gallery", "legacy_lib"}
    assert rows["gallery"]["type"] == "image"
    assert rows["gallery"]["builtin"] == "gallery"
    assert rows["diary"]["source_kind"] == "diary"
    assert rows["legacy_lib"]["name"] == "legacy_lib"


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

    item = gallery.ingest_image(
        "gallery", "IMG_0001.png", PNG, "png", "海边日落，橙色天空",
        note="青岛旅行", tags="海,旅行", width=1280, height=960,
    )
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

    first = store.ingest("note.txt", "唯一内容用于墓碑测试。".encode(), library_id="default")
    doc_id = first["doc_id"]
    trash.trash_document(doc_id)

    # 自动写入路径（目录同步 / 集合 upsert）查墓碑：命中跳过，不复活。
    from src.knowledge.names import PERMANENT_COLLECTION
    from src.knowledge.pg_collections import PgKnowledgeCollections

    collections = PgKnowledgeCollections(store.dsn, schema=env["schema"])
    collections.add_documents(
        PERMANENT_COLLECTION,
        [f"{doc_id}#0"], ["唯一内容用于墓碑测试。"],
        [{"kb_id": doc_id, "filename": "note.txt", "library_id": "default",
          "path": "note.txt", "source": "ingest"}],
    )
    assert store.get(doc_id) is None  # 墓碑拦下自动写入，回收站里的资料不被复活

    # 显式重新上传同一内容 = 用户动作：先恢复回收站条目再按重复上传返回。
    again = store.ingest("note-again.txt", "唯一内容用于墓碑测试。".encode(),
                         library_id="default")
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
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            conn.execute(
                """
                INSERT INTO knowledge_documents(
                    doc_id, filename, content_type, ext, size, sha256, asset_id,
                    status, library_id, modality
                ) VALUES ('kdoc_other', 'copy.png', NULL, 'png', 4, 'sha_other',
                          %s, 'ready', 'default', 'text')
                """,
                (old_asset,),
            )
        other_trashed = trash.trash_document("kdoc_other")
        assert other_trashed["library_id"] == "default"
        assert assets.find(old_asset) is not None
        purged = trash.purge_trash(confirm="1", library_id="default")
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
    item = gallery.ingest_image(
        "gallery", "IMG_0002.png", PNG + b"2", "png", "一只猫",
        album_id=album["album_id"])

    result = gallery.delete_album("gallery", album["album_id"])

    assert result["items_unfiled"] == 1
    assert gallery.get_item("gallery", item["doc_id"])["album_id"] is None


def test_rebuild_only_touches_its_own_library(env):
    service = env["libraries"]
    store = env["store"]
    notes = service.create_library({"name": "笔记", "type": "text"})
    store.ingest("笔记.txt", "笔记正文".encode(), library_id=notes["library_id"])
    store.ingest("默认.txt", "默认正文".encode(), library_id="default")
    env["retriever"].reindex()  # 先把两库都嵌上

    before = service.index_status("default")
    job = service.run_job(service.rebuild(notes["library_id"], "full"))
    after = service.index_status("default")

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
