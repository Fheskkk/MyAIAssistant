"""tools/screencap.py ——look_at_screen 内置工具（条件注册面）。

模型实时看用户的屏幕：壳分离架构上捕获动作在壳端、下发与收口在
服务端（CaptureDispatcher），本件是工具半面——注册同构 look_image
（REGISTRY 里「有无 look_at_screen」= 截屏链能力在不在），执行经下发面拿
CaptureOutcome（结果化，不抛异常）：

- 成功 → 原件经 asset_store.save 落 T0 资产层（content-addressed 去重）→
  tool_result 资产通道回图（assets + asset_meta 可选键：
  不落 user message、不进文本记忆面、无条件折叠）；
- 失败（壳离线/多壳歧义/超时/黑屏/权限/捕获失败）→ 错误
  文本化（str 回给模型，不当轮崩，落账照常）。

首发轮路由：chat 绑定原生视觉（vision_probe 探针 True）→
图像以原生 content-part 附给模型（注入面归 kernel/context，本件只落资产 +
元数据）；探针缺席/False → vision 客户端单轮转写 → 标记前缀 + 转写
原文（SCREEN_TRANSCRIPT_MARK，管线侧包装常量——只进 tool_result，不进
配置面）。

尺寸适配：长边超出厂上限的 PNG 纯标准库解码缩放后送模型（缩放
系数随 asset_meta 记录），原件逐字节不删（原始层不删原则）。非 PNG 或解码
失败的超限图跳过缩放（纯标准库解码面只承诺 8-bit RGB PNG——组装面体积守卫
NATIVE_IMAGE_MAX_BYTES 兜底降级文本形态）。

下发面与视觉客户端都是鸭子面（本模块不 import src.llm / src.adapters——
tools 不横向依赖器官；装配根注入）。历史轮零重放归 kernel/context 注入面
与 projections/folded 折叠面（当轮影子有全文，轮收尾折叠为存档占位）。
"""

from __future__ import annotations

import asyncio
import inspect
import struct
import zlib

from loguru import logger

from src.storage import assets as _assets
from src.tools import builtin as _builtin
from src.tools import registry as _registry
from src.tools.registry import REGISTRY, ToolEntry, ToolSchema

TOOL_NAME = "look_at_screen"

_TIMEOUT_MARGIN_S = 5.0
_FALLBACK_TIMEOUT_S = 60.0

# 送模型图长边出厂上限（模型未声明自身上限时走出厂默认；出厂常量非配置键）
_MODEL_IMAGE_MAX_EDGE_PX = 2048

# 下发面 CaptureOutcome 的状态/错误 kind 值域（契约，字符串面防 import 环）
_STATUS_OFFLINE = "shell_offline"
_STATUS_MULTI_SHELL = "multi_shell"
_STATUS_TIMEOUT = "timeout"

# 转写标记（管线侧包装常量前缀——转写原文一律带此前缀，
# 不进配置面；文案语义 = 屏幕图像转写 + 原图见资产）
SCREEN_TRANSCRIPT_MARK = "【屏幕图像转写，原图见资产】"

# 错误文本表（黑屏/权限/离线/超时四串逐字冻结面；多壳与
# 捕获失败未给逐字文案，语义 token：多壳/歧义/多个 与 捕获+失败）
TEXT_SHELL_OFFLINE = "屏幕捕获不可用：桌面端不在线"
TEXT_BLACK_SCREEN = "捕获完成但内容为黑屏（受保护内容）"
TEXT_PERMISSION_DENIED = "屏幕捕获权限被拒绝，需在系统设置中授权"
TEXT_TIMEOUT = "屏幕捕获超时"
TEXT_MULTI_SHELL = "屏幕捕获不可用：检测到多个桌面端在线，捕获目标歧义"
TEXT_CAPTURE_FAILED = "屏幕捕获失败，请稍后重试"

_ERROR_TEXTS = {
    "black_screen": TEXT_BLACK_SCREEN,
    "permission_denied": TEXT_PERMISSION_DENIED,
    "capture_failed": TEXT_CAPTURE_FAILED,
}

_SLOT: dict = {"dispatcher": None, "vision": None, "vision_probe": None}

