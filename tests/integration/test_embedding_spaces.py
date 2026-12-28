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
    import psycopg

    # default 已退役：预置资料归入一个真实的自建库（未绑定空间 → 继承默认空间）。
    with psycopg.connect(store.dsn) as conn:
        conn.execute(f'SET search_path TO "{store.schema}", public')
        conn.execute(
            "INSERT INTO knowledge_libraries("
            "library_id, name, description, type, source_kind) "
            "VALUES ('notes', '预置库', '', 'text', 'upload') "
            "ON CONFLICT (library_id) DO NOTHING")
    docs = {
        "ops": store.ingest(
            "运行手册.txt", "服务器维护定在午夜，请提前通知用户。".encode(),
            library_id="notes"),
        "finance": store.ingest(
            "财务日历.txt", "季度财务报表在每月五号生成并归档。".encode(),
            library_id="notes"),
        "pets": store.ingest(
            "宠物须知.txt", "猫咪每天需要喝干净的水。".encode(),
            library_id="notes"),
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
    fake24 = CountingFakeEmbedder("fake-24", 24)
    bad = CountingFakeEmbedder("fake-bad", 8, fail_after=1)

    def factory(provider: str, model: str, dimensions: int):
        del provider, dimensions
        return {"fake-8": fake8, "fake-16": fake16, "fake-24": fake24,
                "fake-bad": bad}.get(model)

    service = EmbeddingSpaceService(
        dsn, schema=schema, knowledge_store=store,
        embedder_factory=factory, background=False,
    )
    environment = Environment(dsn, schema, store, service, fake8, fake16)
    environment.bad = bad
    environment.fake24 = fake24
    return environment


def _bind_library_direct(env, library_id: str, space_id: str) -> None:
    """测试专用：绕过业务校验直接把库行绑到空间（用于在作业开始前建立绑定）。"""
    import psycopg

    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "UPDATE knowledge_libraries SET embedding_space_id = %s "
            "WHERE library_id = %s",
            (space_id, library_id),
        )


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
    # 非默认的新空间只含显式绑定它的库：尚无绑定 → 0 个 chunk（不会把未绑定库正文发给它）
    assert done["processed"] == done["total"] == 0
    assert done["error"] is None

    state = env.service.list_spaces()
    assert state["active_space_id"] is None
    space = next(item for item in state["spaces"] if item["space_id"] == done["space_id"])
    assert space["status"] == "ready"

    switched = env.service.switch(done["space_id"])
    assert switched["active_space_id"] == done["space_id"]
    assert switched["space"]["status"] == "active"
    # 切换为默认空间时补齐未绑定库（默认库预置 3 个 chunk）
    assert switched["embedded"] == 3
    assert env.service.vector_store(done["space_id"]).count() == 3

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

    new_doc = env.store.ingest(
        "巡检新规.txt", "新的服务器巡检安排在午夜进行。".encode(), library_id="notes")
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
    job = env.service.start_build({
        "provider": "fake", "model": "fake-bad", "dimensions": 8, "batch_size": 1,
    })
    assert job["status"] == "queued"
    # 非默认空间只处理显式绑定它的库：先把预置默认库绑到该空间，作业才有 chunk 可嵌
    _bind_library_direct(env, "notes", job["space_id"])
    failed = env.service.run_job(job["job_id"])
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
            "新资料.txt", "新的服务器巡检安排在午夜进行。".encode(),
            library_id="notes")["doc_id"]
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
            "新资料.txt", "新的服务器巡检安排在午夜进行。".encode(),
            library_id="notes")["doc_id"]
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
    adapter.embedding_switch_source = env.service.start_switch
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
    switch_job = switched.json()
    assert switch_job["kind"] == "switch" and switch_job["status"] == "queued"
    env.service.run_job(switch_job["job_id"])
    switch_done = client.get(f"/knowledge/embeddings/jobs/{switch_job['job_id']}")
    assert switch_done.status_code == 200
    assert switch_done.json()["status"] == "ready"
    assert client.get("/knowledge/embeddings/spaces").json()["active_space_id"] == job["space_id"]

    import psycopg

    with psycopg.connect(env.dsn) as conn:  # 别的域的空间：知识库切换接口按不存在处理
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vspc_conversation_other', 'fake', 'fake-8', 8, 'ready', 'conversation')"
        )
    other_domain = client.post("/knowledge/embeddings/spaces/vspc_conversation_other/switch")
    # 统一错误信封（error/detail/request_id）：稳定码仍是 not_found
    assert other_domain.status_code == 404
    assert other_domain.json()["error"] == "not_found"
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
    _bind_library_direct(env, "notes", job["space_id"])
    done = env.service.run_job(job["job_id"])
    assert done["status"] == "ready"
    assert done["total"] == 3
    # 3 个 chunk、每批 1 条 = 3 次请求
    assert env.fake8.calls == 3


