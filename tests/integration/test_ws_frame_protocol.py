"""WS 帧契约的行为面：流式、工具、确认、重连、畸形帧与关闭码。

契约见 .agent/docs/notes/design/ws-protocol.md；每个出站帧都用 ws_contract.frame_spec_errors
校验，防止字段漂移。只用 tmp_path 合成数据；不联网、不依赖 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.adapters.web import WebAdapter, ws_contract
from src.kernel.guardrails import ConfirmFlow
from src.storage.assets import AssetStore
from tests._memory_event_store import MemoryEventStore

SID = "ses_frames"


class FakeWS:
    """最小 WS 鸭子面：记录下行文本/二进制帧。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.binary: list[bytes] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def send_bytes(self, data: bytes) -> None:
        self.binary.append(bytes(data))


def _adapter(tmp_path: Path, **kwargs) -> WebAdapter:
    root = tmp_path / "data"
    root.mkdir(exist_ok=True)
    return WebAdapter(MemoryEventStore(root), asyncio.Queue(),
                      asset_store=AssetStore(tmp_path / "assets"), **kwargs)


def _chunk(delta: str = "", **extra) -> SimpleNamespace:
    base = {"delta": delta, "call": None, "citations": None}
    base.update(extra)
    return SimpleNamespace(**base)


def _assert_conforms(frames: list[dict]) -> None:
    for frame in frames:
        assert ws_contract.frame_spec_errors(frame) == [], frame


def test_streaming_turn_emits_chunks_then_done(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws)

    async def scenario():
        await adapter.render(_chunk("你"), SID)
        await adapter.render(_chunk("好"), SID)
        return await adapter.flush(SID)

    assert asyncio.run(scenario()) is None
    assert [frame["type"] for frame in ws.sent] == ["chunk", "chunk", "done"]
    assert [frame.get("delta") for frame in ws.sent[:2]] == ["你", "好"]
    assert ws.sent[-1] == {"type": "done"}
    _assert_conforms(ws.sent)


def test_tool_result_is_emitted_before_done(tmp_path, monkeypatch):
    adapter = _adapter(tmp_path)
    monkeypatch.setattr(adapter, "_tool_result_assets",
                        lambda call_ids: {"call_1": ["ast_" + "0" * 32]})
    ws = FakeWS()
    adapter.hub.register(ws)
    call = SimpleNamespace(call_id="call_1", tool_name="generate_image")

    async def scenario():
        await adapter.render(_chunk("", call=call), SID)
        await adapter.flush(SID)

    asyncio.run(scenario())

    assert [frame["type"] for frame in ws.sent] == ["tool_result", "done"]
    assert ws.sent[0]["call_id"] == "call_1"
    assert ws.sent[0]["assets"] == ["ast_" + "0" * 32]
    _assert_conforms(ws.sent)


def test_citations_and_emotion_precede_done(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws)
    adapter._pending_emotion[SID] = "happy"
    citations = [{"filename": "论文.pdf", "location": "第 3 页"}]

    async def scenario():
        await adapter.render(_chunk("答案", citations=citations), SID)
        await adapter.flush(SID)

    asyncio.run(scenario())

    assert [frame["type"] for frame in ws.sent] == [
        "chunk", "citations", "emotion", "done",
    ]
    _assert_conforms(ws.sent)


def test_auxiliary_frames_conform_to_contract(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws)
    event = SimpleNamespace(event_id="evt_1", ts="2026-12-20T19:20:00+08:00",
                            payload={"content": "你好", "channel": "web"})
    command = SimpleNamespace(payload={
        "name": "ingest-status", "result_summary": "摄取状态：…", "args": {},
    })

    async def scenario():
        await adapter._emit_asr_partial(SID, "你")
        await adapter._emit_user_message(SID, event, "ast_" + "1" * 32)
        await adapter._emit_asr_discarded(SID)
        await adapter._emit_command_frame(command)
        await adapter._on_run_state(SID, "evt_1", "completed")

    asyncio.run(scenario())

    assert [frame["type"] for frame in ws.sent] == [
        "asr_partial", "user_message", "asr_discarded", "command", "run_state",
    ]
    _assert_conforms(ws.sent)


