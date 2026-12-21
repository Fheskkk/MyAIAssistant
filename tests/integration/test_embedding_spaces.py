"""embedding 向量空间生命周期、增量重建与精排独立开关集成测试。

默认跳过；设置 ASSISTANT_RUN_DOCKER_TESTS=1 后启动临时 PostgreSQL（pgvector 镜像）。
所有数据为合成 fixture，使用唯一 schema；不读取真实 data/ 或 configs/*.local.yaml。

两个确定性假 embedding（8 维 / 16 维）让「构建 → 校验 → 切换 → 增量」全程零网络、
可重复：同一文本的语义桶方向稳定，因此切换前后 golden query 的 top doc 可对账。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path

import pytest

from src.knowledge.retrieve_pg import PgKnowledgeRetriever
from src.knowledge.documents import PGKnowledgeStore
from src.llm import health as health_unit
from src.storage.pg_vector_store import (
    PgVectorStore,
    SpaceReadOnlyError,
    chunk_key,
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
    project = f"assistant-task09-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(port),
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
    """合成原件存储：PGKnowledgeStore.ingest 只需 save/delete，不落真实资产目录。"""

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


class CountingFakeEmbedder:
    """确定性假 embedding（维度可变）+ 调用批次账本，用于增量断言。"""

    _SIGNALS = {
        0: ("维护", "检修", "保养", "维修", "巡检"),
        1: ("凌晨", "午夜", "半夜", "深夜", "夜晚"),
        2: ("服务器", "主机", "机器", "设备"),
        3: ("星期", "周", "每月", "号", "财务", "报表", "季度"),
        4: ("网络", "断网", "连接"),
        5: ("数据库", "存储", "归档", "备份", "快照"),
        6: ("猫咪", "宠物", "喝水", "喂水"),
        7: ("通知", "公告", "用户"),
    }

    def __init__(self, model: str, dim: int, *, fail_after: int | None = None) -> None:
        self.model = model
        self.dim = dim
        self.provider = "fake"
        self.fail_after = fail_after
        self.batches: list[list[str]] = []

    @property
    def calls(self) -> int:
        return len(self.batches)

    def embed(self, texts) -> list[list[float]]:
        if self.fail_after is not None and len(self.batches) >= self.fail_after:
            raise RuntimeError("fake embedding 故障")
        batch = [str(text) for text in texts]
        self.batches.append(batch)
        return [self._one(text) for text in batch]

    def _one(self, text: str) -> list[float]:
        vec = [0.01] * self.dim
        for index, words in self._SIGNALS.items():
            if index < self.dim:
                vec[index] += 3.0 * sum(text.count(word) for word in words)
        return vec


@pytest.fixture
def knowledge_env(postgres_dsn):
    schema = f"task09_{uuid.uuid4().hex[:12]}"
    store = PGKnowledgeStore(postgres_dsn, schema=schema, asset_store=_MemoryAssetStore())
    yield postgres_dsn, schema, store
    import psycopg

    with psycopg.connect(postgres_dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _seed_documents(store: PGKnowledgeStore) -> dict:
    docs = {
        "ops": store.ingest("运行手册.txt", "服务器维护定在午夜，请提前通知用户。".encode()),
        "finance": store.ingest("财务日历.txt", "季度财务报表在每月五号生成并归档。".encode()),
        "pets": store.ingest("宠物须知.txt", "猫咪每天需要喝干净的水。".encode()),
    }
    assert all(item["status"] == "ready" for item in docs.values())
    return docs


class Environment:
    def __init__(self, dsn: str, schema: str, store: PGKnowledgeStore,
                 service, fake8: CountingFakeEmbedder, fake16: CountingFakeEmbedder) -> None:
        self.dsn = dsn
        self.schema = schema
        self.store = store
        self.service = service
        self.fake8 = fake8
        self.fake16 = fake16

    def build(self, model: str, dimensions: int, *, batch_size: int = 2) -> dict:
        job = self.service.start_build({
            "provider": "fake", "model": model, "dimensions": dimensions,
            "batch_size": batch_size,
        })
        assert job["status"] == "queued"
        return self.service.run_job(job["job_id"])

    def retriever(self, *, reranker=None) -> PgKnowledgeRetriever:
        return PgKnowledgeRetriever(
            self.store, None, self.fake8,
            vector_store_provider=self.service.recall_store,
            reranker=reranker,
            rerank_enabled=self.service.rerank_enabled,
        )


@pytest.fixture
def env(knowledge_env):
    from src.storage.pg_embedding_spaces import EmbeddingSpaceService

    dsn, schema, store = knowledge_env
    _seed_documents(store)
    fake8 = CountingFakeEmbedder("fake-8", 8)
    fake16 = CountingFakeEmbedder("fake-16", 16)
    bad = CountingFakeEmbedder("fake-bad", 8, fail_after=1)

    def factory(provider: str, model: str, dimensions: int):
        del provider, dimensions
        return {"fake-8": fake8, "fake-16": fake16, "fake-bad": bad}.get(model)

    service = EmbeddingSpaceService(
        dsn, schema=schema, knowledge_store=store,
        embedder_factory=factory, background=False,
    )
    environment = Environment(dsn, schema, store, service, fake8, fake16)
    environment.bad = bad
    return environment


# ------------------------------------------------------------------ 构建 / 切换


def test_build_without_dimensions_probes_model_dimensions(env):
    """维度随模型固定：未传 dimensions 时自动探测，不要求用户选择。"""
    job = env.service.start_build({
        "provider": "fake", "model": "fake-16", "batch_size": 2,
    })
    done = env.service.run_job(job["job_id"])
    assert done["status"] == "ready"
    assert done["space"]["dimensions"] == 16


def test_build_progress_ready_switch_and_query(env):
    done = env.build("fake-8", 8)
    assert done["status"] == "ready"
    assert done["processed"] == done["total"] == 3
    assert done["error"] is None

    state = env.service.list_spaces()
    assert state["active_space_id"] is None
    space = next(item for item in state["spaces"] if item["space_id"] == done["space_id"])
    assert space["status"] == "ready"

    switched = env.service.switch(done["space_id"])
    assert switched["active_space_id"] == done["space_id"]
    assert switched["space"]["status"] == "active"

    hits = env.retriever().retrieve("服务器维护", 5)
    assert hits and hits[0].metadata["doc_id"] == _doc_id(env.store, "运行手册.txt")


def _doc_id(store: PGKnowledgeStore, filename: str) -> str:
    return next(
        row["doc_id"] for row in store.list_documents() if row["filename"] == filename
    )


def test_second_space_switch_and_switch_back_embeds_only_diff(env):
    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    count_a = env.service.vector_store(space_a).count()
    assert count_a == 3

    new_doc = env.store.ingest("巡检新规.txt", "新的服务器巡检安排在午夜进行。".encode())
    assert new_doc["status"] == "ready"

    calls_a_before_b = env.fake8.calls
    second = env.build("fake-16", 16)
    space_b = second["space_id"]
    assert space_b != space_a
    assert env.fake8.calls == calls_a_before_b, "构建 B 不得触碰 A 的 embedder"

    switched_b = env.service.switch(space_b)
    assert switched_b["active_space_id"] == space_b
    golden_before = [
        hit.metadata["doc_id"] for hit in env.retriever().retrieve("服务器维护", 3)
    ]
    assert golden_before and golden_before[0] == _doc_id(env.store, "运行手册.txt")

    calls_before_back = env.fake8.calls
    texts_before_back = sum(len(batch) for batch in env.fake8.batches)
    switched_a = env.service.switch(space_a)
    assert switched_a["active_space_id"] == space_a
    assert switched_a["embedded"] == 1, "切回 A 只应补新增/变更 chunk"
    new_texts = [
        text
        for batch in env.fake8.batches[calls_before_back:]
        for text in batch
    ]
    assert sum(len(batch) for batch in env.fake8.batches) == texts_before_back + 1
    assert len(new_texts) == 1
    assert any("新的服务器巡检" in text for text in new_texts)

    assert env.service.vector_store(space_a).count() == count_a + 1
    state = env.service.list_spaces()
    by_id = {item["space_id"]: item for item in state["spaces"]}
    assert by_id[space_a]["status"] == "active"
    assert by_id[space_b]["status"] == "archived"
    assert by_id[space_b]["chunks"] == 4, "旧空间不自动删除"

    golden_after = [
        hit.metadata["doc_id"] for hit in env.retriever().retrieve("服务器维护", 3)
    ]
    assert golden_after == golden_before


def test_switching_knowledge_space_leaves_other_domains_active(env):
    """切换知识库空间只归档知识域的旧空间：记忆域、对话域的 active 空间由各自模块管理。"""
    import psycopg

    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        for space_id, domain in (("vsp_memory_keep", "memory"), ("vspc_conversation_keep", "conversation")):
            conn.execute(
                "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
                "VALUES (%s, 'fake', 'other-domain', 8, 'active', %s)",
                (space_id, domain),
            )

    first = env.build("fake-8", 8)
    env.service.switch(first["space_id"])
    second = env.build("fake-16", 16)
    env.service.switch(second["space_id"])

    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        status = dict(conn.execute("SELECT space_id, status FROM vector_spaces").fetchall())
    assert status[first["space_id"]] == "archived"  # 知识域的旧空间照常归档
    assert status[second["space_id"]] == "active"
    assert status["vsp_memory_keep"] == status["vspc_conversation_keep"] == "active"


def test_switch_treats_spaces_of_other_domains_as_unknown_and_changes_nothing(env):
    """知识库切换只认知识域的空间：别的域的空间按不存在处理，不归档知识域 active，也不嵌入知识 chunk。"""
    import psycopg

    from src.recall.store import PgConversationStore

    first = env.build("fake-8", 8)
    env.service.switch(first["space_id"])  # 知识域当前的 active 空间
    # provider/model 与知识空间相同：若按 embedder 直接解析，会把知识 chunk 嵌进别的域的空间
    conversation_space = PgConversationStore(env.dsn, schema=env.schema).ensure_space(
        CountingFakeEmbedder("fake-8", 8))
    memory_spaces = ("vsp_memory_ready", "vsp_memory_active")
    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(  # 已退役的对话空间
            "UPDATE vector_spaces SET status = 'archived', archived_at = now() WHERE space_id = %s",
            (conversation_space,),
        )
        for space_id, status in zip(memory_spaces, ("ready", "active")):
            conn.execute(
                "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
                "VALUES (%s, 'fake', 'fake-8', 8, %s, 'memory')",
                (space_id, status),
            )

    def snapshot():
        with psycopg.connect(env.dsn) as conn:
            conn.execute(f'SET search_path TO "{env.schema}", public')
            statuses = dict(conn.execute("SELECT space_id, status FROM vector_spaces").fetchall())
            vectors = dict(conn.execute(
                "SELECT space_id, count(*) FROM knowledge_chunk_vectors GROUP BY space_id"
            ).fetchall())
        return statuses, vectors

    before = snapshot()
    calls_before = env.fake8.calls
    assert before[0][first["space_id"]] == "active" and before[0][conversation_space] == "archived"
    for other in (*memory_spaces, conversation_space):
        with pytest.raises(KeyError):
            env.service.switch(other)

    assert snapshot() == before  # 知识域 active 没被归档，别的域状态原样，没有 chunk 嵌进别的域
    assert env.fake8.calls == calls_before  # embedder 一次都没调用
    assert env.service.list_spaces()["active_space_id"] == first["space_id"]


def test_failed_partial_build_never_activates_and_retry_resumes(env):
    bad = env.bad
    failed = env.build("fake-bad", 8, batch_size=1)
    assert failed["status"] == "failed"
    assert failed["error"]
    assert failed["processed"] < failed["total"]
    by_id = {item["space_id"]: item for item in env.service.list_spaces()["spaces"]}
    assert by_id[failed["space_id"]]["status"] == "failed"

    with pytest.raises(ValueError):
        env.service.switch(failed["space_id"])

    bad.fail_after = None
    queued = env.service.retry(failed["job_id"])
    assert queued["status"] == "queued"
    resumed = env.service.run_job(failed["job_id"])
    assert resumed["status"] == "ready"
    assert resumed["processed"] == resumed["total"] == 3

    switched = env.service.switch(failed["space_id"])
    assert switched["active_space_id"] == failed["space_id"]


def test_archived_space_is_read_only_and_kept(env):
    first = env.build("fake-8", 8)
    second = env.build("fake-16", 16)
    env.service.switch(first["space_id"])
    env.service.switch(second["space_id"])

    archived_store = env.service.vector_store(first["space_id"])
    assert archived_store.count() == 3
    with pytest.raises(SpaceReadOnlyError):
        archived_store.upsert(
            env.store.iter_chunks(),
            env.fake8.embed([row["text"] for row in env.store.iter_chunks()]),
        )
    with pytest.raises(SpaceReadOnlyError):
        archived_store.delete_doc(_doc_id(env.store, "财务日历.txt"))
    assert archived_store.search(env.fake8.embed(["服务器维护"])[0], 3)
    assert archived_store.count() == 3
    assert first["space_id"] in {
        item["space_id"] for item in env.service.list_spaces()["spaces"]
    }


def _vector_bits(dsn: str, schema: str, space_id: str) -> dict[str, str]:
    """按 chunk_key 取每行 embedding 的文本表示，用于对账“原样保留”而非重写。"""
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        rows = conn.execute(
            "SELECT chunk_key, embedding::text FROM knowledge_chunk_vectors "
            "WHERE space_id = %s",
            (space_id,),
        ).fetchall()
    return {str(key): str(bits) for key, bits in rows}


def _insert_stale_vector(dsn: str, schema: str, space_id: str, embedder,
                          doc_id: str, *, version: int = 1, seq: int = 999) -> str:
    """直接写一条孤儿/旧版本向量（任何现有写路径都不会产生/清理它）。

    与 test_pg_retrieval.py::test_search_excludes_vectors_for_stale_version_or_missing_chunk
    同一手法：(doc_id, version, seq) 不对应任何 knowledge_chunks 行。
    """
    import psycopg
    from psycopg.types.json import Jsonb

    key = chunk_key(doc_id, version, seq)
    text = f"手工写入的孤儿向量 {key}"
    vector = embedder.embed([text])[0]
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO knowledge_chunk_vectors(
                    space_id, doc_id, version, seq, chunk_key, text, metadata, embedding
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
                """,
                (space_id, doc_id, version, seq, key, text,
                 Jsonb({"doc_id": doc_id, "version": version, "seq": seq}),
                 json.dumps(vector)),
            )
    return key