def test_channel_failure_pauses_then_probe_recovers_across_restart(env):
    """有限重试用尽 → 暂停并落库；暂停期间零请求；重启不丢；检测成功才恢复。"""
    embedder = ControllableEmbedder()
    embedder.error = _pause_error()
    service = _service(env, lambda provider, model, dimensions: (
        embedder if model == "fake-flaky" else None))

    job = service.start_build({"provider": "fake", "model": "fake-flaky", "batch_size": 1})
    _bind_library_direct(env, "notes", job["space_id"])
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
    _bind_library_direct(env, "notes", first["space_id"])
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



# ------------------------------------------------------------------ 逐库 embedding / 事件

class _LifecycleAccess:
    """授权面替身：记录写入，与真实 LibraryAccess 的「set 后立即可读」一致。"""

    def __init__(self, authorised=("notes",)) -> None:
        self.authorised: set[str] = set(authorised)
        self.calls: list = []

    def authorised_ids(self):
        return frozenset(self.authorised)

    def set_access(self, library_id, ai_access):
        self.calls.append((library_id, bool(ai_access)))
        if ai_access:
            self.authorised.add(library_id)
        else:
            self.authorised.discard(library_id)
        return {}


def _multi_retriever(env):
    """按逐库有效空间检索/补嵌的检索器（真实 EmbeddingSpaceService 解析器）。"""
    return PgKnowledgeRetriever(
        env.store, None, None,
        space_resolver=env.service.effective_space,
        vector_store_for_space=env.service.store_for_space,
        space_pause_gate=env.service.pause,
    )


def _library_service(env, *, sink=None, access=None):
    from src.knowledge.catalog import LibraryService, LibraryStore
    from src.knowledge.lifecycle_events import LifecycleEvents

    store = LibraryStore(env.dsn, schema=env.schema)
    access = access if access is not None else _LifecycleAccess()
    service = LibraryService(
        store,
        library_access=access,
        plans_provider=lambda: {},
        registry_provider=lambda: {},
        pg_library_ids=env.store.permanent_library_ids,
        embedding_spaces=env.service,
        reindex=_multi_retriever(env).reindex,
        asset_store=_MemoryAssetStore(),
        asset_referenced=env.store.asset_referenced,
        events=LifecycleEvents(sink=sink) if sink is not None else None,
    )
    service.ensure_ready()
    return service, access


def test_default_space_marker_bindings_and_archive_protection(env):
    from src.knowledge.lifecycle_events import EventSink
    from src.storage.pg_vector_store import SpaceInUseError

    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    switched = env.service.switch(space_a)
    assert switched["active_space_id"] == space_a
    assert switched["default_space_id"] == space_a
    assert switched["space"]["is_default"] is True

    listed = env.service.list_spaces()
    assert listed["default_space_id"] == space_a
    assert listed["active_space_id"] == space_a
    row_a = next(item for item in listed["spaces"] if item["space_id"] == space_a)
    assert row_a["is_default"] is True
    assert row_a["libraries"] == [] and row_a["library_count"] == 0

    second = env.build("fake-16", 16)
    space_b = second["space_id"]
    assert space_b != space_a

    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    lib = libs.create_library(
        {"name": "图片模型库", "type": "text", "embedding_space_id": space_b})
    lib_id = lib["library_id"]
    assert lib["embedding"]["inherited"] is False
    assert lib["embedding"]["override"] == space_b
    assert lib["embedding"]["space_id"] == space_b
    assert lib["embedding"]["model"] == "fake-16"
    # 绑定 ready 空间时激活为 active（可写）
    info = env.service.effective_space(lib_id)
    assert info["space_id"] == space_b and info["status"] == "active"
    listed = env.service.list_spaces()
    by_id = {item["space_id"]: item for item in listed["spaces"]}
    assert by_id[space_b]["libraries"] == [lib_id]
    assert by_id[space_b]["library_names"] == ["图片模型库"]
    assert by_id[space_b]["library_count"] == 1
    assert by_id[space_a]["is_default"] is True and by_id[space_a]["status"] == "active"
    created = sink.of_type("knowledge_library_created")[-1].payload
    assert created["library_id"] == lib_id
    assert created["embedding_space_id"] == space_b

    # 显式绑定了旧默认空间的库：切默认空间时旧默认保持 active（不归档）
    keep = libs.create_library(
        {"name": "用默认空间", "type": "text", "embedding_space_id": space_a})
    keep_id = keep["library_id"]
    env.service.switch(space_b)
    by_id = {item["space_id"]: item for item in env.service.list_spaces()["spaces"]}
    assert by_id[space_a]["status"] == "active"
    assert by_id[space_a]["is_default"] is False
    assert by_id[space_a]["libraries"] == [keep_id]
    assert by_id[space_b]["status"] == "active"
    assert by_id[space_b]["is_default"] is True

    # 被库绑定的空间拒绝归档（space_in_use）
    with pytest.raises(SpaceInUseError) as excinfo:
        env.service.archive_space(space_a)
    assert getattr(excinfo.value, "code", None) == "space_in_use"
    with pytest.raises(SpaceInUseError):
        env.service.vector_store(space_a).archive_space()
    assert _space_by_id(env.service, space_a)["status"] == "active"


