"""对话原文库：PostgreSQL + pgvector 真实集成测试（迁移 014、PgConversationStore、索引器）。

运行：ASSISTANT_RUN_DOCKER_TESTS=1 python -m pytest tests/integration/test_recall_pg.py -q
只使用临时 compose 项目、随机端口和随机 schema 与合成数据，不连接开发库。
"""

from __future__ import annotations

import asyncio
import math
import os
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import httpx
import psycopg
import pytest

import src.recall.store as store_module
from src.events import Event, new_event
from src.projections.conversations import message_view
from src.llm import health
from src.llm.health import LLMUpstreamError
from src.recall.chunking import split_message
from src.recall.indexer import ConversationIndexer
from src.recall.store import PgConversationStore
from src.storage.pg_event_store import PgEventStore
from src.storage.pg_vector_store import DimensionMismatchError, load_active_space

REPO_ROOT = Path(__file__).resolve().parents[2]
SESSION = "ses_recall"
LONG_TEXT = "".join(f"第{i}句是一段很长回答里的内容。" for i in range(1, 161))  # 约 2000 字


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def postgres_dsn():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")

    port = _free_port()
    project = f"assistant-recall-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(port),
        # 显式覆盖仓库 .env，避免测试误用开发库凭据
        "POSTGRES_DB": "assistant",
        "POSTGRES_USER": "assistant",
        "POSTGRES_PASSWORD": "assistant",
    }
    dsn = f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant"
    try:
        subprocess.run(["docker", "compose", "up", "-d", "postgres"], cwd=REPO_ROOT, env=env, check=True)
        for _attempt in range(60):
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


@pytest.fixture
def schema(postgres_dsn):
    name = f"recall_{uuid.uuid4().hex[:12]}"
    yield name
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


@pytest.fixture
def events(postgres_dsn, schema, tmp_path):
    return PgEventStore(
        postgres_dsn, root=tmp_path, schema=schema, message_view=message_view)


@pytest.fixture
def store(postgres_dsn, schema, events):
    return PgConversationStore(postgres_dsn, schema=schema)


def _q(store: PgConversationStore, sql: str, params=()):
    """在 store 所在 schema 里执行一条查询，返回全部行。"""
    with store._connect() as conn:
        cursor = conn.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def _append(events: PgEventStore, event: Event) -> Event:
    asyncio.run(events.append(event))
    return event


def _msg(event_id: str, ts: str, role: str, content, *, session_id=SESSION, **extra) -> Event:
    payload = {"role": role, "content": content, "channel": "web", **extra}
    if role == "assistant":
        payload.setdefault("model", "fake")
    return Event(event_id=event_id, ts=ts, version=1, type="message",
                 session_id=session_id, payload=payload)


class HashEmbedder:
    """确定性假 embedding：按字符码位落桶后归一化，同文本同向量，字符集不相交的文本正交。"""

    provider = "fake"

    def __init__(self, model: str = "fake-embed-a", dim: int = 16, batch_size: int = 64):
        self.model = model
        self.dim = dim
        self.batch_size = batch_size
        self.texts: list[str] = []  # 所有送来 embedding 的文本

    def embed(self, texts):
        out = []
        for text in texts:
            self.texts.append(text)
            vector = [0.0] * self.dim
            for char in text:
                vector[ord(char) % self.dim] += 1.0
            norm = math.sqrt(sum(x * x for x in vector)) or 1.0
            out.append([x / norm for x in vector])
        return out


VISIBLE = ["u1", "a1", "u2", "a2", "pro", "u3"]  # 种子数据里应进入对话原文库的消息（按 seq 序）


def _seed(events: PgEventStore, store: PgConversationStore) -> dict:
    """写一段混合事件流：可见消息、工具/任务事件、各种应被排除的兜底消息。"""
    plan: list[tuple[str, Event]] = [
        ("u1", _msg("evt_u1", "2026-12-10T09:00:00+08:00", "user", "你好，我想聊聊猫")),
        ("a1", _msg("evt_a1", "2026-12-10T09:00:30+08:00", "assistant", "好呀，你养了猫吗？")),
        ("call", new_event("tool_call", SESSION, call_id="call_1", tool_name="web_search", args={})),
        ("result", new_event("tool_result", SESSION, call_id="call_1", ok=True, result="搜索结果")),
        ("u2", _msg("evt_u2", "2026-12-11T20:15:00+08:00", "user", "我家橘猫叫团子，喜欢趴在窗台")),
        ("failed", _msg("evt_failed", "2026-12-11T20:15:10+08:00", "assistant",
                        "【系统提示】模型调用失败", execution_failed=True)),
        ("a2", _msg("evt_a2", "2026-12-11T20:15:40+08:00", "assistant", LONG_TEXT)),
        ("notice", _msg("evt_notice", "2026-12-11T20:16:00+08:00", "assistant",
                        "工具调用已达上限", system_notice="tool_cap_fallback")),
        ("blank", _msg("evt_blank", "2026-12-11T20:18:00+08:00", "user", "   ")),
        ("turn", new_event("turn_execution", SESSION, turn_ref="evt_u2", execution_ref="evt_a2",
                           state="completed", owner_ref="evt_a2", reason=None,
                           evidence_event_ids=["evt_a2"], recovery_of=None)),
        ("compressed", new_event("context_compressed", SESSION, kept_until="evt_u2",
                                 summary_ref="evt_a2")),
        ("pro", _msg("evt_pro", "2026-12-12T08:00:00+08:00", "assistant",
                     "早上好，今天打算做什么？", session_id=None, proactive=True)),
        ("u3", _msg("evt_u3", "2026-12-12T23:00:00+08:00", "user", "谢谢你，晚安")),
        ("failed2", _msg("evt_failed2", "2026-12-12T23:00:05+08:00", "assistant",
                         "出错了", execution_failed=True)),  # 最后一条是被排除的消息
    ]
    for _label, event in plan:
        _append(events, event)
    by_event = {event_id: seq for event_id, seq in _q(store, "SELECT event_id, seq FROM events")}
    return {
        "ids": {label: event.event_id for label, event in plan},
        "seqs": {label: by_event[event.event_id] for label, event in plan},
    }


