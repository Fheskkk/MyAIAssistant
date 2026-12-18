"""tools/imagegen.py ——image_gen 内置工具（条件注册面）。

与 @tool 装饰器注册的内置工具不同，image_gen 按能力装配：装配根在生图客户端
在场时调 activate_image_gen(client)（REGISTRY 直写，file_search 先例），客户端
缺席/摘除时调 deactivate_image_gen()（REGISTRY.pop，mcp_bridge 先例）——
REGISTRY 里「有无 image_gen」= 生图能力在不在（模型看不见即能力缺席）。

客户端是鸭子面（generate(prompt, *, size) → (bytes, ext, revised_prompt|None)
+ sizes/timeout_s 属性），本模块不 import src.image（tools 不横向依赖
器官；装配根注入）。客户端槽 _SLOT 只在 activate/deactivate 时整体换引用，
工具调用期只读（并发安全）。

执行：prompt 空白 / size 白名单外 → ValueError（执行边界降级 ok=false 错误文本，
客户端零调用零落盘）→ client.generate 经线程池 + 超时护栏（客户端 timeout_s +
余量）→ asset_store.save(bytes, ext, source="image_gen")（asset_store =
builtin._RUNTIME["asset_store"] 既有槽；storage/assets 是唯一写面）→ 返回 dict
{text, assets:[ast_id], revised_prompt?}——执行边界把 assets 抽进 tool_result 事件可选键。
失败（上游错/超时）异常上抛：落盘之前失败天然零残留，落盘后无失败点。

自主上下文白名单：image_gen 默认不进（只产资产，但调用即计费的外呼
动作——按写类工具闸门口径归类）。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from src.tools import builtin as _builtin
from src.tools.registry import REGISTRY, ToolEntry, ToolSchema

TOOL_NAME = "image_gen"

# 超时余量：客户端自身总预算（含轮询）之外给线程池调度留的缓冲
_TIMEOUT_MARGIN_S = 5.0
_FALLBACK_TIMEOUT_S = 120.0

_SLOT: dict = {"client": None}

_DESCRIPTION = (
    "根据文字描述生成一张图片，生成后图片会直接展示给用户。用户想要画图、生成"
    "插画/照片/海报等图像时调用。prompt 请写成段落级的详细场景描述：主体与动作、"
    "画面风格（如水彩/写实摄影/扁平插画）、光照与氛围、构图与视角、材质与色调，"
    "用完整句子描述，不要堆叠关键词标签；用户没说的细节由你合理补全。"
    "size 可选（宽x高，只能取枚举值；不传用默认尺寸）。"
)


def _parameters(sizes: tuple[str, ...]) -> dict:
    size_schema: dict = {"type": "string", "description": "图片尺寸（宽x高）"}
    if sizes:
        size_schema["enum"] = list(sizes)
    return {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "段落级详细场景描述"},
            "size": size_schema,
        },
        "required": ["prompt"],
    }


def _normalize_size(size: object) -> str:
    return str(size or "").strip().lower().replace("*", "x").replace("×", "x").replace(" ", "")


async def image_gen(prompt: str = "", size: str | None = None) -> dict:
    client = _SLOT["client"]
    if client is None:
        raise RuntimeError("生图渠道未装配（image_gen 当前不可用）")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 不能为空：请提供段落级的画面描述")
    sizes = tuple(getattr(client, "sizes", ()) or ())
    chosen = None
    if size not in (None, ""):
        chosen = _normalize_size(size)
        if sizes and chosen not in sizes:
            raise ValueError(f"size {size!r} 不在可选范围内（可选：{', '.join(sizes)}）")
    store = _builtin._RUNTIME.get("asset_store")
    if store is None:
        raise RuntimeError("资产存储未绑定（执行边界未装配）")
    timeout = float(getattr(client, "timeout_s", 0) or _FALLBACK_TIMEOUT_S) + _TIMEOUT_MARGIN_S
    data, ext, revised = await asyncio.wait_for(
        asyncio.to_thread(client.generate, prompt.strip(), size=chosen), timeout=timeout,
    )
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise RuntimeError("生图渠道返回空图片")
    ast_id = store.save(bytes(data), str(ext or "png"), source="image_gen")
    logger.info("image_gen 已生成并落盘：{} ({} bytes, ext={})", ast_id, len(data), ext)
    result: dict = {
        "text": f"图片已生成并展示给用户（asset_id: {ast_id}）。",
        "assets": [ast_id],
    }
    if revised:
        result["revised_prompt"] = str(revised)
    return result


def activate_image_gen(client) -> None:
    """注册/换入 image_gen（幂等：同一客户端重复激活结果不变；新客户端整体换引用，
    schema 的 size 枚举随客户端声明集更新）。"""
    _SLOT["client"] = client
    REGISTRY[TOOL_NAME] = ToolEntry(
        schema=ToolSchema(
            name=TOOL_NAME,
            description=_DESCRIPTION,
            parameters=_parameters(tuple(getattr(client, "sizes", ()) or ())),
        ),
        fn=image_gen,
    )
    logger.info("image_gen 工具已注册（生图客户端在场）")


def deactivate_image_gen() -> None:
    """注销 image_gen（客户端摘除）：REGISTRY 缺席即能力缺席。幂等。"""
    _SLOT["client"] = None
    if REGISTRY.pop(TOOL_NAME, None) is not None:
        logger.info("image_gen 工具已注销（生图客户端缺席）")


def swap_image_client(client) -> None:
    """热更回调（装配根接 ImageConfigWatcher.on_swap）：在场 → activate；None → deactivate。"""
    if client is None:
        deactivate_image_gen()
    else:
        activate_image_gen(client)
