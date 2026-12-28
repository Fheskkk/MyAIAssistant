"""知识资料原件、提取文本与确定性 chunk 的 PostgreSQL/本地目录集成测试。"""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import uuid
from pathlib import Path

import pytest

from src.storage.assets import AssetStore
from src.knowledge.documents import PGKnowledgeStore
from src.knowledge.trash.service import TrashService
from src.knowledge.trash.store import TrashStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def storage_env():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")
    port = _free_port()
    project = f"assistant-task07-{uuid.uuid4().hex[:8]}"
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
        import time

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


@pytest.fixture
def asset_store(tmp_path):
    return AssetStore(tmp_path / "assets-data")


@pytest.fixture
def store(storage_env, asset_store):
    schema = f"task07_{uuid.uuid4().hex[:12]}"
    instance = PGKnowledgeStore(
        storage_env["ASSISTANT_POSTGRES_DSN"],
        schema=schema,
        asset_store=asset_store,
    )
    yield instance
    import psycopg

    with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_library_scoped_upload_and_isolation(store: PGKnowledgeStore):
    """同一内容可分别归入不同逻辑库；库标识非法只返回结构化失败。"""
    content = "同一份资料正文。".encode("utf-8")
    docs = {
        library: store.ingest("同名资料.txt", content, library_id=library)
        for library in ("gamma", "alpha", "beta")
    }
    assert all(item["status"] == "ready" for item in docs.values())
    assert len({item["doc_id"] for item in docs.values()}) == 3
    assert {item["library_id"] for item in docs.values()} == {"gamma", "alpha", "beta"}

    listed = store.list_documents()
    assert {item["library_id"] for item in listed} == {"gamma", "alpha", "beta"}
    chunks = store.iter_chunks()
    assert chunks and all(
        chunk["metadata"]["library_id"] in {"gamma", "alpha", "beta"}
        for chunk in chunks
    )

    bad = store.ingest("坏库.txt", b"x", library_id="../bad")
    assert bad["status"] == "failed"
    assert bad["error_kind"] == "invalid_library"

    duplicate = store.ingest("同名资料.txt", content, library_id="alpha")
    assert duplicate["status"] == "ready" and duplicate["duplicate"] is True
    assert duplicate["doc_id"] == docs["alpha"]["doc_id"]


def _rows(store: PGKnowledgeStore, sql: str, params=()):
    with store._connect() as conn:
        return conn.execute(sql, params).fetchall()


def test_txt_upload_list_get_delete(store: PGKnowledgeStore):
    data = "# 资料标题\n\n第一段内容。\n\n第二段内容。".encode("utf-8")
    result = store.ingest("notes.md", data, "text/markdown", library_id="lib_test")

    assert result["status"] == "ready"
    assert result["duplicate"] is False
    assert result["chunk_count"] >= 1
    doc_id = result["doc_id"]
    assert result["asset_id"].startswith("ast_")

    documents = store.list_documents()
    assert [doc["doc_id"] for doc in documents] == [doc_id]
    assert documents[0]["status"] == "ready"
    assert documents[0]["chunk_count"] == result["chunk_count"]

    detail = store.get(doc_id)
    assert detail["filename"] == "notes.md"
    assert detail["summary"]
    assert detail["preview"].startswith("# 资料标题")
    assert len(detail["chunks"]) == result["chunk_count"]
    assert detail["chunks"][0]["metadata"]["chunk_index"] == 0

    assert store.delete(doc_id) is True
    assert store.list_documents() == []
    assert store.get(doc_id) is None
    assert store.delete(doc_id) is False
    assert _rows(store, "SELECT count(*) FROM knowledge_chunks") == [(0,)]


def test_duplicate_upload_reuses_document_version_and_chunks(store: PGKnowledgeStore):
    data = "重复上传的相同内容，不应产生第二份版本。".encode("utf-8")
    first = store.ingest("a.txt", data, library_id="lib_test")
    second = store.ingest("b.txt", data, library_id="lib_test")

    assert first["status"] == "ready"
    assert second["status"] == "ready"
    assert second["duplicate"] is True
    assert second["doc_id"] == first["doc_id"]
    assert _rows(store, "SELECT count(*) FROM knowledge_documents") == [(1,)]
    assert _rows(store, "SELECT count(*) FROM knowledge_document_versions") == [(1,)]
    assert _rows(store, "SELECT count(*) FROM knowledge_chunks") == [
        (first["chunk_count"],)
    ]


