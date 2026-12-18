"""WebAdapter 插话全链路取消（无 Docker；fake LLM/TTS/上行）。"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

from src.adapters.web import WebAdapter
from src.speech.sentence import flush_remainder, split_sentences

SID = "ses_task14"


class FakeStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.events: list = []

    async def append(self, event) -> None:
        self.events.append(event)


class FakeAssetStore:
    def __init__(self) -> None:
        self.saved: list[tuple[bytes, str, str]] = []
        self._blobs: dict[str, bytes] = {}

    def save(self, data: bytes, ext: str, *, source: str = "upload", asset_id=None) -> str:
        ast_id = f"ast_{len(self.saved):032d}"
        self.saved.append((data, ext, source))
        self._blobs[ast_id] = bytes(data)
        return ast_id


class FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.binary: list[bytes] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))

    async def send_bytes(self, data: bytes) -> None:
        self.binary.append(data)


class FakeTTS:
    provider = "fake-tts"
    model = "fake-tts-1"
    stream = True
    stream_sample_rate = 1000

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started: dict[str, threading.Event] = {}

    def _event(self, text: str) -> threading.Event:
        return self.started.setdefault(text, threading.Event())

    def synthesize_stream(self, text: str):
        self._event(text).set()
        self.release.wait(5.0)  # 模拟在飞 TTS：插话时仍未产出首块
        yield b"\x00\x01" * 8

    def synthesize(self, text: str):
        return b"\x00\x01" * 8, "wav"


class FakeKernel:
    def __init__(self, *, accepted: bool = True) -> None:
        self.accepted = accepted
        self.calls: list[tuple[str, str | None]] = []

    def cancel(self, session_id: str, turn_ref: str | None = None):
        self.calls.append((session_id, turn_ref))
        if not self.accepted:
            return None
        return {"status": "accepted", "session_id": session_id,
                "turn_ref": turn_ref or "evt_current", "state": "cancelling"}


class FakeUplinkWorker:
    def __init__(self) -> None:
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


def _params():
    return SimpleNamespace(
        sentence_min_chars=1,
        soft_flush_idle_s=0.0,
        max_concurrent=2,
        per_sentence_timeout_s=5.0,
        stream=True,
        stream_sample_rate=1000,
        first_chunk_gap_ms=30,
    )


def _adapter(tmp_path: Path, tts, kernel) -> WebAdapter:
    adapter = WebAdapter(
        FakeStorage(tmp_path), asyncio.Queue(), tts_client=tts,
        kernel_ref=kernel, asset_store=FakeAssetStore(),
        speech_params=_params(), sentence_splitter=split_sentences,
        sentence_remainder=flush_remainder,
    )
    adapter._caps_table = {"channels": {"web": {"audio": True}}}
    return adapter


def _render(text: str):
    return SimpleNamespace(delta=text, call=None, citations=None)


def _types(ws: FakeWS) -> list[str]:
    return [frame.get("type") for frame in ws.frames]


def _audio_frames(ws: FakeWS, speech_id: str) -> list[dict]:
    return [frame for frame in ws.frames
            if frame.get("type") in ("audio_chunk", "audio", "audio_done")
            and frame.get("speech_id") == speech_id]


async def _wait_started(tts: FakeTTS, *texts: str, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if all(tts.started.get(text) and tts.started[text].is_set() for text in texts):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"TTS 未启动：{sorted(tts.started)}")


def test_interrupt_cancels_llm_tts_uplink_and_emits_user_activity_last(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr("src.adapters.web.log_speech_call",
                        lambda **fields: calls.append(fields))
    tts = FakeTTS()
    kernel = FakeKernel()

    async def scenario():
        adapter = _adapter(tmp_path, tts, kernel)
        ws = FakeWS()
        adapter.hub.register(SID, ws)
        worker = FakeUplinkWorker()
        adapter._uplink_workers[SID] = worker

        await adapter.render(_render("第一句。第二句。"), SID)
        await _wait_started(tts, "第一句。", "第二句。")
        queue = adapter._speech_active[SID]
        old_id = queue.speech_id
        old_generation = queue.generation

        accepted = await adapter._speech_interrupt(SID, old_id, abort_uplink=True)

        assert accepted is True
        assert kernel.calls == [(SID, None)]  # LLM 在飞流已接受取消
        assert worker.aborted is True        # 上行识别已中止
        assert queue.cancelled is True
        assert queue.generation == old_generation
        assert _types(ws)[-1] == "user_activity"  # 取消被接受后才下发确认
        assert ws.frames[-1]["interrupted_speech_id"] == old_id

        # 旧代次的迟到网络音频/资产回执：不得进入新帧
        await adapter._emit_audio_chunk(SID, old_id, 0, b"\x00\x00", generation=old_generation)
        await adapter._emit_audio_frame(SID, old_id, 1, b"late", "wav",
                                        generation=old_generation)
        await adapter._emit_audio_done(SID, queue, 1, True)
        assert _audio_frames(ws, old_id) == []

        # 新代次只在取消被接受之后建立
        new_queue = adapter._new_speech_queue(SID)
        assert new_queue.generation == old_generation + 1

        # 文本流不回归，但旧 run 的迟到 token 不展示（零伪文本）
        await adapter.render(_render("迟到token"), SID)
        assert all(frame.get("delta") != "迟到token" for frame in ws.frames)
        await adapter._ingest_chat(SID, "新问题")
        await adapter.render(_render("新回答"), SID)
        assert ws.frames[-1]["type"] == "chunk"
        assert ws.frames[-1]["delta"] == "新回答"

        tts.release.set()
        await asyncio.sleep(0.05)
        assert _audio_frames(ws, old_id) == []

        return calls, adapter, ws

    calls, adapter, ws = asyncio.run(scenario())

    cancels = [row for row in calls if row.get("kind") == "tts_cancel"]
    assert cancels, "缺少取消遥测"
    first = cancels[0]
    assert first["endpoint_early_truncated"] == 2
    assert first["late_audio_dropped"] == 0
    assert isinstance(first["cancel_ms"], (int, float))
    assert first["generation"] == 1
    late = [row for row in cancels if row.get("late_audio_dropped") == 1]
    assert len(late) == 3  # 旧代次块 + 资产回执 + 旧句末各被丢弃一次
    assert all(row["generation"] == 1 for row in late)
    assert "第一句" not in str(calls) and "第二句" not in str(calls)


def test_interrupt_without_active_speech_still_cancels_llm(tmp_path):
    tts = FakeTTS()
    kernel = FakeKernel()

    async def scenario():
        adapter = _adapter(tmp_path, tts, kernel)
        ws = FakeWS()
        adapter.hub.register(SID, ws)
        accepted = await adapter._speech_interrupt(SID, "spk_missing")
        return accepted, ws, adapter

    accepted, ws, adapter = asyncio.run(scenario())

    assert accepted is True
    assert kernel.calls == [(SID, None)]
    activity = [frame for frame in ws.frames if frame.get("type") == "user_activity"]
    assert activity and activity[-1]["interrupted_speech_id"] is None
    assert adapter._speech_generation.get(SID) is None  # 未建新代次


def test_rapid_repeated_interrupts_are_idempotent_for_generation(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr("src.adapters.web.log_speech_call",
                        lambda **fields: calls.append(fields))
    tts = FakeTTS()
    kernel = FakeKernel()

    async def scenario():
        adapter = _adapter(tmp_path, tts, kernel)
        adapter.hub.register(SID, FakeWS())
        await adapter.render(_render("唯一句。"), SID)
        await _wait_started(tts, "唯一句。")
        queue = adapter._speech_active[SID]
        speech_id = queue.speech_id
        generation = queue.generation

        first = await adapter._speech_interrupt(SID, speech_id)
        second = await adapter._speech_interrupt(SID, speech_id)
        third = await adapter._speech_interrupt(SID, speech_id)

        assert (first, second, third) == (True, True, True)
        assert queue.generation == generation
        assert adapter._speech_generation[SID] == generation
        assert len(kernel.calls) == 3  # 每次插话都尝试取消运行（幂等）

        tts.release.set()
        await asyncio.sleep(0.05)
        return adapter, queue

    adapter, queue = asyncio.run(scenario())

    rows = [row for row in calls if row.get("kind") == "tts_cancel"]
    # 首次取消记端点截断；重复插话不得产生新的未完成句计数
    assert rows[0]["endpoint_early_truncated"] == 1
    assert all(row["endpoint_early_truncated"] == 0 for row in rows[1:])
    assert all(row["generation"] == 1 for row in rows)


def test_downlink_interrupt_without_speech_id_hits_current_queue(tmp_path):
    tts = FakeTTS()
    kernel = FakeKernel()

    async def scenario():
        adapter = _adapter(tmp_path, tts, kernel)
        ws = FakeWS()
        adapter.hub.register(SID, ws)
        await adapter.render(_render("下行打断句。"), SID)
        await _wait_started(tts, "下行打断句。")
        queue = adapter._speech_active[SID]
        handled = await adapter._handle_downlink_text(
            SID, json.dumps({"type": "interrupt"}))
        tts.release.set()
        await asyncio.sleep(0.05)
        return handled, queue, ws

    handled, queue, ws = asyncio.run(scenario())

    assert handled is True
    assert queue.cancelled is True
    activity = [frame for frame in ws.frames if frame.get("type") == "user_activity"]
    assert activity and activity[-1]["interrupted_speech_id"] == queue.speech_id


def test_interrupt_reports_llm_unavailable_without_error(tmp_path):
    tts = FakeTTS()
    kernel = FakeKernel(accepted=False)

    async def scenario():
        adapter = _adapter(tmp_path, tts, kernel)
        ws = FakeWS()
        adapter.hub.register(SID, ws)
        await adapter.render(_render("旧句。"), SID)
        await _wait_started(tts, "旧句。")
        queue = adapter._speech_active[SID]
        accepted = await adapter._speech_interrupt(SID, queue.speech_id)
        tts.release.set()
        await asyncio.sleep(0.05)
        return accepted, queue

    accepted, queue = asyncio.run(scenario())

    assert accepted is True       # 语音取消仍被接受
    assert queue.cancelled is True
