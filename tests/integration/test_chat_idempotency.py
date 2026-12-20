"""POST /chat 幂等键（client_message_id）：移动端断线重试不产生重复消息。

只使用 tmp_path 合成数据根；不读真实 data/、不访问网络或外部模型服务。
幂等键查重（按 client_message_id 查同会话已落账的用户消息）与事件存储自身的
event_id 去重是两层，本组用例只验证前者。
"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.projections.conversations import message_view
from tests._memory_event_store import MemoryEventStore


def _build(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    adapter = WebAdapter(MemoryEventStore(root), asyncio.Queue())
    return adapter, adapter._queue


def _history(client: TestClient, session_id: str) -> list[dict]:
    response = client.get(f"/history/{session_id}")
    assert response.status_code == 200
    return response.json()


def test_retry_with_same_client_message_id_writes_single_fact(tmp_path):
    adapter, queue = _build(tmp_path)
    client = TestClient(adapter.app)

    first = client.post("/chat", json={"text": "你好", "client_message_id": "cmid-001"})
    assert first.status_code == 202
    first_body = first.json()
    assert first_body["status"] == "accepted"
    assert "duplicate" not in first_body
    session_id = first_body["session_id"]

    retry = client.post(
        "/chat",
        json={"session_id": session_id, "text": "你好", "client_message_id": "cmid-001"},
    )
    assert retry.status_code == 202
    retry_body = retry.json()
    assert retry_body["duplicate"] is True
    assert retry_body["turn_ref"] == first_body["turn_ref"]

    messages = _history(client, session_id)
    user_messages = [m for m in messages if m["role"] == "user"]
    assert len(user_messages) == 1
    assert user_messages[0]["content"] == "你好"
    assert user_messages[0]["client_message_id"] == "cmid-001"
    # 重复入队同样被抑制：信箱恰一条用户消息
    assert queue.qsize() == 1


def test_different_client_message_id_are_distinct_facts(tmp_path):
    adapter, _queue = _build(tmp_path)
    client = TestClient(adapter.app)

    first = client.post("/chat", json={"text": "同文", "client_message_id": "cmid-001"})
    session_id = first.json()["session_id"]
    second = client.post(
        "/chat",
        json={"session_id": session_id, "text": "同文", "client_message_id": "cmid-002"},
    )
    assert second.status_code == 202
    assert "duplicate" not in second.json()

    user_messages = [
        m for m in _history(client, session_id) if m["role"] == "user"
    ]
    assert [m["client_message_id"] for m in user_messages] == ["cmid-001", "cmid-002"]


def test_same_client_message_id_across_sessions_do_not_collide(tmp_path):
    adapter, _queue = _build(tmp_path)
    client = TestClient(adapter.app)

    first = client.post("/chat", json={"text": "会话一", "client_message_id": "cmid-x"})
    second = client.post("/chat", json={"text": "会话二", "client_message_id": "cmid-x"})
    assert "duplicate" not in second.json()
    assert second.json()["session_id"] != first.json()["session_id"]


def test_without_client_message_id_each_post_is_its_own_message(tmp_path):
    adapter, _queue = _build(tmp_path)
    client = TestClient(adapter.app)

    first = client.post("/chat", json={"text": "重复文本"})
    session_id = first.json()["session_id"]
    second = client.post("/chat", json={"session_id": session_id, "text": "重复文本"})
    assert "duplicate" not in second.json()

    user_messages = [
        m for m in _history(client, session_id) if m["role"] == "user"
    ]
    assert len(user_messages) == 2
    assert all("client_message_id" not in m for m in user_messages)


def test_invalid_client_message_id_rejected(tmp_path):
    adapter, _queue = _build(tmp_path)
    client = TestClient(adapter.app)

    for bad in ("", "   ", "有中文", "a" * 129, "cmid 001", "cmid/001"):
        response = client.post("/chat", json={"text": "x", "client_message_id": bad})
        assert response.status_code == 400, bad
        assert "client_message_id" in response.json()["detail"]


def test_message_view_passes_client_message_id_only_when_present(make_event):
    with_id = make_event(
        "evt_1", "message", "ses_a", "2026-01-02T09:00:00+08:00",
        role="user", content="hi", channel="web", client_message_id="cmid-001",
    )
    without = make_event(
        "evt_2", "message", "ses_a", "2026-01-02T09:01:00+08:00",
        role="user", content="hi", channel="web",
    )
    empty = make_event(
        "evt_3", "message", "ses_a", "2026-01-02T09:02:00+08:00",
        role="user", content="hi", channel="web", client_message_id="",
    )

    assert message_view(with_id)["client_message_id"] == "cmid-001"
    assert "client_message_id" not in message_view(without)
    assert "client_message_id" not in message_view(empty)


def test_message_view_includes_incomplete_only_when_true(make_event):
    """GET /history* 只在 payload.incomplete 为真时
    透传该键，与 client_message_id 同款「零新键」回归口径。"""
    partial = make_event(
        "evt_4", "message", "ses_a", "2026-01-02T09:03:00+08:00",
        role="assistant", content="部分", channel="web", model="m", incomplete=True,
    )
    complete = make_event(
        "evt_5", "message", "ses_a", "2026-01-02T09:04:00+08:00",
        role="assistant", content="完整", channel="web", model="m",
    )
    falsy = make_event(
        "evt_6", "message", "ses_a", "2026-01-02T09:05:00+08:00",
        role="assistant", content="完整", channel="web", model="m", incomplete=False,
    )

    assert message_view(partial)["incomplete"] is True
    assert "incomplete" not in message_view(complete)
    assert "incomplete" not in message_view(falsy)


def test_message_view_includes_execution_failed_only_when_true(make_event):
    """后一轮失败时，已展示文本先按未完成回复落账，紧跟一条 execution_failed 错误提示：
    GET /history* 只在 payload.execution_failed 为真时透传该键（与 incomplete
    同款「零新键」口径），桌面端据此把错误提示放在已声明未完成的回复之后。普通回复、
    用户消息、未完成回复都不带这个键。"""
    notice = make_event(
        "evt_7", "message", "ses_a", "2026-01-02T09:06:00+08:00",
        role="assistant", content="【系统提示】模型调用失败（已重试 1 次），本轮未能回答，请稍后重试。",
        channel="web", model="m", execution_failed=True,
    )
    partial = make_event(
        "evt_8", "message", "ses_a", "2026-01-02T09:05:30+08:00",
        role="assistant", content="部分", channel="web", model="m", incomplete=True,
    )
    complete = make_event(
        "evt_9", "message", "ses_a", "2026-01-02T09:07:00+08:00",
        role="assistant", content="完整", channel="web", model="m",
    )
    user = make_event(
        "evt_10", "message", "ses_a", "2026-01-02T09:08:00+08:00",
        role="user", content="你好", channel="web",
    )
    falsy = make_event(
        "evt_11", "message", "ses_a", "2026-01-02T09:09:00+08:00",
        role="assistant", content="完整", channel="web", model="m", execution_failed=False,
    )

    assert message_view(notice)["execution_failed"] is True
    assert "incomplete" not in message_view(notice)
    for event in (partial, complete, user, falsy):
        assert "execution_failed" not in message_view(event)
    assert message_view(partial)["incomplete"] is True