# ---------------------------------------------------------------- 确认流


def _flow(executed: list, *, timeout: float = 300.0, failing: bool = False) -> ConfirmFlow:
    def executor(proposal):
        if failing:
            raise RuntimeError("executor boom")
        executed.append(proposal)
        return "ok"

    return ConfirmFlow(
        executors={"dangerous_op": executor},
        timeout=timeout,
    )


def _propose(flow: ConfirmFlow, session_id: str = SID,
             scene: str = "dangerous_op") -> str:
    async def scenario():
        return await flow.propose(scene, {"session_id": session_id,
                                          "kind": "intention_created"})

    return asyncio.run(scenario())


def _confirm_payload(proposal_id: str, accepted: bool = True) -> dict:
    return {
        "interactive_action": {
            "action_id": "act_1",
            "payload": {"value": {"proposal_id": proposal_id,
                                  "accepted": accepted}},
        },
    }


def test_confirm_success_updates_ws_and_http(tmp_path):
    executed: list = []
    flow = _flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    ws = FakeWS()
    adapter.hub.register(ws)
    client = TestClient(adapter.app)

    pid = _propose(flow)
    request_frame = ws.sent[-1]
    assert request_frame["type"] == "confirm_request"
    assert request_frame["id"] == request_frame["proposal_id"] == pid

    response = client.post("/chat", json=_confirm_payload(pid))

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["consumed"] is True
    assert body["confirm"]["proposal_id"] == pid
    assert body["confirm"]["status"] == "executed"
    assert body["confirm"]["message"] == "已确认并执行。"
    result = ws.sent[-1]
    assert result["type"] == "confirm_result"
    assert result["status"] == "executed"
    assert len(executed) == 1
    _assert_conforms(ws.sent)


def test_confirm_reject_reports_rejected(tmp_path):
    executed: list = []
    flow = _flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    ws = FakeWS()
    adapter.hub.register(ws)
    client = TestClient(adapter.app)

    pid = _propose(flow)
    response = client.post("/chat", json=_confirm_payload(pid, accepted=False))

    assert response.status_code == 202
    assert response.json()["confirm"]["status"] == "rejected"
    assert executed == []
    assert ws.sent[-1]["status"] == "rejected"
    _assert_conforms(ws.sent)


def test_confirm_expired_is_reported_not_silent(tmp_path):
    executed: list = []
    flow = _flow(executed, timeout=0.05)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    ws = FakeWS()
    adapter.hub.register(ws)
    client = TestClient(adapter.app)

    pid = _propose(flow)
    time.sleep(0.12)   # 越过确认窗口（惰性超时判定）
    response = client.post("/chat", json=_confirm_payload(pid))

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["consumed"] is True
    assert body["confirm"]["status"] == "expired"
    assert "未执行" in body["confirm"]["message"]
    assert executed == []
    assert [f["status"] for f in ws.sent if f["type"] == "confirm_result"] == ["expired"]
    _assert_conforms(ws.sent)


def test_confirm_failed_execution_returns_202_with_failed_status(tmp_path):
    executed: list = []
    flow = _flow(executed, failing=True)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    ws = FakeWS()
    adapter.hub.register(ws)
    client = TestClient(adapter.app)

    pid = _propose(flow)
    response = client.post("/chat", json=_confirm_payload(pid))

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["consumed"] is True
    assert body["confirm"]["status"] == "failed"
    statuses = [f["status"] for f in ws.sent if f["type"] == "confirm_result"]
    assert statuses == ["failed"]
    _assert_conforms(ws.sent)


