"""实时语音上行的结束帧：cancel 丢弃当前录音，不落消息、不入队；
end 帧必须带 reason（manual 或 auto），缺失或取值非法时拒绝并关闭，同样不落消息。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.adapters.web import WebAdapter
from src.speech.sentence import flush_remainder, split_sentences
from src.storage.assets import AssetStore


class FakeStorage:
    def __init__(self) -> None:
        self.events = []

    async def append(self, event) -> None:
        self.events.append(event)


class FakeASR:
    def __init__(self, text: str = "不应落账") -> None:
        self.transcribed = False
        self.text = text

    def transcribe(self, audio: bytes, *, format: str) -> str:
        self.transcribed = True
        return self.text


class FakeUplinkWS:
    """依次返回二进制 PCM 与一条控制帧（缺省 cancel），然后保持接收直到被关闭。"""

    def __init__(self, control: dict | None = None) -> None:
        self.closed: list[int] = []
        self.messages = [
            {"type": "websocket.receive", "bytes": b"MAAS" + (16000).to_bytes(4, "little") + b"\x01\x00" * 1600},
            {"type": "websocket.receive", "text": json.dumps({"type": "cancel"} if control is None else control)},
        ]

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


def _adapter(tmp_path: Path, asr: FakeASR):
    queue = asyncio.Queue()
    storage = FakeStorage()
    adapter = WebAdapter(
        storage,
        queue,
        asr_client=asr,
        asset_store=AssetStore(tmp_path),
        asr_params=SimpleNamespace(stream=False, min_audio_ms=100),
        speech_params=SimpleNamespace(
            sentence_min_chars=1,
            soft_flush_idle_s=0.0,
            max_concurrent=1,
            per_sentence_timeout_s=1.0,
            stream=False,
        ),
        sentence_splitter=split_sentences,
        sentence_remainder=flush_remainder,
    )
    return adapter, queue, storage


def test_cancel_discards_audio_without_transcription(tmp_path: Path):
    async def scenario():
        asr = FakeASR()
        adapter, queue, _storage = _adapter(tmp_path, asr)
        ws = FakeUplinkWS()

        cancelled = await adapter._run_uplink(ws, "ses_cancel")

        assert cancelled is False
        assert asr.transcribed is False
        assert queue.empty()
        assert ws.closed == [1000]

    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["manual", "auto"])
def test_end_frame_with_reason_records_transcript_as_user_message(
    tmp_path: Path, monkeypatch, reason: str
):
    monkeypatch.setattr("src.adapters.web.log_speech_call", lambda **fields: None)

    async def scenario():
        asr = FakeASR(text="你好")
        adapter, queue, storage = _adapter(tmp_path, asr)
        ws = FakeUplinkWS({"type": "end", "reason": reason})

        discarded = await adapter._run_uplink(ws, "ses_end")

        assert discarded is False, f"end(reason={reason}) 的非空转写不应被丢弃"
        assert asr.transcribed is True, f"end(reason={reason}) 的录音应送去转写"
        messages = [event for event in storage.events if event.type == "message"]
        assert [event.payload["content"] for event in messages] == ["你好"], (
            f"end(reason={reason}) 应落一条内容为转写文本的用户消息，实际事件：{storage.events}"
        )
        assert queue.qsize() == 1, (
            f"end(reason={reason}) 的用户消息应入队一次，实际 {queue.qsize()}"
        )
        assert ws.closed == [1000], f"end(reason={reason}) 应正常关闭（1000），实际 {ws.closed}"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "control",
    [{"type": "end"}, {"type": "end", "reason": "unknown"}],
    ids=["missing-reason", "unknown-reason"],
)
def test_end_frame_without_valid_reason_is_rejected_and_recording_discarded(
    tmp_path: Path, control: dict
):
    async def scenario():
        asr = FakeASR()
        adapter, queue, storage = _adapter(tmp_path, asr)
        ws = FakeUplinkWS(control)
        frame = json.dumps(control, ensure_ascii=False)

        result = await adapter._run_uplink(ws, "ses_bad_end")

        assert result is False, f"{frame}：非法 end 帧应放弃本次上行，实际返回 {result}"
        assert ws.closed == [1003], f"{frame}：应以 1003（文本帧不在白名单）关闭，实际 {ws.closed}"
        assert asr.transcribed is False, f"{frame}：被拒绝的录音不应送去转写"
        assert storage.events == [], f"{frame}：被拒绝的录音不应落任何事件，实际 {storage.events}"
        assert queue.empty(), f"{frame}：被拒绝的录音不应入队"

    asyncio.run(scenario())
