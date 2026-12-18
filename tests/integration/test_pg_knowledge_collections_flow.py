"""知识集合面（/files、会话临时件、大文件域、ingest 投影）的 PG 集成测试。"""

from __future__ import annotations

import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from src.knowledge.names import PERMANENT_COLLECTION, file_collection, session_collection
from src.knowledge.pg_collections import PgKnowledgeCollections
from src.storage import extension as extension_unit
from src.storage.file_parser import parse
from src.storage.pg_knowledge import PGKnowledgeStore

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
    project = f"assistant-knowledge-{uuid.uuid4().hex[:8]}"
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
        subprocess.run(
            ["docker", "compose", "up", "-d", "postgres"],
            cwd=REPO_ROOT, env=env, check=True,
        )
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
def collections(storage_env):
    schema = f"kbcol_{uuid.uuid4().hex[:12]}"
    instance = PgKnowledgeCollections(
        storage_env["ASSISTANT_POSTGRES_DSN"], schema=schema)
    yield instance
    import psycopg

    with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _add(collections, name, doc_id, chunks, metadata=None):
    metadata = dict(metadata or {})
    collections.add_documents(
        name,
        [f"{doc_id}#{index}" for index in range(len(chunks))],
        chunks,
        [
            {
                "kb_id": doc_id,
                "filename": "note.txt",
                "chunk_index": index,
                **(metadata or {}),
            }
            for index in range(len(chunks))
        ],
    )


def test_permanent_collection_roundtrip(collections):
    _add(collections, PERMANENT_COLLECTION, "kb_a", ["服务器维护在午夜。", "另一段。"])

    entries = collections.collection_all(PERMANENT_COLLECTION)
    assert len(entries) == 2
    assert {entry["metadata"]["kb_id"] for entry in entries} == {"kb_a"}

    hits = collections.query_collection(PERMANENT_COLLECTION, "服务器维护", k=3)
    assert hits and "午夜" in hits[0]["document"]

    collections.delete_documents(PERMANENT_COLLECTION, {"kb_id": "kb_a"})
    assert collections.collection_all(PERMANENT_COLLECTION) == []


def test_session_isolation_and_promote(collections, storage_env):
    from src.knowledge.base import KnowledgeBase

    kb = KnowledgeBase(collections)
    doc = parse("会话临时资料：项目代号是北极星。".encode("utf-8"), "session.txt")
    kb_id = kb.add(doc, "session:s1")

    session_entries = collections.collection_all(session_collection("s1"))
    assert session_entries
    store = PGKnowledgeStore(storage_env["ASSISTANT_POSTGRES_DSN"],
                             schema=collections.schema)
    assert all(chunk["doc_id"] != kb_id for chunk in store.iter_chunks())

    moved = kb.promote("s1")
    assert moved >= 1
    assert kb.meta(kb_id)["scope"] == "permanent"
    assert any(chunk["doc_id"] == kb_id for chunk in store.iter_chunks())
    assert collections.collection_all(session_collection("s1")) == []


def test_meta_and_delete_survive_new_instance(collections):
    from src.knowledge.base import KnowledgeBase

    first = KnowledgeBase(collections)
    doc = parse("重启后仍应可读的长期资料。".encode("utf-8"), "persist.txt")
    kb_id = first.add(doc, "permanent")

    restarted = KnowledgeBase(collections)
    info = restarted.meta(kb_id)
    assert info is not None and info["scope"] == "permanent"

    restarted.delete(kb_id)
    assert collections.collection_all(PERMANENT_COLLECTION) == []
    assert KnowledgeBase(collections).meta(kb_id) is None


def test_drop_session_removes_session_docs(collections, storage_env):
    from src.knowledge.base import KnowledgeBase

    kb = KnowledgeBase(collections)
    doc = parse("待清理的会话资料。".encode("utf-8"), "drop.txt")
    kb_id = kb.add(doc, "session:s2")
    kb.drop_session("s2")

    assert collections.collection_all(session_collection("s2")) == []
    store = PGKnowledgeStore(storage_env["ASSISTANT_POSTGRES_DSN"],
                             schema=collections.schema)
    assert all(chunk["doc_id"] != kb_id for chunk in store.iter_chunks())


@pytest.fixture
def isolated_library_access_slot():
    """``storage.extension`` 的 library_access 槽位是进程级全局：每个用例
    结束后复原，避免串到其它用例（file_search 授权过滤的读面）。"""
    previous = extension_unit._library_access
    yield
    extension_unit._library_access = previous


class _AllowAllAccess:
    """is_authorised 对任意 library_id 恒 True（模拟"该库已授权"）。"""

    def is_authorised(self, _library_id):
        return True