_DESCRIPTION = (
    "实时捕获用户当前的屏幕画面并返回。需要了解用户屏幕此刻显示什么（界面、"
    "窗口、报错提示等）时调用；回看对话里出现过的历史图片用 look_image。"
    "结果为图像附件或带标记的转写文本；失败时返回错误说明。"
)

_PARAMETERS = {"type": "object", "properties": {}}

# 转写模板只承载转写指令本体（提示词中间层不加）
_TRANSCRIBE_PROMPT = (
    "请转写这张屏幕截图：画面里可见的文字内容按原文输出，并简述画面要点。"
)


# ---------------------------------------------------------------- PNG 编解码
# 纯标准库（运行面零 Pillow 依赖）：只覆盖屏幕捕获的主流出厂形态——8-bit RGB
# （color type 2、无隔行）解码 + filter 0 重编码。滤镜 0..4 全支持解（真机
# 截屏多为 filter 0 快路径）。其他位深/色彩类型 → None（调用方跳过缩放，
# 组装面体积守卫兜底）。

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def png_dimensions(data: bytes) -> tuple[int, int] | None:
    """PNG IHDR → (宽, 高)；非 PNG / 截断 / 非法 → None（零解码只读头）。"""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None
    head = bytes(data[:24])
    if len(head) < 24 or head[:8] != _PNG_SIGNATURE or head[12:16] != b"IHDR":
        return None
    width = int.from_bytes(head[16:20], "big")
    height = int.from_bytes(head[20:24], "big")
    if width <= 0 or height <= 0:
        return None
    return width, height