def _space_by_id(service, space_id: str) -> dict:
    return next(
        item for item in service.list_spaces()["spaces"] if item["space_id"] == space_id)


def test_library_binding_validation_rebuild_and_effective_space_views(env):
    import psycopg

    from src.knowledge.catalog import LibraryError
    from src.knowledge.lifecycle_events import EventSink

    first = env.build("fake-8", 8)
    default_space = first["space_id"]
    env.service.switch(default_space)
    second = env.build("fake-16", 16)
    bound_space = second["space_id"]

    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    created = libs.create_library({"name": "笔记", "type": "text"})
    lib_id = created["library_id"]
    assert created["embedding"]["inherited"] is True
    assert created["embedding"]["space_id"] == default_space
    assert created["embedding"]["display"] == "跟随全局"
    assert created["embedding"]["requires_rebuild"] is False

    updated = libs.update_library(lib_id, {"embedding_space_id": bound_space})
    assert updated["embedding"]["inherited"] is False
    assert updated["embedding"]["override"] == bound_space
    assert updated["embedding"]["space_id"] == bound_space
    assert updated["embedding"]["display"] == "fake-16 · 16 维"
    assert updated["embedding"]["requires_rebuild"] is False
    event = sink.of_type("knowledge_library_updated")[-1].payload
    assert event["changed_keys"] == ["embedding_space_id"]
    assert event["before"]["embedding_space_id"] is None
    assert event["after"]["embedding_space_id"] == bound_space

    # 对话域空间不属于知识域：不可绑定
    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vspc_conversation_x', 'fake', 'fake-8', 8, 'ready', 'conversation')")
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vsp_failed_x', 'fake', 'fake-8', 8, 'failed', 'knowledge')")
        conn.execute(
            "INSERT INTO vector_spaces(space_id, provider, model, dimensions, status, domain) "
            "VALUES ('vsp_no_embedder_x', 'fake', 'fake-missing', 8, 'ready', 'knowledge')")
    for bad in ("vsp_missing", "vspc_conversation_x", "vsp_failed_x",
                "vsp_no_embedder_x"):
        with pytest.raises(LibraryError) as excinfo:
            libs.update_library(lib_id, {"embedding_space_id": bad})
        assert excinfo.value.code == "embedding_space_incompatible"
        assert excinfo.value.status == 409
    assert libs.get_library(lib_id)["embedding"]["override"] == bound_space

    # 入库后目标空间缺向量：requires_rebuild=True；索引状态按有效空间统计
    ingested = env.store.ingest(
        "笔记.txt", "服务器维护定在午夜，请提前通知用户。".encode(), library_id=lib_id)
    doc_id = ingested["doc_id"]
    assert env.store.ingest(
        "笔记.md", "笔记正文。".encode(), library_id=lib_id)["status"] == "ready"
    doc_ids = {doc_id, env.store.list_documents(library_id=lib_id)[0]["doc_id"]}
    view = libs.get_library(lib_id)
    assert view["embedding"]["requires_rebuild"] is True
    status = libs.index_status(lib_id)
    assert status["space_id"] == bound_space
    assert status["vectors"] == 0 and status["chunks"] > 0

    # 重建作业目标空间 = 有效空间；space_id 不一致被拒
    with pytest.raises(LibraryError) as mismatch:
        libs.rebuild(lib_id, "full", space_id=default_space)
    assert mismatch.value.code == "embedding_space_incompatible"
    job = libs.rebuild(lib_id, "full")
    assert job["space_id"] == bound_space
    done = libs.run_job(job)
    assert done["state"] == "ready"
    status = libs.index_status(lib_id)
    assert status["space_id"] == bound_space
    assert status["vectors"] == status["chunks"] > 0
    assert libs.get_library(lib_id)["embedding"]["requires_rebuild"] is False
    assert _vector_doc_ids(env.dsn, env.schema, bound_space) >= doc_ids
    assert not (doc_ids & _vector_doc_ids(env.dsn, env.schema, default_space))
    rebuilt = sink.of_type("knowledge_index_rebuilt")[-1].payload
    assert rebuilt["library_id"] == lib_id
    assert rebuilt["space_id"] == bound_space
    assert rebuilt["mode"] == "full"
    assert rebuilt["vectors"] == rebuilt["chunks"] == status["chunks"]

    # 改回继承默认空间：embedding 块恢复「跟随全局」，默认空间缺向量需重建
    back = libs.update_library(lib_id, {"embedding_space_id": None})
    assert back["embedding"]["inherited"] is True
    assert back["embedding"]["override"] is None
    assert back["embedding"]["space_id"] == default_space
    assert back["embedding"]["requires_rebuild"] is True
    assert sink.of_type("knowledge_library_updated")[-1].payload["changed_keys"] == [
        "embedding_space_id"]


