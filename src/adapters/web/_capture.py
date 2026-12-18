"""adapters/web/_capture.py ——WS 截屏控制帧的服务端半面。

壳分离架构：捕获动作在壳端，理解在本体。本件只做通道协议，不落 T0 事件、不碰
资产根、不注册工具（捕获动作由壳端实现，工具面与文本化不在本模块）：

- capture_request（服务器 → 壳）：{"type","request_id"}，不带其他参数；
- capture_result（壳 → 服务器）：{"type","request_id","image_b64","metadata"}；
- capture_error（壳 → 服务器）：{"type","request_id","kind"}，kind ∈ ERROR_KINDS。

「壳在线」= hub 里该会话的下行连接（/stream/{sid}）在场；同壳的 /audio 上行连接
不在 hub，不计入壳数。回帧在两条既有通道上都收：下行（壳常驻连接，主路径）与上行
文本白名单；回帧必须来自请求所属会话（request_id 另为不可猜测串）。

收口一律结果化（CaptureOutcome，不抛异常）：ok / shell_offline / multi_shell /
timeout / error(kind)。默认超时 CAPTURE_TIMEOUT_S 是出厂常量，不是配置键。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import uuid
from dataclasses import dataclass, field

from loguru import logger

FRAME_CAPTURE_REQUEST = "capture_request"
FRAME_CAPTURE_RESULT = "capture_result"
FRAME_CAPTURE_ERROR = "capture_error"
# 壳 → 服务器的回帧 type（上行文本白名单与下行读环共用）
REPLY_TYPES = (FRAME_CAPTURE_RESULT, FRAME_CAPTURE_ERROR)

ERROR_KINDS = ("black_screen", "permission_denied", "capture_failed")

CAPTURE_TIMEOUT_S = 10.0                    # 在飞请求默认超时（出厂常量）
CAPTURE_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 解码后上限，严格大于才拒收

STATUS_OK = "ok"
STATUS_OFFLINE = "shell_offline"
STATUS_MULTI_SHELL = "multi_shell"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"


@dataclass(frozen=True)
class CaptureOutcome:
    """一次截屏请求的结构化收口。ok 带 image+metadata；error 带 kind。"""

    status: str
    request_id: str | None = None
    kind: str | None = None
    image: bytes | None = None
    metadata: dict | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK


@dataclass
class _Pending:
    sid: str | None
    ws: object
    fut: asyncio.Future = field(repr=False)


def _error(rid: str | None, kind: str) -> CaptureOutcome:
    return CaptureOutcome(STATUS_ERROR, request_id=rid, kind=kind)


def _b64_len_cap() -> int:
    """合法 base64 长度上限：超过它解码必然 > CAPTURE_MAX_IMAGE_BYTES（免于先解大串）。"""
    return 4 * ((CAPTURE_MAX_IMAGE_BYTES + 2) // 3)


class CaptureDispatcher:
    """在飞请求登记表 + 下发/对账/收口。frame_lock 与适配器其余下行帧共用同一把锁，
    保证 capture_request 不插进 audio_chunk header 与二进制帧之间。"""

    def __init__(self, hub, frame_lock) -> None:
        self._hub = hub
        self._frame_lock = frame_lock
        self._pending: dict[str, _Pending] = {}
        hub.add_unregister_hook(self._on_shell_gone)

    @property
    def inflight(self) -> int:
        return len(self._pending)

    async def request(self, session_id: str | None = None, *,
                      timeout_s: float | None = None) -> CaptureOutcome:
        """向 session_id 的在线壳下发一次截屏请求并等收口（None = 任意会话的壳）。"""
        conns = self._hub.conns_for(session_id)
        if not conns:
            logger.bind(session_id=session_id).info("web capture 请求收口：壳离线（无下行连接）")
            return CaptureOutcome(STATUS_OFFLINE)
        if len(conns) > 1:
            logger.bind(session_id=session_id).warning(
                "web capture 请求收口：多壳歧义（{} 条下行连接），不下发", len(conns))
            return CaptureOutcome(STATUS_MULTI_SHELL)
        if timeout_s is None or isinstance(timeout_s, bool) or timeout_s <= 0:
            timeout_s = CAPTURE_TIMEOUT_S  # 调用期取值（常量可被测试缝替换）

        ws = conns[0]
        rid = f"cap_{uuid.uuid4().hex}"
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = _Pending(session_id, ws, fut)
        try:
            frame = json.dumps({"type": FRAME_CAPTURE_REQUEST, "request_id": rid})
            try:
                async with self._frame_lock():
                    await ws.send_text(frame)
            except Exception as exc:  # noqa: BLE001 — 发送失败 = 壳已断，结果化收口
                logger.bind(session_id=session_id).warning(
                    "web capture 请求下发失败，按壳离线收口：{!r}", exc)
                return CaptureOutcome(STATUS_OFFLINE, request_id=rid)
            try:
                return await asyncio.wait_for(fut, timeout_s)
            except asyncio.TimeoutError:
                logger.bind(session_id=session_id).warning(
                    "web capture 请求超时（{}s）：{}", timeout_s, rid)
                return CaptureOutcome(STATUS_TIMEOUT, request_id=rid)
        finally:
            self._pending.pop(rid, None)  # 收口即清除；迟到帧按未知 request_id 处理

    def handle_frame(self, session_id: str | None, ctl: dict) -> bool:
        """壳回帧对账。返回是否为 capture 回帧（畸形/未知 request_id 也算已消费：
        忽略 + 日志，不收口、不炸连接）。"""
        ftype = ctl.get("type")
        if ftype not in REPLY_TYPES:
            return False
        log = logger.bind(session_id=session_id)
        rid = ctl.get("request_id")
        if not isinstance(rid, str) or not rid:
            log.warning("web capture 帧畸形（缺 request_id），忽略：{}", ftype)
            return True
        if ftype == FRAME_CAPTURE_RESULT:
            if "image_b64" not in ctl or not isinstance(ctl.get("metadata"), dict):
                log.warning("web capture 帧畸形（缺 image_b64/metadata），忽略：{}", rid)
                return True
        elif "kind" not in ctl:
            log.warning("web capture 帧畸形（缺 kind），忽略：{}", rid)
            return True

        pend = self._pending.get(rid)
        if pend is None or pend.fut.done() or \
                (pend.sid is not None and pend.sid != session_id):
            log.info("web capture 帧忽略（未知或已收口的 request_id）：{}", rid)
            return True

        if ftype == FRAME_CAPTURE_RESULT:
            outcome = self._decode_result(rid, ctl["image_b64"], ctl["metadata"], log)
        else:
            kind = ctl["kind"]
            if kind not in ERROR_KINDS:
                log.warning("web capture_error kind 未知，按 capture_failed 收口：{}", rid)
                kind = "capture_failed"
            outcome = _error(rid, kind)
        pend.fut.set_result(outcome)
        return True

    def handle_text(self, session_id: str | None, text: str) -> bool:
        """下行读环入口：文本帧若是 capture 回帧则对账；其余一律忽略（返回 False）。"""
        try:
            ctl = json.loads(text)
        except (ValueError, RecursionError):  # 超深嵌套抛 RecursionError，同按非回帧忽略
            return False
        return isinstance(ctl, dict) and self.handle_frame(session_id, ctl)

    @staticmethod
    def _decode_result(rid: str, image_b64, metadata: dict, log) -> CaptureOutcome:
        if not isinstance(image_b64, str) or len(image_b64) > _b64_len_cap():
            log.warning("web capture_result 图像非法或超 10MB，拒收：{}", rid)
            return _error(rid, "capture_failed")
        try:
            image = base64.b64decode(image_b64, validate=True)
        except (binascii.Error, ValueError):
            log.warning("web capture_result image_b64 解码失败：{}", rid)
            return _error(rid, "capture_failed")
        if not image or len(image) > CAPTURE_MAX_IMAGE_BYTES:
            log.warning("web capture_result 图像为空或超 10MB，拒收：{}", rid)
            return _error(rid, "capture_failed")
        return CaptureOutcome(STATUS_OK, request_id=rid, image=image, metadata=metadata)

    def _on_shell_gone(self, session_id: str | None, ws) -> None:
        """hub 注销通知：该壳连接上的在飞请求全部以离线结果收口。"""
        for rid, pend in list(self._pending.items()):
            if pend.ws is ws and not pend.fut.done():
                pend.fut.set_result(CaptureOutcome(STATUS_OFFLINE, request_id=rid))
