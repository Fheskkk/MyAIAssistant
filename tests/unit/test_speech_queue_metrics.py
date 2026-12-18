"""SpeechTurnQueue 的预取 / 句间 / underrun 指标与失败跳过。"""

from __future__ import annotations

import asyncio
import threading

from src.adapters.web import monitor as web_monitor
from src.adapters.web._speech_queue import SpeechTurnQueue


class FakeClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def set(self, value: float) -> None:
        self.value = value


def _run(coro):
    return asyncio.run(coro)


def test_prefetched_second_sentence_has_no_underrun():
    clock = FakeClock()
    first_delivered = threading.Event()
    delivered: list[tuple] = []
    playback: list[dict] = []

    async def deliver(seq, audio, fmt):
        delivered.append(("whole", seq, audio, fmt))

    async def deliver_chunk(seq, block):
        delivered.append(("chunk", seq, len(block)))
        if seq == 0:
            first_delivered.set()

    async def deliver_stream_end(seq, ok):
        delivered.append(("end", seq, ok))

    def synth_stream(text):
        if text == "A":
            clock.set(0.1)
            yield b"\x00\x00" * 1000  # 2000 bytes @1000Hz = 1.0s
            return
        first_delivered.wait(2.0)
        clock.set(0.5)  # 上一句播放结束（1.1s）前已就绪
        yield b"\x00\x00" * 1000

    def synth(text):
        return b"\x00\x00" * 1000, "wav"

    async def scenario():
        queue = SpeechTurnQueue(
            max_concurrent=2,
            deliver=deliver,
            deliver_chunk=deliver_chunk,
            deliver_stream_end=deliver_stream_end,
            on_playback=playback.append,
            clock=clock,
            stream_sample_rate=1000,
        )
        queue.submit(0, "A", synth, timeout=2, synth_stream=synth_stream)
        queue.submit(1, "B", synth, timeout=2, synth_stream=synth_stream)
        await queue.drain()

    _run(scenario())

    assert playback[0]["seq"] == 0
    assert playback[0]["first_audio_ms"] == 100.0
    assert playback[0]["prefetch_lag_ms"] is None
    assert playback[0]["gap_ms"] is None
    assert playback[0]["underrun"] is False
    assert playback[0]["sequence_ok"] is True

    assert playback[1]["seq"] == 1
    assert playback[1]["first_audio_ms"] is None  # 首音只记本轮第一句
    assert playback[1]["prefetch_lag_ms"] == -600.0
    assert playback[1]["gap_ms"] == 0.0
    assert playback[1]["underrun"] is False
    assert playback[1]["sequence_ok"] is True


def test_slow_tts_after_previous_playback_records_underrun():
    clock = FakeClock()
    first_delivered = threading.Event()
    playback: list[dict] = []

    async def deliver(seq, audio, fmt):
        return None

    async def deliver_chunk(seq, block):
        if seq == 0:
            first_delivered.set()

    async def deliver_stream_end(seq, ok):
        return None

    def synth_stream(text):
        if text == "A":
            clock.set(0.1)
            yield b"\x00\x00" * 1000
            return
        first_delivered.wait(2.0)
        clock.set(1.4)  # 上一句约 1.1s 播完，TTS 才就绪
        yield b"\x00\x00" * 1000

    def synth(text):
        return b"\x00\x00" * 1000, "wav"

    async def scenario():
        queue = SpeechTurnQueue(
            max_concurrent=2,
            deliver=deliver,
            deliver_chunk=deliver_chunk,
            deliver_stream_end=deliver_stream_end,
            on_playback=playback.append,
            clock=clock,
            stream_sample_rate=1000,
        )
        queue.submit(0, "A", synth, timeout=2, synth_stream=synth_stream)
        queue.submit(1, "B", synth, timeout=2, synth_stream=synth_stream)
        await queue.drain()

    _run(scenario())

    assert playback[1]["prefetch_lag_ms"] == 300.0
    assert playback[1]["gap_ms"] == 300.0
    assert playback[1]["underrun"] is True