def test_rebuild_full_only_touches_target_space_and_cleanup_old_vectors(env):
    from src.knowledge.lifecycle_events import EventSink

    first = env.build("fake-8", 8)
    default_space = first["space_id"]
    env.service.switch(default_space)
    second = env.build("fake-16", 16)
    old_space = second["space_id"]

    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    lib_x = libs.create_library({"name": "模型库X", "type": "text"})
    lib_y = libs.create_library({"name": "模型库Y", "type": "text"})
    x_id, y_id = lib_x["library_id"], lib_y["library_id"]
    libs.update_library(x_id, {"embedding_space_id": old_space})
    libs.update_library(y_id, {"embedding_space_id": old_space})
    doc_x = env.store.ingest(
        "x.txt", "服务器维护定在午夜，请提前通知用户。".encode(), library_id=x_id)
    doc_y = env.store.ingest(
        "y.txt", "季度财务报表在每月五号生成并归档。".encode(), library_id=y_id)
    other = env.store.ingest(
        "另一库.txt", "另一边库的资料：与预置文档内容不同。".encode(), library_id="notes")
    retriever = _multi_retriever(env)
    report = retriever.reindex(library_ids=[x_id, y_id])
    assert report["space_id"] == old_space
    assert doc_x["doc_id"] in _vector_doc_ids(env.dsn, env.schema, old_space)
    assert doc_y["doc_id"] in _vector_doc_ids(env.dsn, env.schema, old_space)
    assert other["doc_id"] not in _vector_doc_ids(env.dsn, env.schema, old_space)

    # 全量重建 X 只删 X 在目标空间的向量：同空间的 Y 不受影响
    retriever.reindex(library_ids=[x_id], full=True)
    assert doc_x["doc_id"] in _vector_doc_ids(env.dsn, env.schema, old_space)
    assert doc_y["doc_id"] in _vector_doc_ids(env.dsn, env.schema, old_space)

    # X 改回继承默认空间并重建：旧空间仍被 Y 绑定 → 保留 X 的旧向量
    env.service.switch(default_space)  # 确保默认空间仍是 fake-8
    libs.update_library(x_id, {"embedding_space_id": None})
    job = libs.run_job(libs.rebuild(x_id, "full"))
    assert job["state"] == "ready"
    assert doc_x["doc_id"] in _vector_doc_ids(env.dsn, env.schema, default_space)
    assert doc_x["doc_id"] in _vector_doc_ids(env.dsn, env.schema, old_space)
    # 默认空间重建不影响旧空间里其他库/文档的向量
    assert doc_y["doc_id"] in _vector_doc_ids(env.dsn, env.schema, old_space)

    # Y 也改回默认空间并重建：旧空间不再被任何库绑定/继承 → 全量清空残留向量并归档
    libs.update_library(y_id, {"embedding_space_id": None})
    job = libs.run_job(libs.rebuild(y_id, "full"))
    assert job["state"] == "ready"
    assert doc_y["doc_id"] in _vector_doc_ids(env.dsn, env.schema, default_space)
    assert _vector_doc_ids(env.dsn, env.schema, old_space) == set()
    assert _space_by_id(env.service, old_space)["status"] == "archived"


def test_cross_space_retrieval_and_knowledge_search_tool(env):
    from src.knowledge.lifecycle_events import EventSink
    from src.main import _knowledge_search_backend

    first = env.build("fake-8", 8)
    default_space = first["space_id"]
    env.service.switch(default_space)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]
    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    text_lib = libs.create_library({"name": "文字库", "type": "text"})
    image_lib = libs.create_library({"name": "图片库", "type": "text"})
    text_id, image_id = text_lib["library_id"], image_lib["library_id"]
    libs.update_library(image_id, {"embedding_space_id": space_b})
    env.store.ingest(
        "运行手册.txt", "服务器维护定在午夜，请提前通知用户。".encode(), library_id=text_id)
    env.store.ingest(
        "财务日历.txt", "季度财务报表在每月五号生成并归档。".encode(), library_id=image_id)
    retriever = _multi_retriever(env)
    retriever.reindex(library_ids=[text_id, image_id])

    # 多库跨空间：每个空间各嵌一次 query（8 维 / 16 维），结果带各自 space_id
    calls8, calls16 = env.fake8.calls, env.fake16.calls
    hits = retriever.retrieve("服务器维护", 5, library_ids=[text_id, image_id])
    assert env.fake8.calls - calls8 == 1
    assert env.fake16.calls - calls16 == 1
    by_lib = {hit.metadata["library_id"]: hit for hit in hits}
    assert set(by_lib) == {text_id, image_id}
    assert by_lib[text_id].metadata["space_id"] == default_space
    assert by_lib[image_id].metadata["space_id"] == space_b

    # 单库（聊天选库）只用该库有效空间，不触碰另一个空间
    calls16 = env.fake16.calls
    selected = retriever.retrieve("服务器维护", 5, library_ids=[text_id])
    assert env.fake16.calls == calls16
    assert selected and all(hit.metadata["library_id"] == text_id for hit in selected)

    class _Access:
        def is_authorised(self, library_id):
            return library_id in (text_id, image_id)

        def authorised_ids(self):
            return frozenset({text_id, image_id})

    backend = _knowledge_search_backend(retriever, _Access())
    both = backend("服务器维护", 5, None)
    assert f"库={text_id}" in both and f"库={image_id}" in both
    single = backend("服务器维护", 5, text_id)
    assert f"库={text_id}" in single and f"库={image_id}" not in single


