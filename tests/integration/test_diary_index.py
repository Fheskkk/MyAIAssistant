"""日记 PG 索引同步集成测试（Spec 10）。

默认跳过；ASSISTANT_RUN_DOCKER_TESTS=1 后启动临时 PostgreSQL（pgvector）。
合成数据 + 唯一 schema；验证整篇重切、版本递增、旧版向量退出检索、空正文移除、
同内容不同日期共存与夜间对账。
"""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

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
    project = f"assistant-diary-{uuid.uuid4().hex[:8]}"
    env = {**os.environ, "COMPOSE_PROJECT_NAME": project, "ASSISTANT_POSTGRES_PORT": str(port)}
    dsn = f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant"
    try:
        subprocess.run(["docker", "compose", "up", "-d", "postgres"],
                       cwd=REPO_ROOT, env=env, check=True)
        import psycopg
        for _ in range(90):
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
        subprocess.run(["docker", "compose", "down", "-v", "--remove-orphans"],
                       cwd=REPO_ROOT, env=env, check=False)


class FakeEmbedder:
    model = "fake-8"
    dim = 8

    def embed(self, texts):
        out = []
        for text in texts:
            vec = [0.0] * 8
            for i, ch in enumerate(str(text)):
                vec[i % 8] += (ord(ch) % 97) / 97.0
            norm = sum(x * x for x in vec) ** 0.5 or 1.0
            out.append([x / norm for x in vec])
        return out


@pytest.fixture()
def schema(postgres_dsn):
    name = f"diary_{uuid.uuid4().hex[:10]}"
    import psycopg
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
    yield name
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'DROP SCHEMA "{name}" CASCADE')


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _setup_space(dsn, schema):
    from src.storage.pg_vector_store import PgVectorStore, VectorSpace
    space = VectorSpace(model="fake-8", dimensions=8, provider="test")
    PgVectorStore(dsn, schema=schema, space=space, embedder=FakeEmbedder())
    return space


def test_index_version_and_old_vectors_exit(postgres_dsn, schema):
    from src.diary.index import DiaryIndexer, diary_doc_id
    from src.knowledge.documents import PGKnowledgeStore
    _setup_space(postgres_dsn, schema)
    indexer = DiaryIndexer(postgres_dsn, schema=schema, embedder=FakeEmbedder())
    store = PGKnowledgeStore(postgres_dsn, schema=schema)

    text1 = "# 今天\n\n去了公园散步。"
    r1 = indexer.index("2026-12-03", text1, _sha(text1))
    assert r1["status"] == "ready" and r1["version"] == 1
    assert indexer.indexed_sha("2026-12-03") == _sha(text1)

    doc_id = diary_doc_id("2026-12-03")
    chunks_v1 = [c for c in store.iter_chunks() if c["doc_id"] == doc_id]
    assert chunks_v1 and all(c["version"] == 1 for c in chunks_v1)
    assert chunks_v1[0]["library_id"] == "diary"

    text2 = "# 今天\n\n去了公园散步，还买了咖啡。"
    r2 = indexer.index("2026-12-03", text2, _sha(text2))
    assert r2["version"] == 2
    chunks_v2 = [c for c in store.iter_chunks() if c["doc_id"] == doc_id]
    assert chunks_v2 and all(c["version"] == 2 for c in chunks_v2)

    import psycopg
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        rows = conn.execute(
            "SELECT version FROM knowledge_chunk_vectors WHERE doc_id = %s", (doc_id,)
        ).fetchall()
    assert rows and all(int(r[0]) == 2 for r in rows)  # 旧版向量已退出


def test_empty_removes_and_same_content_different_dates(postgres_dsn, schema):
    from src.diary.index import DiaryIndexer, diary_doc_id
    _setup_space(postgres_dsn, schema)
    indexer = DiaryIndexer(postgres_dsn, schema=schema, embedder=FakeEmbedder())
    same = "相同内容"
    assert indexer.index("2026-12-01", same, _sha(same))["status"] == "ready"
    assert indexer.index("2026-12-02", same, _sha(same))["status"] == "ready"  # 部分索引放行
    assert indexer.indexed_sha("2026-12-01") == _sha(same)
    empty = indexer.index("2026-12-01", "   ", _sha("   "))
    assert empty["status"] == "empty"
    assert indexer.indexed_sha("2026-12-01") is None
    assert indexer.indexed_sha("2026-12-02") == _sha(same)


def test_reconcile_reindexes_mismatch(postgres_dsn, schema):
    from src.diary.index import DiaryIndexer
    _setup_space(postgres_dsn, schema)
    indexer = DiaryIndexer(postgres_dsn, schema=schema, embedder=FakeEmbedder())
    texts = {"2026-12-01": "甲", "2026-12-02": "乙"}
    indexer.index("2026-12-01", texts["2026-12-01"], _sha(texts["2026-12-01"]))
    texts["2026-12-02"] = "乙·改"
    entries = [{"date": d, "version": _sha(t)} for d, t in texts.items()]
    report = indexer.reconcile(entries, lambda d: texts[d])
    assert report["reindexed"] == 1 and report["failed"] == 0
    assert indexer.indexed_sha("2026-12-02") == _sha("乙·改")


def test_indexed_sha_requires_all_current_vectors(postgres_dsn, schema):
    """文档/chunk 存在但向量不全时仍视为未索引，允许同 SHA 补建。"""
    import psycopg

    from src.diary.index import DiaryIndexer, diary_doc_id
    _setup_space(postgres_dsn, schema)
    indexer = DiaryIndexer(postgres_dsn, schema=schema, embedder=FakeEmbedder())
    text = "需要完整向量"
    version = _sha(text)
    indexer.index("2026-12-03", text, version)

    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(
            "DELETE FROM knowledge_chunk_vectors WHERE ctid = ("
            " SELECT ctid FROM knowledge_chunk_vectors WHERE doc_id = %s LIMIT 1)",
            (diary_doc_id("2026-12-03"),),
        )
        conn.commit()
    assert indexer.indexed_sha("2026-12-03") is None

    repaired = indexer.index("2026-12-03", text, version)
    assert repaired["status"] == "ready"
    assert indexer.indexed_sha("2026-12-03") == version


