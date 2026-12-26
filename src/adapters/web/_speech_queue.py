"""轮内句级合成的顺序交付器。

一轮一实例（web 适配器按会话持有）：submit 即起合成任务（并发经信号量封顶——
适配器实例级共享，多会话共用上限），交付协程按 seq 出队指针只前进地顺序交付；
失败句（抛错 / 逐句超时）记日志点名 seq 后跳过，不阻塞后继。kernel 零感知。

cancel（检查点失败 / flush 被取消）：取消全部未完成任务与交付协程，交付短路——
迟到的合成结果（线程无法中断，to_thread 仍会跑完）永不推帧。

 块级流式：submit 带
synth_stream（返回 bytes 迭代器的可调用）即走流式——工作线程逐块迭代，每块经
loop.call_soon_threadsafe 入该句块队列，交付协程轮到该 seq 时块到即交付
（deliver_chunk），句末交付 deliver_stream_end(seq, ok)；后续句先到的块在各自
队列里缓冲，跨句顺序 =  顺序交付。首块前失败 → 同线程回落整段 synth
（日志点名原因， 禁静默 fallback），交付走既有 deliver（整段 audio 帧）；
已出块后失败 → 截断收尾（deliver_stream_end ok=False）。并发名额自拿到起持有
到工作线程真正退出（严格封顶——流式路径同样收口）；
超时/取消置停止标志，线程在下一块退出并关闭迭代器（上游连接随之作废）。
track(task)：交付期派生的后台任务（异步留档）登记在队列上，drain 等其收尾、
cancel 一并取消。

 遥测：on_record（可选关键字参数）
在每句合成终态回调一次计时统计 dict——seq / mode（stream|whole|degraded）/
submit_ms（本轮队列建立 → 该句提交）/ first_chunk_ms、done_ms（该句提交 → 首块可交付 /
合成完成，含排队等名额）/ chars / bytes / ok / reason（异常类名或 timeout 等短码，
零正文）。取消的句不回调；回调异常吞没（遥测不连坐语音链路）。
on_playback（可选关键字参数）在该句首块真正交付时回调一次播放侧统计 dict——seq /
mode / chars / bytes / first_audio_ms（本轮第一句真正出声，其余 None）/ gap_ms
（句间静音）/ prefetch_lag_ms（首音频就绪 vs 上一句播放结束，正值 = 未预取）/
underrun / sequence_ok；同样零正文，回调异常吞没。
"""
from __future__ import annotations

import asyncio
import secrets
import threading
import time
from typing import Awaitable, Callable, Iterable

from loguru import logger

Deliver = Callable[[int, bytes, str], Awaitable[None]]
Synth = Callable[[str], tuple[bytes, str]]
SynthStream = Callable[[str], Iterable[bytes]]
DeliverChunk = Callable[[int, bytes], Awaitable[None]]
DeliverStreamEnd = Callable[[int, bool], Awaitable[None]]
OnRecord = Callable[[dict], None]

# 流式句块队列条目：("chunk", bytes) / ("end", ok: bool) / ("whole", (bytes, fmt)) / ("skip", None)
_TERMINAL = frozenset({"end", "whole", "skip"})


class _StreamSlot:
    """单句流式状态：工作线程 → 监护协程的原始条目队列 + 交付队列 + 停止标志。"""

    __slots__ = ("raw", "items", "stop", "got_chunk", "last_error")

    def __init__(self) -> None:
        self.raw: asyncio.Queue = asyncio.Queue()
        self.items: asyncio.Queue = asyncio.Queue()
        self.stop = threading.Event()
        self.got_chunk = False
        self.last_error: BaseException | None = None


