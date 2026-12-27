"""STT/TTS 音频持久化与降级（无 Docker 的装配级测试）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from src.adapters.web import WebAdapter
from src.adapters.web import monitor as web_monitor


class FakeAssetStore:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.saved: list[tuple[bytes, str, str]] = []

    def save(self, data: bytes, ext: str, *, source: str = "upload", asset_id=None) -> str:
        if self.fail:
            raise OSError("asset directory not writable")
        ast_id = "ast_" + "a" * 32
        self.saved.append((data, ext, source))
        return ast_id

    def load(self, _asset_id: str):
        return None


class FakeStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.events = []

    async def append(self, event):
        self.events.append(event)


class FakeASR:
    provider = "fake-asr"
    model = "fake-asr-model"

    def transcribe(self, _data, *, format=None):
        return "语音转写结果"


class FakeWorker:
    first_partial_ms = 12.0

    async def finish(self, _timeout):
        return "实时转写结果"

    def abort(self):
        return None


def _adapter(tmp_path: Path, store: FakeAssetStore, **kwargs):
    storage = FakeStorage(tmp_path)
    adapter = WebAdapter(
        storage, asyncio.Queue(), asset_store=store,
        asr_client=FakeASR(), **kwargs,
    )
    return adapter, storage


def test_whole_audio_upload_persists_original_and_reports_metric(tmp_path, monkeypatch):
    calls: list[dict] = []
    # A4 起 /audio 路由在 routers/media.py：补丁点随实现模块走。
    monkeypatch.setattr("src.adapters.web.routers.media.log_speech_call",
                        lambda **fields: calls.append(fields))
    store = FakeAssetStore()
    adapter, storage = _adapter(tmp_path, store)

    from fastapi.testclient import TestClient

    client = TestClient(adapter.app)
    response = client.post(
        "/audio",
        files={"file": ("voice.wav", b"RIFF....WAVE", "audio/wav")},
        data={"session_id": "ses_voice"},
    )

    assert response.status_code == 200
    assert response.json()["asset_id"] == "ast_" + "a" * 32
    assert response.json()["content"] == "语音转写结果"
    assert store.saved == [(b"RIFF....WAVE", "wav", "speech")]
    assert storage.events[-1].payload["assets"] == ["ast_" + "a" * 32]
    assert calls[-1]["kind"] == "asr"
    assert calls[-1]["persist_ok"] is True
    assert calls[-1]["persist_ms"] is not None


def test_audio_upload_asset_write_failure_degrades_to_text_without_asset(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr("src.adapters.web.routers.media.log_speech_call",
                        lambda **fields: calls.append(fields))
    store = FakeAssetStore(fail=True)
    adapter, storage = _adapter(tmp_path, store)

    from fastapi.testclient import TestClient

    response = TestClient(adapter.app).post(
        "/audio",
        files={"file": ("voice.wav", b"RIFF....WAVE", "audio/wav")},
        data={"session_id": "ses_voice_fail"},
    )

    assert response.status_code == 200
    assert response.json()["content"] == "语音转写结果"
    assert "asset_id" not in response.json()
    assert "assets" not in storage.events[-1].payload
    assert calls[-1]["persist_ok"] is False


def test_uplink_final_persists_original_and_drops_empty_audio(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr("src.adapters.web.log_speech_call", lambda **fields: calls.append(fields))
    store = FakeAssetStore()
    adapter, storage = _adapter(tmp_path, store)

    async def scenario():
        dropped = await adapter._finalize_uplink(
            "ses_uplink", FakeASR(), b"", 16000, None, min_audio_ms=50)
        accepted = await adapter._finalize_uplink(
            "ses_uplink", FakeASR(), b"\x00\x00" * 1600, 16000,
            FakeWorker(), min_audio_ms=50)
        return dropped, accepted

    dropped, accepted = asyncio.run(scenario())

    assert dropped is False
    assert accepted is False
    assert len(store.saved) == 1
    assert store.saved[0][2] == "speech"
    assert storage.events[-1].payload["content"] == "实时转写结果"
    assert storage.events[-1].payload["assets"] == ["ast_" + "a" * 32]
    assert any(row.get("persist_ok") is True for row in calls)


def test_tts_sentence_persists_and_failure_skips_audio_frame(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr("src.adapters.web.log_speech_call", lambda **fields: calls.append(fields))
    store = FakeAssetStore()
    adapter, _storage = _adapter(tmp_path, store)

    asyncio.run(adapter._emit_audio_frame("ses_tts", "spk_1", 1, b"mp3-bytes", "mp3"))
    assert store.saved == [(b"mp3-bytes", "mp3", "speech")]
    assert adapter._round_media_assets["ses_tts"][0]["asset_id"] == "ast_" + "a" * 32
    assert calls[-1]["kind"] == "persist"
    assert calls[-1]["persist_ok"] is True

    failing, _ = _adapter(tmp_path / "fail", FakeAssetStore(fail=True))
    asyncio.run(failing._emit_audio_frame("ses_tts", "spk_2", 1, b"mp3-bytes", "mp3"))
    assert failing._round_media_assets.get("ses_tts") is None
    assert calls[-1]["kind"] == "persist"
    assert calls[-1]["persist_ok"] is False


def test_speech_monitor_reports_persistence_metrics_without_text():
    rows = [
        {"kind": "asr", "mode": "whole", "persist_ok": True, "persist_ms": 12.0,
         "first_chunk_ms": 30.0, "ok": True, "content": "不得进入聚合"},
        {"kind": "asr", "mode": "whole", "persist_ok": False, "persist_ms": 20.0,
         "first_chunk_ms": 40.0, "ok": True, "content": "不得进入聚合"},
        {"kind": "persist", "mode": "tts", "persist_ok": True, "persist_ms": 5.0,
         "ok": True, "content": "不得进入聚合"},
    ]

    result = web_monitor.aggregate_speech(rows)

    assert result["persistence"] == {
        "count": 3, "ok": 2, "failed": 1, "p50_ms": 12.0, "p90_ms": 20.0,
    }
    assert "不得进入聚合" not in str(result)


# ------------------------------------------------- 失败提示准确化（discard 显式模式与关闭原因）


class _UpstreamFailure(Exception):
    def __init__(self, status=None, diagnostic=""):
        super().__init__("synthetic upstream failure")
        self.status = status
        self.diagnostic = diagnostic


class _ScriptedASR:
    provider = "fake-asr"
    model = "fake-asr-model"

    def __init__(self, *, text: str = "", error: Exception | None = None) -> None:
        self.text = text
        self.error = error

    def transcribe(self, _data, *, format=None):
        if self.error is not None:
            raise self.error
        return self.text


class _RecordingUplinkWS:
    """记录 close 的 code 与 reason、以及服务端发给本连接文本帧的上行假连接。"""

    def __init__(self, messages: list[dict]) -> None:
        self._messages = list(messages)
        self.sent: list[dict] = []
        self.close_code: int | None = None
        self.close_reason: str | None = None

    async def receive(self):
        if self._messages:
            return self._messages.pop(0)
        await asyncio.Event().wait()

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_code = code
        self.close_reason = reason


def _uplink_messages() -> list[dict]:
    # 每帧 1600 采样 = 100ms（不超过 max_frame_ms=120），三帧共 300ms
    frame = b"MAAS" + (16000).to_bytes(4, "little") + b"\x01\x00" * 1600
    return [
        *({"type": "websocket.receive", "bytes": frame} for _ in range(3)),
        {"type": "websocket.receive", "text": json.dumps({"type": "end", "reason": "manual"})},
    ]


def _asr_adapter(tmp_path: Path, asr, store: FakeAssetStore):
    storage = FakeStorage(tmp_path)
    queue = asyncio.Queue()
    adapter = WebAdapter(
        storage, queue, asset_store=store, asr_client=asr,
        asr_params=SimpleNamespace(stream=False, min_audio_ms=100, max_frame_ms=120),
    )
    return adapter, queue, storage


def test_discard_uplink_failure_drops_recording_and_tells_speaker_why(tmp_path):
    """开启新模式的客户端：识别 401 失败时不留录音文件、不塞 (语音)、不叫 AI，且收到真实原因。"""
    store = FakeAssetStore()
    asr = _ScriptedASR(error=_UpstreamFailure(status=401, diagnostic="invalid api key"))
    adapter, queue, storage = _asr_adapter(tmp_path, asr, store)
    ws = _RecordingUplinkWS(_uplink_messages())

    asyncio.run(adapter._run_uplink(ws, "timeline", discard_asr_failure=True))

    assert store.saved == [], "识别失败的录音不应保存到资产库"
    assert storage.events == [], "识别失败不应落 '(语音)' 用户消息事件"
    assert queue.empty(), "识别失败不应把占位文本送进 AI 队列触发无效回复"
    notices = [f for f in ws.sent if f.get("type") == "speech_notice"]
    assert len(notices) == 1, f"说话端应恰好收到一条失败说明，实得 {ws.sent}"
    assert notices[0]["kind"] == "asr" and notices[0]["code"] == "asr_auth_failed"
    assert "API Key" in notices[0]["message"] or "密钥" in notices[0]["message"]
    assert ws.close_code == 1000 and ws.close_reason == "asr_auth_failed"


def test_discard_uplink_empty_is_reported_without_fake_message(tmp_path):
    store = FakeAssetStore()
    adapter, queue, storage = _asr_adapter(tmp_path, _ScriptedASR(text=""), store)
    ws = _RecordingUplinkWS(_uplink_messages())

    asyncio.run(adapter._run_uplink(ws, "timeline", discard_asr_failure=True))

    notices = [f for f in ws.sent if f.get("type") == "speech_notice"]
    assert [n.get("code") for n in notices] == ["asr_empty"]
    assert ws.close_reason == "asr_empty"
    assert store.saved == [] and storage.events == [] and queue.empty()


def _real_deepseek_asr(text: str):
    import httpx

    from src.speech.providers import DeepseekAsrClient

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, json={"request_id": "r", "text": text}))
    return DeepseekAsrClient(
        base_url="https://api.deepseek.com", api_key="synthetic-test-key",
        model="asr", transport=transport)


def test_deepseek_client_empty_uplink_discard_reports_asr_empty(tmp_path):
    """真实 DeepSeek 客户端遇到静音返回空文本时，连续对话收到「没听清」（asr_empty）而不是故障挂断。"""
    store = FakeAssetStore()
    adapter, queue, storage = _asr_adapter(
        tmp_path, _real_deepseek_asr("   "), store)
    ws = _RecordingUplinkWS(_uplink_messages())

    asyncio.run(adapter._run_uplink(ws, "timeline", discard_asr_failure=True))

    notices = [f for f in ws.sent if f.get("type") == "speech_notice"]
    assert [n.get("code") for n in notices] == ["asr_empty"], (
        f"DeepSeek 空转写应按没听清上报，实得 {ws.sent}")
    assert ws.close_code == 1000 and ws.close_reason == "asr_empty"
    assert store.saved == [] and storage.events == [] and queue.empty()


def test_deepseek_client_legacy_auto_empty_silence_not_ingested_as_placeholder(tmp_path):
    """未开 discard 的旧客户端遇 60s 静音自动收尾：按契约保留原件但不落 (语音) 占位、不误触发 AI。"""
    store = FakeAssetStore()
    adapter, queue, storage = _asr_adapter(
        tmp_path, _real_deepseek_asr(""), store)
    msgs = _uplink_messages()
    msgs[-1] = {"type": "websocket.receive", "text": json.dumps({"type": "end", "reason": "auto"})}
    ws = _RecordingUplinkWS(msgs)

    discarded = asyncio.run(adapter._run_uplink(ws, "timeline"))

    assert discarded is True, "自动收尾空转写应标记为已丢弃，让路由补发 asr_discarded"
    assert len(store.saved) == 1, "legacy 默认模式按保全契约保留 WAV 原件"
    assert storage.events == [] and queue.empty(), (
        "静音自动收尾不得落 (语音) 占位消息或触发 AI 回复")


def test_discard_uplink_success_saves_and_ingests_normally(tmp_path):
    store = FakeAssetStore()
    adapter, queue, storage = _asr_adapter(tmp_path, _ScriptedASR(text="今晚吃什么"), store)
    ws = _RecordingUplinkWS(_uplink_messages())

    asyncio.run(adapter._run_uplink(ws, "timeline", discard_asr_failure=True))

    assert len(store.saved) == 1 and store.saved[0][1] == "wav"
    assert storage.events[-1].payload["content"] == "今晚吃什么"
    assert queue.qsize() == 1
    assert [f for f in ws.sent if f.get("type") == "speech_notice"] == []
    assert ws.close_code == 1000 and not ws.close_reason


def test_legacy_uplink_without_opt_in_keeps_placeholder_and_original(tmp_path):
    """未升级旧客户端（不传 on_asr_failure）保持既有保全原件 + (语音) 占位语义不变。"""
    store = FakeAssetStore()
    asr = _ScriptedASR(error=_UpstreamFailure(status=401, diagnostic="invalid api key"))
    adapter, queue, storage = _asr_adapter(tmp_path, asr, store)
    ws = _RecordingUplinkWS(_uplink_messages())

    asyncio.run(adapter._run_uplink(ws, "timeline"))

    assert len(store.saved) == 1, "旧模式仍须先保全原件"
    assert storage.events[-1].payload["content"] == "(语音)"
    assert queue.qsize() == 1
    assert [f for f in ws.sent if f.get("type") == "speech_notice"] == []


def test_http_audio_discard_mode_returns_specific_errors_and_saves_nothing(tmp_path):
    from fastapi.testclient import TestClient

    cases = [
        (_ScriptedASR(error=_UpstreamFailure(status=401, diagnostic="bad key")), 502, "asr_auth_failed"),
        (_ScriptedASR(error=TimeoutError("timed out")), 502, "asr_timeout"),
        (_ScriptedASR(text=""), 422, "asr_empty"),
    ]
    for asr, expected_status, expected_code in cases:
        store = FakeAssetStore()
        adapter, queue, storage = _asr_adapter(tmp_path / expected_code, asr, store)
        response = TestClient(adapter.app).post(
            "/audio",
            files={"file": ("voice.wav", b"RIFF....WAVE", "audio/wav")},
            data={"on_asr_failure": "discard"},
        )
        assert response.status_code == expected_status, (
            f"{expected_code} 期望 HTTP {expected_status}，实得 {response.status_code}: {response.text}"
        )
        assert response.json()["error"] == expected_code
        assert response.json()["detail"], "错误体必须带可读中文 detail"
        assert store.saved == [] and storage.events == [] and queue.empty()

    ok_store = FakeAssetStore()
    ok_adapter, _q, ok_storage = _asr_adapter(
        tmp_path / "ok", _ScriptedASR(text="测试通过"), ok_store)
    ok_resp = TestClient(ok_adapter.app).post(
        "/audio",
        files={"file": ("voice.wav", b"RIFF....WAVE", "audio/wav")},
        data={"on_asr_failure": "discard"},
    )
    assert ok_resp.status_code == 200 and ok_resp.json()["content"] == "测试通过"
    assert len(ok_store.saved) == 1 and ok_storage.events[-1].payload["content"] == "测试通过"


def test_get_speech_params_returns_asr_block_alongside_tts(tmp_path):
    """客户端经 GET /config/speech/params 能同时读到 tts 与 asr 合并参数。"""
    from fastapi.testclient import TestClient

    bridge = SimpleNamespace(
        view_params=lambda: {"voice": "stella", "format": "wav"},
        view_asr_params=lambda: {"vad_threshold_db": -38, "vad_silence_ms": 1200},
    )
    adapter = WebAdapter(
        FakeStorage(tmp_path), asyncio.Queue(), asset_store=FakeAssetStore(),
        speech_admin=bridge)
    resp = TestClient(adapter.app).get("/config/speech/params")

    assert resp.status_code == 200, resp.text
    assert resp.json()["params"]["asr"]["vad_threshold_db"] == -38
    assert resp.json()["params"]["tts"]["format"] == "wav"


def test_http_audio_unavailable_discard_distinguishes_key_missing_from_unbound(tmp_path):
    from fastapi.testclient import TestClient

    store = FakeAssetStore()
    adapter, _q, _s = _asr_adapter(tmp_path, None, store)
    client = TestClient(adapter.app)

    legacy = client.post("/audio", files={"file": ("a.wav", b"RIFF", "audio/wav")})
    assert legacy.status_code == 503 and legacy.json()["error"] == "unavailable"

    unbound = client.post("/audio", files={"file": ("a.wav", b"RIFF", "audio/wav")},
                          data={"on_asr_failure": "discard"})
    assert unbound.status_code == 503 and unbound.json()["error"] == "asr_not_configured"

    adapter._asr_unavailable_code = "asr_key_missing"
    no_key = client.post("/audio", files={"file": ("a.wav", b"RIFF", "audio/wav")},
                         data={"on_asr_failure": "discard"})
    assert no_key.status_code == 503 and no_key.json()["error"] == "asr_key_missing"


def test_discarded_asr_rows_do_not_pollute_asset_store_persistence_metrics():
    result = web_monitor.aggregate_speech([
        {"kind": "asr", "mode": "whole", "ok": False, "reason": "SpeechUpstreamError",
         "persist_ok": None, "persist_ms": None},
    ])
    assert result["persistence"] == {
        "count": 0, "ok": 0, "failed": 0, "p50_ms": None, "p90_ms": None,
    }, "未尝试落盘的失败录音不应被统计为资产存储写入失败"