class _DenyAllAccess:
    """is_authorised 对任意 library_id 恒 False（模拟"该库未授权"）。"""

    def is_authorised(self, _library_id):
        return False


def test_large_file_dual_domain_and_file_search(collections, isolated_library_access_slot):
    from src.knowledge.base import KnowledgeBase

    extension_unit.set_library_access(_AllowAllAccess())
    kb = KnowledgeBase(collections)
    text = "极光计划。" + ("这是大文件正文段落，用于专属检索域。" * 2000)
    doc = parse(text.encode("utf-8"), "big.txt")
    kb_id, mode = kb.ingest(doc, scope="permanent", filename="big.txt")

    assert kb_id and "file_search" in mode
    file_entries = collections.collection_all(file_collection(kb_id))
    assert file_entries
    assert all(entry["metadata"]["kb_id"] == kb_id for entry in file_entries)
    assert "极光计划" in kb._file_search_text("极光计划", kb_id)


def test_file_search_hides_unauthorised_permanent_library(
    collections, isolated_library_access_slot
):
    """长期保存的大文件按其文档的
    library_id 过滤已授权库；长期大文件不按 kb_id 单文件请求时同样过滤
    候选集（枚举全部专属 collection 的降级面）。"""
    from src.knowledge.base import KnowledgeBase

    extension_unit.set_library_access(_AllowAllAccess())
    kb = KnowledgeBase(collections)
    text = "极光计划机密内容。" + ("未授权库的大文件正文。" * 2000)
    doc = parse(text.encode("utf-8"), "secret.txt")
    kb_id, _mode = kb.ingest(
        doc, scope="permanent", filename="secret.txt",
        extra_metadata={"library_id": "restricted"})

    # 授权库：可检索
    assert "极光计划机密" in kb._file_search_text("极光计划机密", kb_id)
    assert "极光计划机密" in kb._file_search_text("极光计划机密")  # 不带 kb_id 的降级面

    # 该库未授权：同一份文档不可检索（候选集过滤发生在结果进模型之前）
    extension_unit.set_library_access(_DenyAllAccess())
    assert "极光计划机密" not in kb._file_search_text("极光计划机密", kb_id)
    assert "极光计划机密" not in kb._file_search_text("极光计划机密")
    assert "没有已入库" in kb._file_search_text("极光计划机密") \
        or "未检索到" in kb._file_search_text("极光计划机密")


def _ingest_session_and_permanent_big_files(kb):
    """同一个 default 库里的两份大文件：会话附件（scope='session:s1'）与长期资料。
    会话大文件的文档行同样落在 default 库（library_id='default'）。"""
    session_text = "极光计划会话附件。" + ("这是会话里刚上传的大文件正文段落。" * 2000)
    permanent_text = "北辰计划长期资料。" + ("这是长期保存的大文件正文段落。" * 2000)
    session_id, session_mode = kb.ingest(
        parse(session_text.encode("utf-8"), "chat_big.txt"),
        scope="session:s1", filename="chat_big.txt")
    permanent_id, permanent_mode = kb.ingest(
        parse(permanent_text.encode("utf-8"), "perm_big.txt"),
        scope="permanent", filename="perm_big.txt",
        extra_metadata={"library_id": "default"})
    assert "file_search" in session_mode and "file_search" in permanent_mode
    return session_id, permanent_id


def test_file_search_keeps_session_attachments_searchable_when_default_library_is_revoked(
    collections, isolated_library_access_slot
):
    """授权开关管的是长期知识库，会话附件（文档 scope='session'）
    不是库内容。大文件会话附件的文档行虽然落在 default 库里，default 库被撤销授权
    （或授权对象缺席）时它仍须可检索；同一状态下 default 库里的长期大文件继续隐藏
    （失败关闭不变）。"""
    from src.knowledge.base import KnowledgeBase

    extension_unit.set_library_access(_AllowAllAccess())
    kb = KnowledgeBase(collections)
    session_id, permanent_id = _ingest_session_and_permanent_big_files(kb)
    # 授权时两份都可检索（不带 kb_id 的降级面同样）
    assert "极光计划会话附件" in kb._file_search_text("极光计划会话附件", session_id)
    assert "北辰计划长期资料" in kb._file_search_text("北辰计划长期资料", permanent_id)
    assert "极光计划会话附件" in kb._file_search_text("极光计划会话附件")
    assert "北辰计划长期资料" in kb._file_search_text("北辰计划长期资料")

    for access in (_DenyAllAccess(), None):  # default 库被撤销 / 授权对象缺席
        extension_unit.set_library_access(access)
        assert "极光计划会话附件" in kb._file_search_text("极光计划会话附件", session_id)
        assert "极光计划会话附件" in kb._file_search_text("极光计划会话附件")
        assert "北辰计划长期资料" not in kb._file_search_text("北辰计划长期资料", permanent_id)
        assert "北辰计划长期资料" not in kb._file_search_text("北辰计划长期资料")