def test_empty_unsupported_and_parse_failure_are_visible_and_not_ready(store: PGKnowledgeStore, monkeypatch):
    empty = store.ingest("empty.txt", b"   \n\t ", library_id="lib_test")
    assert empty["status"] == "failed"
    assert empty["error_kind"] == "empty_text"

    unsupported = store.ingest("unsupported.docx", b"PK\x03\x04docx-bytes", library_id="lib_test")
    assert unsupported["status"] == "failed"
    assert unsupported["error_kind"] == "unsupported"

    import src.knowledge.documents as pg_knowledge

    def explode(*_args, **_kwargs):
        raise ValueError("parser exploded")

    monkeypatch.setattr(pg_knowledge, "parse", explode)
    broken = store.ingest("broken.md", b"# heading", library_id="lib_test")
    assert broken["status"] == "failed"
    assert broken["error_kind"] == "parse_failed"

    documents = store.list_documents()
    assert documents
    assert all(doc["status"] == "failed" for doc in documents)
    assert all(doc["error"] for doc in documents)
    assert _rows(store, "SELECT count(*) FROM knowledge_document_versions") == [(0,)]
    assert _rows(store, "SELECT count(*) FROM knowledge_chunks") == [(0,)]


def test_pg_failure_after_asset_upload_leaves_no_ready_record_and_compensates(
    store: PGKnowledgeStore, monkeypatch
):
    data = b"will-fail-in-pg-after-asset-upload"
    digest = hashlib.sha256(data).hexdigest()
    expected_asset = f"ast_{digest[:32]}"

    def fail(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "_persist_ready", fail)

    result = store.ingest("fail.txt", data, library_id="lib_test")
    assert result["status"] == "failed"
    assert result["error_kind"] == "pg_failed"
    assert store.asset_store.load(expected_asset) is None
    assert _rows(
        store, "SELECT status FROM knowledge_documents WHERE sha256 = %s", (digest,)
    ) == [("failed",)]
    assert _rows(store, "SELECT count(*) FROM knowledge_document_versions") == [(0,)]


def test_new_store_instance_reads_existing_documents(storage_env, asset_store):
    schema = f"task07_restart_{uuid.uuid4().hex[:12]}"
    first = PGKnowledgeStore(
        storage_env["ASSISTANT_POSTGRES_DSN"], schema=schema, asset_store=asset_store
    )
    result = first.ingest("restart.txt", b"restart-proof", library_id="lib_test")
    assert result["status"] == "ready"

    reopened = PGKnowledgeStore(
        storage_env["ASSISTANT_POSTGRES_DSN"], schema=schema, asset_store=asset_store
    )
    detail = reopened.get(result["doc_id"])
    assert detail is not None
    assert detail["filename"] == "restart.txt"
    assert detail["chunk_count"] == 1

    import psycopg

    with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


# ------------------------------------------------- 知识库授权读面


def test_permanent_library_ids_excludes_session_scope(store: PGKnowledgeStore):
    store.ingest("甲.txt", b"permanent content a", library_id="lib_a")
    store.ingest("乙.txt", b"permanent content b", library_id="lib_b")
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO knowledge_documents(doc_id, filename, ext, size, sha256, "
            "status, scope, session_id, library_id) VALUES ('kdoc_session1', "
            "'session.txt', 'txt', 1, 'sha_session1', 'ready', 'session', "
            "'ses_x', 'lib_session')"
        )

    ids = store.permanent_library_ids()

    assert ids == ["lib_a", "lib_b"]
    assert "lib_session" not in ids