def test_migration_020_idempotent_and_default_self_heal(env, knowledge_env):
    import psycopg

    from src.storage.pg_event_store import apply_migrations
    from src.storage.pg_vector_store import (
        ensure_default_knowledge_space,
        load_active_space,
    )

    dsn, schema, _store = knowledge_env
    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)

    # 可重复应用：同一迁移 SQL 连跑两次不报错、不改变已是默认的空间
    sql = (REPO_ROOT / "migrations" / "020_embedding_space_default.sql").read_text(
        encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        conn.execute(sql)
        conn.execute(sql)
        flags = dict(conn.execute(
            "SELECT space_id, is_default FROM vector_spaces WHERE domain = 'knowledge'"
        ).fetchall())
    assert flags[space_a] is True

    # 模拟旧备份（恢复后 is_default 全 false）：读取回退最新 active，自愈补回默认标记
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        conn.execute("UPDATE vector_spaces SET is_default = false")
    assert load_active_space(dsn, schema=schema)["space_id"] == space_a
    assert ensure_default_knowledge_space(dsn, schema=schema) == space_a
    assert ensure_default_knowledge_space(dsn, schema=schema) == space_a  # 幂等

    # 更彻底地模拟旧备份：列不存在（DROP CASCADE 连索引）后重新应用迁移
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        conn.execute("ALTER TABLE vector_spaces DROP COLUMN is_default CASCADE")
        conn.execute(
            "DELETE FROM schema_migrations WHERE version = '020_embedding_space_default.sql'")
    apply_migrations(dsn, schema)
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        healed = conn.execute(
            "SELECT space_id FROM vector_spaces WHERE domain = 'knowledge' AND is_default"
        ).fetchall()
    assert [str(row[0]) for row in healed] == [space_a]
    assert ensure_default_knowledge_space(dsn, schema=schema) == space_a

    # 知识域默认标记唯一：已有默认时另一个空间不能同时设默认
    second = env.build("fake-16", 16)
    violation = None
    with psycopg.connect(dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        try:
            with conn.transaction():
                conn.execute(
                    "UPDATE vector_spaces SET is_default = true WHERE space_id = %s",
                    (second["space_id"],))
        except Exception as exc:  # noqa: BLE001 — 期望唯一约束冲突
            violation = exc
    assert violation is not None
    assert "vector_spaces_default_knowledge" in str(violation) or \
        "unique" in str(violation).lower()



def test_switch_to_active_non_default_fills_missing_and_cleans_stale(env):
    """目标已是 active 但不是默认空间：必须补齐缺失/清残留/促默认，不能提前返回。"""
    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]

    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    lib = libs.create_library({"name": "绑B库", "type": "text"})
    lib_id = lib["library_id"]
    libs.update_library(lib_id, {"embedding_space_id": space_b})
    assert _space_by_id(env.service, space_b)["status"] == "active"  # 已绑定激活
    doc_x = env.store.ingest(
        "x.txt", "绑B库专属正文：丙。".encode(), library_id=lib_id)
    lib_z = libs.create_library({"name": "继承库", "type": "text"})
    z_id = lib_z["library_id"]
    doc_z = env.store.ingest(
        "z.txt", "继承库专属正文：丁。".encode(), library_id=z_id)
    stale_key = _insert_stale_vector(
        env.dsn, env.schema, space_b, env.fake16, doc_z["doc_id"],
        version=1, seq=999)

    switched = env.service.switch(space_b)

    assert switched["active_space_id"] == space_b
    assert switched["space"]["is_default"] is True
    # 补齐：预置默认库 3 篇 + 绑定 B 的库 + 未绑定继承库
    assert switched["embedded"] >= 5
    b_docs = _vector_doc_ids(env.dsn, env.schema, space_b)
    assert doc_x["doc_id"] in b_docs and doc_z["doc_id"] in b_docs
    assert {row["doc_id"] for row in env.store.list_documents()} <= b_docs
    assert stale_key not in _vector_bits(env.dsn, env.schema, space_b)
    by_id = {item["space_id"]: item for item in env.service.list_spaces()["spaces"]}
    assert by_id[space_b]["is_default"] is True
    assert by_id[space_a]["status"] == "archived"


def test_build_and_switch_never_embed_libraries_bound_to_other_spaces(env):
    """隐私边界：绑定其他空间的库正文不发往目标空间模型商，也不改动它的向量。"""
    import psycopg

    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]
    third = env.build("fake-24", 24)
    space_c = third["space_id"]

    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    x = libs.create_library({"name": "绑B", "type": "text"})
    y = libs.create_library({"name": "绑C", "type": "text"})
    z = libs.create_library({"name": "继承", "type": "text"})
    x_id, y_id, z_id = x["library_id"], y["library_id"], z["library_id"]
    libs.update_library(x_id, {"embedding_space_id": space_b})
    libs.update_library(y_id, {"embedding_space_id": space_c})
    doc_x = env.store.ingest(
        "x2.txt", "丙丙专属内容。".encode(), library_id=x_id)
    doc_y = env.store.ingest(
        "y2.txt", "丁丁专属内容。".encode(), library_id=y_id)
    doc_z = env.store.ingest(
        "z2.txt", "戊戊专属内容。".encode(), library_id=z_id)
    retriever = _multi_retriever(env)
    retriever.reindex(library_ids=[x_id, y_id])
    assert doc_x["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_b)
    assert doc_y["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_c)
    assert doc_y["doc_id"] not in _vector_doc_ids(env.dsn, env.schema, space_b)

    # 手工在 B 放一条归属 C 的库的向量（历史残留）：切默认 B 也不得删改它
    rows_y = [row for row in env.store.iter_chunks()
              if row["doc_id"] == doc_y["doc_id"]]
    _insert_current_vectors(env.dsn, env.schema, space_b, env.fake16, rows_y)
    assert doc_y["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_b)
    c_before = _vector_doc_ids(env.dsn, env.schema, space_c)

    env.service.switch(space_b)

    b_docs = _vector_doc_ids(env.dsn, env.schema, space_b)
    assert doc_x["doc_id"] in b_docs and doc_z["doc_id"] in b_docs
    assert doc_y["doc_id"] in b_docs  # 归属 C 的库残留不被清理/改动
    assert _vector_doc_ids(env.dsn, env.schema, space_c) == c_before
    assert _space_by_id(env.service, space_a)["status"] == "archived"

    # 非默认 active 空间 C（只绑 Y）上重建：只处理显式绑定它的库
    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "DELETE FROM knowledge_chunk_vectors WHERE space_id = %s", (space_c,))
    doc_y2 = env.store.ingest(
        "y3.txt", "己己专属内容。".encode(), library_id=y_id)
    job = env.service.start_build({
        "provider": "fake", "model": "fake-24", "dimensions": 24, "batch_size": 2})
    assert job["space_id"] == space_c
    done = env.service.run_job(job["job_id"])
    assert done["status"] == "ready"
    c_docs = _vector_doc_ids(env.dsn, env.schema, space_c)
    assert c_docs == {doc_y["doc_id"], doc_y2["doc_id"]}
    assert doc_x["doc_id"] not in c_docs and doc_z["doc_id"] not in c_docs


def test_cleanup_skips_space_with_running_job_then_clears_and_archives(env):
    import psycopg

    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]

    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    lib = libs.create_library({"name": "临时库", "type": "text"})
    lib_id = lib["library_id"]
    libs.update_library(lib_id, {"embedding_space_id": space_b})
    doc = env.store.ingest(
        "t.txt", "临时库正文内容。".encode(), library_id=lib_id)
    _multi_retriever(env).reindex(library_ids=[lib_id])
    assert doc["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_b)

    # 库已解绑，但 B 上有一个运行中的逐库重建作业：清理必须跳过它
    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "UPDATE knowledge_libraries SET embedding_space_id = NULL "
            "WHERE library_id = %s", (lib_id,))
        conn.execute(
            "INSERT INTO knowledge_index_jobs(job_id, library_id, space_id, mode, "
            "status, total) VALUES ('kjob_busy', %s, %s, 'full', 'running', 1)",
            (lib_id, space_b),
        )
    assert env.service.cleanup_unreferenced_library_vectors(
        lib_id, keep_space_id=space_a) == 0
    assert doc["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_b)
    assert _space_by_id(env.service, space_b)["status"] == "active"

    # 作业结束后：全量清空（不只当前库）并归档无引用的 active 旧空间
    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "UPDATE knowledge_index_jobs SET status = 'ready' WHERE job_id = 'kjob_busy'")
    deleted = env.service.cleanup_unreferenced_library_vectors(
        lib_id, keep_space_id=space_a)
    assert deleted >= 1
    assert _vector_doc_ids(env.dsn, env.schema, space_b) == set()
    assert _space_by_id(env.service, space_b)["status"] == "archived"


def test_http_archive_space_protects_default_and_bound_spaces(env, tmp_path):
    import asyncio
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter

    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]

    from src.knowledge.lifecycle_events import EventSink

    sink = EventSink()
    libs, _access = _library_service(env, sink=sink)
    lib = libs.create_library({"name": "绑定库", "type": "text"})
    libs.update_library(lib["library_id"], {"embedding_space_id": space_b})

    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        knowledge_store=env.store)
    adapter.embedding_archive_source = env.service.archive_space
    client = TestClient(adapter.app)

    default_resp = client.post(f"/knowledge/embeddings/spaces/{space_a}/archive")
    assert default_resp.status_code == 409
    assert default_resp.json()["error"] == "space_in_use"
    bound_resp = client.post(f"/knowledge/embeddings/spaces/{space_b}/archive")
    assert bound_resp.status_code == 409
    assert bound_resp.json()["error"] == "space_in_use"

    # 直接走 PgVectorStore.set_status 与 HTTP/服务层同一保护口径
    from src.storage.pg_vector_store import SpaceInUseError

    with pytest.raises(SpaceInUseError):
        env.service.vector_store(space_a).set_status("archived")
    with pytest.raises(SpaceInUseError):
        env.service.vector_store(space_b).set_status("archived")

    libs.update_library(lib["library_id"], {"embedding_space_id": None})
    ok = client.post(f"/knowledge/embeddings/spaces/{space_b}/archive")
    assert ok.status_code == 200, ok.text
    assert ok.json()["archived"] is True
    assert ok.json()["space"]["status"] == "archived"


