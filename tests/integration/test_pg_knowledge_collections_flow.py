"""知识集合面（/files、会话临时件、大文件域、ingest 投影）的 PG 集成测试。"""

from __future__ import annotations

import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from src.knowledge.names import PERMANENT_COLLECTION, file_collection
from src.knowledge.pg_collections import PgKnowledgeCollections
from src.storage import extension as extension_unit
from src.storage.file_parser import parse
from src.knowledge.documents import PGKnowledgeStore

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


def test_legacy_session_scope_rows_merge_into_permanent_without_touching_permanent(
    collections, storage_env
):
    """历史 scope='session' 行由迁移 021 归为普通 permanent 资料：不删除任何行、
    不动已晋升的 permanent 文档，重复应用幂等。"""
    import psycopg

    dsn = storage_env["ASSISTANT_POSTGRES_DSN"]
    schema = collections.schema
    store = PGKnowledgeStore(dsn, schema=schema)
    # 已晋升的永久文档：迁移不得改动它
    from src.knowledge.base import KnowledgeBase

    kb = KnowledgeBase(collections)
    permanent_id = kb.add(
        parse("已晋升的永久资料。".encode("utf-8"), "kept.txt"), "permanent")

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        conn.execute(
            "INSERT INTO knowledge_documents(doc_id, filename, ext, size, sha256,"
            " status, library_id, scope, session_id, mode)"
            " VALUES ('kdoc_legacy', 'legacy.txt', 'txt', 6, 'sha_legacy',"
            " 'ready', 'notes', 'session', 's_old', 'indexed')"
        )
        conn.execute(
            "INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count)"
            " VALUES ('kdoc_legacy', 1, '遗留资料', 1)"
        )
        conn.execute(
            "INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata, chunk_id)"
            " VALUES ('kdoc_legacy', 1, 0, '遗留资料',"
            " '{\"scope\": \"session:s_old\", \"session_id\": \"s_old\", \"kb_id\": \"kdoc_legacy\"}'::jsonb,"
            " 'kdoc_legacy#0')"
        )
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vsp_legacy_020', 'fake', 'fake-3', 3, 'active', 'knowledge') "
            "ON CONFLICT (space_id) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO knowledge_chunk_vectors("
            "space_id, doc_id, version, seq, chunk_key, text, metadata, embedding"
            ") VALUES ('vsp_legacy_020', 'kdoc_legacy', 1, 0, 'kdoc_legacy#0:0', '遗留资料',"
            " '{\"scope\": \"session:s_old\", \"session_id\": \"s_old\"}'::jsonb,"
            " (SELECT array_fill(0.1, ARRAY[3])::vector))"
        )
        migration = (REPO_ROOT / "migrations" / "021_knowledge_session_scope_merge.sql").read_text(
            encoding="utf-8")
        conn.execute(migration)
        conn.execute(migration)  # 幂等可重复应用

        row = conn.execute(
            "SELECT scope, session_id FROM knowledge_documents WHERE doc_id = 'kdoc_legacy'"
        ).fetchone()
        kept = conn.execute(
            "SELECT scope, session_id FROM knowledge_documents WHERE doc_id = %s",
            (permanent_id,),
        ).fetchone()
        meta = conn.execute(
            "SELECT metadata FROM knowledge_chunks WHERE doc_id = 'kdoc_legacy'"
        ).fetchone()[0]
        vector_meta = conn.execute(
            "SELECT metadata FROM knowledge_chunk_vectors "
            "WHERE space_id = 'vsp_legacy_020' AND doc_id = 'kdoc_legacy'"
        ).fetchone()[0]

    assert row == ("permanent", None)
    assert kept == ("permanent", None)
    assert meta.get("scope") == "permanent" and "session_id" not in meta
    assert vector_meta.get("scope") == "permanent" and "session_id" not in vector_meta
    # 迁移后是普通资料：进入 permanent collection 与检索读面
    entries = collections.collection_all(PERMANENT_COLLECTION)
    assert {entry["doc_id"] for entry in entries} == {"kdoc_legacy", permanent_id}
    assert any(chunk["doc_id"] == "kdoc_legacy" for chunk in store.iter_chunks())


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