def _vector_doc_ids(dsn: str, schema: str, space_id: str) -> set[str]:
    """某个空间里已经有向量的 doc_id 集合。"""
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        rows = conn.execute(
            "SELECT DISTINCT doc_id FROM knowledge_chunk_vectors WHERE space_id = %s",
            (space_id,),
        ).fetchall()
    return {str(row[0]) for row in rows}


def _insert_current_vectors(dsn: str, schema: str, space_id: str, embedder, rows) -> None:
    """按 chunk 行直接写入「当前」向量（绕过空间只读检查，形态同 DiaryIndexer：
    按 SQL 写进它绑定的空间，即使那个空间此刻已归档）。"""
    import psycopg
    from psycopg.types.json import Jsonb

    vectors = embedder.embed([str(row["text"]) for row in rows])
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        with conn.transaction():
            for row, vector in zip(rows, vectors):
                key = chunk_key(row["doc_id"], row["version"], row["seq"])
                conn.execute(
                    """
                    INSERT INTO knowledge_chunk_vectors(
                        space_id, doc_id, version, seq, chunk_key, text, metadata, embedding
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
                    """,
                    (space_id, row["doc_id"], row["version"], row["seq"], key,
                     str(row["text"]),
                     Jsonb({"doc_id": row["doc_id"], "version": row["version"], "seq": row["seq"]}),
                     json.dumps(vector)),
                )