def test_duplicate_confirm_replays_terminal_without_second_execution(tmp_path):
    executed: list = []
    flow = _flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    ws = FakeWS()
    adapter.hub.register(ws)
    client = TestClient(adapter.app)

    pid = _propose(flow)
    first = client.post("/chat", json=_confirm_payload(pid))
    again = client.post("/chat", json=_confirm_payload(pid))

    assert first.json()["confirm"]["status"] == "executed"
    assert again.status_code == 202
    assert again.json()["consumed"] is True
    assert again.json()["confirm"]["status"] == "executed"
    assert len(executed) == 1
    statuses = [f["status"] for f in ws.sent if f["type"] == "confirm_result"]
    assert statuses == ["executed", "executed"]   # 跃迁帧 + 无跃迁补发帧
    _assert_conforms(ws.sent)


def test_unknown_proposal_is_answered_with_unknown_status(tmp_path):
    executed: list = []
    adapter = _adapter(tmp_path, confirm_flow=_flow(executed))
    ws = FakeWS()
    adapter.hub.register(ws)
    client = TestClient(adapter.app)

    response = client.post("/chat", json=_confirm_payload("prop_missing"))

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["consumed"] is True
    assert body["confirm"]["status"] == "unknown"
    assert "未执行" in body["confirm"]["message"]
    assert adapter._queue.qsize() == 0
    result = ws.sent[-1]
    assert result["type"] == "confirm_result"
    assert result["status"] == "unknown"
    _assert_conforms(ws.sent)


# ---------------------------------------------------------------- 重连与缓冲


def test_first_connect_buffer_replays_then_live_frames_follow(tmp_path):
    adapter = _adapter(tmp_path)

    async def scenario():
        # 从未注册过：文本帧进首连前有界缓冲
        await adapter.render(_chunk("早"), SID)
        ws = FakeWS()
        adapter.hub.register(ws)
        await adapter._replay_buffer(SID, ws)
        await adapter.render(_chunk("晚"), SID)
        return ws

    ws = asyncio.run(scenario())

    assert [frame.get("delta") for frame in ws.sent] == ["早", "晚"]
    _assert_conforms(ws.sent)


def test_seen_session_does_not_replay_after_reconnect(tmp_path):
    adapter = _adapter(tmp_path)
    first = FakeWS()
    adapter.hub.register(first)

    async def scenario():
        await adapter.render(_chunk("一"), SID)
        adapter.hub.unregister(first)
        # 曾连过：断连期间帧直接丢弃，不进缓冲
        await adapter.render(_chunk("丢"), SID)
        second = FakeWS()
        adapter.hub.register(second)
        await adapter._replay_buffer(SID, second)
        await adapter.render(_chunk("二"), SID)
        return first, second

    first, second = asyncio.run(scenario())

    assert [frame.get("delta") for frame in first.sent] == ["一"]
    assert [frame.get("delta") for frame in second.sent] == ["二"]   # 无回放
    assert adapter.hub.count() == 1


# ---------------------------------------------------------------- 畸形/未知帧


def test_downlink_unknown_and_malformed_text_kept_open_until_binary(tmp_path):
    adapter = _adapter(tmp_path)
    adapter.api_token = "secret-token"
    client = TestClient(adapter.app)

    with client.websocket_connect("/stream?token=secret-token") as ws:
        ws.send_text("not json at all")
        ws.send_text(json.dumps({"type": "totally_unknown"}))
        ws.send_text(json.dumps({"type": 123}))
        # 以上都应被忽略且保持连接；二进制帧是协议违规 → 1003
        ws.send_bytes(b"\x00\x01")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()

    assert exc.value.code == ws_contract.WS_CLOSE_UNSUPPORTED


