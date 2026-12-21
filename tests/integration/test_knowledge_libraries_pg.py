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
from pathlib import Path

import pytest

from src.knowledge.catalog import LibraryService, LibraryStore
from src.knowledge.documents import PGKnowledgeStore
from src.knowledge.gallery import GalleryService, GalleryStore
from src.knowledge.retrieve_pg import PgKnowledgeRetriever
from src.storage.assets import AssetStore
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
    assets = AssetStore(tmp_path / "assets-data")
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
        asset_store=assets,
        asset_referenced=store.asset_referenced,
    )
    libraries.ensure_ready()
    gallery = GalleryService(
        GalleryStore(postgres_dsn, schema=schema),
        libraries,
        asset_store=assets,
        reindex=lambda library_id: retriever.reindex(library_ids=[library_id]),
        asset_referenced=store.asset_referenced,
    )
    return {
        "store": store, "libraries": libraries, "gallery": gallery,
        "vector_store": vector_store, "retriever": retriever,
        "library_store": library_store, "schema": schema,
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


def test_library_crud_hard_delete_is_not_restorable(env):
    service = env["libraries"]
    created = service.create_library({"name": "周报", "type": "text"})
    library_id = created["library_id"]
    assert created["ai_access"] is False

    renamed = service.update_library(library_id, {"name": "周报与复盘"})
    assert renamed["name"] == "周报与复盘"
    assert renamed["revision"] == 2

    deleted = service.delete_library(library_id, confirm=library_id)
    assert deleted["mode"] == "hard" and deleted["restorable"] is False
    assert library_id not in [row["library_id"] for row in service.list_libraries()["libraries"]]
    assert env["library_store"].get(library_id) is None

    # 删除事实写墓碑：自动写入路径据此拒绝复活。
    with env["store"]._connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM knowledge_library_tombstones WHERE library_id = %s",
            (library_id,),
        ).fetchone() is not None


def test_builtin_library_is_protected(env):
    from src.knowledge.catalog import LibraryError

    with pytest.raises(LibraryError) as excinfo:
        env["libraries"].delete_library("gallery", confirm="gallery")
    assert excinfo.value.code == "library_builtin_protected"


def test_gallery_ingest_search_trash_restore_and_purge(env):
    gallery = env["gallery"]

    item = gallery.ingest_image(
        "gallery", "IMG_0001.png", PNG, "png", "海边日落，橙色天空",
        note="青岛旅行", tags="海,旅行", width=1280, height=960,
    )
    assert item["modality"] == "image"
    assert item["asset_id"].startswith("ast_")
    assert {tag["name"] for tag in item["tags"]} == {"海", "旅行"}

    hit = gallery.search("gallery", "青岛")
    assert hit["count"] == 1 and hit["items"][0]["match"] == "note"

    # 图库条目不出现在普通资料列表里（与日记同一规则）
    assert env["store"].list_documents() == []

    deleted = gallery.delete_item("gallery", item["doc_id"])
    assert deleted["retention_days"] == 30

    page = gallery.trash("gallery")
    assert [row["doc_id"] for row in page["items"]] == [item["doc_id"]]

    gallery.restore("gallery", item["doc_id"])
    assert gallery.get_item("gallery", item["doc_id"])["deleted_at"] is None

    gallery.delete_item("gallery", item["doc_id"])
    purged = gallery.purge_trash("gallery", confirm="1")
    assert purged["purged"] == 1
    with pytest.raises(Exception):
        gallery.get_item("gallery", item["doc_id"])


def test_album_delete_only_unfiles_items(env):
    gallery = env["gallery"]
    album = gallery.create_album("gallery", {"name": "旅行"})["album"]
    item = gallery.ingest_image(
        "gallery", "IMG_0002.png", PNG + b"2", "png", "一只猫",
        album_id=album["album_id"])

    result = gallery.delete_album("gallery", album["album_id"])

    assert result["items_unfiled"] == 1
    assert gallery.get_item("gallery", item["doc_id"])["album_id"] is None


def test_gallery_unfiled_and_ranked_paginated_search(env):
    gallery = env["gallery"]
    album = gallery.create_album("gallery", {"name": "旅行"})["album"]
    base = PNG + b"search-"

    def add(name, marker, *, title, note="", tags="", caption="默认画面",
            album_id=None):
        return gallery.ingest_image(
            "gallery", name, base + marker, "png", caption,
            title=title, note=note, tags=tags, album_id=album_id)

    add("t.png", b"t", title="海")
    add("tag.png", b"tag", title="无题标签", tags="海")
    add("note.png", b"note", title="无题备注", note="海")
    add("cap.png", b"cap", title="无题描述", caption="画面里有海")
    add("海上.png", b"file", title="无题文件")
    add("none.png", b"none", title="无关", note="无关", caption="无关")
    filed = add("filed.png", b"filed", title="海", album_id=album["album_id"])

    first = gallery.search("gallery", "海", limit=2)
    assert first["total"] == 6
    assert [item["match"] for item in first["items"]] == ["title", "title"]
    second = gallery.search(
        "gallery", "海", limit=2, cursor=first["next_cursor"])
    assert [item["match"] for item in second["items"]] == ["tag", "note"]
    third = gallery.search(
        "gallery", "海", limit=2, cursor=second["next_cursor"])
    assert [item["match"] for item in third["items"]] == ["caption", "file"]
    assert third["next_cursor"] is None
    seen = [item["doc_id"] for item in first["items"] + second["items"] + third["items"]]
    assert len(seen) == len(set(seen)) == 6
    assert filed["doc_id"] in seen

    unfiled_page = gallery.list_items("gallery", unfiled=True, limit=2)
    unfiled_ids = [item["doc_id"] for item in unfiled_page["items"]]
    cursor = unfiled_page["next_cursor"]
    while cursor:
        page = gallery.list_items("gallery", unfiled=True, limit=2, cursor=cursor)
        unfiled_ids.extend(item["doc_id"] for item in page["items"])
        cursor = page["next_cursor"]
    assert len(unfiled_ids) == len(set(unfiled_ids)) == 6
    assert filed["doc_id"] not in unfiled_ids

    unfiled_hits = gallery.search("gallery", "海", unfiled=True, limit=10)
    assert unfiled_hits["total"] == 5
    assert filed["doc_id"] not in {item["doc_id"] for item in unfiled_hits["items"]}

    with pytest.raises(Exception) as conflict:
        gallery.search("gallery", "海", album_id=album["album_id"], unfiled=True)
    assert getattr(conflict.value, "code", "") == "invalid_filter"

    # 非法游标按第一页降级
    degraded = gallery.search("gallery", "海", limit=2, cursor="bad-cursor")
    assert [item["doc_id"] for item in degraded["items"]] == [
        item["doc_id"] for item in first["items"]]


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