def test_sentences_are_delivered_in_sequence_even_when_later_one_finishes_first():
    release_slow = threading.Event()
    delivered: list[int] = []

    def synth(text):
        if text == "slow":
            release_slow.wait(2.0)
            return b"slow-audio", "wav"
        return b"fast-audio", "wav"

    async def deliver(seq, audio, fmt):
        delivered.append(seq)

    async def scenario():
        queue = SpeechTurnQueue(max_concurrent=2, deliver=deliver)
        queue.submit(0, "slow", synth, timeout=2)
        queue.submit(1, "fast", synth, timeout=2)
        await asyncio.sleep(0.05)
        release_slow.set()
        await queue.drain()

    _run(scenario())

    assert delivered == [0, 1]


def test_submitted_sentences_are_synthesized_concurrently():
    barrier = threading.Barrier(2)
    started: list[str] = []
    delivered: list[int] = []

    def synth(text):
        started.append(text)
        barrier.wait(timeout=2.0)  # 两句必须同时在飞，否则超时失败
        return b"audio", "wav"

    async def deliver(seq, audio, fmt):
        delivered.append(seq)

    async def scenario():
        queue = SpeechTurnQueue(max_concurrent=2, deliver=deliver)
        queue.submit(0, "A", synth, timeout=3)
        queue.submit(1, "B", synth, timeout=3)
        await queue.drain()

    _run(scenario())

    assert sorted(started) == ["A", "B"]
    assert delivered == [0, 1]


def test_single_sentence_failure_skips_audio_and_later_sentences_continue():
    records: list[dict] = []
    playback: list[dict] = []
    delivered: list[tuple] = []

    def synth(text):
        if text == "bad":
            raise RuntimeError("tts down")
        return b"good-audio", "wav"

    async def deliver(seq, audio, fmt):
        delivered.append((seq, audio, fmt))

    async def scenario():
        queue = SpeechTurnQueue(
            max_concurrent=2,
            deliver=deliver,
            on_record=records.append,
            on_playback=playback.append,
        )
        queue.submit(0, "bad", synth, timeout=2)
        queue.submit(1, "good", synth, timeout=2)
        await queue.drain()

    _run(scenario())

    assert delivered == [(1, b"good-audio", "wav")]
    assert [row["ok"] for row in records] == [False, True]
    assert records[0]["reason"] == "RuntimeError"
    assert [row["seq"] for row in playback] == [1]
    assert playback[0]["underrun"] is False


def test_monitor_aggregates_playback_metrics_without_private_text():
    rows = [
        {"kind": "tts_playback", "seq": 0, "first_audio_ms": 100.0,
         "gap_ms": None, "prefetch_lag_ms": None, "underrun": False,
         "sequence_ok": True, "content": "不得进入聚合"},
        {"kind": "tts_playback", "seq": 1, "first_audio_ms": 500.0,
         "gap_ms": 300.0, "prefetch_lag_ms": 300.0, "underrun": True,
         "sequence_ok": True, "content": "不得进入聚合"},
        {"kind": "tts_playback", "seq": 2, "first_audio_ms": 300.0,
         "gap_ms": 0.0, "prefetch_lag_ms": -100.0, "underrun": False,
         "sequence_ok": False, "content": "不得进入聚合"},
    ]

    result = web_monitor.aggregate_speech(rows)

    playback = result["playback"]
    assert playback["count"] == 3
    assert playback["first_audio"] == {"p50_ms": 300.0, "p95_ms": 500.0}
    assert playback["gaps"] == {"p50_ms": 0.0, "p95_ms": 300.0}
    assert playback["prefetch_lag"] == {"p50_ms": -100.0, "p95_ms": 300.0}
    assert playback["underruns"] == 1
    assert playback["underrun_rate"] == 0.3333
    assert playback["sequence_ok"] is False
    assert "不得进入聚合" not in str(result)


def test_monitor_playback_block_is_honest_empty():
    playback = web_monitor.aggregate_speech([])["playback"]
    assert playback["count"] == 0
    assert playback["first_audio"] == {"p50_ms": None, "p95_ms": None}
    assert playback["underruns"] == 0
    assert playback["underrun_rate"] is None
    assert playback["sequence_ok"] is True