def test_migration_creates_tables_indexes_and_vector_column(postgres_dsn, store, schema):
    tables = {row[0] for row in _q(
        store, "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
        (schema,))}
    assert {"conversation_chunks", "conversation_chunk_vectors",
            "conversation_vector_rejects", "conversation_index_state"} <= tables
    indexes = {row[0]: row[1] for row in _q(
        store, "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s", (schema,))}
    assert {"conversation_chunks_pkey", "conversation_chunks_seq",
            "conversation_chunks_timeline", "conversation_chunk_vectors_pkey",
            "conversation_chunk_vectors_chunk", "conversation_vector_rejects_pkey",
            "conversation_vector_rejects_chunk", "conversation_index_state_pkey"} <= set(indexes)
    assert "chunk_index = 0" in indexes["conversation_chunks_timeline"]  # 部分索引
    assert _q(store, "SELECT 1 FROM schema_migrations WHERE version = %s",
              ("014_conversation_recall.sql",))
    assert _q(store, "SELECT to_regclass('public.conversation_chunks')") == [(None,)]
    column_type = _q(
        store,
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = 'conversation_chunk_vectors'::regclass AND attname = 'embedding'",
    )[0][0]
    assert column_type == "vector"  # 不带维度，维度由向量空间声明
    PgConversationStore(postgres_dsn, schema=schema)  # 重复装配幂等


def test_sync_collects_only_visible_messages_and_advances_past_excluded_tail(events, store):
    seed = _seed(events, store)
    indexer = ConversationIndexer(store)

    result = indexer.sync(embed=False)

    rows = _q(store, "SELECT DISTINCT event_id FROM conversation_chunks")
    assert {row[0] for row in rows} == {seed["ids"][label] for label in VISIBLE}
    assert result["processed_messages"] == 10  # 6 条可见 + 4 条被排除的 message 事件
    parts = split_message(LONG_TEXT)
    assert len(parts) >= 3
    assert result["written_chunks"] == 5 + len(parts)
    # 最后一条是被排除的兜底消息：位点仍越过它，下一轮不会重读
    last = seed["seqs"]["failed2"]
    assert store.cursor() == result["cursor"] == last
    assert indexer.sync(embed=False)["processed_messages"] == 0
    assert store.stats(None) == {
        "messages": 6, "chunks": 5 + len(parts), "vectors": 0, "missing_vectors": 0,
        "rejected_vectors": 0, "cursor": last, "latest_message_seq": last,
    }


def test_chunks_join_to_the_authoritative_text_and_copy_event_fields(events, store):
    seed = _seed(events, store)
    ConversationIndexer(store).sync(embed=False)

    long_id = seed["ids"]["a2"]
    chunks = store.message_chunks(long_id)
    assert len(chunks) == len(split_message(LONG_TEXT)) >= 3
    assert all(1 <= len(chunk) <= 800 for chunk in chunks)
    assert "".join(chunks) == LONG_TEXT == store.message_texts([long_id])[long_id]
    assert store.message_chunks(seed["ids"]["u1"]) == ["你好，我想聊聊猫"]
    assert store.message_chunks(seed["ids"]["failed"]) == []  # 被排除的消息没有 chunk

    # role、seq、ts、ts_text 都是所属消息事件的副本
    assert _q(store, """
        SELECT count(*) FROM conversation_chunks c JOIN events e ON e.event_id = c.event_id
        WHERE c.seq <> e.seq OR c.ts <> e.ts OR c.ts_text <> e.ts_text
           OR c.role <> e.payload->>'role'
    """) == [(0,)]
    assert _q(store, "SELECT ts_text FROM conversation_chunks WHERE event_id = 'evt_u2'") == [
        ("2026-12-11T20:15:00+08:00",)]
    assert [row[0] for row in _q(
        store, "SELECT chunk_index FROM conversation_chunks WHERE event_id = %s ORDER BY 1",
        (long_id,))] == list(range(len(chunks)))


def test_incremental_sync_and_idempotent_write_chunks(events, store):
    seed = _seed(events, store)
    indexer = ConversationIndexer(store)
    indexer.sync(embed=False)
    before = _q(store, "SELECT count(*) FROM conversation_chunks")[0][0]

    later = _append(events, _msg("evt_later", "2026-12-13T09:00:00+08:00", "user", "新的一天"))
    result = indexer.sync(embed=False)

    assert result["processed_messages"] == 1 and result["written_chunks"] == 1
    assert _q(store, "SELECT count(*) FROM conversation_chunks")[0][0] == before + 1
    assert store.cursor() > seed["seqs"]["failed2"]

    # 重复写同一批：主键冲突跳过，返回新插入行数；位点仍按给定值设置
    existing = list(store.iter_corpus(0))
    assert store.write_chunks(existing, cursor=store.cursor()) == 0
    extra = replace(existing[0], event_id=later.event_id, chunk_index=1, text="补充段")
    assert store.write_chunks([existing[0], extra], cursor=store.cursor()) == 1


