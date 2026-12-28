"""pgvector 混合检索与向量空间集成测试。

默认跳过；设置 ASSISTANT_RUN_DOCKER_TESTS=1 后启动临时 PostgreSQL（pgvector 镜像）。
所有数据为合成 fixture，使用唯一 schema；不读取真实 data/ 或 configs/*.local.yaml。
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from src.knowledge.citations import build_citations
from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan
from src.knowledge.retrieve_pg import PgKnowledgeRetriever
from src.retrieval.bm25 import BM25Index
from src.knowledge.documents import PGKnowledgeStore
from src.storage.pg_vector_store import (
    DimensionMismatchError,
    PgVectorStore,
    VectorSpace,
    VectorSpaceMismatchError,
    chunk_key,
    load_space,
)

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
    project = f"assistant-task08-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(port),
        # 显式覆盖仓库 .env，避免测试误用生产 PG 凭据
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


class _MemoryAssetStore:
    """合成原件存储：PGKnowledgeStore.ingest 只需 save/delete，不写本地资产目录。"""

    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}

    def save(self, data: bytes, ext: str, *, source: str = "upload") -> str:
        digest = hashlib.sha256(bytes(data)).hexdigest()
        asset_id = f"ast_{digest[:32]}"
        self.items[asset_id] = bytes(data)
        return asset_id

    def delete(self, asset_id: str) -> None:
        self.items.pop(asset_id, None)

    def load(self, asset_id: str):
        return self.items.get(asset_id)


class FakeEmbedder:
    """确定性假 embedding：概念桶 + 均匀底噪，零网络、可重复。

    概念桶让「半夜机器保养」与「服务器维护定在午夜」在无共同 BM25 词时仍可
    向量命中；均匀底噪只保证零信号文本向量非零，不引入任意方向的哈希噪声。
    """

    _SIGNALS = {
        0: ("维护", "检修", "保养", "维修"),
        1: ("凌晨", "午夜", "半夜", "深夜", "夜晚"),
        2: ("服务器", "主机", "机器", "设备"),
        3: ("星期", "周", "每月", "号", "财务", "报表", "季度"),
        4: ("网络", "断网", "连接"),
        5: ("数据库", "存储", "归档", "备份", "快照"),
        6: ("猫咪", "宠物", "喝水", "喂水"),
        7: ("通知", "公告", "用户"),
    }

    def __init__(self, model: str = "fake-8", dim: int = 8) -> None:
        self.model = model
        self.dim = dim
        self.provider = "fake"

    def embed(self, texts) -> list[list[float]]:
        return [self._one(str(text)) for text in texts]

    def _one(self, text: str) -> list[float]:
        vec = [0.01] * self.dim
        for dim, words in self._SIGNALS.items():
            if dim < self.dim:
                vec[dim] += 3.0 * sum(text.count(word) for word in words)
        return vec


@pytest.fixture
def knowledge_env(postgres_dsn):
    schema = f"task08_{uuid.uuid4().hex[:12]}"
    store = PGKnowledgeStore(postgres_dsn, schema=schema, asset_store=_MemoryAssetStore())
    yield postgres_dsn, schema, store
    import psycopg

    with psycopg.connect(postgres_dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _seed_documents(store: PGKnowledgeStore) -> dict:
    docs = {
        "ops": store.ingest(
            "运行手册.txt", "服务器维护定在午夜，请提前通知用户。".encode(),
            library_id="ops"),
        "finance": store.ingest(
            "财务日历.txt", "季度财务报表在每月五号生成并归档。".encode(),
            library_id="finance"),
        "pets": store.ingest(
            "宠物须知.txt", "猫咪每天需要喝干净的水。".encode(),
            library_id="pets"),
    }
    assert all(item["status"] == "ready" for item in docs.values())
    return docs


def _vector_store(dsn: str, schema: str, embedder: FakeEmbedder, **kwargs) -> PgVectorStore:
    space = kwargs.pop(
        "space",
        VectorSpace(provider="fake", model=embedder.model, dimensions=embedder.dim),
    )
    return PgVectorStore(dsn, schema=schema, space=space, embedder=embedder, **kwargs)


def _retriever(store, embedder, *, reranker=None) -> tuple[PgKnowledgeRetriever, PgVectorStore]:
    vector_store = _vector_store(store.dsn, store.schema, embedder)
    retriever = PgKnowledgeRetriever(store, vector_store, embedder, reranker=reranker)
    return retriever, vector_store


# ------------------------------------------------------------------ 向量存储


def test_upsert_delete_metadata_filter_and_query(knowledge_env):
    dsn, schema, store = knowledge_env
    docs = _seed_documents(store)
    embedder = FakeEmbedder()
    vector_store = _vector_store(dsn, schema, embedder)
    chunks = store.iter_chunks()

    written = vector_store.upsert(chunks, embedder.embed([row["text"] for row in chunks]))
    assert written == len(chunks) == vector_store.count()

    query_vec = embedder.embed(["服务器维护"])[0]
    hits = vector_store.search(query_vec, 5)
    assert hits and hits[0]["metadata"]["doc_id"] == docs["ops"]["doc_id"]
    assert hits[0]["metadata"]["space_id"] == vector_store.space_id
    assert hits[0]["similarity"] >= hits[-1]["similarity"]

    filtered = vector_store.search(query_vec, 5, filters={"doc_id": docs["finance"]["doc_id"]})
    assert filtered
    assert {hit["metadata"]["doc_id"] for hit in filtered} == {docs["finance"]["doc_id"]}

    assert vector_store.delete_doc(docs["finance"]["doc_id"]) >= 1
    assert vector_store.count() == len(chunks) - len(
        [row for row in chunks if row["doc_id"] == docs["finance"]["doc_id"]]
    )


def test_dimension_mismatch_unknown_and_empty_space(knowledge_env):
    dsn, schema, store = knowledge_env
    _seed_documents(store)
    embedder = FakeEmbedder()
    vector_store = _vector_store(dsn, schema, embedder)
    chunks = store.iter_chunks()

    assert load_space(dsn, schema=schema, space_id="vsp_missing") is None
    empty_space = VectorSpace(provider="fake", model="empty-8", dimensions=8)
    empty_store = PgVectorStore(dsn, schema=schema, space=empty_space)
    assert empty_store.count() == 0
    assert empty_store.search(embedder.embed(["任何查询"])[0], 3) == []

    with pytest.raises(DimensionMismatchError):
        vector_store.upsert(chunks, [[0.0] * 16 for _ in chunks])
    with pytest.raises(DimensionMismatchError):
        vector_store.search([0.0] * 16, 3)


def test_two_spaces_cannot_mix_and_archived_is_read_only(knowledge_env):
    dsn, schema, store = knowledge_env
    _seed_documents(store)
    chunks = store.iter_chunks()
    fake8, fake16 = FakeEmbedder("fake-8", 8), FakeEmbedder("fake-16", 16)

    store8 = _vector_store(dsn, schema, fake8, space_id="fixed_space")
    with pytest.raises(VectorSpaceMismatchError):
        _vector_store(
            dsn, schema, fake8,
            space=VectorSpace(provider="fake", model="other-8", dimensions=8),
            space_id="fixed_space",
        )

    store16 = _vector_store(dsn, schema, fake16)
    store8.upsert(chunks, fake8.embed([row["text"] for row in chunks]))
    store16.upsert(chunks, fake16.embed([row["text"] for row in chunks]))

    hits8 = store8.search(fake8.embed(["服务器维护"])[0], 10)
    hits16 = store16.search(fake16.embed(["服务器维护"])[0], 10)
    assert {hit["metadata"]["space_id"] for hit in hits8} == {store8.space_id}
    assert {hit["metadata"]["space_id"] for hit in hits16} == {store16.space_id}
    assert len(hits8) == len(hits16) == len(chunks)

    store16.archive_space()
    with pytest.raises(ValueError):
        store16.upsert(chunks, fake16.embed([row["text"] for row in chunks]))
    with pytest.raises(ValueError):
        store16.delete_doc(chunks[0]["doc_id"])
    assert store16.search(fake16.embed(["服务器维护"])[0], 10)


# ------------------------------------------------------------------ 混合检索


def test_hybrid_retrieval_keyword_vector_only_metadata_and_citations(knowledge_env):
    _, _, store = knowledge_env
    docs = _seed_documents(store)
    embedder = FakeEmbedder()
    retriever, vector_store = _retriever(store, embedder)
    report = retriever.reindex()
    assert report["embedded"] > 0
    assert report["space_id"] == vector_store.space_id

    keyword = retriever.retrieve("财务报表", 5)
    assert keyword and keyword[0].metadata["doc_id"] == docs["finance"]["doc_id"]
    ops_key = chunk_key(docs["ops"]["doc_id"], 1, 0)
    candidates = retriever.recall("服务器维护", 5)
    top = next(candidate for candidate in candidates if candidate.key == ops_key)
    assert top.source == "fused"
    assert set(top.ranks) == {"bm25", "vector"}

    paraphrase = retriever.recall("半夜机器保养", 5)
    vector_only = next(
        candidate for candidate in paraphrase
        if candidate.chunk.metadata.get("doc_id") == docs["ops"]["doc_id"]
    )
    assert "bm25" not in vector_only.ranks
    assert "vector" in vector_only.ranks

    hits = retriever.retrieve("财务报表", 5)
    metadata = hits[0].metadata
    assert metadata["doc_id"] == docs["finance"]["doc_id"]
    assert metadata["filename"] == "财务日历.txt"
    assert metadata["chunk_index"] == 0
    assert metadata["version"] == 1
    assert metadata["source"] == "knowledge"
    assert metadata["space_id"] == vector_store.space_id

    citations = build_citations(hits)
    assert citations
    assert citations[0].filename == "财务日历.txt"
    assert citations[0].source == "knowledge"
    assert citations[0].location


def test_deleted_document_is_not_returned(knowledge_env):
    _, _, store = knowledge_env
    docs = _seed_documents(store)
    embedder = FakeEmbedder()
    retriever, _ = _retriever(store, embedder)
    retriever.reindex()
    assert retriever.retrieve("财务报表", 5)

    assert store.delete(docs["finance"]["doc_id"]) is True
    assert all(
        hit.metadata.get("doc_id") != docs["finance"]["doc_id"]
        for hit in retriever.retrieve("财务报表", 5)
    )


class _BrokenReranker:
    available = True
    candidates = 10
    oversample = 1

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.last_outcome = None

    def __call__(self, query, candidates):
        self.last_outcome = "error"
        raise self.error


@pytest.mark.parametrize("error", [None, TimeoutError("rerank timeout"), RuntimeError("rerank failed")])
def test_rerank_absent_timeout_failure_falls_back_to_hybrid(knowledge_env, error):
    _, _, store = knowledge_env
    docs = _seed_documents(store)
    embedder = FakeEmbedder()
    reranker = None if error is None else _BrokenReranker(error)
    retriever, _ = _retriever(store, embedder, reranker=reranker)
    retriever.reindex()

    hits = retriever.retrieve("服务器维护", 5)
    assert hits
    assert hits[0].metadata["doc_id"] == docs["ops"]["doc_id"]
    if error is None:
        assert retriever.last_chain["rerank"] == "absent"
    else:
        assert retriever.last_chain["rerank"] == "error"


def test_golden_fixture_stable_and_bm25_baseline_unchanged(knowledge_env):
    _, _, store = knowledge_env
    docs = _seed_documents(store)
    embedder = FakeEmbedder()
    retriever, _ = _retriever(store, embedder)
    retriever.reindex()

    for query, expected_doc in (
        ("服务器维护", docs["ops"]["doc_id"]),
        ("财务报表", docs["finance"]["doc_id"]),
        ("猫咪喝水", docs["pets"]["doc_id"]),
    ):
        first = [hit.metadata["doc_id"] for hit in retriever.retrieve(query, 3)]
        second = [hit.metadata["doc_id"] for hit in retriever.retrieve(query, 3)]
        assert first == second
        assert first[0] == expected_doc

        rows = store.iter_chunks()
        index = BM25Index([
            (chunk_key(row["doc_id"], row["version"], row["seq"]), row["text"])
            for row in rows
        ])
        baseline = [key for key, _score in index.search(query, 3)]
        assert baseline, "golden query 应在 BM25 上有命中（解释向量腿的增益，不掩盖退化）"
        assert baseline[0] == chunk_key(expected_doc, 1, 0)


def test_retrieval_status_and_domain_boundary(knowledge_env):
    _, _, store = knowledge_env
    _seed_documents(store)
    embedder = FakeEmbedder()
    retriever, _ = _retriever(store, embedder)
    retriever.reindex()

    hits = retriever.retrieve("财务报表", 5)
    assert hits and hits[0].metadata["doc_id"]
    assert not hasattr(retriever, "search_memory")  # 知识不冒充记忆检索
    status = retriever.retrieval_status()
    assert status["legs"] == {"bm25": "ok", "vector": "ok"}
    assert retriever.last_chain.get("candidates") is not None


# ------------------------------------------------------------ 逐库方案 / 领域隔离


def _seed_library_documents(store: PGKnowledgeStore) -> dict:
    return {
        "alpha": store.ingest(
            "运行手册.txt", "服务器维护定在午夜，请提前通知用户。".encode(),
            library_id="alpha"),
        "beta": store.ingest(
            "财务日历.txt", "季度财务报表在每月五号生成并归档。".encode(),
            library_id="beta"),
        "gamma": store.ingest(
            "宠物须知.txt", "猫咪每天需要喝干净的水。".encode(),
            library_id="gamma"),
    }


def test_library_scoped_bm25_and_vector_filters(knowledge_env):
    dsn, schema, store = knowledge_env
    docs = _seed_library_documents(store)
    embedder = FakeEmbedder()
    retriever, vector_store = _retriever(store, embedder)
    retriever.reindex()

    alpha = retriever.retrieve("服务器维护", 5, library_ids=["alpha"])
    assert alpha
    assert {hit.metadata["library_id"] for hit in alpha} == {"alpha"}
    assert {hit.metadata["doc_id"] for hit in alpha} == {docs["alpha"]["doc_id"]}

    multi = retriever.retrieve("财务报表", 5, library_ids=["alpha", "beta"])
    assert multi
    assert {hit.metadata["library_id"] for hit in multi} <= {"alpha", "beta"}

    missing = retriever.retrieve("服务器维护", 5, library_ids=["missing"])
    assert list(missing) == []  # 不存在库不得退化为全库

    vector_hits = vector_store.search(
        embedder.embed(["季度财务报表"])[0], 5, filters={"library_id": "beta"})
    assert vector_hits
    assert {hit["metadata"]["library_id"] for hit in vector_hits} == {"beta"}


def test_per_library_retrieval_plan(knowledge_env):
    _, _, store = knowledge_env
    _seed_library_documents(store)
    embedder = FakeEmbedder()
    vector_store = _vector_store(store.dsn, store.schema, embedder)
    plans = {
        "alpha": LibraryPlan(
            library_id="alpha", name="运行库",
            retrieval=RetrievalPlan(
                bm25=True, vector=False, rerank=False, top_k=1),
            generation=GenerationPlan(role="chat"),
        ),
    }
    # default 已退役：不限定库的全局默认方案改由 global_plan_provider 提供。
    global_plan = LibraryPlan(
        library_id="", name="",
        retrieval=RetrievalPlan(top_k=5, rerank=False),
        generation=GenerationPlan(),
    )
    retriever = PgKnowledgeRetriever(
        store, vector_store, embedder, plans=plans,
        global_plan_provider=lambda: global_plan)
    retriever.reindex()

    alpha = retriever.retrieve("服务器维护", library_ids=["alpha"])
    assert len(alpha) <= 1
    assert alpha and alpha[0].metadata["library_id"] == "alpha"
    status = retriever.retrieval_status()
    assert status["plan"] == "alpha"
    assert status["vector"] is False
    assert status["legs"] == {"bm25": "ok"}

    beta = retriever.retrieve("财务报表", library_ids=["beta"])
    assert beta  # beta 未单独配置 → 继承全局默认（含向量腿）


def test_pg_knowledge_assembly(knowledge_env, monkeypatch):
    """主装配路径：知识检索器直接装配（无记忆域合并层），选库查询只带目标库。"""
    dsn, schema, store = knowledge_env
    _seed_library_documents(store)
    monkeypatch.setenv("ASSISTANT_RETRIEVAL_STORE", "postgres")
    monkeypatch.setenv("ASSISTANT_EVENT_STORE", "postgres")
    monkeypatch.setenv("ASSISTANT_POSTGRES_DSN", dsn)
    monkeypatch.setenv("ASSISTANT_POSTGRES_SCHEMA", schema)
    from src.main import _build_knowledge_retriever, _quality_sources

    retriever = _build_knowledge_retriever(embedding_client=FakeEmbedder())
    assert isinstance(retriever, PgKnowledgeRetriever)

    # 管理面必须直接从检索器读到向量空间服务（否则两处 503 回归）
    assert retriever.embedding_admin is not None
    quality = _quality_sources(retriever, FakeEmbedder())
    assert callable(quality.get("embedding_spaces_source"))
    assert callable(quality.get("rerank_status_source"))

    hits = list(retriever.retrieve("服务器维护", k=5, library_ids=["alpha"]))
    assert hits
    assert all(hit.metadata.get("library_id") == "alpha" for hit in hits)
    assert all(hit.metadata.get("source") == "knowledge" for hit in hits)
    assert all("mem_id" not in hit.metadata for hit in hits)
    assert not hasattr(retriever, "search_memory")


def test_deleted_document_vectors_are_purged_from_every_space(knowledge_env):
    """PGKnowledgeStore.delete 必须清掉文档在所有向量空间（含归档空间）的残留向量，
    不只是让 search 不再返回它：knowledge_chunk_vectors 没有外键，留下的孤儿行
    会一直冒充当前内容，直到被后续的空间切换/查询意外触发。"""
    dsn, schema, store = knowledge_env
    docs = _seed_documents(store)
    fake8, fake16 = FakeEmbedder("fake-8", 8), FakeEmbedder("fake-16", 16)
    store8 = _vector_store(dsn, schema, fake8)
    store16 = _vector_store(dsn, schema, fake16)
    chunks = store.iter_chunks()
    store8.upsert(chunks, fake8.embed([row["text"] for row in chunks]))
    store16.upsert(chunks, fake16.embed([row["text"] for row in chunks]))
    store16.archive_space()

    doc_id = docs["finance"]["doc_id"]
    assert store.delete(doc_id) is True

    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        row = conn.execute(
            "SELECT count(*) FROM knowledge_chunk_vectors WHERE doc_id = %s", (doc_id,)
        ).fetchone()
    assert row[0] == 0  # 两个空间（含已归档的 store16）都不该再有残留向量


def test_search_excludes_vectors_for_stale_version_or_missing_chunk(knowledge_env):
    """search 的查询期保证独立于任何删除路径是否完整：直接伪造一条孤儿向量
    （对应的 chunk 行已不存在）和一条旧版本向量，两者都不得被返回。"""
    dsn, schema, store = knowledge_env
    docs = _seed_documents(store)
    embedder = FakeEmbedder()
    vector_store = _vector_store(dsn, schema, embedder)
    chunks = store.iter_chunks()
    vector_store.upsert(chunks, embedder.embed([row["text"] for row in chunks]))
    doc_id = docs["ops"]["doc_id"]

    import psycopg
    from psycopg.types.json import Jsonb

    from src.storage.pg_vector_store import chunk_key

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        with conn.transaction():
            # 孤儿：seq=99 没有对应的 knowledge_chunks 行
            conn.execute(
                """
                INSERT INTO knowledge_chunk_vectors(
                    space_id, doc_id, version, seq, chunk_key, text, metadata, embedding
                ) VALUES (%s, %s, 1, 99, %s, %s, %s, %s::vector)
                """,
                (vector_store.space_id, doc_id, chunk_key(doc_id, 1, 99),
                 "孤儿块：没有对应 chunk 行",
                 Jsonb({"doc_id": doc_id, "version": 1, "seq": 99}),
                 json.dumps(embedder.embed(["孤儿块：没有对应 chunk 行"])[0])),
            )
            # 旧版本：version=0 不是该文档的当前（最大）版本
            conn.execute(
                """
                INSERT INTO knowledge_chunk_vectors(
                    space_id, doc_id, version, seq, chunk_key, text, metadata, embedding
                ) VALUES (%s, %s, 0, 0, %s, %s, %s, %s::vector)
                """,
                (vector_store.space_id, doc_id, chunk_key(doc_id, 0, 0),
                 "旧版本块",
                 Jsonb({"doc_id": doc_id, "version": 0, "seq": 0}),
                 json.dumps(embedder.embed(["旧版本块"])[0])),
            )

    query_vec = embedder.embed(["服务器维护"])[0]
    hits = vector_store.search(query_vec, 50)
    returned_keys = {hit["id"] for hit in hits}
    assert chunk_key(doc_id, 1, 99) not in returned_keys
    assert chunk_key(doc_id, 0, 0) not in returned_keys
    # 当前版本的真实 chunk 仍然正常返回
    assert any(key.startswith(f"{doc_id}#1:") for key in returned_keys)