def test_archive_rejects_building_and_busy_jobs(env):
    """构建中/有排队或运行中作业的空间不能归档（否则收尾会把状态改回 ready）。"""
    job = env.service.start_build({
        "provider": "fake", "model": "fake-8", "dimensions": 8, "batch_size": 2,
    })
    space_id = job["space_id"]
    assert _space_by_id(env.service, space_id)["status"] == "building"
    with pytest.raises(ValueError) as building_error:
        env.service.archive_space(space_id)
    assert str(building_error.value) == "space_busy"
    assert _space_by_id(env.service, space_id)["status"] == "building"

    # 跑完构建成为 ready；再登记一个 queued 作业时仍被拒绝归档（作业排队中）
    done = env.service.run_job(job["job_id"])
    assert done["status"] == "ready"
    assert _space_by_id(env.service, space_id)["status"] == "ready"
    queued = env.service.start_build({
        "provider": "fake", "model": "fake-8", "dimensions": 8, "batch_size": 2,
    })
    assert queued["status"] == "queued" and queued["space_id"] == space_id
    with pytest.raises(ValueError) as queued_error:
        env.service.archive_space(space_id)
    assert str(queued_error.value) == "space_busy"
    env.service.run_job(queued["job_id"])
    archived = env.service.archive_space(space_id)
    assert archived["status"] == "archived"


