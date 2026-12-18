"""STT/TTS 音频持久化与降级（无 Docker 的装配级测试）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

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