def test_fetch_messages_after_returns_only_message_events_in_seq_order(events, store):
    seed = _seed(events, store)

    fetched = store.fetch_messages_after(0, 100)

    assert [event.event_id for _seq, event in fetched] == [
        seed["ids"][label] for label in (
            "u1", "a1", "u2", "failed", "a2", "notice", "blank", "pro", "u3", "failed2")]
    assert [seq for seq, _event in fetched] == sorted(seq for seq, _event in fetched)
    assert fetched[0][1].payload["content"] == "你好，我想聊聊猫"
    assert fetched[0][1].ts == "2026-12-10T09:00:00+08:00"
    page = store.fetch_messages_after(fetched[2][0], 3)
    assert [seq for seq, _event in page] == [seq for seq, _event in fetched[3:6]]
    assert store.fetch_messages_after(fetched[-1][0], 10) == []
    assert store.fetch_messages_after(0, 0) == []


def test_write_chunks_is_atomic_with_cursor_and_rejects_unknown_events(events, store):
    _seed(events, store)
    indexer = ConversationIndexer(store)
    indexer.sync(embed=False)
    cursor = store.cursor()
    chunks = _q(store, "SELECT count(*) FROM conversation_chunks")[0][0]
    ghost = next(store.iter_corpus(0))
    bad = [replace(ghost, event_id="evt_missing", chunk_index=0), replace(ghost, chunk_index=7)]

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        store.write_chunks(bad, cursor=cursor + 1000)

    assert store.cursor() == cursor  # 位点与 chunk 同事务：整批回滚
    assert _q(store, "SELECT count(*) FROM conversation_chunks")[0][0] == chunks


def test_timeline_reads_only_visible_messages_in_seq_order(events, store):
    seed = _seed(events, store)
    ConversationIndexer(store).sync(embed=False)
    ids, seqs = seed["ids"], seed["seqs"]
    parts = len(split_message(LONG_TEXT))

    entry = store.entry(ids["a2"])
    assert (entry.event_id, entry.seq, entry.role, entry.chunk_count) == (
        ids["a2"], seqs["a2"], "assistant", parts)
    assert entry.ts_text == "2026-12-11T20:15:40+08:00"
    assert store.entry(ids["u1"]).chunk_count == 1
    assert store.entry(ids["failed"]) is None  # 被排除
    assert store.entry(ids["call"]) is None  # 非消息
    assert store.entry("evt_unknown") is None

    # 工具事件和被排除的消息夹在中间，但相邻关系只看可见消息
    before = store.entries_before(seqs["a2"], 2)
    assert [item.event_id for item in before] == [ids["a1"], ids["u2"]]
    assert [item.event_id for item in store.entries_before(seqs["a2"], 10)] == [
        ids["u1"], ids["a1"], ids["u2"]]
    assert [item.event_id for item in store.entries_after(seqs["u2"], 2)] == [ids["a2"], ids["pro"]]
    assert [item.event_id for item in store.entries_after(seqs["a2"], 1)] == [ids["pro"]]
    assert store.entries_before(seqs["u1"], 5) == []
    assert store.entries_after(seqs["u3"], 5) == []  # 其后只有被排除的消息
    assert store.entries_before(seqs["u2"], 0) == [] and store.entries_after(0, -1) == []
    assert next(item for item in store.entries_after(0, 10) if item.event_id == ids["a2"]
                ).chunk_count == parts

    assert store.count_between(seqs["u1"], seqs["u3"]) == 4  # a1、u2、a2、pro
    assert store.count_between(seqs["u1"], seqs["a1"]) == 0  # 中间只有工具事件
    assert store.count_between(seqs["u2"], seqs["a2"]) == 0  # 中间只有被排除的兜底回复
    assert store.count_between(0, 10**9) == 6


def test_timeline_entry_and_reader_output_surface_the_incomplete_marker(events, store):
    """conversation_chunks 本身没有 incomplete 列，
    标记从 events.payload.incomplete 读时补齐（entry()/_timeline()），并经
    recall.reader 的 conversation_search / conversation_read 输出带上
    （未完成）标记——对真实 PgConversationStore 的端到端证明，不是内存替身。"""
    from src.recall import reader

    _append(events, _msg("evt_u1", "2026-12-11T20:10:00+08:00", "user", "上周三聊了什么"))
    incomplete_id = "evt_a1_partial"
    _append(events, _msg(
        incomplete_id, "2026-12-11T20:10:30+08:00", "assistant",
        "我先说这么多", incomplete=True,
    ))
    _append(events, _msg("evt_u2", "2026-12-11T20:11:00+08:00", "user", "继续"))
    ConversationIndexer(store).sync(embed=False)

    entry = store.entry(incomplete_id)
    assert entry.incomplete is True
    assert store.entry("evt_u1").incomplete is False

    before = store.entries_before(entry.seq, 5)
    assert before[-1].incomplete is False
    after = store.entries_after(entry.seq, 5)
    assert after[0].incomplete is False

    searched = reader.assemble(store, [(incomplete_id, 0, 0.9)], k=5)
    assert "AI（未完成）（命中）" in searched

    read_text = reader.read(store, incomplete_id, direction="around", count=3)
    assert "AI（未完成）" in read_text


def test_message_texts_returns_authoritative_content_only_for_messages(events, store):
    seed = _seed(events, store)
    ids = seed["ids"]
    indexer = ConversationIndexer(store)
    indexer.sync(embed=False)

    texts = store.message_texts([ids["u1"], ids["a2"], ids["call"], "evt_unknown"])

    assert texts == {ids["u1"]: "你好，我想聊聊猫", ids["a2"]: LONG_TEXT}
    assert store.message_texts([]) == {}
    # 权威正文取事件本身：chunk 表被改动也不影响
    _q(store, "UPDATE conversation_chunks SET text = '被篡改' WHERE event_id = %s", (ids["u1"],))
    assert store.message_texts([ids["u1"]]) == {ids["u1"]: "你好，我想聊聊猫"}