def test_build_finishing_after_space_archived_keeps_it_archived(env):
    """构建收尾时若空间已归档，不能把它改回 ready（保持 archived 只读）。"""
    import psycopg

    job = env.service.start_build({
        "provider": "fake", "model": "fake-8", "dimensions": 8, "batch_size": 2,
    })
    space_id = job["space_id"]
    _bind_library_direct(env, "notes", space_id)
    original_validate = env.service._validate_space

    def validate_then_archive(checked_space, dims, expected):
        ok = original_validate(checked_space, dims, expected)
        with psycopg.connect(env.dsn) as conn:
            conn.execute(f'SET search_path TO "{env.schema}", public')
            conn.execute(
                "UPDATE vector_spaces SET status = 'archived', archived_at = now() "
                "WHERE space_id = %s", (checked_space,))
        return ok

    env.service._validate_space = validate_then_archive
    try:
        done = env.service.run_job(job["job_id"])
    finally:
        env.service._validate_space = original_validate
    assert done["status"] == "ready"
    assert done["space"]["status"] == "archived"
    assert _space_by_id(env.service, space_id)["status"] == "archived"


def test_cleanup_preserves_ready_space_vectors(env):
    """清理只针对无引用的 active 旧空间：已完成构建的 ready 空间及其向量保留。"""
    built = env.build("fake-16", 16)
    space_r = built["space_id"]
    assert _space_by_id(env.service, space_r)["status"] == "ready"
    rows = list(env.store.iter_chunks())[:1]
    _insert_current_vectors(env.dsn, env.schema, space_r, env.fake16, rows)
    assert rows[0]["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_r)

    deleted = env.service.cleanup_unreferenced_library_vectors("notes")

    assert deleted == 0
    assert rows[0]["doc_id"] in _vector_doc_ids(env.dsn, env.schema, space_r)
    assert _space_by_id(env.service, space_r)["status"] == "ready"


# ------------------------------------------------------------------ 后台切换作业 / 重启恢复


def test_switch_runs_as_background_job_with_progress_and_batch_size(env):
    """切换默认空间登记后台作业立即返回，按请求的批大小补齐，跑完才设为默认。"""
    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]

    started = env.service.start_switch(space_b, {"batch_size": 2})

    assert started["kind"] == "switch"
    assert started["status"] == "queued"
    assert started["batch_size"] == 2
    assert env.service.list_spaces()["default_space_id"] == space_a
    assert env.fake16.calls == 0

    done = env.service.run_job(started["job_id"])

    assert done["status"] == "ready"
    assert done["processed"] == done["total"] == 3
    # 3 条缺失片段按批大小 2 发送：两批（2 条 + 1 条）
    assert [len(batch) for batch in env.fake16.batches] == [2, 1]
    spaces = env.service.list_spaces()
    assert spaces["default_space_id"] == space_b
    assert _space_by_id(env.service, space_b)["status"] == "active"


