"""tools/imagelook.py ——look_image 内置工具（条件注册面）。

模型主动重看一张对话里出现过的图片：与 image_gen 同款按能力装配——
装配根在「看图能力」在场（vision 角色客户端，或 chat 绑定原生视觉时以 chat 配置
构造的同形客户端）时调 activate_look_image(client)，缺席时 deactivate_look_image()；
REGISTRY 里「有无 look_image」= 看图能力在不在（模型看不见即能力缺席）。

客户端是鸭子面（transcribe(image, *, mime, prompt) -> str + 可选 timeout 属性——
llm/vision.VisionClient 形态），本模块不 import src.llm（tools 不横向依赖
器官；装配根注入）。

越权守卫（口径：满足任一即可查看——
  ① asset_id 是**整条全局时间线**事件流中在场引用的图片资产：message
     asset_kind="image" 的 assets，或 tool_result 的 assets（如 image_gen 产物）；
  ② asset_id 被**已开启 AI 访问授权**的图库在架条目引用（`bind_gallery_ref_checker`
     注入的守卫；未注入/未开启授权 = 不放行）。
  语音资产（message 无 asset_kind）不算图片；不按 session_id 过滤。未通过守卫 →
  ToolRejected（ok=false）且**零读盘**（守卫先于资产读取）。session_id 仅保留作为
  注入缝的兼容入参，不参与过滤。
通过 → asset_store.load 读字节（storage/assets 唯一读面）→ 魔数复核是图片 →
客户端单轮调用（模板 + question + 图片段，不过 translate）→ 回答文本（str，无新
assets、零文件写、零事件落账——只读感官；tool_result 由执行边界照常落）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from loguru import logger

from src.storage import assets as _assets
from src.storage.reader import iter_events
from src.tools import builtin as _builtin
from src.tools import registry as _registry
from src.tools.registry import REGISTRY, ToolEntry, ToolRejected, ToolSchema

TOOL_NAME = "look_image"

_IMAGE_ASSET_KIND = "image"
_TIMEOUT_MARGIN_S = 5.0
_FALLBACK_TIMEOUT_S = 60.0
_DEFAULT_QUESTION = "请详细描述这张图片的内容。"
# 调用模板只承载调用方的 question（提示词中间层不加）
_PROMPT_TEMPLATE = "请仔细查看这张图片，回答下面的问题。\n问题：{question}"

_SLOT: dict = {"client": None, "resolve_ref": None, "extra_ref_check": None}

_DESCRIPTION = (
    "查看一张图片并回答关于它的问题（图片可来自对话中出现过的用户图/生成图，"
    "也可来自已开启 AI 访问授权的图库中的照片）。"
    "需要核对图片细节（文字、数字、颜色、位置、人物外观、数量等）而文字信息不够时调用。"
    "asset_id 取自对话中的 asset_id（ast_ 开头）或 gallery_list 返回的 asset_id；"
    "question 写清楚要看什么。"
)

_PARAMETERS = {
    "type": "object",
    "properties": {
        "asset_id": {"type": "string", "description": "图片资产 id（ast_ 开头）"},
        "question": {"type": "string", "description": "关于这张图片要回答的问题"},
    },
    "required": ["asset_id"],
}


def timeline_image_referenced(root, asset_id: str) -> bool:
    """整条时间线事件流是否以图片语义引用该资产（缺省 resolve_ref 的实现，只读）：
    message 携 asset_kind="image" 且 assets 含该 id，或 tool_result 的 assets 含该 id
    （image_gen 产物——tool_result 资产通道当前唯一生产者）。语音资产
    （message 无 asset_kind）不算图片；不按 session_id 过滤，旧 ses_* 与各来源均可见。"""
    if root is None or not asset_id:
        return False
    for event in iter_events(Path(root)):
        payload = event.payload or {}
        refs = payload.get("assets")
        if not isinstance(refs, list) or asset_id not in refs:
            continue
        if event.type == "message" and payload.get("asset_kind") == _IMAGE_ASSET_KIND:
            return True
        if event.type == "tool_result":
            return True
    return False


def _default_resolve_ref(session_id: str, asset_id: str) -> bool:
    del session_id  # 单时间线：不做会话过滤
    return timeline_image_referenced(_builtin._RUNTIME.get("root"), asset_id)


def bind_gallery_ref_checker(fn) -> None:
    """装配根注入「图库在架且已授权 AI 访问」的资产引用判定 ``fn(asset_id) -> bool``。

    独立于 ``resolve_ref`` 保存：切换 vision 客户端（activate/deactivate）不影响本钩子；
    传 None 解绑。判定异常一律在 ``look_image`` 侧失败关闭。
    """
    _SLOT["extra_ref_check"] = fn


def gallery_asset_ref_checker(store, access):
    """生成图库资产查看守卫：资产须被某个 ``ai_access=true`` 图库的在架条目引用。"""
    def _check(asset_id: str) -> bool:
        key = str(asset_id or "").strip()
        if not key or store is None or access is None:
            return False
        try:
            items = store.items_by_asset(key)
        except Exception:  # noqa: BLE001 — 存储故障 = 失败关闭
            return False
        for item in items or []:
            lib = str(item.get("library_id") or "").strip()
            if not lib:
                continue
            try:
                if access.is_authorised(lib) is True:
                    return True
            except Exception:  # noqa: BLE001 — 授权故障 = 不凭该条放行
                continue
        return False

    return _check


async def look_image(asset_id: str = "", question: str = "") -> str:
    client = _SLOT["client"]
    if client is None:
        raise RuntimeError("看图能力未装配（look_image 当前不可用）")
    asset_id = asset_id.strip() if isinstance(asset_id, str) else ""
    session_id = _registry.current_session_id()
    resolve = _SLOT["resolve_ref"] or _default_resolve_ref
    # 越权守卫先于任何资产读盘（防任意 ast_id 探测）：对话图片引用 或 已授权图库在架引用
    allowed = bool(
        asset_id and await asyncio.to_thread(resolve, session_id, asset_id)
    )
    if not allowed and asset_id:
        extra = _SLOT.get("extra_ref_check")
        if extra is not None:
            try:
                allowed = bool(await asyncio.to_thread(extra, asset_id))
            except Exception:  # noqa: BLE001 — 守卫异常失败关闭
                allowed = False
    if not asset_id or not allowed:
        raise ToolRejected("拒绝：该 asset_id 不是对话中出现过的图片，也不在已授权图库中，无法查看")
    store = _builtin._RUNTIME.get("asset_store")
    if store is None:
        raise RuntimeError("资产存储未绑定（执行边界未装配）")
    loaded = store.load(asset_id)
    if loaded is None:
        raise RuntimeError("图片资产已不存在，无法查看")
    data, ext = loaded
    sniffed = _assets.sniff_image_ext(data)
    if sniffed is None:
        raise RuntimeError("该资产不是可识别的图片")
    mime = _assets.image_media_type(ext) or _assets.image_media_type(sniffed)
    asked = question.strip() if isinstance(question, str) and question.strip() else _DEFAULT_QUESTION
    timeout = float(getattr(client, "timeout", 0) or _FALLBACK_TIMEOUT_S) + _TIMEOUT_MARGIN_S
    answer = await asyncio.wait_for(
        asyncio.to_thread(client.transcribe, data, mime=mime,
                          prompt=_PROMPT_TEMPLATE.format(question=asked)),
        timeout=timeout,
    )
    answer = str(answer or "").strip()
    if not answer:
        raise RuntimeError("看图渠道返回空回答")
    logger.info("look_image 已回答：{}（{} bytes）", asset_id, len(data))
    return answer


def activate_look_image(client, resolve_ref=None) -> None:
    """注册/换入 look_image（幂等）。resolve_ref(session_id, asset_id) -> bool 为
    越权守卫判定缝（装配侧注入；None = 缺省扫整条全局时间线事件流）。"""
    _SLOT["client"] = client
    _SLOT["resolve_ref"] = resolve_ref
    REGISTRY[TOOL_NAME] = ToolEntry(
        schema=ToolSchema(name=TOOL_NAME, description=_DESCRIPTION,
                          parameters=dict(_PARAMETERS)),
        fn=look_image,
    )
    logger.info("look_image 工具已注册（看图能力在场）")


def deactivate_look_image() -> None:
    """注销 look_image（看图能力缺席）：REGISTRY 缺席即能力缺席。幂等。"""
    _SLOT["client"] = None
    _SLOT["resolve_ref"] = None
    if REGISTRY.pop(TOOL_NAME, None) is not None:
        logger.info("look_image 工具已注销（看图能力缺席）")