def test_message_roles_only_returns_visible_messages(events, store):
    seed = _seed(events, store)
    ids = seed["ids"]
    ConversationIndexer(store).sync(embed=False)

    roles = store.message_roles([ids["u1"], ids["a2"], ids["call"], "evt_unknown"])

    assert roles == {ids["u1"]: "user", ids["a2"]: "assistant"}
    assert store.message_roles([]) == {}
    assert ids["failed"] not in store.message_roles([ids["failed"]])  # 被排除的兜底回复不可见


LETTERS = [  # 字母码位模 16 互不相同：对应向量两两正交，便于断言排序与过滤
    ("evt_la", "2026-12-10T10:00:00+08:00", "user", "aaaa"),
    ("evt_lb", "2026-12-11T10:00:00+08:00", "assistant", "bbbb"),
    ("evt_lc", "2026-12-12T10:00:00+08:00", "user", "cccc"),
    ("evt_ld", "2026-12-13T10:00:00+08:00", "assistant", "dddd"),
]


def _seed_letters(events: PgEventStore) -> None:
    for event_id, ts, role, content in LETTERS:
        _append(events, _msg(event_id, ts, role, content))


def _vectors_in(store: PgConversationStore, space_id: str) -> int:
    return _q(store, "SELECT count(*) FROM conversation_chunk_vectors WHERE space_id = %s",
              (space_id,))[0][0]


def _hit_ids(hits) -> set[str]:
    return {hit.event_id for hit in hits}


def test_vector_search_ranks_by_cosine_similarity(events, store):
    _seed_letters(events)
    embedder = HashEmbedder()
    indexer = ConversationIndexer(store, embedder)
    assert indexer.sync()["embedded"] == 4
    space = indexer.space_id

    exact = store.vector_search(space, embedder.embed(["aaaa"])[0], 4)
    assert exact[0].event_id == "evt_la"
    assert exact[0].similarity == pytest.approx(1.0, abs=1e-5)
    assert [hit.similarity for hit in exact[1:]] == pytest.approx([0.0] * 3, abs=1e-5)

    mixed = store.vector_search(space, embedder.embed(["aaaabbbb"])[0], 4)
    assert [hit.event_id for hit in mixed[:2]] == ["evt_la", "evt_lb"]  # 并列按 seq
    assert mixed[0].similarity == pytest.approx(math.sqrt(0.5), abs=1e-5)
    assert [hit.chunk_index for hit in mixed] == [0, 0, 0, 0]

    assert len(store.vector_search(space, embedder.embed(["aaaa"])[0], 2)) == 2
    assert store.vector_search(space, embedder.embed(["aaaa"])[0], 0) == []
    assert store.vector_search("vspc_unknown", embedder.embed(["aaaa"])[0], 3) == []


def test_vector_search_filters_by_role_and_half_open_time_range(events, store):
    _seed_letters(events)
    embedder = HashEmbedder()
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    space = indexer.space_id
    query = embedder.embed(["abcd"])[0]
    day11 = datetime.fromisoformat("2026-12-11T10:00:00+08:00")
    day13 = datetime.fromisoformat("2026-12-13T10:00:00+08:00")

    assert _hit_ids(store.vector_search(space, query, 10, role="assistant")) == {
        "evt_lb", "evt_ld"}
    assert _hit_ids(store.vector_search(space, query, 10, role="user")) == {"evt_la", "evt_lc"}
    assert _hit_ids(store.vector_search(space, query, 10, since=day11)) == {  # since 含
        "evt_lb", "evt_lc", "evt_ld"}
    assert _hit_ids(store.vector_search(space, query, 10, until=day13)) == {  # until 不含
        "evt_la", "evt_lb", "evt_lc"}
    assert _hit_ids(store.vector_search(space, query, 10, since=day11, until=day13)) == {
        "evt_lb", "evt_lc"}
    assert _hit_ids(store.vector_search(
        space, query, 10, role="assistant", since=day11, until=day13)) == {"evt_lb"}
    # 不带时区的时间按北京时间解释：10:00 恰是 evt_lb 的时刻；若误当 UTC 则 evt_lb 会被漏掉
    assert _hit_ids(store.vector_search(
        space, query, 10, since=datetime(2026, 12, 11, 10, 0))) == {"evt_lb", "evt_lc", "evt_ld"}
    assert store.vector_search(space, query, 10, role="system") == []


def test_vector_search_excludes_event_ids_in_sql_before_the_limit(events, store):
    _seed_letters(events)
    embedder = HashEmbedder()
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    space = indexer.space_id
    query = embedder.embed(["aaaa"])[0]  # 与 evt_la 的向量完全相同，其余两两正交

    assert [hit.event_id for hit in store.vector_search(space, query, 1)] == ["evt_la"]
    # 排除发生在 LIMIT 之前：k=1 仍给出一条别的消息（若是取回后再丢弃，这里会得到 0 条）
    runner_up = store.vector_search(space, query, 1, exclude_event_ids=["evt_la"])
    assert len(runner_up) == 1 and runner_up[0].event_id != "evt_la"
    assert _hit_ids(store.vector_search(
        space, query, 10, exclude_event_ids=["evt_la", "evt_lc"])) == {"evt_lb", "evt_ld"}
    # 与角色、时间过滤叠加；单个字符串按一个 id 处理
    assert _hit_ids(store.vector_search(
        space, query, 10, role="user", exclude_event_ids=["evt_la"])) == {"evt_lc"}
    assert _hit_ids(store.vector_search(
        space, query, 10, until=datetime.fromisoformat("2026-12-12T10:00:00+08:00"),
        exclude_event_ids="evt_la")) == {"evt_lb"}

    # 空值与不存在的 id 不改变结果；id 只作参数绑定，带引号和分号的值照常当普通字符串
    everything = _hit_ids(store.vector_search(space, query, 10))
    assert everything == {"evt_la", "evt_lb", "evt_lc", "evt_ld"}
    for nothing in (None, [], (), "", [""], ["evt_unknown"], ["x'); DROP TABLE conversation_chunks; --"]):
        assert _hit_ids(store.vector_search(space, query, 10, exclude_event_ids=nothing)) == everything
    assert _q(store, "SELECT count(*) FROM conversation_chunks") == [(4,)]


