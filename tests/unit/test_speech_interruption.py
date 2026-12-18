"""语音插话取消与迟到音频（队列层 + 监控聚合）。

覆盖五个取消点的队列侧半面：
- LLM/TTS 在飞：cancel 后合成线程的迟到结果不推帧；
- 网络/排队音频：旧代次（generation）的迟到回调被丢弃并计数；
- 播放：cancel 后零交付。
Text-only 路径不经过本队列（回归由既有 characterization 承接）。
"""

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


def test_cancel_during_tts_synthesis_delivers_nothing_after_cancel():
    release = threading.Event()
    delivered: list[tuple] = []

    def synth_stream(_text):
        release.wait(2.0)
        yield b"\x00\x00" * 8

    def synth(_text):
        return b"\x00\x00" * 8, "wav"

    async def deliver(seq, audio, fmt):
        delivered.append(("whole", seq))

    async def deliver_chunk(seq, block):
        delivered.append(("chunk", seq))

    async def deliver_stream_end(seq, ok):
        delivered.append(("end", seq))

    async def scenario():
        queue = SpeechTurnQueue(
            max_concurrent=1, generation=7,
            deliver=deliver, deliver_chunk=deliver_chunk,
            deliver_stream_end=deliver_stream_end,
            clock=FakeClock(),
        )
        queue.submit(0, "旧代次", synth, timeout=2, synth_stream=synth_stream)
        await asyncio.sleep(0.02)
        pending = queue.cancel()
        assert pending == 1  # 端点过早截断：取消时未完成的句数
        release.set()
        await asyncio.sleep(0.05)
        assert delivered == []
        assert queue.generation == 7  # 旧队列代次不变（新一代由会话分配）
        assert queue.late_audio_dropped == 0  # 任务已取消：无旧音频可交付

    _run(scenario())


def test_cancel_reports_all_pending_sentences_as_early_truncated():
    blocker = threading.Event()

    def synth(_text):
        blocker.wait(2.0)
        return b"audio", "wav"

    delivered: list[int] = []

    async def deliver(seq, audio, fmt):
        delivered.append(seq)

    async def scenario():
        queue = SpeechTurnQueue(
            max_concurrent=2, generation=2, deliver=deliver,
            clock=FakeClock(),
        )
        queue.submit(0, "A", synth, timeout=2)
        queue.submit(1, "B", synth, timeout=2)
        queue.submit(2, "C", synth, timeout=2)
        pending = queue.cancel()
        blocker.set()
        await asyncio.sleep(0.05)
        assert pending == 3
        assert delivered == []

    _run(scenario())


def test_monitor_aggregates_cancel_latency_late_audio_and_truncation():
    rows = [
        {"kind": "tts_cancel", "generation": 2, "cancel_ms": 12.0,
         "late_audio_dropped": 0, "endpoint_early_truncated": 2,
         "content": "不得进入聚合"},
        {"kind": "tts_cancel", "generation": 3, "cancel_ms": 30.0,
         "late_audio_dropped": 1, "endpoint_early_truncated": 1,
         "content": "不得进入聚合"},
        {"kind": "tts_cancel", "generation": 3, "cancel_ms": 18.0,
         "late_audio_dropped": 2, "endpoint_early_truncated": 0,
         "content": "不得进入聚合"},
    ]

    result = web_monitor.aggregate_speech(rows)

    cancel = result["cancel"]
    assert cancel["count"] == 3
    assert cancel["cancel_ms"] == {"p50_ms": 18.0, "p95_ms": 30.0}
    assert cancel["late_audio_dropped"] == 3
    assert cancel["endpoint_early_truncated"] == 3
    assert cancel["last_generation"] == 3
    assert "不得进入聚合" not in str(result)


def test_monitor_cancel_block_is_honest_empty():
    cancel = web_monitor.aggregate_speech([])["cancel"]
    assert cancel["count"] == 0
    assert cancel["cancel_ms"] == {"p50_ms": None, "p95_ms": None}
    assert cancel["late_audio_dropped"] == 0
    assert cancel["endpoint_early_truncated"] == 0
    assert cancel["last_generation"] is None