class FakeUplinkWS:
    """上行鸭子面：按序返回消息，随后保持接收直到被服务端关闭。"""

    def __init__(self, messages: list[dict]) -> None:
        self.closed: list[int] = []
        self.messages = list(messages)

    async def receive(self):
        if self.messages:
            return self.messages.pop(0)
        await asyncio.Event().wait()

    async def send_text(self, text: str) -> None:
        return None

    async def send_bytes(self, data: bytes) -> None:
        return None

    async def close(self, code: int = 1000) -> None:
        self.closed.append(code)


def _uplink_adapter(tmp_path: Path) -> WebAdapter:
    class FakeASR:
        def transcribe(self, audio: bytes, *, format: str) -> str:
            return "不应落账"

    adapter = WebAdapter(
        MemoryEventStore(tmp_path / "data"), asyncio.Queue(),
        asr_client=FakeASR(), asset_store=AssetStore(tmp_path / "assets"),
        asr_params=SimpleNamespace(stream=False, min_audio_ms=100),
    )
    return adapter


def test_audio_uplink_unknown_text_frame_closes_1003(tmp_path):
    adapter = _uplink_adapter(tmp_path)
    ws = FakeUplinkWS([
        {"type": "websocket.receive", "text": json.dumps({"type": "bogus"})},
    ])

    assert asyncio.run(adapter._run_uplink(ws, SID)) is False
    assert ws.closed == [ws_contract.WS_CLOSE_UNSUPPORTED]


def test_audio_uplink_malformed_text_frame_closes_1003(tmp_path):
    adapter = _uplink_adapter(tmp_path)
    ws = FakeUplinkWS([
        {"type": "websocket.receive", "text": "not json"},
    ])

    assert asyncio.run(adapter._run_uplink(ws, SID)) is False
    assert ws.closed == [ws_contract.WS_CLOSE_UNSUPPORTED]


# ---------------------------------------------------------------- 形象动作帧


def test_avatar_action_frame_only_goes_to_overlay_connections(tmp_path):
    """AI 的形象指令只送到显示形象的悬浮小窗，主窗与手机收不到也不算送达。"""
    adapter = _adapter(tmp_path)
    overlay_first, overlay_second = FakeWS(), FakeWS()
    main_pc, android, undeclared = FakeWS(), FakeWS(), FakeWS()
    adapter.hub.register(overlay_first, client_kind="pc-overlay")
    adapter.hub.register(overlay_second, client_kind="pc-overlay")
    adapter.hub.register(main_pc, client_kind="pc")
    adapter.hub.register(android, client_kind="android")
    adapter.hub.register(undeclared)

    delivered = asyncio.run(adapter.publish_avatar_action(
        SID, avatar_id="hiyori", action="expression_on",
        capability_id="exp:微笑", fade_ms=300,
    ))

    assert delivered is True
    for ws in (overlay_first, overlay_second):
        assert [frame["type"] for frame in ws.sent] == ["avatar_action"]
        frame = ws.sent[0]
        assert frame["session_id"] == SID
        assert frame["avatar_id"] == "hiyori"
        assert frame["action"] == "expression_on"
        assert frame["capability_id"] == "exp:微笑"
        assert frame["fade_ms"] == 300
        assert frame["request_id"].startswith("ava_")
        assert "file" not in frame and "model_url" not in frame
        _assert_conforms(ws.sent)
    # 多条悬浮窗连接收到同一指令时 request_id 一致，接收窗口据此去重
    assert overlay_first.sent[0]["request_id"] == overlay_second.sent[0]["request_id"]
    assert main_pc.sent == []
    assert android.sent == []
    assert undeclared.sent == []


def test_avatar_clear_frame_has_no_capability_id(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws, client_kind="pc-overlay")

    asyncio.run(adapter.publish_avatar_action(
        SID, avatar_id="hiyori", action="clear_expressions"))

    assert "capability_id" not in ws.sent[0]
    _assert_conforms(ws.sent)