def test_read_window_around_before_after(store: PGKnowledgeStore):
    # 切块目标 800 字/段：每段填够字数才能稳定产生 ≥5 个独立 chunk。
    text = "\n\n".join(f"第{i}段内容正文。" * 100 for i in range(1, 8))
    result = store.ingest("窗口.txt", text.encode("utf-8"), library_id="lib_w")
    assert result["status"] == "ready"
    doc_id = result["doc_id"]
    total = result["chunk_count"]
    assert total >= 5

    around = store.read_window(doc_id, 3, direction="around", count=3)
    assert around["doc_id"] == doc_id
    assert around["library_id"] == "lib_w"
    assert around["filename"] == "窗口.txt"
    assert [c["seq"] for c in around["chunks"]] == [2, 3, 4]

    before = store.read_window(doc_id, 3, direction="before", count=2)
    assert [c["seq"] for c in before["chunks"]] == [1, 2]

    after = store.read_window(doc_id, 3, direction="after", count=2)
    assert [c["seq"] for c in after["chunks"]] == [4, 5]

    first = store.read_window(doc_id, 0, direction="before", count=3)
    assert first["chunks"] == []
    assert first["has_more_before"] is False

    last = store.read_window(doc_id, total - 1, direction="after", count=3)
    assert last["chunks"] == []
    assert last["has_more_after"] is False


def test_read_window_rejects_unknown_doc_or_non_permanent_or_bad_args(store: PGKnowledgeStore):
    result = store.ingest("已知.txt", b"known content for window read", library_id="lib_k")
    doc_id = result["doc_id"]

    assert store.read_window("kdoc_missing", 0) is None
    assert store.read_window(doc_id, 999, direction="around", count=3) is None
    assert store.read_window(doc_id, 0, direction="sideways", count=3) is None
    assert store.read_window(doc_id, 0, direction="around", count=0) is None
    assert store.read_window(doc_id, 0, direction="around", count=True) is None

    with store._connect() as conn:
        conn.execute(
            "INSERT INTO knowledge_documents(doc_id, filename, ext, size, sha256, "
            "status, scope, session_id, library_id) VALUES ('kdoc_session2', "
            "'session2.txt', 'txt', 1, 'sha_session2', 'ready', 'session', "
            "'ses_y', 'lib_k')"
        )
        conn.execute(
            "INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count) "
            "VALUES ('kdoc_session2', 1, 'x', 1)"
        )
        conn.execute(
            "INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata) "
            "VALUES ('kdoc_session2', 1, 0, 'x', '{}')"
        )
    assert store.read_window("kdoc_session2", 0) is None  # 会话临时件不可读


def test_read_window_uses_the_current_version_after_rewrite(store: PGKnowledgeStore):
    result = store.ingest("改写.txt", b"version one original content", library_id="lib_v")
    doc_id = result["doc_id"]
    with store._connect() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count) "
                "VALUES (%s, 2, 'version two rewritten content', 1)",
                (doc_id,),
            )
            conn.execute(
                "INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata) "
                "VALUES (%s, 2, 0, 'version two rewritten content', '{}')",
                (doc_id,),
            )

    window = store.read_window(doc_id, 0, direction="around", count=3)

    assert window["version"] == 2
    assert window["chunks"] == [{"seq": 0, "text": "version two rewritten content"}]


