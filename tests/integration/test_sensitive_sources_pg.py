"""敏感来源 PG 定位器（storage/pg_source_locator）：真实 PostgreSQL + pgvector 集成测试。

运行：ASSISTANT_RUN_DOCKER_TESTS=1 python -m pytest tests/integration/test_sensitive_sources_pg.py -q
只使用临时 compose 项目、随机端口和随机 schema 与合成数据，不连接开发库。
定位器只返回标识与计数：种子数据里的正文都带 SECRET 标记，任何定位结果里出现它即失败。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import psycopg
import pytest

from src.events import Event, new_event
from src.projections.conversations import message_view
from src.storage.pg_event_store import PgEventStore
from src.storage.pg_source_locator import PgSourceLocator
from src.storage.sensitive_sources import SensitiveGovernance

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET = "SECRET-BODY-不可外泄"
TS = "2026-12-01T10:00:00+08:00"
VERSION = "a" * 64


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def postgres_dsn():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")

    port = _free_port()
    project = f"assistant-sensitive-{uuid.uuid4().hex[:8]}"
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
        subprocess.run(["docker", "compose", "up", "-d", "postgres"], cwd=REPO_ROOT, env=env,
                       check=True)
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
    name = f"sensitive_{uuid.uuid4().hex[:12]}"
    yield name
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


def _message(event_id: str, role: str, session_id: str = "ses_1") -> Event:
    payload = {"role": role, "content": SECRET, "channel": "web"}
    if role == "assistant":
        payload["model"] = "fake"
    return Event(event_id=event_id, ts=TS, version=1, type="message",
                 session_id=session_id, payload=payload)


@pytest.fixture
def seeded(postgres_dsn, schema, tmp_path):
    """合成数据：两条被选中的消息 + 一条无关消息，对应的 chunk/向量/拒收，摄取与旧记忆事件，
    以及知识库里的普通文档、孤儿向量和日记文档（所有向量空间都有数据）。"""
    store = PgEventStore(
        postgres_dsn, root=tmp_path, schema=schema, message_view=message_view)

    def append(event):
        asyncio.run(store.append(event))

    append(_message("evt_msg_1", "user"))
    append(_message("evt_msg_2", "assistant"))
    append(_message("evt_other", "user"))
    append(new_event("ingested", None, path="notes/a.md", content_hash="h1", text=SECRET,
                     content_time=TS, trigger="scan"))
    append(new_event("updated", None, path="notes/a.md", content_hash="h2", text=SECRET,
                     content_time=TS, trigger="scan"))
    append(new_event("ingested", None, path="notes/b.md", content_hash="h3", text=SECRET,
                     content_time=TS, trigger="scan"))

    vector = "'[0.1,0.2]'::vector"
    with psycopg.connect(postgres_dsn) as conn:
        conn.execute(f'SET search_path TO "{schema}", public')
        for space, domain in (("sp_conv_a", "conversation"), ("sp_conv_b", "conversation"),
                              ("sp_know_a", "knowledge"), ("sp_know_old", "knowledge")):
            conn.execute(
                "INSERT INTO vector_spaces(space_id, model, dimensions, domain) "
                "VALUES (%s, 'fake', 2, %s)", (space, domain))
        for event_id, role, count in (("evt_msg_1", "user", 3), ("evt_msg_2", "assistant", 1),
                                      ("evt_other", "user", 1)):
            for index in range(count):
                conn.execute(
                    "INSERT INTO conversation_chunks(event_id, chunk_index, seq, role, ts, "
                    "ts_text, text) VALUES (%s, %s, (SELECT seq FROM events WHERE event_id = %s), "
                    "%s, now(), %s, %s)", (event_id, index, event_id, role, TS, SECRET))
        for space, count in (("sp_conv_a", 3), ("sp_conv_b", 2)):
            for index in range(count):
                conn.execute(
                    "INSERT INTO conversation_chunk_vectors(space_id, event_id, chunk_index, "
                    f"embedding) VALUES (%s, 'evt_msg_1', %s, {vector})", (space, index))
        conn.execute(
            "INSERT INTO conversation_chunk_vectors(space_id, event_id, chunk_index, embedding) "
            f"VALUES ('sp_conv_a', 'evt_other', 0, {vector})")
        conn.execute(
            "INSERT INTO conversation_vector_rejects(space_id, event_id, chunk_index, reason) "
            "VALUES ('sp_conv_b', 'evt_msg_1', 2, 'content_filter')")

        def document(doc_id, library_id, versions):
            conn.execute(
                "INSERT INTO knowledge_documents(doc_id, filename, ext, size, sha256, status, "
                "library_id) VALUES (%s, %s, 'md', 10, %s, 'ready', %s)",
                (doc_id, f"{doc_id}.md", f"sha-{doc_id}", library_id))
            for version, chunk_texts in versions.items():
                conn.execute(
                    "INSERT INTO knowledge_document_versions(doc_id, version, text, chunk_count) "
                    "VALUES (%s, %s, %s, %s)", (doc_id, version, SECRET, len(chunk_texts)))
                for seq, metadata in enumerate(chunk_texts):
                    conn.execute(
                        "INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (doc_id, version, seq, SECRET, json.dumps(metadata)))

        def knowledge_vector(space, doc_id, version, seq, metadata):
            conn.execute(
                "INSERT INTO knowledge_chunk_vectors(space_id, doc_id, version, seq, chunk_key, "
                f"text, metadata, embedding) VALUES (%s, %s, %s, %s, %s, %s, %s, {vector})",
                (space, doc_id, version, seq, f"{doc_id}#{version}#{seq}", SECRET,
                 json.dumps(metadata)))

        path_a, path_b = {"path": "notes/a.md"}, {"path": "notes/b.md"}
        document("ing:file1", "default", {1: [path_a, path_a]})
        document("ing:other", "default", {1: [path_b]})
        document("diary_2026-12-01", "diary", {1: [{"date": "2026-12-01"}] * 2,
                                               2: [{"date": "2026-12-01"}]})
        knowledge_vector("sp_know_a", "ing:file1", 1, 0, path_a)
        knowledge_vector("sp_know_a", "ing:file1", 1, 1, path_a)
        knowledge_vector("sp_know_old", "ing:file1", 1, 0, path_a)
        knowledge_vector("sp_know_a", "ing:gone", 1, 0, path_a)  # 文档已删，向量成孤儿
        knowledge_vector("sp_know_a", "ing:other", 1, 0, path_b)
        knowledge_vector("sp_know_a", "diary_2026-12-01", 2, 0, {"date": "2026-12-01"})
        knowledge_vector("sp_know_old", "diary_2026-12-01", 1, 0, {"date": "2026-12-01"})
        knowledge_vector("sp_know_old", "diary_2026-12-01", 1, 1, {"date": "2026-12-01"})
    return PgSourceLocator(postgres_dsn, schema=schema)


def _by_kind(found: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for asset in found["assets"]:
        out.setdefault(asset["kind"], []).append(asset)
    return out


def test_conversation_lookup_reports_the_event_its_projection_and_every_derived_copy(seeded):
    found = seeded.conversation(["evt_msg_1", "evt_missing"])

    kinds = _by_kind(found)
    assert kinds["event"] == [
        {"kind": "event", "id": "evt_msg_1", "state": "immutable", "event_type": "message"}]
    assert kinds["conversation_message"] == [
        {"kind": "conversation_message", "id": "evt_msg_1", "state": "located", "count": 1}]
    assert kinds["conversation_chunk"] == [
        {"kind": "conversation_chunk", "id": "evt_msg_1", "state": "located", "count": 3}]
    # 所有向量空间都要列出，包括构建中、尚未切换的空间
    assert [(a["space_id"], a["count"]) for a in kinds["conversation_vector"]] == [
        ("sp_conv_a", 3), ("sp_conv_b", 2)]
    assert [(a["space_id"], a["count"]) for a in kinds["conversation_reject"]] == [
        ("sp_conv_b", 1)]
    assert found["matched"]["source_event_ids"] == {"evt_msg_1"}
    assert all(asset["id"] == "evt_msg_1" for asset in found["assets"])  # 无关消息不入列
    assert SECRET not in json.dumps(found, default=sorted, ensure_ascii=False)


def test_conversation_lookup_with_no_ids_or_no_hits_is_empty(seeded):
    assert seeded.conversation([])["assets"] == []
    assert seeded.conversation(["evt_nope"]) == {
        "assets": [], "matched": {"source_event_ids": set(), "source_paths": set(),
                                  "doc_ids": set()}}


def test_event_copies_cover_ingest_events(seeded):
    found = seeded.event_copies(["evt_msg_1"], ["notes/a.md", "2026-12-01.md"])

    kinds = _by_kind(found)
    assert kinds["ingest_event"] == [
        {"kind": "ingest_event", "id": "notes/a.md", "state": "immutable", "count": 2}]
    assert all(asset["state"] == "immutable" for asset in found["assets"])
    assert found["matched"]["source_paths"] == {"notes/a.md"}
    assert SECRET not in json.dumps(found, default=sorted, ensure_ascii=False)


def test_document_lookup_by_path_lists_versions_chunks_and_vectors_in_every_space(seeded):
    found = seeded.documents(["notes/a.md"], [])

    kinds = _by_kind(found)
    documents = {a["id"]: a for a in kinds["knowledge_document"]}
    assert set(documents) == {"ing:file1"}  # 孤儿文档没有文档行；notes/b.md 的文档不入列
    assert documents["ing:file1"]["library_id"] == "default"
    assert documents["ing:file1"]["source_paths"] == ["notes/a.md"]
    assert [(a["id"], a["count"]) for a in kinds["knowledge_version"]] == [("ing:file1", 1)]
    assert [(a["id"], a["count"]) for a in kinds["knowledge_chunk"]] == [("ing:file1", 2)]
    vectors = {(a["id"], a["space_id"]): (a["count"], a.get("orphan", False))
               for a in kinds["knowledge_vector"]}
    assert vectors == {("ing:file1", "sp_know_a"): (2, False),
                       ("ing:file1", "sp_know_old"): (1, False),
                       ("ing:gone", "sp_know_a"): (1, True)}
    assert found["matched"]["doc_ids"] == {"ing:file1", "ing:gone"}
    assert found["matched"]["source_paths"] == {"notes/a.md"}
    assert SECRET not in json.dumps(found, default=sorted, ensure_ascii=False)


def test_document_lookup_by_diary_document_id_covers_every_version(seeded):
    found = seeded.documents([], ["diary_2026-12-01", "diary_2026-12-09"])

    kinds = _by_kind(found)
    assert [(a["id"], a["library_id"]) for a in kinds["knowledge_document"]] == [
        ("diary_2026-12-01", "diary")]
    assert [a["count"] for a in kinds["knowledge_version"]] == [2]
    assert [a["count"] for a in kinds["knowledge_chunk"]] == [3]  # 全部版本的 chunk
    assert {(a["space_id"], a["count"]) for a in kinds["knowledge_vector"]} == {
        ("sp_know_a", 1), ("sp_know_old", 2)}
    assert found["matched"]["doc_ids"] == {"diary_2026-12-01"}


def test_the_locator_connection_is_read_only(seeded):
    with seeded._connect() as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("INSERT INTO conversation_index_state(name, seq) VALUES ('x', 1)")


def test_governance_plans_the_whole_cascade_without_changing_the_database(
        seeded, postgres_dsn, schema, tmp_path):
    def counts():
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'SET search_path TO "{schema}", public')
            return [conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("events", "conversation_messages", "conversation_chunks",
                                  "conversation_chunk_vectors", "conversation_vector_rejects",
                                  "knowledge_documents", "knowledge_document_versions",
                                  "knowledge_chunks", "knowledge_chunk_vectors")]

    before = counts()
    root = tmp_path / "data"
    root.mkdir()
    governance = SensitiveGovernance(root, locator=seeded, soul_paragraphs=lambda: [])

    record = governance.submit({
        "confirm": True, "request_id": "req_pg",
        "scope": {"source_event_ids": ["evt_msg_1"], "source_paths": ["notes/a.md"]}})

    assert record["status"] == "located"
    assert record["destructive_actions"] == 0
    assert {"event", "conversation_message", "conversation_chunk", "conversation_vector",
            "conversation_reject", "ingest_event", "knowledge_document",
            "knowledge_version", "knowledge_chunk", "knowledge_vector"} <= {
        asset["kind"] for asset in record["assets"]}
    assert record["unmatched"] == [] and record["uncertain"] == []
    assert counts() == before  # 只读：任何表都没有行被改动
    assert SECRET not in (root / "state" / "deletion_control.json").read_text(encoding="utf-8")


def test_a_database_failure_is_uncertain_and_leaks_neither_the_dsn_nor_the_password(
        seeded, tmp_path):
    seeded.dsn = f"postgresql://assistant:hunter2@127.0.0.1:{_free_port()}/assistant"
    root = tmp_path / "data"
    root.mkdir()

    plan = SensitiveGovernance(root, locator=seeded, soul_paragraphs=lambda: []).plan(
        {"source_event_ids": ["evt_msg_1"], "source_paths": ["notes/a.md"]})

    assert {u["kind"]: u["reason"] for u in plan["uncertain"]} == {
        "conversation": "OperationalError", "event_copies": "OperationalError",
        "knowledge": "OperationalError"}
    assert plan["status"] == "needs_review"
    assert plan["unmatched"] == []
    assert "hunter2" not in json.dumps(plan) and "127.0.0.1" not in json.dumps(plan)
