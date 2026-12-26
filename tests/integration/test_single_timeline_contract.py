"""单时间线横切契约：媒体上传、后台任务、旧会话接口退场与全局语音上行互斥。

只用 tmp_path 合成数据；不依赖 PostgreSQL、网络或真实模型。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.adapters.web import WebAdapter, ws_contract
from src.common.timeline import TIMELINE_SESSION_ID
from src.kernel.background_tasks import BackgroundTaskService, InMemoryTaskStore
from src.storage.assets import AssetStore
from tests._memory_event_store import MemoryEventStore


class FakeASR:
    provider = "fake-asr"
    model = "fake-asr-model"

    def transcribe(self, _audio: bytes, *, format: str) -> str:
        del format
        return "你好"


class FakeVision:
    provider = "fake-vision"
    model = "fake-vision-model"

    def transcribe(self, _image: bytes, *, mime: str, prompt: str = "") -> str:
        del mime, prompt
        return "一张图片"


def _adapter(tmp_path) -> tuple[WebAdapter, asyncio.Queue]:
    root = tmp_path / "data"
    root.mkdir(exist_ok=True)
    queue: asyncio.Queue = asyncio.Queue()
    adapter = WebAdapter(
        MemoryEventStore(root),
        queue,
        assets_root=tmp_path,
        asset_store=AssetStore(tmp_path / "assets"),
        asr_client=FakeASR(),
        vision_client=FakeVision(),
    )
    return adapter, queue


def test_audio_and_image_uploads_write_timeline_source_marker_without_session_id(tmp_path):
    adapter, queue = _adapter(tmp_path)
    client = TestClient(adapter.app)

    audio = client.post(
        "/audio",
        files={"file": ("voice.wav", b"RIFF....WAVE", "audio/wav")},
        data={"session_id": "ignored-legacy-audio"},
    )
    assert audio.status_code == 200, audio.text
    audio_body = audio.json()
    assert "session_id" not in audio_body
    assert audio_body["content"] == "你好"
    assert audio_body["transcribed"] is True
    assert audio_body["asset_id"].startswith("ast_")

    image = client.post(
        "/images",
        files={"file": ("photo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png")},
        data={"session_id": "ignored-legacy-image"},
    )
    assert image.status_code == 200, image.text
    image_body = image.json()
    assert "session_id" not in image_body
    assert image_body["asset_id"].startswith("ast_")
    assert image_body["transcribed"] is True

    events = [event for event in adapter._storage.iter_events() if event.type == "message"]
    assert len(events) == 2
    assert {event.session_id for event in events} == {TIMELINE_SESSION_ID}
    assert events[0].payload["assets"] == [audio_body["asset_id"]]
    assert events[1].payload["assets"] == [image_body["asset_id"]]
    assert events[1].payload["asset_kind"] == "image"
    assert queue.qsize() == 2


def test_tasks_and_chat_contracts_no_longer_carry_session_identity(tmp_path):
    adapter, queue = _adapter(tmp_path)
    adapter.task_service = BackgroundTaskService(InMemoryTaskStore(), None)
    client = TestClient(adapter.app)

    chat = client.post("/chat", json={"text": "你好", "client_message_id": "cmid-1"})
    assert chat.status_code == 202
    chat_body = chat.json()
    assert "session_id" not in chat_body
    assert chat_body["turn_ref"].startswith("evt_")
    assert queue.qsize() == 1

    created = client.post("/tasks", json={"instruction": "整理资料", "title": "整理"})
    assert created.status_code == 202
    assert "session_id" not in created.json()
    task_id = created.json()["task_id"]
    listed = client.get("/tasks")
    assert listed.status_code == 200
    assert [task["task_id"] for task in listed.json()["tasks"]] == [task_id]
    assert "session_id" not in listed.json()["tasks"][0]

    # /tasks 的旧 session_id（query/body）统一明确 400 deprecated_parameter
    for bad in (
        client.get("/tasks", params={"session_id": "ses_old"}),
        client.post("/tasks", json={"instruction": "整理", "session_id": "ses_old"}),
        client.post("/tasks", params={"session_id": "ses_old"}, json={"instruction": "整理"}),
    ):
        assert bad.status_code == 400, bad.text
        assert bad.json()["error"] == "deprecated_parameter"


def test_removed_session_routes_are_not_found(tmp_path):
    adapter, _queue = _adapter(tmp_path)
    client = TestClient(adapter.app)

    assert client.post("/session").status_code == 404
    assert client.get("/history/ses_old").status_code == 404
    assert client.get("/sessions").status_code == 404
    assert client.delete("/sessions/ses_old").status_code == 404
    assert client.post("/knowledge/files/kb_1/promote").status_code == 404


def test_audio_uplink_is_globally_exclusive_and_second_connection_closes_1008(tmp_path):
    adapter, _queue = _adapter(tmp_path)
    client = TestClient(adapter.app)

    with client.websocket_connect("/stream/audio") as _first:
        with client.websocket_connect("/stream/audio") as second:
            with pytest.raises(WebSocketDisconnect) as exc:
                second.receive_text()
        assert exc.value.code == ws_contract.WS_CLOSE_POLICY == 1008
    # 第一条连接断开后名额释放，可以重新建立上行
    with client.websocket_connect("/stream/audio") as _third:
        pass


def _recv_close(ws) -> WebSocketDisconnect:
    with pytest.raises(WebSocketDisconnect) as exc:
        while True:
            ws.receive_text()
    return exc.value


def _send_one_utterance(ws) -> None:
    # 每帧 100ms（≤120ms 上限），发 3 帧共 300ms
    frame = b"MAAS" + (16000).to_bytes(4, "little") + b"\x01\x00" * 1600
    for _ in range(3):
        ws.send_bytes(frame)
    ws.send_text(json.dumps({"type": "end", "reason": "manual"}))


def test_audio_uplink_close_reasons_name_exact_unavailable_cause(tmp_path):
    """客户端靠关闭 reason 分清：没绑识别模型 / 密钥没设 / 存储未就绪 / 另一处正在收音。"""
    adapter, _queue = _adapter(tmp_path)
    client = TestClient(adapter.app)

    adapter._asr_client = None
    with client.websocket_connect("/stream/audio") as ws:
        exc = _recv_close(ws)
    assert exc.code == 1013 and exc.reason == "asr_not_configured", (
        f"未绑定识别模型应给 1013/asr_not_configured，实得 {exc.code}/{exc.reason!r}"
    )

    adapter._asr_unavailable_code = "asr_key_missing"
    with client.websocket_connect("/stream/audio") as ws:
        exc = _recv_close(ws)
    assert exc.code == 1013 and exc.reason == "asr_key_missing"

    adapter._asr_client = FakeASR()
    adapter._asset_store = None
    with client.websocket_connect("/stream/audio") as ws:
        exc = _recv_close(ws)
    assert exc.code == 1013 and exc.reason == "asset_store_missing"

    adapter2, _q2 = _adapter(tmp_path)
    adapter2._uplink_active = True
    with TestClient(adapter2.app).websocket_connect("/stream/audio") as ws:
        exc = _recv_close(ws)
    assert exc.code == 1008 and exc.reason == ws_contract.CLOSE_REASON_UPLINK_BUSY == "uplink_busy"


def test_real_ws_discard_mode_drops_failed_recording_and_skips_ai(tmp_path):
    """走真实 /stream/audio：带 on_asr_failure=discard 时识别 401 失败——磁盘无 WAV、队列无消息、收到原因。"""

    class _RejectingASR:
        provider = "deepseek"
        model = "asr"

        def transcribe(self, _audio, *, format):
            err = RuntimeError("upstream rejected")
            err.status = 401
            err.diagnostic = "Authentication Fails (bad api key)"
            raise err

    adapter, queue = _adapter(tmp_path)
    adapter._asr_client = _RejectingASR()
    client = TestClient(adapter.app)

    with client.websocket_connect("/stream/audio?on_asr_failure=discard") as ws:
        _send_one_utterance(ws)
        notice = json.loads(ws.receive_text())
        assert notice["type"] == "speech_notice" and notice["kind"] == "asr"
        assert notice["code"] == "asr_auth_failed", f"应告知密钥被拒，实得 {notice}"
        exc = _recv_close(ws)
        assert exc.code == 1000 and exc.reason == "asr_auth_failed"

    asset_files = [p for p in (tmp_path / "assets").rglob("*") if p.is_file()]
    assert asset_files == [], f"失败的录音文件不应写入磁盘，实际残留 {asset_files}"
    assert queue.empty(), "识别失败不应触发 AI 回复队列"


def test_real_ws_legacy_mode_still_delivers_placeholder_to_ai(tmp_path):
    """不带新参数的旧客户端走原逻辑：识别失败后仍落 (语音) 并进入回复队列。"""

    class _FailingASR:
        provider = "fake-asr"
        model = "m"

        def transcribe(self, _audio, *, format):
            raise RuntimeError("synthetic asr down")

    adapter, queue = _adapter(tmp_path)
    adapter._asr_client = _FailingASR()
    client = TestClient(adapter.app)

    with client.websocket_connect("/stream/audio") as ws:
        _send_one_utterance(ws)
        exc = _recv_close(ws)
        assert exc.code == 1000, f"旧模式应正常关闭，实得 {exc.code}"

    assert queue.qsize() == 1, "旧客户端不带新参数时必须保持原有占位入队行为"