def test_vector_search_excludes_every_chunk_of_a_long_message(events, store):
    _seed(events, store)
    embedder = HashEmbedder()
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    space = indexer.space_id
    long_chunks = len(store.message_chunks("evt_a2"))
    assert long_chunks >= 3
    query = embedder.embed([LONG_TEXT[:400]])[0]

    before = {(hit.event_id, hit.chunk_index) for hit in store.vector_search(space, query, 50)}
    assert {("evt_a2", index) for index in range(long_chunks)} <= before

    after = {(hit.event_id, hit.chunk_index) for hit in store.vector_search(
        space, query, 50, exclude_event_ids=["evt_a2"])}
    assert after == {pair for pair in before if pair[0] != "evt_a2"}  # 整条消息的 chunk 一起排除，其余不变


def test_vector_search_rejects_mismatched_or_invalid_query_vectors(events, store):
    _seed_letters(events)
    indexer = ConversationIndexer(store, HashEmbedder())
    indexer.sync()

    with pytest.raises(DimensionMismatchError):
        store.vector_search(indexer.space_id, [0.1, 0.2, 0.3], 3)
    with pytest.raises(ValueError):
        store.vector_search(indexer.space_id, [float("nan")] * 16, 3)


def test_write_vectors_skips_missing_chunks_updates_conflicts_and_validates(events, store):
    _seed_letters(events)
    embedder = HashEmbedder()
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    space = indexer.space_id
    vec_b = embedder.embed(["bbbb"])[0]

    # 删除 chunk 时其向量随之级联删除
    _q(store, "DELETE FROM conversation_chunks WHERE event_id = 'evt_lb'")
    assert _vectors_in(store, space) == 3

    # 对应 chunk 已不存在的项跳过；已有向量的项冲突时更新
    assert store.write_vectors(space, [("evt_lb", 0, vec_b), ("evt_la", 0, vec_b)]) == 1
    assert _vectors_in(store, space) == 3
    hits = store.vector_search(space, vec_b, 3)
    assert hits[0].event_id == "evt_la"  # evt_la 现在持有 bbbb 的向量
    assert hits[0].similarity == pytest.approx(1.0, abs=1e-5)

    assert store.write_vectors(space, []) == 0
    with pytest.raises(ValueError):  # 空间不存在
        store.write_vectors("vspc_missing", [("evt_la", 0, vec_b)])
    with pytest.raises(DimensionMismatchError):  # 维度与空间声明不符：整批拒绝
        store.write_vectors(space, [("evt_lc", 0, vec_b), ("evt_la", 0, [0.1, 0.2])])
    with pytest.raises(ValueError):
        store.write_vectors(space, [("evt_la", 0, [float("inf")] * 16)])


def test_switching_embedder_retires_old_space_only_after_new_one_is_complete(
        postgres_dsn, events, store, schema):
    _seed_letters(events)
    model_a, model_b = HashEmbedder("fake-embed-a", 16), HashEmbedder("fake-embed-b", 8)
    indexer = ConversationIndexer(store, model_a, max_embed=2)
    indexer.sync()
    indexer.sync()  # 每次最多 2 段，两次补齐旧空间
    space_a = indexer.space_id
    assert _vectors_in(store, space_a) == 4

    indexer.set_embedder(model_b)
    space_b = indexer.space_id
    assert space_b != space_a
    assert all(item.startswith("vspc_") and len(item) == len("vspc_") + 24
               for item in (space_a, space_b))

    first = indexer.sync()
    assert (first["embedded"], first["retired_vectors"]) == (2, 0)
    assert _vectors_in(store, space_a) == 4  # 新空间没补齐前旧向量继续服务
    second = indexer.sync()
    assert (second["embedded"], second["retired_vectors"]) == (2, 4)
    assert _vectors_in(store, space_a) == 0 and _vectors_in(store, space_b) == 4

    spaces = {row[0]: row[1:] for row in _q(
        store, "SELECT space_id, status, domain, archived_at IS NOT NULL, dimensions "
               "FROM vector_spaces")}
    assert spaces[space_a] == ("archived", "conversation", True, 16)
    assert spaces[space_b] == ("active", "conversation", False, 8)
    # 对话空间与知识空间互不可见
    assert load_active_space(postgres_dsn, schema=schema) is None
    assert load_active_space(postgres_dsn, schema=schema, domain="conversation")["space_id"] == (
        space_b)

    # 切回旧模型：同身份空间重新激活并补齐，另一个空间被清理
    indexer.set_embedder(model_a)
    assert store.ensure_space(model_a) == space_a
    indexer.sync()
    last = indexer.sync()
    assert last["retired_vectors"] == 4
    assert _vectors_in(store, space_a) == 4 and _vectors_in(store, space_b) == 0
    assert _q(store, "SELECT status, archived_at IS NULL FROM vector_spaces WHERE space_id = %s",
              (space_a,)) == [("active", True)]