class SpeechTurnQueue:
    """seq → asyncio.Task 有界字典（交付即弹）+ 出队指针 + 并发信号量。"""

    def __init__(self, *, max_concurrent: int, deliver: Deliver,
                 semaphore: asyncio.Semaphore | None = None,
                 deliver_chunk: DeliverChunk | None = None,
                 deliver_stream_end: DeliverStreamEnd | None = None,
                 on_record: OnRecord | None = None,
                 on_playback: OnRecord | None = None,
                 clock: Callable[[], float] | None = None,
                 stream_sample_rate: int | None = None,
                 generation: int = 0,
                 on_late: OnRecord | None = None,
                 on_failure=None) -> None:
        # semaphore（可选关键字参数）：适配器实例级共享信号量；缺省 = 本队列独享
        self._sem = semaphore if semaphore is not None \
            else asyncio.Semaphore(max(1, int(max_concurrent)))
        self._deliver = deliver
        #  块级交付回调（可选关键字参数）：缺席时 submit 的 synth_stream 被忽略（整段）
        self._deliver_chunk = deliver_chunk
        self._deliver_stream_end = deliver_stream_end
        self._speech_id = f"spk_{secrets.token_hex(8)}"
        # generation 标识 + 迟到音频计数。generation 由会话
        # 单调分配（新轮严格大于旧轮），cancel 后迟到的合成/交付回调据此丢弃。
        self._generation = int(generation)
        self._on_late = on_late
        self._late_audio_dropped = 0
        self._late_audio_bytes = 0
        # 可选失败回调（seq, info{reason, exc, truncated}）：供上层给用户发失败原因提示；
        # 与 on_record 遥测分离（异常对象/诊断文本绝不进 speech_calls.jsonl）。
        self._on_failure = on_failure
        self._tasks: dict[int, asyncio.Task] = {}
        self._streams: dict[int, _StreamSlot] = {}
        self._background: set[asyncio.Task] = set()
        self._next = 0
        self._closed = False
        self._cancelled = False
        self._wake = asyncio.Event()
        self._pump: asyncio.Task | None = None
        #  逐句计时（seq → 统计；终态 _record 弹出并回调 on_record）
        self._on_record = on_record
        self._stats: dict[int, dict] = {}
        #  播放侧遥测：提交/首音频/交付时刻 → 句间空隙、预取滞后、
        # underrun；on_playback 在首块真正交付时回调一次（零正文）
        self._on_playback = on_playback
        self._clock = clock if clock is not None else time.monotonic
        self._t0 = self._clock()
        self._stream_sample_rate = int(stream_sample_rate) \
            if stream_sample_rate and int(stream_sample_rate) > 0 else 0
        self._playback_stats: dict[int, dict] = {}
        self._playback_recorded: set[int] = set()
        self._prev_play_end: float | None = None
        self._prev_delivered_seq = -1
        self._playback_t0 = self._clock()

    @property
    def speech_id(self) -> str:
        return self._speech_id

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def late_audio_dropped(self) -> int:
        return self._late_audio_dropped

    @property
    def late_audio_bytes(self) -> int:
        return self._late_audio_bytes

    @property
    def pending_sentences(self) -> int:
        """取消时仍未完成的句数（端点过早截断指标）。"""
        return 0 if self._cancelled else len(self._tasks)

    def _note_late(self, seq: int, nbytes: int = 0, mode: str | None = None) -> None:
        """取消后的迟到交付：只计数 + 回调遥测，永不推帧。"""
        self._late_audio_dropped += 1
        self._late_audio_bytes += max(0, int(nbytes or 0))
        if self._on_late is None:
            return
        try:
            self._on_late({
                "seq": seq,
                "mode": mode,
                "bytes": max(0, int(nbytes or 0)),
                "late_audio_dropped": 1,
                "generation": self._generation,
            })
        except Exception as exc:  # noqa: BLE001 — 遥测失败不连坐语音链路
            logger.debug("语音迟到丢弃遥测回调失败（seq={}）：{!r}", seq, exc)

    def submit(self, seq: int, text: str, synth: Synth, *, timeout: float,
               synth_stream: SynthStream | None = None) -> None:
        """提交一句（立即起合成任务；交付按 seq 顺序）。cancel/drain 之后的提交忽略。
        synth_stream（可选关键字参数）：有且装了块级回调 → 流式；否则整段。"""
        if self._cancelled or self._closed:
            return
        streaming = synth_stream is not None and self._deliver_chunk is not None \
            and self._deliver_stream_end is not None
        now = self._clock()
        self._stats[seq] = {"t": now, "submit_ms": (now - self._t0) * 1000.0,
                            "mode": "stream" if streaming else "whole",
                            "chars": len(text), "bytes": 0, "first": None}
        self._playback_stats[seq] = {
            "t": now, "mode": "stream" if streaming else "whole",
            "chars": len(text), "first": None, "bytes": 0, "play_start": None,
        }
        if streaming:
            slot = _StreamSlot()
            self._streams[seq] = slot
            coro = self._synth_stream(seq, text, synth, synth_stream, timeout, slot)
        else:
            coro = self._synth(seq, text, synth, timeout)
        self._tasks[seq] = asyncio.create_task(coro)
        if self._pump is None:
            self._pump = asyncio.create_task(self._run_pump())
        self._wake.set()

    def track(self, task: asyncio.Task) -> None:
        """登记交付期派生的后台任务（异步留档）：drain 等其收尾，cancel 一并取消。"""
        if self._cancelled:
            task.cancel()
            return
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _record(self, seq: int, ok: bool, reason: str | None = None, *,
                mode: str | None = None, first: float | None = None,
                nbytes: int | None = None) -> None:
        """该句终态：弹出计时统计并回调 on_record（缺席/回调异常 = 静默跳过）。"""
        st = self._stats.pop(seq, None)
        if st is None or self._on_record is None:
            return
        now = self._clock()
        first = first if first is not None else st["first"]
        try:
            self._on_record({
                "seq": seq,
                "mode": mode or st["mode"],
                "submit_ms": round(st["submit_ms"], 1),
                "first_chunk_ms": round((first - st["t"]) * 1000.0, 1) if first is not None else None,
                "done_ms": round((now - st["t"]) * 1000.0, 1),
                "chars": st["chars"],
                "bytes": nbytes if nbytes is not None else st["bytes"],
                "ok": bool(ok),
                "reason": reason,
            })
        except Exception as exc:  # noqa: BLE001 — 遥测失败不连坐语音链路
            logger.debug("语音遥测回调失败（seq={}）：{!r}", seq, exc)

    def _notify_failure(self, seq: int, exc, reason: str | None = None, *,
                        truncated: bool = False) -> None:
        if self._on_failure is None:
            return
        try:
            self._on_failure(seq, {"reason": reason, "exc": exc, "truncated": bool(truncated)})
        except Exception as cb_exc:  # noqa: BLE001 — 提示回调失败不连坐语音队列
            logger.debug("语音失败提示回调异常（seq={}）：{!r}", seq, cb_exc)

    async def drain(self) -> None:
        """await 全部已提交句按序交付完毕（失败句跳过）+ 后台留档收尾；之后不再接受提交。"""
        self._closed = True
        self._wake.set()
        if self._cancelled:
            return
        if self._pump is not None:
            try:
                await self._pump
            except asyncio.CancelledError:
                if not self._cancelled:
                    raise
        if self._background and not self._cancelled:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    def cancel(self) -> int:
        """取消全部未完成任务（检查点失败 / flush 被取消）——之后零交付。
        返回取消时仍未完成的句数（端点过早截断指标）；重复调用幂等返回 0。"""
        if self._cancelled:
            return 0
        pending = len(self._tasks)
        self._cancelled = True
        self._stats.clear()  # 取消的句不落遥测
        self._playback_stats.clear()
        self._playback_recorded.clear()
        for slot in self._streams.values():
            slot.stop.set()  # 工作线程下一块退出并关闭迭代器（上游连接作废）
        for task in self._tasks.values():
            task.cancel()
        self._tasks.clear()
        for task in list(self._background):
            task.cancel()
        if self._pump is not None:
            self._pump.cancel()
        return pending

    async def cancel_and_wait(self, grace_s: float = 0.05) -> int:
        """cancel + 短暂等待在飞任务收尾（不阻塞事件循环；超时即返回）。"""
        tasks = list(self._tasks.values())
        pump = self._pump
        background = list(self._background)
        pending = self.cancel()
        wait = [task for task in tasks if not task.done()]
        if pump is not None and not pump.done():
            wait.append(pump)
        wait += [task for task in background if not task.done()]
        if wait:
            await asyncio.wait(wait, timeout=max(0.0, float(grace_s)))
        return pending

    async def _synth(self, seq: int, text: str, synth: Synth,
                     timeout: float) -> tuple[bytes, str] | None:
        async with self._sem:
            try:
                # 逐句护栏：计时自拿到并发名额起，排队不计入
                result = await asyncio.wait_for(asyncio.to_thread(synth, text), timeout=timeout)
            except asyncio.CancelledError:
                self._stats.pop(seq, None)
                raise
            except Exception as exc:  # noqa: BLE001 — 单句失败（异常/超时）= 跳过该句
                logger.warning(
                    "web 句级语音合成失败，跳过该句（seq={}，speech_id={}；文本与回执不受影响）：{!r}",
                    seq, self._speech_id, exc,
                )
                reason = "timeout" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
                self._notify_failure(seq, exc, reason, truncated=False)
                self._record(seq, False, reason)
                return None
            audio = result[0] if isinstance(result, tuple) and result else b""
            done = self._clock()
            entry = self._playback_stats.get(seq)
            if entry is not None:
                entry["first"] = done
                entry["bytes"] = len(audio) if isinstance(audio, (bytes, bytearray)) else 0
            self._record(seq, True, first=done,
                         nbytes=len(audio) if isinstance(audio, (bytes, bytearray)) else 0)
            return result

    # ------------------------------------------------ 块级流式

    async def _synth_stream(self, seq: int, text: str, synth: Synth,
                            synth_stream: SynthStream, timeout: float,
                            slot: _StreamSlot) -> None:
        """监护协程：拿名额 → 工作线程 → 逐条转交（每条等待 ≤ timeout，首块/块间
        静默护栏，计时自拿到名额起）。名额由工作线程退出时释放（严格封顶）。"""
        await self._sem.acquire()
        loop = asyncio.get_running_loop()

        def push(item) -> None:
            try:
                loop.call_soon_threadsafe(slot.raw.put_nowait, item)
            except RuntimeError:
                pass  # 事件循环已关闭：无人消费

        def release() -> None:
            try:
                loop.call_soon_threadsafe(self._sem.release)
            except RuntimeError:
                pass

        try:
            loop.run_in_executor(None, self._stream_worker, seq, text, synth,
                                 synth_stream, slot, push, release)
        except Exception as exc:  # noqa: BLE001 — 派发失败（如停机时 executor 已关）= 跳过该句
            self._sem.release()
            logger.warning(
                "web 句级流式合成派发失败，跳过该句（seq={}，speech_id={}）：{!r}",
                seq, self._speech_id, exc,
            )
            slot.items.put_nowait(("skip", None)) # 终止条目唤醒交付协程，drain 不挂
            self._notify_failure(seq, exc, "dispatch", truncated=False)
            self._record(seq, False, "dispatch")
            return
        except BaseException:
            self._sem.release()
            raise
        try:
            while True:
                item = await asyncio.wait_for(slot.raw.get(), timeout=timeout)
                slot.items.put_nowait(item)
                self._observe(seq, item, slot)
                if item[0] in _TERMINAL:
                    return
        except asyncio.TimeoutError:
            slot.stop.set()
            logger.warning(
                "web 句级流式合成超时（seq={}，speech_id={}，{}s 无新块）——{}",
                seq, self._speech_id, timeout,
                "截断该句" if slot.got_chunk else "跳过该句",
            )
            slot.items.put_nowait(("end", False) if slot.got_chunk else ("skip", None))
            self._notify_failure(seq, None, "timeout", truncated=bool(slot.got_chunk))
            self._record(seq, False, "timeout")
        except asyncio.CancelledError:
            slot.stop.set()
            self._stats.pop(seq, None)
            raise

    def _observe(self, seq: int, item, slot: _StreamSlot | None = None) -> None:
        """流式条目计时（监护协程内，事件循环线程）：首块时刻、累计字节、终态回调。"""
        st = self._stats.get(seq)
        if st is None:
            return
        kind, value = item
        if kind == "chunk":
            if st["first"] is None:
                st["first"] = self._clock()
            st["bytes"] += len(value)
            entry = self._playback_stats.get(seq)
            if entry is not None:
                if entry["first"] is None:
                    entry["first"] = st["first"]
                entry["bytes"] += len(value)
        elif kind == "end":
            if not value:
                self._notify_failure(seq, slot.last_error if slot else None, "truncated",
                                     truncated=True)
            self._record(seq, bool(value), None if value else "truncated")
        elif kind == "whole":
            audio = value[0] if value else b""
            done = self._clock()
            entry = self._playback_stats.get(seq)
            if entry is not None:
                entry["first"] = done
                entry["bytes"] = len(audio) if isinstance(audio, (bytes, bytearray)) else 0
            self._record(seq, True, mode="degraded", first=done,
                         nbytes=len(audio) if isinstance(audio, (bytes, bytearray)) else 0)
        elif kind == "skip":
            self._notify_failure(seq, slot.last_error if slot else None, None, truncated=False)
            self._record(seq, False, "failed", mode="degraded")

    def _stream_worker(self, seq: int, text: str, synth: Synth,
                       synth_stream: SynthStream, slot: _StreamSlot,
                       push: Callable, release: Callable) -> None:
        """工作线程：逐块迭代上游；首块前失败回落整段；停止标志 → 下一块退出。"""
        iterator = None
        carry = b"" # PCM16 两字节对齐：奇数块末字节与下一块拼接；句末残半样本丢弃
        try:
            try:
                iterator = iter(synth_stream(text))
                for block in iterator:
                    if slot.stop.is_set():
                        return
                    if not block:
                        continue
                    data = carry + bytes(block)
                    cut = len(data) - (len(data) % 2)
                    carry = data[cut:]
                    if not cut:
                        continue
                    slot.got_chunk = True
                    push(("chunk", data[:cut]))
            except Exception as exc:  # noqa: BLE001 — 流式失败分首块前/后两支
                slot.last_error = exc
                if slot.stop.is_set():
                    return
                if slot.got_chunk:
                    logger.warning(
                        "web 句级流式合成中途失败，截断该句（seq={}，speech_id={}）：{!r}",
                        seq, self._speech_id, exc,
                    )
                    push(("end", False))
                    return
                logger.warning(
                    "web 句级流式合成首块前失败，回落整段 synthesize（seq={}，speech_id={}，"
                    "原因：{!r}）", seq, self._speech_id, exc,
                )
                try:
                    audio, fmt = synth(text)
                except Exception as exc2:  # noqa: BLE001 — 整段也失败 = 跳过该句
                    logger.warning(
                        "web 句级语音合成失败，跳过该句（seq={}，speech_id={}；整段回落亦失败）：{!r}",
                        seq, self._speech_id, exc2,
                    )
                    slot.last_error = exc2
                    push(("skip", None))
                    return
                push(("whole", (audio, fmt)))
                return
            if not slot.stop.is_set():
                push(("end", True))
        finally:
            close = getattr(iterator, "close", None)
            if callable(close):
                try:
                    close()  # 提前退出：生成器 finally 作废上游连接（中止在飞任务）
                except Exception:  # noqa: BLE001
                    pass
            release()

    def _entry_duration_s(self, entry: dict) -> float:
        """句音频时长（仅流式 PCM16 可判）：bytes / (2 * sample_rate)；未知 = 0。"""
        if entry.get("mode") != "stream" or self._stream_sample_rate <= 0:
            return 0.0
        return max(0, int(entry.get("bytes") or 0)) / (2.0 * self._stream_sample_rate)

    def _observe_playback(self, seq: int) -> None:
        """首块真正交付时记录播放侧指标（只回调一次；零正文）。

        prefetch_lag_ms = 本句首音频就绪 − 上一句（按 PCM 时长推算的）播放结束；
        正值 = 未预取到、产生句间静音（underrun），负值 = 已提前预取。
        """
        if seq in self._playback_recorded:
            return
        entry = self._playback_stats.get(seq)
        if entry is None or self._on_playback is None:
            return
        now = self._clock()
        first = entry.get("first")
        if first is None:
            first = now
        entry["play_start"] = now
        prefetch_lag_ms = None
        gap_ms = None
        underrun = False
        if self._prev_delivered_seq == seq - 1 and self._prev_play_end is not None:
            lag = first - self._prev_play_end
            prefetch_lag_ms = round(lag * 1000.0, 1)
            gap_ms = round(max(0.0, lag) * 1000.0, 1)
            underrun = lag > 0
        self._playback_recorded.add(seq)
        first_audio_ms = None
        if self._prev_delivered_seq == -1:
            # 本轮第一句真正出声（前句失败时由后继第一句承担）
            first_audio_ms = round((first - self._playback_t0) * 1000.0, 1)
        try:
            self._on_playback({
                "seq": seq,
                "mode": entry.get("mode"),
                "chars": entry.get("chars"),
                "bytes": entry.get("bytes"),
                "first_audio_ms": first_audio_ms,
                "gap_ms": gap_ms,
                "prefetch_lag_ms": prefetch_lag_ms,
                "underrun": underrun,
                "sequence_ok": seq > self._prev_delivered_seq,
            })
        except Exception as exc:  # noqa: BLE001 — 遥测失败不连坐语音链路
            logger.debug("语音播放遥测回调失败（seq={}）：{!r}", seq, exc)

    def _complete_delivery(self, seq: int) -> None:
        """该句首块已交付 → 记住其播放结束时刻，供下一句计算预取滞后。"""
        if seq not in self._playback_recorded:
            return
        entry = self._playback_stats.get(seq)
        if entry is None:
            return
        start = entry.get("play_start")
        if start is None:
            return
        self._prev_play_end = start + self._entry_duration_s(entry)
        self._prev_delivered_seq = seq

    async def _deliver_stream(self, seq: int, slot: _StreamSlot) -> None:
        """轮到该 seq：块到即交付，终止条目收尾（end → 句末回调；whole → 整段交付）。"""
        first_chunk = True
        while True:
            kind, value = await slot.items.get()
            if self._cancelled:
                self._note_late(seq, len(value) if kind == "chunk" else 0,
                                "stream" if kind == "chunk" else None)
                return
            try:
                if kind == "chunk":
                    if first_chunk:
                        self._observe_playback(seq)
                        first_chunk = False
                    await self._deliver_chunk(seq, value)
                    continue
                if kind == "end":
                    await self._deliver_stream_end(seq, bool(value))
                elif kind == "whole":
                    self._observe_playback(seq)
                    await self._deliver(seq, value[0], str(value[1] or "mp3"))
            except Exception as exc:  # noqa: BLE001 — 交付失败只丢该块/该句
                logger.warning("web 句级音频交付失败（seq={}，{}）：{!r}", seq, kind, exc)
                if kind == "chunk":
                    continue
            return

    async def _run_pump(self) -> None:
        while True:
            task = self._tasks.get(self._next)
            if task is None:
                if self._closed:
                    if not self._tasks:
                        return
                    self._next = min(self._tasks)  # seq 不连续（容错）：跳到最小在册
                    continue
                self._wake.clear()
                await self._wake.wait()
                continue
            seq = self._next
            slot = self._streams.get(seq)
            if slot is not None:
                await self._deliver_stream(seq, slot)
                self._complete_delivery(seq)
                self._tasks.pop(seq, None)
                self._streams.pop(seq, None)
                self._next += 1
                continue
            result = await task
            self._tasks.pop(self._next, None)
            self._next += 1
            if result is None:
                continue
            if self._cancelled:
                self._note_late(seq, len(result[0]) if isinstance(result[0], (bytes, bytearray))
                                else 0, "whole")
                continue
            self._observe_playback(seq)
            try:
                await self._deliver(seq, result[0], str(result[1] or "mp3"))
            except Exception as exc:  # noqa: BLE001 — 交付失败只丢该句
                logger.warning("web 句级音频交付失败，跳过该句（seq={}）：{!r}", seq, exc)
            finally:
                self._complete_delivery(seq)