def _png_chunks(data: bytes):
    """PNG chunk 迭代（(tag, payload)；截断即停——调用方按 None/缺失降级）。"""
    pos = 8
    total = len(data)
    while pos + 8 <= total:
        length = int.from_bytes(data[pos:pos + 4], "big")
        tag = bytes(data[pos + 4:pos + 8])
        start = pos + 8
        end = start + length
        if length > (1 << 31) or end + 4 > total:
            return
        yield tag, data[start:end]
        pos = end + 4
        if tag == b"IEND":
            return


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def png_decode_rgb8(data: bytes) -> tuple[int, int, list[bytes]] | None:
    """8-bit RGB PNG → (宽, 高, 逐行像素 bytes)。filters 0..4 全支持；
    其他位深/色彩类型/隔行/损坏 → None（缩放面降级，不炸轮）。"""
    width = height = None
    idat = bytearray()
    for tag, payload in _png_chunks(data):
        if tag == b"IHDR":
            if len(payload) < 13:
                return None
            width = int.from_bytes(payload[0:4], "big")
            height = int.from_bytes(payload[4:8], "big")
            if payload[8] != 8 or payload[9] != 2 or payload[12] != 0:
                return None
        elif tag == b"IDAT":
            idat += payload
        elif tag == b"IEND":
            break
    if not width or not height or not idat:
        return None
    stride = width * 3
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    if len(raw) < height * (stride + 1):
        return None
    rows: list[bytes] = []
    prev = bytes(stride)
    pos = 0
    for _ in range(height):
        ftype = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        if ftype == 0:  # None——快路径（屏幕捕获管线常态）
            pass
        elif ftype == 1:  # Sub
            for i in range(3, stride):
                line[i] = (line[i] + line[i - 3]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = line[i - 3] if i >= 3 else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = line[i - 3] if i >= 3 else 0
                line[i] = (line[i] + _paeth(left, prev[i], prev[i - 3] if i >= 3 else 0)) & 0xFF
        else:
            return None
        rows.append(bytes(line))
        prev = line
    return width, height, rows


def downscale_rgb_rows(rows: list[bytes], width: int, height: int,
                       target_w: int, target_h: int) -> list[bytes]:
    """最近邻等比缩小（屏幕图降采样够用；纯标准库零依赖）。目标行/列按
    int(t · 源/目标) 取样。"""
    sx = width / target_w
    sy = height / target_h
    out: list[bytes] = []
    for ty in range(target_h):
        src = rows[min(height - 1, int(ty * sy))]
        row = bytearray(target_w * 3)
        for tx in range(target_w):
            x = int(tx * sx) * 3
            row[tx * 3:tx * 3 + 3] = src[x:x + 3]
        out.append(bytes(row))
    return out


def png_encode_rgb8(rows: list[bytes], width: int, height: int) -> bytes:
    """逐行像素 → 8-bit RGB PNG（filter 0 全零行滤镜；zlib 压缩）。"""
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rows)
    return (_PNG_SIGNATURE + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _scaled_target(width: int, height: int) -> tuple[int, int]:
    """长边钉到出厂上限的等比目标尺寸（向上取整不小于 1）。"""
    if width >= height:
        tw = _MODEL_IMAGE_MAX_EDGE_PX
        th = max(1, round(height * _MODEL_IMAGE_MAX_EDGE_PX / width))
    else:
        th = _MODEL_IMAGE_MAX_EDGE_PX
        tw = max(1, round(width * _MODEL_IMAGE_MAX_EDGE_PX / height))
    return tw, th


# ---------------------------------------------------------------- 装配缝


def _probe_true(probe) -> bool:
    """原生视觉零参探针（鸭子面，None = 无探针 → 转写路由）；异常按 False。"""
    if probe is None:
        return False
    try:
        return probe() is True
    except Exception as exc:  # noqa: BLE001 — 探针故障 = 按无原生视觉处理
        logger.warning("look_at_screen 视觉探针失败（按无原生视觉处理）：{!r}", exc)
        return False


async def _request_capture(dispatcher, session_id: str | None):
    """下发面容忍调用：session_id kw 优先（执行边界上下文里的会话域请求），
    不收 kw 的鸭子面退回无参形态。"""
    try:
        outcome = dispatcher(session_id=session_id)
    except TypeError:
        outcome = dispatcher()
    if inspect.isawaitable(outcome):
        outcome = await outcome
    return outcome


def _error_text(kind) -> str:
    """capture_error kind → 错误文本；未映射 kind 按捕获失败收口
    （kind 不在三类枚举内不空等）。"""
    text = _ERROR_TEXTS.get(str(kind or ""))
    if text is None:
        logger.warning("look_at_screen 捕获错误 kind 未映射，按捕获失败收口：{!r}", kind)
        text = TEXT_CAPTURE_FAILED
    return text


def _encode_scaled(rows: list[bytes], width: int, height: int,
                   target_w: int, target_h: int) -> bytes:
    return png_encode_rgb8(
        downscale_rgb_rows(rows, width, height, target_w, target_h),
        target_w, target_h)


async def _finalize_capture(image: bytes, metadata: dict) -> dict | str:
    """捕获成功半面：原件落资产（content-addressed 去重）→ 超限缩放 →
    按探针路由（原生附件 / vision 转写）。"""
    ext = _assets.sniff_image_ext(image)
    if ext is None:
        logger.warning("look_at_screen 捕获字节不是可识别图片，按捕获失败收口")
        return TEXT_CAPTURE_FAILED
    store = _builtin._RUNTIME.get("asset_store")
    if store is None:
        raise RuntimeError("资产存储未绑定（执行边界未装配）")
    # 原件先落（原始层不删原则）；同字节重复捕获同 id 单文件（去重）
    ast_id = await asyncio.to_thread(
        store.save, image, ext, source="screen_capture")
    attach = image
    asset_meta: dict = {
        "source": "screen_capture",
        "display": metadata.get("display_id"),
        "logical_size": metadata.get("logical_size"),
        "pixel_size": metadata.get("pixel_size"),
        "capture_method": metadata.get("capture_method"),
        "scale_factor": metadata.get("scale_factor"),
    }
    dims = png_dimensions(image) if ext == "png" else None
    if dims is not None:
        width, height = dims
        if max(width, height) > _MODEL_IMAGE_MAX_EDGE_PX:
            decoded = png_decode_rgb8(image)
            if decoded is None:
                logger.warning("look_at_screen 超限 PNG 解码失败（跳过缩放，"
                               "{}x{} 原件已落资产）", width, height)
            else:
                target_w, target_h = _scaled_target(width, height)
                attach = await asyncio.to_thread(
                    _encode_scaled, decoded[2], width, height, target_w, target_h)
                scaled_ast = await asyncio.to_thread(
                    store.save, attach, "png", source="screen_capture")
                asset_meta["scaled_asset"] = scaled_ast
                asset_meta["scale_applied"] = round(target_w / width, 4)
                logger.info("look_at_screen 超限缩放：{}x{} → {}x{}（系数 {}）",
                            width, height, target_w, target_h,
                            asset_meta["scale_applied"])
    if _probe_true(_SLOT["vision_probe"]):
        # 原生路由：图像 content-part 由组装面按 asset_meta 注入
        return {
            "result": "已捕获当前屏幕，图像已附上供你直接查看。",
            "assets": [ast_id],
            "asset_meta": asset_meta,
        }
    vision = _SLOT["vision"]
    if vision is None:
        # 注册面保证 vision 在场；防御面按捕获失败文本收口（不当轮崩）
        logger.warning("look_at_screen 视觉客户端缺席（防御面），按捕获失败收口")
        return TEXT_CAPTURE_FAILED
    mime = _assets.image_media_type(ext) or "application/octet-stream"
    timeout = float(getattr(vision, "timeout", 0) or _FALLBACK_TIMEOUT_S) + _TIMEOUT_MARGIN_S
    transcript = await asyncio.wait_for(
        asyncio.to_thread(vision.transcribe, attach, mime=mime,
                          prompt=_TRANSCRIBE_PROMPT),
        timeout=timeout,
    )
    transcript = str(transcript or "").strip()
    if not transcript:
        raise RuntimeError("屏幕转写渠道返回空结果")
    logger.info("look_at_screen 已转写：{}（{} bytes → {} chars）",
                ast_id, len(image), len(transcript))
    return {
        "result": SCREEN_TRANSCRIPT_MARK + transcript,
        "assets": [ast_id],
        "asset_meta": asset_meta,
    }


async def look_at_screen():
    """实时截屏（无参，仅光标屏）：下发面一次请求 → 结果化收口分派。

    失败分支一律返回错误说明文本（不当轮崩）；成功分支返回带
    assets/asset_meta 的 dict（tool_result 资产通道）。vision 转写
    故障按既有异常降级面走（执行边界 ok=false 收口，轮不中断）。"""
    dispatcher = _SLOT["dispatcher"]
    if dispatcher is None:
        raise RuntimeError("截屏链未装配（look_at_screen 当前不可用）")
    session_id = _registry.current_session_id()
    outcome = await _request_capture(dispatcher, session_id)
    status = str(getattr(outcome, "status", "") or "")
    if status == _STATUS_OFFLINE:
        return TEXT_SHELL_OFFLINE
    if status == _STATUS_MULTI_SHELL:
        return TEXT_MULTI_SHELL
    if status == _STATUS_TIMEOUT:
        return TEXT_TIMEOUT
    image = getattr(outcome, "image", None)
    if not getattr(outcome, "ok", False) or not isinstance(image, (bytes, bytearray)) or not image:
        return _error_text(getattr(outcome, "kind", None))
    metadata = getattr(outcome, "metadata", None)
    return await _finalize_capture(bytes(image), metadata if isinstance(metadata, dict) else {})


def activate_look_at_screen(dispatcher, vision=None, *, vision_probe=None) -> None:
    """注册/换入 look_at_screen（幂等）。双缺面：壳下发面或
    视觉客户端任一缺席 → 不注册并注销既有条目（声明式缺席，模型不可见）。
    vision_probe 为可选的原生视觉零参探针（与 ContextBuilder
    native_image_probe 同素材——装配根注入；None = 恒走转写路由）。"""
    _SLOT["dispatcher"] = dispatcher
    _SLOT["vision"] = vision
    _SLOT["vision_probe"] = vision_probe
    if dispatcher is None or vision is None:
        logger.info("look_at_screen 不注册（壳下发面或视觉能力缺席）")
        REGISTRY.pop(TOOL_NAME, None)
        return
    REGISTRY[TOOL_NAME] = ToolEntry(
        schema=ToolSchema(name=TOOL_NAME, description=_DESCRIPTION,
                          parameters=dict(_PARAMETERS)),
        fn=look_at_screen,
    )
    logger.info("look_at_screen 工具已注册（壳下发面 + 视觉能力在场）")


def deactivate_look_at_screen() -> None:
    """注销 look_at_screen（壳通道/视觉能力缺席）：REGISTRY 缺席即能力缺席。
    幂等。"""
    _SLOT["dispatcher"] = None
    _SLOT["vision"] = None
    _SLOT["vision_probe"] = None
    if REGISTRY.pop(TOOL_NAME, None) is not None:
        logger.info("look_at_screen 工具已注销（截屏链能力缺席）")