@contextlib.contextmanager
def _after_chunk_snapshot(store, action):
    """让 store.iter_chunks 在「把 chunk 快照交出去之后」执行一次 action(real_iter)：
    模拟 service 取快照之后才发生的并发写入（上传钩子 reindex、日记索引器写向量）。
    返回的字典 ``fired`` 记录 action 是否真的被触发。"""
    real_iter = store.iter_chunks
    state = {"fired": False}

    def wrapped():
        rows = real_iter()
        if not state["fired"]:
            state["fired"] = True
            action(real_iter)
        return rows

    store.iter_chunks = wrapped
    try:
        yield state
    finally:
        store.iter_chunks = real_iter


def test_active_build_keeps_vectors_written_after_the_chunk_snapshot(env):
    """已激活空间上的构建作业只清「取 chunk 快照之前就已在库」的残留
    向量。快照之后才落库的新文档（上传钩子 reindex 把它嵌进 active 空间）的向量
    是有效的，不能被当成残留清掉；快照之前就在的残留向量照常被清。"""
    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    ops_doc_id = _doc_id(env.store, "运行手册.txt")
    stale_key = _insert_stale_vector(
        env.dsn, env.schema, space_a, env.fake8, ops_doc_id, version=1, seq=999,
    )
    retriever = env.retriever()
    late: dict = {}

    def late_upload(_real_iter):
        late["doc_id"] = env.store.ingest(
            "新资料.txt", "新的服务器巡检安排在午夜进行。".encode())["doc_id"]
        retriever.reindex()  # 上传钩子：把新文档嵌进当前 active 空间

    job = env.service.start_build({
        "provider": "fake", "model": "fake-8", "dimensions": 8, "batch_size": 2,
    })
    assert job["space_id"] == space_a
    with _after_chunk_snapshot(env.store, late_upload) as race:
        done = env.service.run_job(job["job_id"])

    assert race["fired"] and done["status"] == "ready"
    assert done["space"]["status"] == "active"
    assert late["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_a)
    assert stale_key not in _vector_bits(env.dsn, env.schema, space_a)


def test_switch_keeps_vectors_a_writer_adds_to_the_target_space_after_the_chunk_snapshot(env):
    """switch() 同理——日记索引器之类仍绑定目标空间的写入者，在 chunk
    快照之后往目标空间写入的当前向量，激活时不能被当成残留清掉；切换前就在目标
    空间里的残留向量仍然被清。"""
    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    env.service.switch(second["space_id"])  # space_a 归档
    ops_doc_id = _doc_id(env.store, "运行手册.txt")
    stale_key = _insert_stale_vector(
        env.dsn, env.schema, space_a, env.fake8, ops_doc_id, version=1, seq=999,
    )
    late: dict = {}

    def late_writer(real_iter):
        late["doc_id"] = env.store.ingest(
            "新资料.txt", "新的服务器巡检安排在午夜进行。".encode())["doc_id"]
        rows = [row for row in real_iter() if row["doc_id"] == late["doc_id"]]
        assert rows
        _insert_current_vectors(env.dsn, env.schema, space_a, env.fake8, rows)

    with _after_chunk_snapshot(env.store, late_writer) as race:
        switched = env.service.switch(space_a)

    assert race["fired"] and switched["active_space_id"] == space_a
    assert late["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_a)
    assert stale_key not in _vector_bits(env.dsn, env.schema, space_a)


def test_rerank_toggle_does_not_embed_or_write_vectors(env):
    built = env.build("fake-8", 8)
    env.service.switch(built["space_id"])

    calls = {"rerank": 0}

    class CountingReranker:
        available = True
        candidates = 10
        oversample = 1
        last_outcome = None

        def __call__(self, query, candidates):
            calls["rerank"] += 1
            return list(candidates)

    retriever = env.retriever(reranker=CountingReranker())
    retriever.retrieve("服务器维护", 5)
    assert calls["rerank"] == 1

    vector_store = env.service.vector_store(built["space_id"])
    embed_batches = env.fake8.calls
    vectors = vector_store.count()

    disabled = env.service.set_rerank({"enabled": False})
    assert disabled["enabled"] is False
    assert env.fake8.calls == embed_batches, "精排开关本身不得触发 embedding"
    retriever.retrieve("服务器维护", 5)
    assert calls["rerank"] == 1, "精排关闭后不得再调用 reranker"
    assert vector_store.count() == vectors

    retriever.retrieve("服务器维护", 5)
    # 关闭开关 = 明确报 off（不是故障，也不是「看起来在重排」）
    assert retriever.retrieval_status()["rerank"] == "off"

    enabled = env.service.set_rerank({"enabled": True})
    assert enabled["enabled"] is True
    assert vector_store.count() == vectors
    retriever.retrieve("服务器维护", 5)
    assert calls["rerank"] == 2
    assert vector_store.count() == vectors


# ------------------------------------------------------------------ HTTP 契约


def test_http_embedding_space_endpoints_secret_free(env, tmp_path):
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter
    from src.projections.conversations import message_view
    from src.storage.pg_event_store import OutboxQueue, PgEventStore

    events = PgEventStore(
        env.dsn, root=tmp_path, schema=env.schema, message_view=message_view)
    adapter = WebAdapter(events, OutboxQueue(events), knowledge_store=env.store)
    adapter.embedding_spaces_source = env.service.list_spaces
    adapter.embedding_build_source = env.service.start_build
    adapter.embedding_job_source = env.service.job
    adapter.embedding_switch_source = env.service.switch
    adapter.embedding_retry_source = env.service.retry
    adapter.rerank_status_source = env.service.get_rerank
    adapter.rerank_update_source = env.service.set_rerank
    client = TestClient(adapter.app)

    listed = client.get("/knowledge/embeddings/spaces")
    assert listed.status_code == 200, listed.text
    assert listed.json()["spaces"] == []
    assert listed.json()["remote_egress"]["notice"]

    started = client.post(
        "/knowledge/embeddings/spaces",
        json={"provider": "fake", "model": "fake-8", "dimensions": 8, "batch_size": 2},
    )
    assert started.status_code == 200, started.text
    job = started.json()
    assert job["status"] == "queued"

    running = client.get(f"/knowledge/embeddings/jobs/{job['job_id']}")
    assert running.status_code == 200
    assert running.json()["status"] == "queued"

    env.service.run_job(job["job_id"])
    finished = client.get(f"/knowledge/embeddings/jobs/{job['job_id']}")
    assert finished.status_code == 200
    assert finished.json()["status"] == "ready"

    switched = client.post(f"/knowledge/embeddings/spaces/{job['space_id']}/switch")
    assert switched.status_code == 200, switched.text
    assert switched.json()["active_space_id"] == job["space_id"]

    import psycopg

    with psycopg.connect(env.dsn) as conn:  # 别的域的空间：知识库切换接口按不存在处理
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vspc_conversation_other', 'fake', 'fake-8', 8, 'ready', 'conversation')"
        )
    other_domain = client.post("/knowledge/embeddings/spaces/vspc_conversation_other/switch")
    assert other_domain.status_code == 404 and other_domain.json() == {"error": "not_found"}
    assert client.get("/knowledge/embeddings/spaces").json()["active_space_id"] == job["space_id"]

    rerank = client.get("/config/rerank")
    assert rerank.status_code == 200
    assert rerank.json()["enabled"] is True
    off = client.put("/config/rerank", json={"enabled": False})
    assert off.status_code == 200
    assert off.json()["enabled"] is False

    missing = client.post("/knowledge/embeddings/jobs/does-not-exist/retry")
    assert missing.status_code == 404

    for response in (listed, started, running, finished, switched, rerank, off):
        text = response.text.lower()
        assert "api_key" not in text
        assert "secret" not in text
        assert "sk-" not in text


# ------------------------------------------------------------------ 批大小 / 暂停 / 取代


class ControllableEmbedder:
    """可控假 embedding：可注入渠道级失败、可在指定批次卡住（模拟上游卡死）。

    维度固定 8；每次调用记录一批文本（用来对账「有没有重复嵌入」）。
    """

    def __init__(self, model: str = "fake-flaky", dim: int = 8) -> None:
        self.model = model
        self.dim = dim
        self.provider = "fake"
        self.error: BaseException | None = None
        self.block_on_call: int | None = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.batches: list[list[str]] = []
        self._lock = threading.Lock()

    @property
    def calls(self) -> int:
        return len(self.batches)

    @property
    def text_count(self) -> int:
        return sum(len(batch) for batch in self.batches)

    def embed(self, texts) -> list[list[float]]:
        batch = [str(text) for text in texts]
        with self._lock:
            self.batches.append(batch)
            index = len(self.batches)
        if self.block_on_call == index:
            self.entered.set()
            self.release.wait(timeout=10)
        if self.error is not None:
            raise self.error
        return [[0.1] * self.dim for _ in batch]


def _pause_error(code: str = "upstream_timeout") -> BaseException:
    """渠道级失败（pause=True）：构建面据此把空间标为「已暂停」。"""
    return health_unit.LLMTransportError(
        "upstream down", provider="fake", model="fake-flaky",
        info=health_unit.FailureInfo(
            error_code=code, error_source="network", retryable=True, pause=True,
            message="connect timeout"),
    )


def _service(env, factory):
    from src.storage.pg_embedding_spaces import EmbeddingSpaceService

    return EmbeddingSpaceService(
        env.dsn, schema=env.schema, knowledge_store=env.store,
        embedder_factory=factory, background=False,
    )


def _space_by_id(service, space_id: str) -> dict:
    return next(
        item for item in service.list_spaces()["spaces"] if item["space_id"] == space_id)


def test_default_batch_size_is_one(env):
    """不传 batch_size 时作业按出厂默认 1 跑（用户要求：不再是 64）。"""
    job = env.service.start_build({"provider": "fake", "model": "fake-8"})
    assert job["batch_size"] == 1
    done = env.service.run_job(job["job_id"])
    assert done["status"] == "ready"
    # 3 个 chunk、每批 1 条 = 3 次请求
    assert env.fake8.calls == 3


def test_channel_failure_pauses_then_probe_recovers_across_restart(env):
    """有限重试用尽 → 暂停并落库；暂停期间零请求；重启不丢；检测成功才恢复。"""
    embedder = ControllableEmbedder()
    embedder.error = _pause_error()
    service = _service(env, lambda provider, model, dimensions: (
        embedder if model == "fake-flaky" else None))

    job = service.start_build({"provider": "fake", "model": "fake-flaky", "batch_size": 1})
    done = service.run_job(job["job_id"])
    space_id = done["space_id"]
    assert done["status"] == "failed"
    assert done["error_code"] == "upstream_timeout"
    assert "上游超时" in done["error"]
    paused_space = _space_by_id(service, space_id)
    assert paused_space["status"] == "failed"
    assert paused_space["pause"]["code"] == "upstream_timeout"
    assert paused_space["pause"]["label"] == "上游超时"

    calls = embedder.calls
    with pytest.raises(ValueError) as start_error:
        service.start_build({"provider": "fake", "model": "fake-flaky"})
    assert str(start_error.value) == "embedding_paused"
    with pytest.raises(ValueError) as retry_error:
        service.retry(job["job_id"])
    assert str(retry_error.value) == "embedding_paused"
    assert embedder.calls == calls, "暂停后不得再向上游发请求"

    # 「重启」= 同一 PG 上新建服务实例（进程内缓存/锁全丢）：暂停状态仍在
    restarted = _service(env, lambda provider, model, dimensions: (
        embedder if model == "fake-flaky" else None))
    assert _space_by_id(restarted, space_id)["pause"]["code"] == "upstream_timeout"
    with pytest.raises(ValueError):
        restarted.start_build({"provider": "fake", "model": "fake-flaky"})
    assert embedder.calls == calls

    # 检测失败：保持暂停并更新原因（只发一条最小请求）
    failed_probe = restarted.probe(space_id)
    assert failed_probe["ok"] is False
    assert failed_probe["resumed"] is False
    assert failed_probe["reason"]["code"] == "upstream_timeout"
    assert failed_probe["pause"]["last_probe_at"]
    assert failed_probe["pause"]["last_probe_ok"] is False
    assert embedder.calls == calls + 1

    # 上游恢复 → 检测通过 → 解除暂停，重试从已完成进度继续到 ready
    embedder.error = None
    ok_probe = restarted.probe(space_id)
    assert ok_probe["ok"] is True and ok_probe["resumed"] is True
    assert ok_probe["dimensions"] == 8
    assert restarted.pause(space_id) is None
    assert _space_by_id(restarted, space_id)["pause"] is None

    queued = restarted.retry(job["job_id"])
    assert queued["status"] == "queued"
    resumed = restarted.run_job(job["job_id"])
    assert resumed["status"] == "ready"
    assert resumed["processed"] == resumed["total"] == 3


def test_changing_batch_size_supersedes_the_running_job_and_reuses_progress(env):
    """上游卡住时改批大小再点开始构建：旧作业被取消、新作业用新批大小，
    已完成片段不重复嵌入，绝不出现两个构建同时写同一空间。"""
    embedder = ControllableEmbedder(model="fake-slow")
    embedder.block_on_call = 2  # 第二批开始前「卡住」
    service = _service(env, lambda provider, model, dimensions: (
        embedder if model == "fake-slow" else None))

    first = service.start_build({"provider": "fake", "model": "fake-slow", "batch_size": 1})
    worker = threading.Thread(target=service.run_job, args=(first["job_id"],))
    worker.start()
    assert embedder.entered.wait(10), "第一批应已完成、第二批卡住"

    second = service.start_build({"provider": "fake", "model": "fake-slow", "batch_size": 2})
    assert second["job_id"] != first["job_id"]
    assert second["batch_size"] == 2
    assert service.job(first["job_id"])["status"] == "canceled"
    assert service.job(first["job_id"])["error_code"] == "canceled_by_new_build"

    embedder.release.set()
    worker.join(10)
    assert not worker.is_alive()
    # 旧线程收尾时看到 canceled：不得把它改写为 failed/ready，也不得把空间标 ready
    assert service.job(first["job_id"])["status"] == "canceled"
    assert _space_by_id(service, second["space_id"])["status"] != "ready"

    done = service.run_job(second["job_id"])
    assert done["status"] == "ready"
    assert done["processed"] == done["total"] == 3
    # 3 个 chunk 一共只嵌入了 3 条文本：前两条在旧作业完成，第三条由新作业补
    assert embedder.text_count == 3
    assert len(embedder.batches) == 3


def test_concurrent_start_build_clicks_start_only_one_job(env):
    """并发点两次「开始构建」（同参数）= 同一个作业，不重复启动。"""
    results: list[dict] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def click() -> None:
        barrier.wait()
        try:
            results.append(env.service.start_build(
                {"provider": "fake", "model": "fake-16", "batch_size": 2}))
        except BaseException as exc:  # noqa: BLE001 — 断言里显式报出
            errors.append(exc)

    threads = [threading.Thread(target=click) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert errors == []
    assert len(results) == 2
    assert results[0]["job_id"] == results[1]["job_id"]
    assert results[0]["space_id"] == results[1]["space_id"]

    import psycopg

    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        active = conn.execute(
            "SELECT count(*) FROM vector_space_jobs "
            "WHERE space_id = %s AND status IN ('queued', 'running')",
            (results[0]["space_id"],),
        ).fetchone()[0]
    assert active == 1
    assert env.fake16.calls == 0, "登记作业本身不得触发 embedding"
