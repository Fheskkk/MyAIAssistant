"""截屏下发目标选择：按 WS 握手的截屏能力声明选唯一壳，忽略非壳/不支持截屏连接。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

from src.adapters.web import _capture
from src.adapters.web import StreamHub


class _FakeWS:
    def __init__(self, dispatcher_holder=None) -> None:
        self.sent: list[dict] = []
        self._holder = dispatcher_holder

    async def send_text(self, frame: str) -> None:
        ctl = json.loads(frame)
        self.sent.append(ctl)
        dispatcher = self._holder[0] if self._holder else None
        if dispatcher is not None:
            dispatcher.handle_frame(None, {
                "type": "capture_error",
                "request_id": ctl["request_id"],
                "kind": "capture_failed",
            })


@asynccontextmanager
async def _no_lock():
    yield


def _dispatcher(hub: StreamHub) -> _capture.CaptureDispatcher:
    return _capture.CaptureDispatcher(hub, lambda: _no_lock())


def test_capture_declaration_reads_query_and_headers():
    def ws(query=None, headers=None):
        return SimpleNamespace(query_params=query or {}, headers=headers or {})

    assert _capture.capture_declaration(ws({"capture": "1"}))[0] is True
    assert _capture.capture_declaration(ws({"client_kind": "pc"}))[0] is True
    assert _capture.capture_declaration(ws(headers={"X-Client-Capture": "1"}))[0] is True
    assert _capture.capture_declaration(ws({"client_kind": "android"}))[0] is False
    assert _capture.capture_declaration(ws({"client_kind": "pc-overlay"}))[0] is False
    assert _capture.capture_declaration(ws({"capture": "0"}))[0] is False
    assert _capture.capture_declaration(ws(headers={"x-client-platform": "android"}))[0] is False
    assert _capture.capture_declaration(ws())[0] is None


def test_capture_targets_only_declared_shell_ignoring_android_and_overlay():
    async def scenario():
        hub = StreamHub()
        main_ws = _FakeWS()
        android_ws = _FakeWS()
        overlay_ws = _FakeWS()
        hub.register(main_ws, capture=True, client_kind="pc")
        hub.register(android_ws, capture=False, client_kind="android")
        hub.register(overlay_ws, capture=False, client_kind="pc-overlay")
        dispatcher = _dispatcher(hub)
        holder = [dispatcher]
        main_ws._holder = holder
        android_ws._holder = holder
        overlay_ws._holder = holder

        outcome = await dispatcher.request()

        assert outcome.status == _capture.STATUS_ERROR  # 假主壳回了 capture_error，但请求确实下发到它
        assert len(main_ws.sent) == 1
        assert android_ws.sent == []
        assert overlay_ws.sent == []

    asyncio.run(scenario())


def test_capture_targets_unique_shell_with_unknown_legacy_connection():
    async def scenario():
        hub = StreamHub()
        main_ws = _FakeWS()
        android_ws = _FakeWS()
        hub.register(main_ws, capture=True, client_kind="pc")
        hub.register(android_ws, capture=False, client_kind="android")
        dispatcher = _dispatcher(hub)
        holder = [dispatcher]
        main_ws._holder = holder

        outcome = await dispatcher.request()

        assert outcome.status != _capture.STATUS_MULTI_SHELL
        assert len(main_ws.sent) == 1

    asyncio.run(scenario())


def test_capture_multi_shell_only_for_multiple_capable_connections():
    async def scenario():
        hub = StreamHub()
        first = _FakeWS()
        second = _FakeWS()
        hub.register(first, capture=True, client_kind="pc")
        hub.register(second, capture=True, client_kind="pc")
        dispatcher = _dispatcher(hub)

        outcome = await dispatcher.request()

        assert outcome.status == _capture.STATUS_MULTI_SHELL
        assert first.sent == [] and second.sent == []

    asyncio.run(scenario())


def test_capture_offline_when_only_unsupported_clients_online():
    async def scenario():
        hub = StreamHub()
        hub.register(_FakeWS(), capture=False, client_kind="android")
        hub.register(_FakeWS(), capture=False, client_kind="pc-overlay")
        dispatcher = _dispatcher(hub)

        outcome = await dispatcher.request()

        assert outcome.status == _capture.STATUS_OFFLINE

    asyncio.run(scenario())


def test_capture_legacy_single_unknown_connection_still_works():
    async def scenario():
        hub = StreamHub()
        legacy = _FakeWS()
        hub.register(legacy)  # 未声明能力的旧客户端/测试替身
        dispatcher = _dispatcher(hub)
        legacy._holder = [dispatcher]

        outcome = await dispatcher.request()

        assert len(legacy.sent) == 1
        assert outcome.status == _capture.STATUS_ERROR

    asyncio.run(scenario())