def test_indexed_sha_requires_current_chunk_profile(postgres_dsn, schema):
    """旧切分口径的 chunk 视为未索引，夜间对账据此自动按新规则重建。"""
    import psycopg

    from src.diary.index import DiaryIndexer, diary_doc_id
    _setup_space(postgres_dsn, schema)
    indexer = DiaryIndexer(postgres_dsn, schema=schema, embedder=FakeEmbedder())
    text = "旧口径正文"
    indexer.index("2026-12-03", text, _sha(text))
    assert indexer.indexed_sha("2026-12-03") == _sha(text)

    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(
            "UPDATE knowledge_chunks SET metadata = metadata - 'chunk_profile' "
            "WHERE doc_id = %s",
            (diary_doc_id("2026-12-03"),),
        )
        conn.commit()
    assert indexer.indexed_sha("2026-12-03") is None


def test_diary_rewrite_and_delete_purge_vectors_in_other_spaces_too(postgres_dsn, schema):
    """日记 doc_id 全局唯一：索引器自己的 DELETE 必须跨空间，否则改写/删除后，
    另一个知识域空间（哪怕已归档）仍留着该日记的旧版/已删向量，切回它时会冒充
    当前内容。"""
    import psycopg

    from src.diary.index import DiaryIndexer, diary_doc_id
    from src.storage.pg_vector_store import PgVectorStore, VectorSpace

    class _Fake16Embedder(FakeEmbedder):
        model = "fake-16"
        dim = 16

        def embed(self, texts):
            return [vec + vec for vec in super().embed(texts)]  # 8 维拼成 16 维

    primary_space = _setup_space(postgres_dsn, schema)
    other_space = VectorSpace(model="fake-16", dimensions=16, provider="test")
    embedder16 = _Fake16Embedder()
    other_store = PgVectorStore(
        postgres_dsn, schema=schema, space=other_space, embedder=embedder16,
    )
    doc_id = diary_doc_id("2026-12-05")

    # 另一个空间里手工放一条该日记的向量，模拟“曾经嵌入过、后来归档”的空间。
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        with conn.transaction():
            conn.execute(
                "INSERT INTO knowledge_chunk_vectors("
                "space_id, doc_id, version, seq, chunk_key, text, metadata, embedding"
                ") VALUES (%s, %s, 1, 0, %s, 'stale', '{}'::jsonb, "
                "(SELECT array_fill(0.1, ARRAY[16])::vector))",
                (other_store.space_id, doc_id, f"{doc_id}#1:0"),
            )
    other_store.archive_space()

    indexer = DiaryIndexer(
        postgres_dsn, schema=schema, embedder=FakeEmbedder(), space_id=primary_space.space_id,
    )
    text = "今天写了点东西。"
    indexer.index("2026-12-05", text, _sha(text))

    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        row = conn.execute(
            "SELECT count(*) FROM knowledge_chunk_vectors "
            "WHERE doc_id = %s AND space_id = %s",
            (doc_id, other_store.space_id),
        ).fetchone()
    assert row[0] == 0  # 改写清掉了另一个（已归档）空间里该日记的旧向量

    # 再放一条，验证删除路径（空正文 → _remove）同样跨空间清理。
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        with conn.transaction():
            conn.execute(
                "INSERT INTO knowledge_chunk_vectors("
                "space_id, doc_id, version, seq, chunk_key, text, metadata, embedding"
                ") VALUES (%s, %s, 2, 0, %s, 'stale2', '{}'::jsonb, "
                "(SELECT array_fill(0.1, ARRAY[16])::vector))",
                (other_store.space_id, doc_id, f"{doc_id}#2:0"),
            )
    indexer.index("2026-12-05", "   ", _sha("   "))  # 空正文 → 删除
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        row = conn.execute(
            "SELECT count(*) FROM knowledge_chunk_vectors WHERE doc_id = %s", (doc_id,),
        ).fetchone()
    assert row[0] == 0

def test_indexed_shas_batch_matches_single(postgres_dsn, schema):
    """启动扫描用的批量查询与单篇查询口径一致：就绪返回 sha，缺失/向量不全为 None。"""
    import psycopg

    from src.diary.index import DiaryIndexer, diary_doc_id
    _setup_space(postgres_dsn, schema)
    indexer = DiaryIndexer(postgres_dsn, schema=schema, embedder=FakeEmbedder())
    text_a = "第一篇日记正文。"
    text_b = "第二篇日记正文。"
    indexer.index("2026-12-01", text_a, _sha(text_a))
    indexer.index("2026-12-02", text_b, _sha(text_b))

    # 2026-12-02 删掉一条向量，应判为未完整索引。
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(
            "DELETE FROM knowledge_chunk_vectors WHERE ctid = ("
            " SELECT ctid FROM knowledge_chunk_vectors WHERE doc_id = %s LIMIT 1)",
            (diary_doc_id("2026-12-02"),),
        )
        conn.commit()

    result = indexer.indexed_shas(["2026-12-01", "2026-12-02", "2026-12-03"])

    assert result == {
        "2026-12-01": _sha(text_a),
        "2026-12-02": None,
        "2026-12-03": None,
    }
    assert indexer.indexed_sha("2026-12-01") == _sha(text_a)
    assert indexer.indexed_sha("2026-12-02") is None
