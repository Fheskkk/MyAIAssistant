"""adapters/web/_capture.py ——WS 截屏控制帧的服务端半面。

壳分离架构：捕获动作在壳端，理解在本体。本件只做通道协议，不落 T0 事件、不碰
资产根、不注册工具（捕获动作由壳端实现，工具面与文本化不在本模块）：

- capture_request（服务器 → 壳）：{"type","request_id"}，不带其他参数；
- capture_result（壳 → 服务器）：{"type","request_id","image_b64","metadata"}；
- capture_error（壳 → 服务器）：{"type","request_id","kind"}，kind ∈ ERROR_KINDS。

壳身份/能力：下行 WS /stream 握手时声明是否支持截屏——查询参数
`capture=1|0`（或 `client_kind=pc|android|pc-overlay`）或握手头
`X-Client-Capture` / `X-Client-Kind`（桌面主窗声明可截屏；安卓、形象窗等非壳/
不支持截屏的连接明确声明不支持或不计入歧义）。`capture_declaration(ws)` 归一为
(True=可截屏 / False=明确不支持 / None=旧客户端未声明)。同壳的 /stream/audio
上行连接不在 hub，不计入壳数。回帧在两条既有通道上都收：下行（壳常驻连接，主
路径）与上行文本白名单；request_id 为不可猜测串，按它配对收口。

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


_CAPTURE_TRUE = frozenset({"1", "true", "yes", "on", "capture"})
_CAPTURE_FALSE = frozenset({"0", "false", "no", "off"})
_SHELL_KINDS = frozenset({"pc", "desktop", "tauri", "shell", "pc-shell", "windows"})


def _ws_params(ws) -> tuple[object, object]:
    """WS 握手参数访问（Starlette query_params/headers 或测试替身 dict）。"""
    return (
        getattr(ws, "query_params", None) or {},
        getattr(ws, "headers", None) or {},
    )


def _param_get(params, name: str) -> str:
    if params is None:
        return ""
    getter = getattr(params, "get", None)
    if not callable(getter):
        return ""
    try:
        value = getter(name)
        if value is not None:
            return str(value).strip()
    except Exception:  # noqa: BLE001 — 测试替身/异常头面按缺失处理
        return ""
    # 普通 dict 键大小写不敏感兜底（HTTP 头名大小写不敏感）
    if isinstance(params, dict):
        lowered = name.lower()
        for key, value in params.items():
            if str(key).lower() == lowered and value is not None:
                return str(value).strip()
    return ""


def capture_declaration(ws) -> tuple[bool | None, str]:
    """从 WS 握手声明归一 (capture, client_kind)。

    capture: True=声明支持截屏；False=明确不支持（安卓/形象窗/显式关闭）；
    None=未声明（旧客户端）。显式 `capture` 标记优先；否则按 client_kind 判断。
    """
    query, headers = _ws_params(ws)
    raw_capture = (
        _param_get(query, "capture")
        or _param_get(headers, "x-client-capture")
        or _param_get(headers, "x-client-capabilities")
    )
    kind = (
        _param_get(query, "client_kind")
        or _param_get(query, "client")
        or _param_get(headers, "x-client-kind")
        or _param_get(headers, "x-client-platform")
    ).lower()
    if raw_capture:
        tokens = {token.strip().lower() for token in raw_capture.replace(";", ",").split(",")}
        if tokens & _CAPTURE_TRUE:
            return True, kind
        if tokens & _CAPTURE_FALSE:
            return False, kind
    if kind:
        return (kind in _SHELL_KINDS), kind
    return None, kind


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
        """向在线壳下发一次截屏请求并等收口（单时间线：下行连接即壳连接）。"""
        del session_id  # 单时间线：连接不再按会话区分
        conns = self._hub.connections()
        if not conns:
            logger.info("web capture 请求收口：壳离线（无下行连接）")
            return CaptureOutcome(STATUS_OFFLINE)
        candidates: list = []
        unknown: list = []
        for conn in conns:
            meta_getter = getattr(self._hub, "meta_of", None)
            meta = meta_getter(conn) if callable(meta_getter) else {}
            declared = (meta or {}).get("capture")
            if declared is True:
                candidates.append(conn)
            elif declared is None:
                unknown.append(conn)
            # declared is False：安卓/形象窗等明确不支持截屏的连接，不计入歧义
        if len(candidates) > 1:
            logger.warning(
                "web capture 请求收口：多壳歧义（{} 个可截屏壳连接），不下发",
                len(candidates))
            return CaptureOutcome(STATUS_MULTI_SHELL)
        if len(candidates) == 1:
            ws = candidates[0]
        elif len(unknown) == 1:
            # 唯一未声明的连接（旧桌面客户端或测试替身）按兼容壳处理
            ws = unknown[0]
        elif len(unknown) > 1:
            logger.warning(
                "web capture 请求收口：多壳歧义（{} 条连接未声明截屏能力），不下发",
                len(unknown))
            return CaptureOutcome(STATUS_MULTI_SHELL)
        else:
            logger.info("web capture 请求收口：壳离线（没有声明支持截屏的连接）")
            return CaptureOutcome(STATUS_OFFLINE)
        if timeout_s is None or isinstance(timeout_s, bool) or timeout_s <= 0:
            timeout_s = CAPTURE_TIMEOUT_S  # 调用期取值（常量可被测试缝替换）
        rid = f"cap_{uuid.uuid4().hex}"
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = _Pending(ws, fut)
        try:
            frame = json.dumps({"type": FRAME_CAPTURE_REQUEST, "request_id": rid})
            try:
                async with self._frame_lock():
                    await ws.send_text(frame)
            except Exception as exc:  # noqa: BLE001 — 发送失败 = 壳已断，结果化收口
                logger.warning("web capture 请求下发失败，按壳离线收口：{!r}", exc)
                return CaptureOutcome(STATUS_OFFLINE, request_id=rid)
            try:
                return await asyncio.wait_for(fut, timeout_s)
            except asyncio.TimeoutError:
                logger.warning("web capture 请求超时（{}s）：{}", timeout_s, rid)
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
        if pend is None or pend.fut.done():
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

    def _on_shell_gone(self, ws) -> None:
        """hub 注销通知：该壳连接上的在飞请求全部以离线结果收口。"""
        for rid, pend in list(self._pending.items()):
            if pend.ws is ws and not pend.fut.done():
                pend.fut.set_result(CaptureOutcome(STATUS_OFFLINE, request_id=rid))
