"""PostgreSQL EventStore 真实集成测试。"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.events import new_event
from src.projections.conversations import message_view
from src.storage.errors import DuplicateEventError
from src.storage.pg_event_store import OutboxQueue, PgEventStore
from src.storage.reader import iter_events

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
    project = f"assistant-task03-{uuid.uuid4().hex[:8]}"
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
        subprocess.run(["docker", "compose", "up", "-d", "postgres"], cwd=REPO_ROOT, env=env, check=True)
        import psycopg

        for _attempt in range(60):
            try:
                with psycopg.connect(dsn, connect_timeout=1) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT 1")
                        cursor.fetchone()
                break
            except psycopg.OperationalError:
                import time

                time.sleep(1)
        else:
            raise AssertionError("PostgreSQL 未就绪")
        yield dsn
    finally:
        subprocess.run(
            ["docker", "compose", "down", "-v", "--remove-orphans"],
            cwd=REPO_ROOT,
            env=env,
            check=False,
        )


@pytest.fixture
def store(postgres_dsn, tmp_path):
    schema = f"task03_{uuid.uuid4().hex[:12]}"
    instance = PgEventStore(
        postgres_dsn, root=tmp_path, schema=schema, message_view=message_view)
    yield instance
    import psycopg

    with psycopg.connect(postgres_dsn) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _rows(store: PgEventStore, sql: str):
    with store._connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchall()


def _user(session_id: str, text: str):
    return new_event("message", session_id, role="user", content=text, channel="web")


def _assistant(session_id: str, text: str):
    return new_event("message", session_id, role="assistant", content=text, channel="web", model="fake")


def test_append_writes_projections_and_global_timeline_pages(store):
    session_id = "ses_pg"
    user = _user(session_id, "你好")
    assistant = _assistant(session_id, "你好呀")
    asyncio.run(store.append(user))
    asyncio.run(store.append(assistant))

    # 会话投影仍安全保留（备份/健康/敏感来源面依赖）；新接口读全局时间线
    projected = _rows(
        store,
        "SELECT message FROM conversation_messages ORDER BY seq",
    )
    assert [row[0]["content"] for row in projected] == ["你好", "你好呀"]
    assert "session_id" not in projected[0][0]
    assert _rows(store, "SELECT seq FROM projection_offsets WHERE name = 'conversations'") == [(2,)]

    page = store.timeline_messages(limit=10)
    assert [event.payload["content"] for event in page["events"]] == ["你好呀", "你好"]
    assert page["total"] == 2 and page["has_more"] is False and page["has_newer"] is False


def test_timeline_messages_keyset_paging_includes_null_and_old_sessions(store):
    events = [
        _user("ses_old", "旧会话"),
        new_event("message", None, role="assistant", content="主动消息",
                  channel="terminal", model="m", proactive=True),
        _user("timeline", "时间线一"),
        _assistant("timeline", "时间线二"),
    ]
    for event in events:
        asyncio.run(store.append(event))

    first = store.timeline_messages(limit=2)
    assert [e.payload["content"] for e in first["events"]] == ["时间线二", "时间线一"]
    assert first["total"] == 4 and first["has_more"] is True and first["has_newer"] is False
    last = first["events"][-1]
    older = store.timeline_messages(limit=2, before=(last.ts, last.event_id))
    assert [e.payload["content"] for e in older["events"]] == ["主动消息", "旧会话"]
    assert older["has_more"] is False and older["has_newer"] is True
    anchored = store.timeline_messages(limit=2, anchor=first["events"][0].event_id)
    assert [e.payload["content"] for e in anchored["events"]] == ["时间线二", "时间线一"]
    assert anchored["has_newer"] is False
    missing = store.timeline_messages(limit=2, anchor="evt_missing")
    assert missing["anchor_found"] is False
    # 019 时间线索引随迁移建立
    indexes = _rows(
        store,
        "SELECT indexname FROM pg_indexes WHERE tablename = 'events'",
    )
    assert any(row[0] == "events_timeline_ts_id" for row in indexes)


def test_timeline_messages_includes_intention_cards_and_intention_events_replay(store):
    """时间线 keyset 分页纳入安排卡片来源事件（intention_created/cancelled），
    其他 intention 事件（updated）不入时间线；intention_events 按写入顺序返回。"""
    def _stamped(event, ts: str):
        event.ts = ts
        return event

    user = _stamped(_user("timeline", "记一下安排"), "2026-12-18T09:00:00+08:00")
    created = _stamped(new_event(
        "intention_created", None, intention_id="int_1", title="买菜",
        horizon="today", due_at="2026-12-28T18:00:00+08:00"), "2026-12-18T09:00:30+08:00")
    updated = _stamped(new_event(
        "intention_updated", None, intention_id="int_1",
        changes={"title": "买菜和水果"}), "2026-12-18T09:00:40+08:00")
    assistant = _stamped(_assistant("timeline", "记上了"), "2026-12-18T09:01:00+08:00")
    cancelled = _stamped(new_event(
        "intention_cancelled", None, intention_id="int_1", reason="不需要了",
        title="买菜和水果", horizon="today"), "2026-12-18T09:02:00+08:00")
    for event in (user, created, updated, assistant, cancelled):
        asyncio.run(store.append(event))

    page = store.timeline_messages(limit=10)
    assert [event.type for event in page["events"]] == [
        "intention_cancelled", "message", "intention_created", "message",
    ]
    assert [event.event_id for event in page["events"]] == [
        cancelled.event_id, assistant.event_id, created.event_id, user.event_id,
    ]
    assert page["total"] == 4 and page["has_more"] is False

    first = store.timeline_messages(limit=2)
    assert [event.event_id for event in first["events"]] == [
        cancelled.event_id, assistant.event_id,
    ]
    assert first["has_more"] is True and first["total"] == 4
    last = first["events"][-1]
    older = store.timeline_messages(limit=2, before=(last.ts, last.event_id))
    assert [event.event_id for event in older["events"]] == [
        created.event_id, user.event_id,
    ]
    assert older["has_more"] is False and older["has_newer"] is True

    anchored = store.timeline_messages(limit=10, anchor=cancelled.event_id)
    assert [event.event_id for event in anchored["events"]] == [
        cancelled.event_id, assistant.event_id, created.event_id, user.event_id,
    ]

    replay = store.intention_events()
    assert [event.event_id for event in replay] == [
        created.event_id, updated.event_id, cancelled.event_id,
    ]


def test_find_user_message_by_client_id_is_global_across_source_markers(store):
    target = new_event(
        "message", "ses_pg_client_id", role="user", content="你好", channel="web",
        client_message_id="cmid-42",
    )
    other = _user("timeline", "别的消息")
    asyncio.run(store.append(target))
    asyncio.run(store.append(other))

    found = store.find_user_message_by_client_id("cmid-42")
    assert found is not None
    assert found.event_id == target.event_id
    assert found.payload.get("client_message_id") == "cmid-42"
    assert store.find_user_message_by_client_id("cmid-missing") is None


def test_outbox_redelivers_after_commit_only_once(store):
    event = _user("ses_outbox", "提交后崩溃")
    asyncio.run(store.append(event))
    assert _rows(store, "SELECT COUNT(*) FROM event_outbox WHERE delivered_at IS NULL") == [(1,)]

    queue = OutboxQueue(store)

    async def scenario():
        await store.redeliver_pending(queue)
        await store.redeliver_pending(queue)
        return queue.qsize()

    assert asyncio.run(scenario()) == 1
    assert _rows(store, "SELECT COUNT(*) FROM event_outbox WHERE delivered_at IS NULL") == [(0,)]


def test_duplicate_append_and_concurrent_chain(store, postgres_dsn, tmp_path):
    event = _user("ses_duplicate", "只落一次")
    asyncio.run(store.append(event))
    with pytest.raises(DuplicateEventError):
        asyncio.run(store.append(event))

    other = PgEventStore(
        postgres_dsn, root=tmp_path, schema=store.schema, message_view=message_view)
    events = [_user("ses_chain", f"消息 {index}") for index in range(8)]

    def append_at(index: int):
        target = store if index % 2 == 0 else other
        asyncio.run(target.append(events[index]))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(append_at, range(len(events))))

    rows = _rows(store, "SELECT seq, content_hash, prev_hash FROM events ORDER BY seq")
    assert len(rows) == 9
    assert rows[0][2] is None
    for previous, current in zip(rows[1:], rows[2:]):
        assert current[2] == previous[1]
    assert len({row[1] for row in rows}) == 9


def test_projection_rebuild_matches_incremental_history(store):
    first = _user("ses_rebuild", "第一条")
    second = _assistant("ses_rebuild", "第二条")
    asyncio.run(store.append(first))
    asyncio.run(store.append(second))
    before = _rows(
        store,
        "SELECT event_id, message FROM conversation_messages ORDER BY seq",
    )

    store.rebuild_projections()

    assert _rows(
        store,
        "SELECT event_id, message FROM conversation_messages ORDER BY seq",
    ) == before


def test_web_history_uses_storage_keyset_query_not_full_event_scan(store, monkeypatch):
    event = _assistant("ses_web", "来自查询")
    asyncio.run(store.append(event))
    monkeypatch.setenv("ASSISTANT_EVENT_STORE", "postgres")
    monkeypatch.setenv("ASSISTANT_POSTGRES_DSN", store.dsn)
    monkeypatch.setenv("ASSISTANT_POSTGRES_SCHEMA", store.schema)

    assert [item.event_id for item in iter_events(store.root)] == [event.event_id]

    def fail_reader(_root):
        raise AssertionError("历史端点不应全量扫描事件")

    monkeypatch.setattr("src.storage.reader.iter_events", fail_reader)
    from fastapi.testclient import TestClient
    from src.adapters.web import WebAdapter

    adapter = WebAdapter(store, OutboxQueue(store))
    client = TestClient(adapter.app)

    history_response = client.get("/history")
    assert history_response.status_code == 200
    body = history_response.json()
    assert [m["content"] for m in body["messages"]] == ["来自查询"]
    assert all("session_id" not in m for m in body["messages"])
    assert client.get("/history/ses_web").status_code == 404
    assert client.get("/sessions").status_code == 404


def test_monitor_eventstream_counts_events_by_day_and_type(store, monkeypatch):
    """监测页显示的事件总数和按天分布是对的。"""
    timeline = [  # 跨两天、两种类型，按时间顺序落账
        ("2026-03-01T09:00:00+08:00", new_event("session_started", "ses_stats", channel="web")),
        ("2026-03-01T09:00:01+08:00", _user("ses_stats", "第一天提问")),
        ("2026-03-01T09:00:02+08:00", _assistant("ses_stats", "第一天回答")),
        ("2026-03-02T10:00:00+08:00", _user("ses_stats", "第二天提问")),
    ]
    for ts, event in timeline:
        event.ts = ts
        asyncio.run(store.append(event))
    monkeypatch.setenv("ASSISTANT_EVENT_STORE", "postgres")
    monkeypatch.setenv("ASSISTANT_POSTGRES_DSN", store.dsn)
    monkeypatch.setenv("ASSISTANT_POSTGRES_SCHEMA", store.schema)
    from fastapi.testclient import TestClient
    from src.adapters.web import WebAdapter

    client = TestClient(WebAdapter(store, OutboxQueue(store)).app)

    response = client.get("/monitor/eventstream")

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"total", "total_bytes", "day_count", "first_day", "last_day",
                         "last_event_ts", "by_type", "days"}
    assert (body["total"], body["day_count"]) == (4, 2)
    assert (body["first_day"], body["last_day"]) == ("2026-03-01", "2026-03-02")
    assert body["last_event_ts"] == "2026-03-02T10:00:00+08:00"
    assert body["by_type"] == {"message": 3, "session_started": 1}
    assert [set(day) for day in body["days"]] == [{"date", "count", "bytes", "by_type"}] * 2
    first_day, second_day = body["days"]
    assert (first_day["date"], first_day["count"], first_day["by_type"]) == (
        "2026-03-01", 3, {"message": 2, "session_started": 1})
    assert (second_day["date"], second_day["count"], second_day["by_type"]) == (
        "2026-03-02", 1, {"message": 1})
    assert first_day["bytes"] > 0 and second_day["bytes"] > 0
    assert body["total_bytes"] == first_day["bytes"] + second_day["bytes"]


def test_events_are_append_only(store):
    event = _user("ses_append_only", "不可改")
    asyncio.run(store.append(event))

    with pytest.raises(Exception, match="events_append_only"):
        _rows(store, f"UPDATE events SET type = 'changed' WHERE event_id = '{event.event_id}'")
    with pytest.raises(Exception, match="events_append_only"):
        _rows(store, f"DELETE FROM events WHERE event_id = '{event.event_id}'")


def test_put_nowait_marks_outbox_delivered(store):
    event = _user("ses_put_nowait", "正常投递")
    asyncio.run(store.append(event))
    queue = OutboxQueue(store)

    queue.put_nowait(event)

    assert queue.qsize() == 1
    assert _rows(store, "SELECT COUNT(*) FROM event_outbox WHERE delivered_at IS NULL") == [(0,)]


def test_append_many_writes_batch_in_one_chain_and_rolls_back_duplicates(store):
    events = [
        new_event(
            "knowledge_document_removed", None, library_id="lib_a",
            doc_id=f"d{index}", reason="library_deleted")
        for index in range(3)
    ]
    asyncio.run(store.append_many(events))

    rows = _rows(
        store,
        "SELECT content_hash, prev_hash, payload->>'doc_id' FROM events ORDER BY seq")
    assert [row[2] for row in rows] == ["d0", "d1", "d2"]
    assert rows[0][1] is None
    assert rows[1][1] == rows[0][0]
    assert rows[2][1] == rows[1][0]

    # 批内任一条重复（同一 event 对象）→ 整批回滚，表里不多出行
    duplicate_batch = [
        new_event("knowledge_document_removed", None, library_id="lib_a",
                  doc_id="d9", reason="library_deleted"),
        events[0],
    ]
    with pytest.raises(DuplicateEventError):
        asyncio.run(store.append_many(duplicate_batch))
    count = _rows(store, "SELECT count(*) FROM events")[0][0]
    assert count == 3