def test_switch_job_is_idempotent_and_blocks_build_and_other_switch(env):
    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]
    third = env.build("fake-24", 24)
    space_c = third["space_id"]

    started = env.service.start_switch(space_b)
    again = env.service.start_switch(space_b)
    assert again["job_id"] == started["job_id"]

    with pytest.raises(ValueError) as other_error:
        env.service.start_switch(space_c)
    assert str(other_error.value) == "job_running"

    with pytest.raises(ValueError) as build_error:
        env.service.start_build({
            "provider": "fake", "model": "fake-16", "dimensions": 16, "batch_size": 1,
        })
    assert str(build_error.value) == "job_running"

    done = env.service.run_job(started["job_id"])
    assert done["status"] == "ready"
    assert env.service.list_spaces()["default_space_id"] == space_b


def test_restart_recovers_interrupted_jobs_and_keeps_space_retryable(env):
    """后端重启后遗留的 queued/running 作业落可重试失败，不卡在「构建中」。"""
    import psycopg

    first = env.build("fake-8", 8)
    space_a = first["space_id"]
    env.service.switch(space_a)
    second = env.build("fake-16", 16)
    space_b = second["space_id"]
    switch_job = env.service.start_switch(space_b)
    env.service._update_job(switch_job["job_id"], status="running")
    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "UPDATE vector_spaces SET status = 'building' WHERE space_id = %s",
            (space_b,),
        )

    restarted = _service(env, lambda provider, model, dimensions: {
        "fake-8": env.fake8, "fake-16": env.fake16, "fake-24": env.fake24,
    }.get(model))

    recovered = restarted.job(switch_job["job_id"])
    assert recovered["status"] == "failed"
    assert recovered["error_code"] == "interrupted_by_restart"
    assert "重启" in recovered["error"]
    by_id = {item["space_id"]: item for item in restarted.list_spaces()["spaces"]}
    assert by_id[space_b]["status"] == "ready"  # 切换目标恢复可重试，不卡构建中

    retried = restarted.retry(switch_job["job_id"])
    assert retried["status"] == "queued"
    done = restarted.run_job(switch_job["job_id"])
    assert done["status"] == "ready"
    assert restarted.list_spaces()["default_space_id"] == space_b


def test_restart_marks_interrupted_build_space_failed(env):
    import psycopg

    job = env.service.start_build({
        "provider": "fake", "model": "fake-8", "dimensions": 8, "batch_size": 1,
    })
    space_id = job["space_id"]
    env.service._update_job(job["job_id"], status="running")
    with psycopg.connect(env.dsn) as conn:
        conn.execute(f'SET search_path TO "{env.schema}", public')
        conn.execute(
            "UPDATE vector_spaces SET status = 'building' WHERE space_id = %s",
            (space_id,),
        )

    restarted = _service(env, lambda provider, model, dimensions: env.fake8)

    recovered = restarted.job(job["job_id"])
    assert recovered["status"] == "failed"
    assert recovered["error_code"] == "interrupted_by_restart"
    assert _space_by_id(restarted, space_id)["status"] == "failed"
    queued = restarted.retry(job["job_id"])
    assert queued["status"] == "queued"
    done = restarted.run_job(job["job_id"])
    assert done["status"] == "ready"


def test_spaces_list_marks_unavailable_model(env):
    job = env.service.start_build({
        "provider": "fake", "model": "fake-8", "dimensions": 8, "batch_size": 1,
    })
    done = env.service.run_job(job["job_id"])
    space_id = done["space_id"]

    missing_factory = _service(env, lambda provider, model, dimensions: None)
    items = {item["space_id"]: item for item in missing_factory.list_spaces()["spaces"]}
    assert items[space_id]["model_available"] is False

    items = {item["space_id"]: item for item in env.service.list_spaces()["spaces"]}
    assert items[space_id]["model_available"] is True
