"""历史 channel="terminal" 事件的读取与内核处理回归保护。

终端对话模式已移除，但历史事件里可能仍保留 channel="terminal"：
读取面（GET /history）与内核处理面（无缺省 renderer、空注册表）都必须正常兼容。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.events import Event, new_event
from src.kernel.kernel import Kernel
from tests._memory_event_store import MemoryEventStore


def test_history_reads_events_with_legacy_terminal_channel(tmp_path):
    event = Event(
        event_id="evt_terminal",
        ts="2026-12-18T09:00:00+08:00",
        version=1,
        type="message",
        session_id="ses_legacy",
        payload={"role": "user", "content": "旧终端消息", "channel": "terminal"},
        content_hash="",
        prev_hash=None,
    )
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path)
    adapter._global_timeline_messages = lambda: [event]  # type: ignore[method-assign]
    client = TestClient(adapter.app)

    response = client.get("/history?limit=10")

    assert response.status_code == 200, response.text
    messages = response.json()["messages"]
    assert [item["event_id"] for item in messages] == ["evt_terminal"]
    assert messages[0]["channel"] == "terminal"
    assert messages[0]["content"] == "旧终端消息"


class _Builder:
    def build(self, session, event, with_current=True):
        return SimpleNamespace(
            system="system",
            history=list(session.messages),
            injected=[],
            tools=[],
            current=event if with_current else None,
            current_parts=None,
        )


class _LLM:
    model = "fake-chat"

    async def chat(self, _ctx):
        yield SimpleNamespace(delta="历史终端回复", call=None)


def test_kernel_processes_legacy_terminal_message_without_renderer(tmp_path):
    """无缺省 renderer、注册表为空：terminal 渠道消息轮正常产出回复且不崩溃/不落回执。"""

    async def scenario():
        writer = MemoryEventStore(tmp_path)
        kernel = Kernel(writer, asyncio.Queue(), _LLM(), _Builder(), renderer=None)
        event = new_event(
            "message", "ses_legacy", role="user", content="旧终端输入",
            channel="terminal",
        )
        chunks = [chunk async for chunk in kernel.handle_message(event)]
        return chunks, list(writer.iter_events())

    chunks, events = asyncio.run(scenario())

    assert "".join(getattr(chunk, "delta", "") or "" for chunk in chunks) == "历史终端回复"
    assert any(event.type == "message" and event.payload.get("channel") == "terminal"
               for event in events)
    assert all(event.type != "delivery" for event in events)