def test_reset_and_rebuild_recreate_the_same_index(events, store):
    seed = _seed(events, store)
    embedder = HashEmbedder()
    indexer = ConversationIndexer(store, embedder)
    indexer.sync()
    space = indexer.space_id

    def snapshot():
        return (
            sorted((row.event_id, row.chunk_index, row.seq, row.text) for row in store.iter_corpus(0)),
            _vectors_in(store, space), store.cursor(),
        )

    expected = snapshot()
    assert expected[1] == len(expected[0]) > 0

    store.reset()
    assert snapshot() == ([], 0, 0)
    assert _q(store, "SELECT status FROM vector_spaces WHERE space_id = %s", (space,)) == [
        ("active",)]  # 向量空间行保留

    result = indexer.rebuild()

    assert snapshot() == expected
    assert result["processed_messages"] == 10
    assert result["written_chunks"] == len(expected[0])
    assert result["embedded"] == len(expected[0])
    assert result["cursor"] == seed["seqs"]["failed2"]


def test_whitespace_only_chunks_are_kept_but_never_need_vectors(events, store):
    text = "a" + " " * 2400 + "b"  # 切块后含全空白段
    parts = split_message(text)
    blanks = [part for part in parts if not part.strip()]
    assert blanks and len(parts) - len(blanks) == 2
    _append(events, _msg("evt_spaces", "2026-12-10T10:00:00+08:00", "user", text))
    embedder = HashEmbedder()
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()

    assert store.message_chunks("evt_spaces") == parts  # 时间线与原文拼接不受影响
    assert result["written_chunks"] == len(parts)
    assert result["embedded"] == 2
    assert len(embedder.texts) == 2 and all(item.strip() for item in embedder.texts)  # 空白段不外发
    assert store.missing_vector_count(indexer.space_id) == 0
    assert store.chunks_missing_vectors(indexer.space_id, 10) == []
    assert store.stats(indexer.space_id)["missing_vectors"] == 0
    assert store.stats(indexer.space_id)["vectors"] == 2


def test_chunks_missing_vectors_orders_by_seq_and_counts_per_space(events, store):
    _seed_letters(events)
    ConversationIndexer(store).sync(embed=False)
    embedder = HashEmbedder()
    space = store.ensure_space(embedder)
    other = store.ensure_space(HashEmbedder("fake-embed-b", 8))

    assert [row.event_id for row in store.chunks_missing_vectors(space, 10)] == [
        "evt_la", "evt_lb", "evt_lc", "evt_ld"]
    assert [row.event_id for row in store.chunks_missing_vectors(space, 2)] == ["evt_la", "evt_lb"]
    assert store.chunks_missing_vectors(space, 0) == []
    assert store.missing_vector_count(space) == 4

    vectors = embedder.embed(["aaaa", "cccc"])
    assert store.write_vectors(space, [("evt_la", 0, vectors[0]), ("evt_lc", 0, vectors[1])]) == 2
    assert [row.event_id for row in store.chunks_missing_vectors(space, 10)] == [
        "evt_lb", "evt_ld"]
    assert store.missing_vector_count(space) == 2
    assert store.missing_vector_count(other) == 4  # 缺失按空间分别计算
    assert store.stats(space) == {
        "messages": 4, "chunks": 4, "vectors": 2, "missing_vectors": 2, "rejected_vectors": 0,
        "cursor": store.cursor(), "latest_message_seq": store.cursor(),
    }


def test_corpus_fingerprint_and_paged_iteration(events, store, monkeypatch):
    seed = _seed(events, store)
    ConversationIndexer(store).sync(embed=False)
    expected = sorted(
        ((row.seq, row.chunk_index, row.event_id) for row in store.iter_corpus(0)))
    total = len(expected)
    parts = len(split_message(LONG_TEXT))

    assert total == 5 + parts
    assert store.corpus_fingerprint() == (total, seed["seqs"]["u3"])  # 最大 seq 是最后一条可见消息
    assert [(row.seq, row.chunk_index, row.event_id) for row in store.iter_corpus(0)] == expected

    monkeypatch.setattr(store_module, "_CORPUS_PAGE", 2)  # 小页：长消息的多段会跨页
    assert [(row.seq, row.chunk_index, row.event_id) for row in store.iter_corpus(0)] == expected
    after = seed["seqs"]["u2"]
    assert [(row.seq, row.chunk_index) for row in store.iter_corpus(after)] == [
        (seq, index) for seq, index, _event in expected if seq > after]
    assert list(store.iter_corpus(seed["seqs"]["u3"])) == []
    iterator = store.iter_corpus(0)  # 中途放弃迭代不泄漏连接
    next(iterator)
    iterator.close()

    # 追加后指纹变化，供检索侧判断缓存失效
    _append(events, _msg("evt_more", "2026-12-14T10:00:00+08:00", "user", "追加一条"))
    ConversationIndexer(store).sync(embed=False)
    assert store.corpus_fingerprint()[0] == total + 1
    assert store.corpus_fingerprint()[1] > seed["seqs"]["u3"]


def test_advisory_lock_is_exclusive_across_connections_and_scoped_per_schema(
        postgres_dsn, store, schema):
    other = PgConversationStore(postgres_dsn, schema=schema)
    elsewhere_schema = f"{schema}_b"
    elsewhere = PgConversationStore(postgres_dsn, schema=elsewhere_schema)
    try:
        with store.lock() as first:
            assert first is True
            with other.lock(blocking=False) as second:
                assert second is False  # 另一个连接拿不到，且不等待
            with elsewhere.lock(blocking=False) as third:
                assert third is True  # 锁键含 schema：别的 schema 互不阻塞

            acquired = threading.Event()

            def wait_for_lock():
                with other.lock(blocking=True) as got:
                    assert got is True
                    acquired.set()

            waiter = threading.Thread(target=wait_for_lock)
            waiter.start()
            assert not acquired.wait(0.5)  # 阻塞等待，直到持有者释放
        assert acquired.wait(10)
        waiter.join(10)

        with other.lock(blocking=False) as again:
            assert again is True
        with pytest.raises(RuntimeError):  # 持锁期间抛异常也会释放
            with store.lock():
                raise RuntimeError("boom")
        with other.lock(blocking=False) as after_error:
            assert after_error is True
    finally:
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{elsewhere_schema}" CASCADE')


