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


def test_gallery_same_rank_cursor_order_and_match_field(env):
    """同分（rank=1 标题命中）跨页：created_at DESC, doc_id DESC 且不重不漏。"""
    gallery = env["gallery"]
    base = PNG + b"same-rank-"
    items = []
    for index in range(5):
        item = gallery.ingest_image(
            "gallery", f"same{index}.png", base + str(index).encode(), "png",
            "默认画面", title=f"共同{index}")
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
        return gallery.ingest_image(
            "gallery", name, base + marker, "png", "默认画面", title=title, note=note)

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
    store.ingest("笔记.txt", "笔记正文".encode(), library_id=notes["library_id"])
    store.ingest("默认.txt", "默认正文".encode(), library_id="default")
    env["retriever"].reindex()  # 先把两库都嵌上

    before = service.index_status("default")
    job = service.run_job(service.rebuild(notes["library_id"], "full"))
    after = service.index_status("default")

    assert job["state"] == "ready"
    assert after["vectors"] == before["vectors"]
    assert service.index_status(notes["library_id"])["state"] == "ready"
