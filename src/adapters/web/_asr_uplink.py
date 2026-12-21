"""adapters/web/_asr_uplink.py ——上行 WS 实时 ASR 的帧协议与流式识别驱动。

 的适配器内部件：

- 上行帧协议：二进制帧 = b"MAAS" + u32le sample_rate + PCM16 LE 单声道。magic 错 /
  采样率不在白名单（16000/48000）/ 同连接中途变更采样率 / PCM 字节数为奇数 → 1003；
  单帧时长 > max_frame_ms → 1009（parse_uplink_frame 只判定，关闭动作归路由）。
- StreamWorker：在专用守护线程里迭代注入 ASR 的 transcribe_stream 鸭子方法——feed()
  逐帧送入线程安全队列（裸 PCM，帧头已剥），partial 经 loop.call_soon_threadsafe
  回到事件循环、由消费协程按序交给 on_partial（下行 asr_partial 帧）；finish() 送
  收尾哨兵并等待 final 文本（失败/超时原样上抛，降级判定在调用方）。专用线程而非
  默认线程池：一次识别可长达 60s，不占用 /audio 等短任务共用的执行器名额。
- 先行 final：settled / succeeded 只读面——上游在客户端 end 之前即收尾（vad=provider
  的 sentence_end → 主动 finish-task）时，上行环不等 end 直接走落账。
- 放弃 / 等 final 超时：帧迭代器即可关闭句柄（FrameFeed.bind_cancel 鸭子
  缝）——直接关闭上游连接、不发 finish-task，识别线程随连接关闭退出，上游不再为已
  丢弃的音频继续识别。

我是：适配器内部件（零事件、零落盘、零 import speech——ASR 以鸭子面注入）。
我不是：落账面（final → asset_store.save → user message → 入队归 WebAdapter）。
"""

from __future__ import annotations

import asyncio
import queue
import struct
import threading
import time

from loguru import logger

from src.adapters.web import ws_contract

UPLINK_MAGIC = b"MAAS"
UPLINK_HEADER_BYTES = 8
UPLINK_RATES = (16000, 48000)        # 采样率白名单（前端 16k 主路；48k 为原生采样直送容忍）
UPLINK_MAX_AUDIO_S = 60.0            # 单次累积上限（与 /audio 413 时长口径同）→ 超限自动 end
# 关闭码唯一定义在 ws_contract（契约文档 .agent/docs/notes/design/ws-protocol.md）
CLOSE_UNSUPPORTED = ws_contract.WS_CLOSE_UNSUPPORTED   # 非法 magic / 采样率 / 帧形态
CLOSE_POLICY = ws_contract.WS_CLOSE_POLICY             # 同 session 并发第二条上行
CLOSE_TOO_BIG = ws_contract.WS_CLOSE_TOO_BIG           # 单帧时长超 max_frame_ms
CLOSE_UNAVAILABLE = ws_contract.WS_CLOSE_UNAVAILABLE   # ASR/资产存储未装配（/audio 503 同义）

_SENTINEL = None
_CANCEL = object()


class StreamCancelled(RuntimeError):
    """识别被放弃（帧迭代中途抛出：发送侧据此不补 finish-task）。"""


class FrameFeed:
    """识别线程消费的帧迭代器 + 可关闭句柄。

    transcribe_stream 实现方若具 bind_cancel，连接建立后登记关闭回调；cancel() 即在
    守护线程里执行该回调（关闭可能等握手，不阻塞事件循环）——登记前已取消则登记即关。
    迭代遇取消抛 StreamCancelled，发送侧据此不补 finish-task。"""

    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._closer = None
        self._cancelled = False

    def put(self, pcm: bytes) -> None:
        self._q.put(pcm)

    def end(self) -> None:
        self._q.put(_SENTINEL)

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            closer = self._closer
        self._q.put(_CANCEL)
        if closer is not None:
            _run_closer(closer)

    def bind_cancel(self, closer) -> None:
        with self._lock:
            self._closer = closer
            cancelled = self._cancelled
        if cancelled:
            _run_closer(closer)

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        item = self._q.get()
        if item is _SENTINEL:
            self._q.put(_SENTINEL)  # 耗尽幂等
            raise StopIteration
        if item is _CANCEL:
            self._q.put(_CANCEL)
            raise StreamCancelled("识别已放弃")
        return item


def _run_closer(closer) -> None:
    def run() -> None:
        try:
            closer()
        except Exception:  # noqa: BLE001 — 作废连接的关闭失败无后果
            pass

    threading.Thread(target=run, name="asr-uplink-cancel", daemon=True).start()


class UplinkFrameError(ValueError):
    """上行帧违规：code = WS 关闭码，reason = 日志短语（不回显帧内容）。"""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