def test_concurrent_syncs_from_separate_workers_do_not_duplicate_work(
        postgres_dsn, events, store, schema):
    total = 120
    for index in range(total):
        _append(events, _msg(
            f"evt_c{index:04d}", f"2026-12-10T10:{index % 60:02d}:00+08:00",
            "user" if index % 2 == 0 else "assistant", f"并发消息 {index}"))
    # 两个互不共享进程内锁的索引器，模拟两个进程：只有 PG advisory lock 能串行它们
    workers = [
        ConversationIndexer(PgConversationStore(postgres_dsn, schema=schema), HashEmbedder(),
                            max_messages=10, max_embed=50)
        for _ in range(2)
    ]
    start = threading.Barrier(2)
    results: list[dict] = []

    def run(indexer):
        start.wait()
        results.append(indexer.sync())

    threads = [threading.Thread(target=run, args=(worker,)) for worker in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert len(results) == 2
    # 若两个同步重叠，两边都会从位点 0 起各处理 120 条
    assert sorted(item["processed_messages"] for item in results) == [0, total]
    assert sum(item["written_chunks"] for item in results) == total
    assert sum(item["embedded"] for item in results) == 100  # 每次最多 50 段
    workers[0].sync()
    assert _q(store, "SELECT count(*) FROM conversation_chunks") == [(total,)]
    assert _q(store, "SELECT count(*) FROM conversation_chunk_vectors") == [(total,)]
    assert store.cursor() == _q(store, "SELECT max(seq) FROM events")[0][0]


def test_indexer_status_reports_pending_and_vector_progress(events, store):
    _seed(events, store)
    embedder = HashEmbedder("fake-embed-a")
    indexer = ConversationIndexer(store, embedder, max_embed=3)

    before = indexer.status()
    assert before["pending_messages"] is True and before["cursor"] == 0 and before["messages"] == 0
    assert before["embedding_model"] == "fake-embed-a"
    assert before["space_id"] == indexer.space_id

    indexer.sync()
    middle = indexer.status()
    assert middle["pending_messages"] is False
    assert middle["vectors"] == 3 and middle["missing_vectors"] == middle["chunks"] - 3 > 0

    while indexer.status()["missing_vectors"]:
        indexer.sync()
    done = indexer.status()
    assert done["vectors"] == done["chunks"] and done["messages"] == 6

    _append(events, _msg("evt_new", "2026-12-14T08:00:00+08:00", "user", "新消息"))
    assert indexer.status()["pending_messages"] is True


# ============================================================ 拒收记录（迁移 014 conversation_vector_rejects）


def _content_rejection():
    """走真实分类逻辑的 400 内容审核错误（request_invalid：不暂停、不可重试）。"""
    request = httpx.Request("POST", "https://embedding.invalid/v1/embeddings")
    response = httpx.Response(400, request=request, json={"error": {
        "code": "data_inspection_failed", "type": "data_inspection_failed", "message": "rejected"}})
    return LLMUpstreamError(
        "上游拒收", request=request, response=response, provider="fake", model="fake-embed-a",
        info=health.classify_response(response))


class PoisonHashEmbedder(HashEmbedder):
    """请求里含 POISON 的文本时整个请求被 400 拒绝；其余照常。"""

    def embed(self, texts):
        if any("POISON" in text for text in texts):
            self.texts.extend(texts)
            raise _content_rejection()
        return super().embed(texts)


def _rejects(store: PgConversationStore) -> list[tuple]:
    return _q(store, "SELECT space_id, event_id, chunk_index, reason FROM conversation_vector_rejects "
                     "ORDER BY space_id, event_id, chunk_index")


def test_rejected_chunks_leave_the_missing_set_per_space(events, store):
    _seed_letters(events)
    ConversationIndexer(store).sync(embed=False)
    space = store.ensure_space(HashEmbedder())
    other = store.ensure_space(HashEmbedder("fake-embed-b", 8))

    # 对应 chunk 不存在的项跳过；只记原因码
    assert store.reject_chunks(space, [("evt_lb", 0, "request_invalid"),
                                       ("evt_gone", 0, "request_invalid")]) == 1
    assert [row.event_id for row in store.chunks_missing_vectors(space, 10)] == [
        "evt_la", "evt_lc", "evt_ld"]
    assert store.missing_vector_count(space) == 3
    assert store.missing_vector_count(other) == 4  # 拒收按空间记录：另一个空间仍缺它
    assert [row.event_id for row in store.chunks_missing_vectors(other, 10)] == [
        "evt_la", "evt_lb", "evt_lc", "evt_ld"]
    assert store.stats(space)["rejected_vectors"] == 1
    assert store.stats(space)["missing_vectors"] == 3
    assert store.stats(other)["rejected_vectors"] == 0
    assert store.stats(None)["rejected_vectors"] == 0

    # 已有记录保持原样；空列表无操作；未知空间拒绝
    assert store.reject_chunks(space, [("evt_lb", 0, "other_reason")]) == 0
    assert store.reject_chunks(space, []) == 0
    assert _rejects(store) == [(space, "evt_lb", 0, "request_invalid")]
    with pytest.raises(ValueError):
        store.reject_chunks("vspc_missing", [("evt_la", 0, "request_invalid")])

    # 补齐其余三段后缺向量数归零：被拒收的片段不再计入
    vectors = HashEmbedder().embed(["aaaa", "cccc", "dddd"])
    store.write_vectors(space, [("evt_la", 0, vectors[0]), ("evt_lc", 0, vectors[1]),
                                ("evt_ld", 0, vectors[2])])
    assert store.missing_vector_count(space) == 0
    assert store.chunks_missing_vectors(space, 10) == []


def test_rejects_cascade_with_their_chunk_and_are_cleared_by_reset(events, store):
    _seed_letters(events)
    ConversationIndexer(store).sync(embed=False)
    space = store.ensure_space(HashEmbedder())
    store.reject_chunks(space, [("evt_la", 0, "request_invalid"), ("evt_lb", 0, "request_invalid")])

    _q(store, "DELETE FROM conversation_chunks WHERE event_id = 'evt_la'")  # 片段被删：拒收记录级联清除

    assert _rejects(store) == [(space, "evt_lb", 0, "request_invalid")]

    store.reset()

    assert _rejects(store) == []
    assert _q(store, "SELECT count(*) FROM conversation_chunks") == [(0,)]
    assert _q(store, "SELECT status FROM vector_spaces WHERE space_id = %s", (space,)) == [
        ("active",)]  # 向量空间行保留


def test_indexer_isolates_a_rejected_chunk_against_real_postgres(events, store):
    for event_id, ts, role, content in [
        ("evt_p1", "2026-12-10T10:00:00+08:00", "user", "aaaa"),
        ("evt_p2", "2026-12-10T10:01:00+08:00", "assistant", "POISON bbbb"),
        ("evt_p3", "2026-12-10T10:02:00+08:00", "user", "cccc"),
        ("evt_p4", "2026-12-10T10:03:00+08:00", "assistant", "dddd"),
    ]:
        _append(events, _msg(event_id, ts, role, content))
    embedder = PoisonHashEmbedder(batch_size=4)
    indexer = ConversationIndexer(store, embedder)

    result = indexer.sync()

    space = indexer.space_id
    assert (result["embedded"], result["rejected"]) == (3, 1)
    assert _rejects(store) == [(space, "evt_p2", 0, "request_invalid")]  # 原因码，不含原文
    status = indexer.status()
    assert (status["vectors"], status["missing_vectors"], status["rejected_vectors"]) == (3, 0, 1)
    assert "POISON" not in repr(_rejects(store))

    sent = len(embedder.texts)
    again = indexer.sync()
    assert (again["embedded"], again["rejected"]) == (0, 0)
    assert len(embedder.texts) == sent  # 不再为被拒收的片段发请求

    # 换模型：新空间里同一片段再次被拒收，但不再算缺向量，旧空间照常退役并带走自己的拒收记录
    indexer.set_embedder(PoisonHashEmbedder("fake-embed-b", 8, batch_size=4))
    switched = indexer.sync()
    new_space = indexer.space_id
    assert (switched["embedded"], switched["rejected"], switched["retired_vectors"]) == (3, 1, 3)
    assert _rejects(store) == [(new_space, "evt_p2", 0, "request_invalid")]
    assert indexer.status()["missing_vectors"] == 0


def test_rebuild_records_a_chunk_the_service_still_rejects_again_on_real_postgres(events, store):
    _seed_letters(events)
    _append(events, _msg("evt_pz", "2026-12-14T10:00:00+08:00", "user", "POISON zzzz"))
    indexer = ConversationIndexer(store, PoisonHashEmbedder(batch_size=8))
    first = indexer.sync()
    space = indexer.space_id
    assert (first["embedded"], first["rejected"]) == (4, 1)

    result = indexer.rebuild()

    # 重建先清空拒收记录；服务仍然拒收它，所以同步里再记一次，计数不会因重建回到 0
    assert (result["embedded"], result["rejected"]) == (4, 1)
    assert _rejects(store) == [(space, "evt_pz", 0, "request_invalid")]
    assert indexer.status()["rejected_vectors"] == 1


def test_reset_does_not_corrupt_a_concurrent_repeatable_read_snapshot(
        postgres_dsn, schema, events, store):
    """在线联合备份在 REPEATABLE READ 单快照里逐表导出：并发的 reset 提交之后才读到
    conversation_chunks，也必须读到同一时刻的旧 chunk、向量、拒收记录和位点（TRUNCATE 做不到）。"""
    _seed_letters(events)
    indexer = ConversationIndexer(store, HashEmbedder())
    indexer.sync()
    other = store.ensure_space(HashEmbedder("fake-embed-b", 8))
    store.reject_chunks(other, [("evt_la", 0, "request_invalid")])
    old_cursor = store.cursor()
    assert old_cursor > 0

    with psycopg.connect(postgres_dsn) as snapshot:
        with snapshot.transaction():
            snapshot.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            snapshot.execute(f'SET search_path TO "{schema}", public')
            assert snapshot.execute("SELECT count(*) FROM events").fetchone()[0] == 4  # 快照从这里起算
            store.reset()  # 另一个会话：清空并提交
            counts = tuple(
                snapshot.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("conversation_chunks", "conversation_chunk_vectors",
                              "conversation_vector_rejects"))
            cursor = snapshot.execute(
                "SELECT seq FROM conversation_index_state WHERE name = 'cursor'").fetchone()[0]

    assert counts == (4, 4, 1) and cursor == old_cursor
    assert store.cursor() == 0  # 重置本身已经生效
    assert _q(store, "SELECT count(*) FROM conversation_chunks") == [(0,)]