def test_avatar_action_without_overlay_connection_reports_false(tmp_path):
    """没有悬浮小窗在线（哪怕主窗或手机在线）时如实报未送达，不假报已下发。"""
    adapter = _adapter(tmp_path)

    assert asyncio.run(adapter.publish_avatar_action(
        SID, avatar_id="hiyori", action="clear_expressions")) is False

    main_pc, android = FakeWS(), FakeWS()
    adapter.hub.register(main_pc, client_kind="pc")
    adapter.hub.register(android, client_kind="android")

    assert asyncio.run(adapter.publish_avatar_action(
        SID, avatar_id="hiyori", action="clear_expressions")) is False
    assert main_pc.sent == []
    assert android.sent == []


def test_explicit_avatar_turn_skips_emotion_frame(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws, client_kind="pc-overlay")
    adapter._pending_emotion[SID] = "happy"

    async def scenario():
        await adapter.render(_chunk("好"), SID)
        await adapter.publish_avatar_action(
            SID, avatar_id="hiyori", action="motion", capability_id="motion:Idle:1")
        await adapter.flush(SID)

    asyncio.run(scenario())

    assert [frame["type"] for frame in ws.sent] == ["chunk", "avatar_action", "done"]
    _assert_conforms(ws.sent)


def test_explicit_avatar_turn_does_not_leak_to_next_turn(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws, client_kind="pc-overlay")

    async def scenario():
        await adapter.publish_avatar_action(
            SID, avatar_id="hiyori", action="clear_expressions")
        adapter._pending_emotion[SID] = "calm"
        await adapter.flush(SID)
        adapter._pending_emotion[SID] = "happy"
        await adapter.flush(SID)

    asyncio.run(scenario())

    assert [frame["type"] for frame in ws.sent] == [
        "avatar_action", "done", "emotion", "done",
    ]
    _assert_conforms(ws.sent)


# ---------------------------------------------------------------- 单时间线广播

def test_two_connections_receive_the_same_stream_and_run_state_frames(tmp_path):
    """多设备在线：两条下行连接收到同一段流（chunk/done）与同一 run_state 广播。"""
    adapter = _adapter(tmp_path)
    first, second = FakeWS(), FakeWS()
    adapter.hub.register(first)
    adapter.hub.register(second)

    async def scenario():
        await adapter.render(_chunk("你"), "timeline")
        await adapter.render(_chunk("好"), "timeline")
        await adapter.flush("timeline")
        await adapter._on_run_state("timeline", "evt_turn", "completed")

    asyncio.run(scenario())

    for ws in (first, second):
        assert [frame["type"] for frame in ws.sent] == [
            "chunk", "chunk", "done", "run_state",
        ]
        assert [frame.get("delta") for frame in ws.sent[:2]] == ["你", "好"]
        _assert_conforms(ws.sent)


def test_confirm_frames_broadcast_to_every_connection(tmp_path):
    """确认请求与终态回执广播给全部连接（任何一端都可点确认，服务端按 proposal_id 幂等）。"""
    executed: list = []
    flow = _flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    first, second = FakeWS(), FakeWS()
    adapter.hub.register(first)
    adapter.hub.register(second)

    async def scenario():
        pid = await flow.propose("dangerous_op", {"kind": "intention_created"})
        await flow.confirm(pid, True)

    asyncio.run(scenario())

    for ws in (first, second):
        assert [frame["type"] for frame in ws.sent] == ["confirm_request", "confirm_result"]
        assert ws.sent[0]["proposal_id"] == ws.sent[1]["proposal_id"]
        assert ws.sent[1]["status"] == "executed"
        _assert_conforms(ws.sent)


def test_only_global_stream_paths_are_registered(tmp_path):
    """旧会话作用域 WS 路径已删除：只注册 /stream 与 /stream/audio。"""
    adapter = _adapter(tmp_path)
    paths = [getattr(route, "path", "") for route in adapter.app.routes]
    assert {path for path in paths if path.startswith("/stream")} == {"/stream", "/stream/audio"}