def test_file_search_lookup_failures_and_unknown_documents_fail_closed(
    collections, isolated_library_access_slot, monkeypatch
):
    """作用域/库查询异常、文档行不存在：对应文档不可检索（失败关闭）；库查询失败
    只影响需要库判定的长期大文件，不波及不需要它的会话附件。"""
    from src.knowledge.base import KnowledgeBase

    extension_unit.set_library_access(_AllowAllAccess())
    kb = KnowledgeBase(collections)
    session_id, permanent_id = _ingest_session_and_permanent_big_files(kb)

    # 文档行不存在（缺行）：不可检索
    assert "没有已入库" in kb._file_search_text("极光计划会话附件", "kb_does_not_exist")

    def boom(_doc_ids):
        raise RuntimeError("查询失败")

    # 库查询失败：长期大文件不可检索，会话附件仍可检索
    with monkeypatch.context() as patch:
        patch.setattr(collections, "library_ids_for", boom)
        assert "北辰计划长期资料" not in kb._file_search_text("北辰计划长期资料", permanent_id)
        assert "极光计划会话附件" in kb._file_search_text("极光计划会话附件", session_id)

    # 作用域查询失败：无法判定是不是会话附件，一律不可检索
    with monkeypatch.context() as patch:
        patch.setattr(collections, "scopes_for", boom)
        assert "没有已入库" in kb._file_search_text("极光计划会话附件", session_id)
        assert "没有已入库" in kb._file_search_text("北辰计划长期资料", permanent_id)


def test_ingest_projection_metadata_update_and_filter_delete(collections):
    name = PERMANENT_COLLECTION
    metadata = {
        "source": "ingest",
        "file_id": "f1",
        "path": "notes/a.md",
        "library_id": "alpha",
        "filename": "a.md",
    }
    collections.add_documents(
        name,
        ["ingest:f1:v1:0"],
        ["资料正文第一段。"],
        [{**metadata, "chunk_index": 0}],
    )
    collections.update_metadatas(
        name, ["ingest:f1:v1:0"], [{**metadata, "library_id": "beta"}])
    entries = collections.collection_all(name)
    assert entries[0]["metadata"]["library_id"] == "beta"

    collections.delete_documents(name, {"$and": [
        {"source": "ingest"}, {"library_id": "beta"},
    ]})
    assert collections.collection_all(name) == []


def test_persist_document_shrinking_chunk_count_does_not_leave_stale_seqs(collections, storage_env):
    """_persist_document 的 upsert 不会主动删除旧 seq：同一文档（同版本）第二次
    写入的 chunk 数比第一次少时，必须把多出来的高 seq chunk 与向量一并清掉，
    否则它们会在 collection_all / 向量检索里冒充当前内容残留。"""
    name = PERMANENT_COLLECTION
    doc_id = "kb_shrink"
    _add(collections, name, doc_id, ["第一段。", "第二段。", "第三段。"])
    entries = collections.collection_all(name)
    assert len(entries) == 3

    import psycopg

    dsn = storage_env["ASSISTANT_POSTGRES_DSN"]
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{collections.schema}", public')
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vsp_test', 'fake', 'fake-8', 8, 'active', 'knowledge') "
            "ON CONFLICT (space_id) DO NOTHING",
        )
        conn.execute(
            "INSERT INTO knowledge_chunk_vectors("
            "space_id, doc_id, version, seq, chunk_key, text, metadata, embedding"
            ") VALUES ('vsp_test', %s, 1, 0, %s, 'x', '{}'::jsonb, "
            "(SELECT array_fill(0.1, ARRAY[8])::vector))",
            (doc_id, f"{doc_id}#1:0"),
        )

    # 第二次写入只给 1 个 chunk：旧的 seq 1、2 必须被清掉（chunk 与向量）。
    _add(collections, name, doc_id, ["唯一的一段。"])
    entries = collections.collection_all(name)
    assert len(entries) == 1
    assert entries[0]["seq"] == 0

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{collections.schema}", public')
        chunk_rows = conn.execute(
            "SELECT seq FROM knowledge_chunks WHERE doc_id = %s", (doc_id,),
        ).fetchall()
        vector_rows = conn.execute(
            "SELECT seq FROM knowledge_chunk_vectors WHERE doc_id = %s", (doc_id,),
        ).fetchall()
    assert sorted(r[0] for r in chunk_rows) == [0]
    assert sorted(r[0] for r in vector_rows) == [0]