def parse_uplink_frame(data: bytes, *, max_frame_ms: int,
                       expect_rate: int | None) -> tuple[int, bytes]:
    """上行二进制帧 → (sample_rate, 裸 PCM16)；违规 → UplinkFrameError。
    帧长 = PCM 字节数 / (2 × sample_rate) × 1000 ms，恰等于 max_frame_ms 合法。"""
    if len(data) < UPLINK_HEADER_BYTES or bytes(data[:4]) != UPLINK_MAGIC:
        raise UplinkFrameError(CLOSE_UNSUPPORTED, "magic 非法")
    rate = struct.unpack_from("<I", data, 4)[0]
    if rate not in UPLINK_RATES:
        raise UplinkFrameError(CLOSE_UNSUPPORTED, f"采样率 {rate} 不在白名单")
    if expect_rate is not None and rate != expect_rate:
        raise UplinkFrameError(CLOSE_UNSUPPORTED, "同连接中途变更采样率")
    pcm = bytes(data[UPLINK_HEADER_BYTES:])
    if len(pcm) % 2:
        raise UplinkFrameError(CLOSE_UNSUPPORTED, "PCM16 字节数非偶数")
    if len(pcm) * 1000 > int(max_frame_ms) * 2 * rate:
        raise UplinkFrameError(CLOSE_TOO_BIG, f"单帧超过 {max_frame_ms}ms")
    return rate, pcm


def pcm_ms(nbytes: int, sample_rate: int | None) -> float:
    """PCM16 单声道字节数 → 毫秒（采样率未知 = 0）。"""
    if not sample_rate:
        return 0.0
    return nbytes * 1000.0 / (2 * sample_rate)


class StreamWorker:
    """transcribe_stream 的线程驱动（一次识别一个实例；feed/finish/abort 只在事件循环调用）。"""

    def __init__(self, asr, sample_rate: int, on_partial, *, session_id: str | None = None) -> None:
        self._asr = asr
        self._rate = int(sample_rate)
        self._on_partial = on_partial
        self._sid = session_id
        self._frames = FrameFeed()
        self._partials: asyncio.Queue = asyncio.Queue()
        self._loop = asyncio.get_running_loop()
        self._result: asyncio.Future = self._loop.create_future()
        self._consumer: asyncio.Task | None = None
        self._closed = False
        self.t_start = time.monotonic()
        self.first_partial_ms: float | None = None

    # ------------------------------------------------------------- 事件循环侧

    def start(self) -> None:
        # 结果异常恒被取回（超时/放弃后迟到的失败不触发「never retrieved」告警）
        self._result.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._consumer = self._loop.create_task(self._consume())
        threading.Thread(target=self._drive, name="asr-uplink-stream", daemon=True).start()

    @property
    def failed(self) -> bool:
        return self._result.done() and self._result.exception() is not None

    @property
    def settled(self) -> asyncio.Future:
        """识别结果 future（只读等待面：上行环据此在 end 之前感知「上游已产 final」——
         vad=provider 上游断句后主动收尾）。调用方不得取消它。"""
        return self._result

    @property
    def succeeded(self) -> bool:
        return self._result.done() and self._result.exception() is None

    def feed(self, pcm: bytes) -> None:
        """送一帧裸 PCM（识别线程已失败/已收尾 → 丢弃；服务端另有完整累积供降级）。"""
        if pcm and not self._closed and not self._result.done():
            self._frames.put(pcm)

    async def finish(self, timeout: float) -> str:
        """收尾：送哨兵 → 等 final（≤ timeout）→ 排空 partial 消费者 → final 文本。
        识别失败 / 超时 → 异常原样上抛（调用方降级整段）；超时即关闭上游连接。"""
        if not self._closed:
            self._closed = True
            self._frames.end()
        try:
            return await asyncio.wait_for(asyncio.shield(self._result), timeout=timeout)
        except asyncio.TimeoutError:
            self._frames.cancel()
            raise
        finally:
            await self._stop_consumer()

    def abort(self) -> None:
        """放弃本次识别（违规关闭 / 不足最短时长 / 取消）：直接关闭上游连接（不发
        finish-task），识别线程随连接关闭退出。"""
        self._closed = True
        self._frames.cancel()
        if self._consumer is not None and not self._consumer.done():
            self._consumer.cancel()

    async def _stop_consumer(self) -> None:
        if self._consumer is None:
            return
        self._partials.put_nowait(_SENTINEL)
        try:
            await self._consumer
        except asyncio.CancelledError:
            pass

    async def _consume(self) -> None:
        while True:
            text = await self._partials.get()
            if text is _SENTINEL:
                return
            try:
                await self._on_partial(text)
            except Exception as exc:  # noqa: BLE001 — 回显是增强面，失败不连坐识别
                logger.bind(session_id=self._sid).debug("asr_partial 下行失败：{!r}", exc)

    # ------------------------------------------------------------- 识别线程侧

    def _post(self, fn, *args) -> None:
        try:
            self._loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # 事件循环已关闭（停机）：结果无人消费
            pass

    def _settle(self, value=None, exc: BaseException | None = None) -> None:
        if self._result.done():
            return
        if exc is not None:
            self._result.set_exception(exc)
        else:
            self._result.set_result(value)

    def _drive(self) -> None:
        final: str | None = None
        try:
            events = self._asr.transcribe_stream(self._frames, sample_rate=self._rate)
            for ev in events:
                kind = getattr(ev, "kind", None)
                text = str(getattr(ev, "text", "") or "")
                if kind == "partial":
                    if self.first_partial_ms is None:
                        self.first_partial_ms = round((time.monotonic() - self.t_start) * 1000.0, 1)
                    if text:
                        self._post(self._partials.put_nowait, text)
                elif kind == "final":
                    final = text
            if final is None:
                raise RuntimeError("流式识别未产出 final")
        except BaseException as exc:  # noqa: BLE001 — 线程边界：异常交回事件循环
            self._post(self._settle, None, exc)
            return
        self._post(self._settle, final)