def _ingest_two_permanent_big_files(kb):
    """同一 PG 里的两份长期大文件（不同逻辑库）：普通库资料与受限库资料。"""
    normal_text = "极光计划长期资料。" + ("这是长期保存的大文件正文段落。" * 2000)
    restricted_text = "北辰计划受限资料。" + ("这是受限库的大文件正文段落。" * 2000)
    normal_id, normal_mode = kb.ingest(
        parse(normal_text.encode("utf-8"), "normal_big.txt"),
        scope="permanent", filename="normal_big.txt",
        extra_metadata={"library_id": "notes"})
    restricted_id, restricted_mode = kb.ingest(
        parse(restricted_text.encode("utf-8"), "restricted_big.txt"),
        scope="permanent", filename="restricted_big.txt",
        extra_metadata={"library_id": "restricted"})
    assert "file_search" in normal_mode and "file_search" in restricted_mode
    return normal_id, restricted_id


def test_file_search_filters_every_document_by_its_library_authorisation(
    collections, isolated_library_access_slot
):
    """全部大文件都按文档 library_id 过滤授权（历史会话临时件已归为普通资料，
    不再有免授权特例）：授权撤销时两份都隐藏，授权后都恢复。"""
    from src.knowledge.base import KnowledgeBase

    extension_unit.set_library_access(_AllowAllAccess())
    kb = KnowledgeBase(collections)
    normal_id, restricted_id = _ingest_two_permanent_big_files(kb)
    # 授权时两份都可检索（不带 kb_id 的降级面同样）
    assert "极光计划长期资料" in kb._file_search_text("极光计划长期资料", normal_id)
    assert "北辰计划受限资料" in kb._file_search_text("北辰计划受限资料", restricted_id)
    assert "极光计划长期资料" in kb._file_search_text("极光计划长期资料")
    assert "北辰计划受限资料" in kb._file_search_text("北辰计划受限资料")

    for access in (_DenyAllAccess(), None):  # 授权被撤销 / 授权对象缺席
        extension_unit.set_library_access(access)
        assert "极光计划长期资料" not in kb._file_search_text("极光计划长期资料", normal_id)
        assert "北辰计划受限资料" not in kb._file_search_text("北辰计划受限资料", restricted_id)
        assert "没有已入库" in kb._file_search_text("极光计划长期资料")


def test_file_search_lookup_failures_and_unknown_documents_fail_closed(
    collections, isolated_library_access_slot, monkeypatch
):
    """库查询异常、文档行不存在：对应文档不可检索（失败关闭）。"""
    from src.knowledge.base import KnowledgeBase

    extension_unit.set_library_access(_AllowAllAccess())
    kb = KnowledgeBase(collections)
    normal_id, restricted_id = _ingest_two_permanent_big_files(kb)

    # 文档行不存在（缺行）：不可检索
    assert "没有已入库" in kb._file_search_text("极光计划长期资料", "kb_does_not_exist")

    def boom(_doc_ids):
        raise RuntimeError("查询失败")

    # 库查询失败：大文件一律不可检索（失败关闭）
    with monkeypatch.context() as patch:
        patch.setattr(collections, "library_ids_for", boom)
        assert "没有已入库" in kb._file_search_text("北辰计划受限资料", restricted_id)
        assert "没有已入库" in kb._file_search_text("极光计划长期资料", normal_id)


def test_add_documents_without_library_id_records_empty_ownership(collections, storage_env):
    """无库区域的摄取文档不再落 default：library_id 记空串，不进库目录与授权目录。"""
    import psycopg
    from src.knowledge.documents import PGKnowledgeStore

    _add(collections, PERMANENT_COLLECTION, "kb_nolib", ["没有库归属的正文。"])
    store = PGKnowledgeStore(
        storage_env["ASSISTANT_POSTGRES_DSN"], schema=collections.schema)
    with psycopg.connect(storage_env["ASSISTANT_POSTGRES_DSN"]) as conn:
        conn.execute(f'SET search_path TO "{collections.schema}", public')
        row = conn.execute(
            "SELECT library_id FROM knowledge_documents WHERE doc_id = %s",
            ("kb_nolib",),
        ).fetchone()
    assert row == ("",)
    assert store.permanent_library_ids() == []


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