def test_knowledge_files_http_routes_when_store_injected(store: PGKnowledgeStore, tmp_path):
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter
    from src.knowledge.catalog import LibraryService, LibraryStore
    from src.projections.conversations import message_view
    from src.storage.pg_event_store import OutboxQueue, PgEventStore

    events = PgEventStore(
        store.dsn, root=tmp_path, schema=store.schema, message_view=message_view)
    trash = TrashService(
        TrashStore(store.dsn, schema=store.schema),
        asset_store=store.asset_store, data_root=tmp_path,
    )
    libraries = LibraryService(
        LibraryStore(store.dsn, schema=store.schema),
        plans_provider=lambda: {}, registry_provider=lambda: {},
        pg_library_ids=store.permanent_library_ids,
    )
    lib_id = libraries.create_library({"name": "路由库", "type": "text"})["library_id"]
    adapter = WebAdapter(
        events, OutboxQueue(events), knowledge_store=store,
        asset_store=store.asset_store, trash_service=trash,
        library_service=libraries,
    )
    client = TestClient(adapter.app)

    response = client.post(
        "/knowledge/files",
        data={"library_id": lib_id},
        files={"file": ("route.txt", "路由上传内容。".encode("utf-8"), "text/plain")},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "ready"
    doc_id = body["doc_id"]

    listed = client.get("/knowledge/files")
    assert listed.status_code == 200
    assert [row["doc_id"] for row in listed.json()["documents"]] == [doc_id]

    detail = client.get(f"/knowledge/files/{doc_id}")
    assert detail.status_code == 200
    assert "路由上传内容" in detail.json()["summary"]

    bad = client.post(
        "/knowledge/files",
        data={"library_id": lib_id},
        files={"file": ("bad.docx", b"docx", "application/octet-stream")},
    )
    assert bad.status_code == 415
    assert bad.json()["error"] == "unsupported_media"
    assert bad.json()["error_kind"] == "unsupported"
    assert "不支持" in bad.json()["detail"]

    deleted = client.delete(f"/knowledge/files/{doc_id}")
    assert deleted.status_code == 200
    assert client.get(f"/knowledge/files/{doc_id}").status_code == 404


# ---------------------------------------------------------------- 资料分页


def _ingest_many(store: PGKnowledgeStore, library_id: str, names: list[str]) -> list[str]:
    doc_ids = []
    for name in names:
        result = store.ingest(
            name, f"{name} 的正文内容。".encode("utf-8"), "text/plain",
            library_id=library_id)
        assert result["status"] == "ready", result
        doc_ids.append(result["doc_id"])
    return doc_ids


def _expected_bytes(names: list[str]) -> int:
    return sum(len(f"{name} 的正文内容。".encode("utf-8")) for name in names)


def _walk(store: PGKnowledgeStore, library_id: str, **kwargs) -> tuple[list[str], int, int, int]:
    """按游标走到最后一页，返回 (doc_id 顺序, 页数, total 取值数, total_bytes 取值数)。"""
    seen: list[str] = []
    pages = 0
    totals: set[int] = set()
    byte_totals: set[int] = set()
    cursor = None
    while True:
        page = store.page_documents(library_id, cursor=cursor, **kwargs)
        pages += 1
        totals.add(page["total"])
        byte_totals.add(page["total_bytes"])
        seen.extend(item["doc_id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            return seen, pages, len(totals), len(byte_totals)


def test_page_documents_walks_whole_library_without_duplicates(store):
    names = [f"分页-{index}.txt" for index in range(5)]
    doc_ids = _ingest_many(store, "lib_page", names)

    seen, pages, total_variants, byte_variants = _walk(store, "lib_page", limit=2)

    assert pages == 3
    assert total_variants == 1  # total 与翻页无关，始终是全库条数
    assert byte_variants == 1  # 总字节同理：全库合计，不随页变化
    assert len(seen) == len(set(seen)) == 5
    assert set(seen) == set(doc_ids)

    first = store.page_documents("lib_page", limit=2)
    assert first["total_bytes"] == _expected_bytes(names)


def test_page_documents_search_covers_every_page(store):
    _ingest_many(store, "lib_search", [f"季度报告-{index}.md" for index in range(3)])
    _ingest_many(store, "lib_search", [f"杂项-{index}.md" for index in range(3)])

    first = store.page_documents("lib_search", query="季度报告", limit=2)
    assert first["total"] == 3  # 命中数覆盖全库，不只是第一页
    assert first["total_bytes"] == _expected_bytes(
        [f"季度报告-{index}.md" for index in range(3)])

    seen, _, _, _ = _walk(store, "lib_search", query="季度报告", limit=2)
    assert len(seen) == 3 and len(set(seen)) == 3


def test_page_documents_is_stable_after_delete_and_insert(store):
    doc_ids = _ingest_many(
        store, "lib_stable", [f"稳定-{index}.txt" for index in range(4)])

    first = store.page_documents("lib_stable", limit=2)
    first_ids = [item["doc_id"] for item in first["items"]]
    assert len(first_ids) == 2
    assert first["total"] == 4 and first["next_cursor"]
    assert first["total_bytes"] == _expected_bytes(
        [f"稳定-{index}.txt" for index in range(4)])

    # 翻页途中删掉第一页的一条、再新增一条（更新）：游标仍指向第一页末尾，
    # 后续页既不重复已见条目，也不会因为行位移跳过剩余条目。
    assert store.delete(first_ids[0]) is True
    _ingest_many(store, "lib_stable", ["稳定-新增.txt"])

    seen = list(first_ids[1:])
    cursor = first["next_cursor"]
    last_bytes = first["total_bytes"]
    while cursor is not None:
        page = store.page_documents("lib_stable", limit=2, cursor=cursor)
        seen.extend(item["doc_id"] for item in page["items"])
        last_bytes = page["total_bytes"]
        cursor = page["next_cursor"]

    assert len(seen) == len(set(seen))  # 不重复
    assert set(seen) == {doc_id for doc_id in doc_ids if doc_id != first_ids[0]}
    # 删除与新增都会立刻反映在全库字节合计里（不是翻页开始时的快照）。
    expected_after = _expected_bytes(
        [f"稳定-{index}.txt" for index in range(1, 4)] + ["稳定-新增.txt"])
    assert last_bytes == expected_after


def test_knowledge_files_route_returns_total_and_cursor(store: PGKnowledgeStore, tmp_path):
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter
    from src.knowledge.catalog import LibraryService, LibraryStore
    from src.projections.conversations import message_view
    from src.storage.pg_event_store import OutboxQueue, PgEventStore

    events = PgEventStore(
        store.dsn, root=tmp_path, schema=store.schema, message_view=message_view)
    trash = TrashService(
        TrashStore(store.dsn, schema=store.schema),
        asset_store=store.asset_store, data_root=tmp_path,
    )
    libraries = LibraryService(
        LibraryStore(store.dsn, schema=store.schema),
        plans_provider=lambda: {}, registry_provider=lambda: {},
        pg_library_ids=store.permanent_library_ids,
    )
    lib_id = libraries.create_library({"name": "路由库", "type": "text"})["library_id"]
    adapter = WebAdapter(
        events, OutboxQueue(events), knowledge_store=store,
        asset_store=store.asset_store, trash_service=trash,
        library_service=libraries,
    )
    client = TestClient(adapter.app)

    for index in range(3):
        response = client.post(
            "/knowledge/files",
            data={"library_id": lib_id},
            files={"file": (f"路由分页-{index}.txt",
                            f"路由分页正文 {index}".encode("utf-8"), "text/plain")},
        )
        assert response.status_code == 201, response.text

    expected_bytes = sum(
        len(f"路由分页正文 {index}".encode("utf-8")) for index in range(3))

    first = client.get("/knowledge/files", params={"limit": 2}).json()
    assert first["count"] == 2 and first["total"] == 3 and first["limit"] == 2
    assert first["total_bytes"] == expected_bytes
    assert first["next_cursor"]

    second = client.get(
        "/knowledge/files", params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert second["count"] == 1 and second["total"] == 3
    assert second["total_bytes"] == expected_bytes  # 与游标无关，全库口径
    assert second["next_cursor"] is None
    assert not (
        {row["doc_id"] for row in first["documents"]}
        & {row["doc_id"] for row in second["documents"]}
    )

    # 按库筛选时总字节只算该库（三份资料都在这个自建库里）。
    by_library = client.get(
        "/knowledge/files", params={"library_id": lib_id, "limit": 1}).json()
    assert by_library["total_bytes"] == expected_bytes

    # 不传 library_id 上传：400 invalid_library，不写任何新文档行（读面口径不变）。
    before_total = client.get("/knowledge/files", params={"limit": 1}).json()["total"]
    rejected = client.post(
        "/knowledge/files",
        files={"file": ("缺库.txt", b"no library id", "text/plain")},
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "invalid_library"
    assert client.get("/knowledge/files", params={"limit": 1}).json()["total"] == before_total
