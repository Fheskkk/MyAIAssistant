"""tools/avatar_tools.py ——形象表情/动作工具（条件注册面）。

我是：让模型按名字调用当前 Live2D 形象自带的表情与动作——``avatar_set_expression``
（切换静态表情）、``avatar_play_motion``（播一次动作）、``avatar_clear_expression``
（清除表情）。名字来自模型文件（导入/加载时扫描，见 companion/capabilities.py），
本模块不编语义、不做模糊匹配。

注册形态照抄截屏链（``src/tools/screencap.py`` 的成熟形态）：装配根 main 注入
「当前激活形象能力读取」的鸭子面（provider）与「下发面」（dispatcher，web 适配器
``publish_avatar_action``）；形象当前没有对应 kind 的能力 → 工具不注册（模型看不见
= 不提供的准确含义）。形象切换后由装配根重建注册。

执行纪律（唯一判据 = 当前激活形象的清单，每次调用重读，不缓存）：
- 名字精确匹配（大小写敏感、无拼音/模糊）；
- kind 必须与工具匹配（动作工具不接受表情名，反之亦然）；
- ``supported == false`` 直接拒绝（混不出来的表情别用）；
- 服务端节流：表情间隔 ≥1000ms、动作 ≥400ms，超频不排队、返回可读拒绝；
- 无连接 → 返回「当前没有能显示形象的桌面端」（诚实缺席，不谎报成功）；
- 成功文案只说「已下发」——不承诺已渲染（客户端能力/前台状态由客户端决定）。
"""

from __future__ import annotations

import inspect
import time

from loguru import logger

from src.tools import registry as _registry
from src.tools.registry import REGISTRY, ToolEntry, ToolSchema

TOOL_SET_EXPRESSION = "avatar_set_expression"
TOOL_PLAY_MOTION = "avatar_play_motion"
TOOL_CLEAR_EXPRESSION = "avatar_clear_expression"

TOOL_NAMES = (TOOL_SET_EXPRESSION, TOOL_PLAY_MOTION, TOOL_CLEAR_EXPRESSION)

# 服务端节流（出厂常量，非配置键）：表情 ≥1000ms、动作 ≥400ms
EXPRESSION_MIN_INTERVAL_S = 1.0
MOTION_MIN_INTERVAL_S = 0.4

FADE_MS = 300            # 下发帧的淡入淡出建议值（客户端自行决定实现）
_ENUM_LIMIT = 32         # 名字数 ≤ 此值时全量进 enum；超出降级为字符串 + 描述预览
_DESCRIPTION_PREVIEW = 40
_THROTTLE_ENTRIES_MAX = 512

TEXT_NO_DESKTOP = "当前没有能显示形象的桌面端"

_SLOT: dict = {
    "provider": None,     # () -> (avatar_id, capabilities)；每次调用重读
    "dispatcher": None,   # async (session_id, *, avatar_id, action, capability_id, fade_ms) -> bool
    "clock": time.monotonic,
    "last": {},           # (session_id, "expression"|"motion") -> monotonic
}

_REPLY_HINT = "「已下发」只代表指令已发出，不代表画面已变化；回复用户时说已发出指令，不要打包票说画面已经变了。"
_SET_EXPRESSION_DESCRIPTION = (
    "切换当前 Live2D 形象的静态表情。只能用列表里的名字；这些名字来自模型文件本身，"
    "不保证代表某种情绪。新表情会覆盖上一个表情，需要恢复时调用 avatar_clear_expression。"
    "只想让画面有点变化时再用，不要每句都换。" + _REPLY_HINT
)
_PLAY_MOTION_DESCRIPTION = (
    "播放一次当前形象自带的动作（挥手、点头等，说完话或待机时更容易被看到）。"
    "空闲、眨眼、口型由运行时自动处理，不要用本工具。名字来自模型文件，"
    "括号里的序号只是组内位置，不代表含义。" + _REPLY_HINT
)
_CLEAR_EXPRESSION_DESCRIPTION = (
    "清除当前形象由 AI 设置的表情，回到模型默认表情。用户想恢复原样时调用。" + _REPLY_HINT
)


def _fail(text: str) -> _registry.ToolFailed:
    return _registry.ToolFailed(text)


# ---------------------------------------------------------------- 当前形象


def _current() -> tuple[str, list[dict]]:
    """读取当前激活形象的能力清单（每次调用重读；故障 = 可读拒绝）。"""
    provider = _SLOT["provider"]
    if provider is None:
        raise _fail("形象能力未装配（当前不可用）")
    try:
        value = provider()
    except Exception as exc:  # noqa: BLE001 — 读取故障不炸轮
        logger.warning("形象能力读取失败（按不可用处理）：{!r}", exc)
        raise _fail("当前形象能力读取失败，请稍后再试") from None
    if not value:
        raise _fail("当前没有激活的形象")
    avatar_id, capabilities = value
    return str(avatar_id or ""), [c for c in capabilities if isinstance(c, dict)]


def _names(capabilities: list[dict]) -> str:
    names = [str(item.get("name")) for item in capabilities if item.get("name")]
    return "、".join(names) if names else "无"


def _pick(capabilities: list[dict], name: str, kind: str, label: str) -> dict:
    """白名单三连校验：kind → supported → 精确名字；失败给出可读拒绝。"""
    candidates = [item for item in capabilities if item.get("kind") == kind]
    usable = [item for item in candidates if item.get("supported") is not False]
    for item in usable:
        if item.get("name") == name:
            return item
    if any(item.get("name") == name for item in candidates):
        raise _fail(f"「{name}」在当前形象里不支持（参数混合方式不受支持），换一个")
    if any(item.get("name") == name for item in capabilities):
        raise _fail(f"「{name}」不是{label}，{label}工具不接受这个名字")
    raise _fail(f"这个形象没有叫「{name}」的{label}（可用：{_names(usable)}）")


# ---------------------------------------------------------------- 节流


def _check_throttle(session_id: str | None, bucket: str, min_interval: float) -> None:
    last = _SLOT["last"]
    if len(last) > _THROTTLE_ENTRIES_MAX:  # 有界：极端多会话时整体重置（只影响体验）
        last.clear()
    now = _SLOT["clock"]()
    previous = last.get((session_id, bucket))
    if previous is not None and now - previous < min_interval:
        raise _fail(
            "刚刚已经换过表情了，等一下再换"
            if bucket == "expression"
            else "刚刚已经做过动作了，等一下再做"
        )


def _mark_throttle(session_id: str | None, bucket: str) -> None:
    _SLOT["last"][(session_id, bucket)] = _SLOT["clock"]()


# ---------------------------------------------------------------- 下发


async def _dispatch(*, avatar_id: str, action: str, capability_id: str | None) -> None:
    """经注入的下发面推一帧（异步/同步鸭子面都接）；无连接 = 可读拒绝。"""
    dispatcher = _SLOT["dispatcher"]
    if dispatcher is None:
        raise _fail(TEXT_NO_DESKTOP)
    session_id = _registry.current_session_id()
    try:
        delivered = dispatcher(
            session_id,
            avatar_id=avatar_id,
            action=action,
            capability_id=capability_id,
            fade_ms=FADE_MS,
        )
        if inspect.isawaitable(delivered):
            delivered = await delivered
    except Exception as exc:  # noqa: BLE001 — 下发故障不炸轮
        logger.warning("形象动作下发失败（{} / {}）：{!r}", action, capability_id, exc)
        raise _fail("形象动作下发失败，请稍后再试") from None
    if not delivered:
        raise _fail(TEXT_NO_DESKTOP)


# ---------------------------------------------------------------- 工具本体


async def avatar_set_expression(name: str) -> str:
    """切换静态表情：校验 → 节流 → 下发（只说「已下发」，不承诺已渲染）。"""
    avatar_id, capabilities = _current()
    capability = _pick(capabilities, name, "expression_toggle", "表情")
    session_id = _registry.current_session_id()
    _check_throttle(session_id, "expression", EXPRESSION_MIN_INTERVAL_S)
    await _dispatch(
        avatar_id=avatar_id, action="expression_on", capability_id=capability["id"]
    )
    _mark_throttle(session_id, "expression")
    return f"已下发：表情「{capability['name']}」"


async def avatar_play_motion(name: str) -> str:
    """播放一次动作：校验 → 节流 → 下发。"""
    avatar_id, capabilities = _current()
    capability = _pick(capabilities, name, "action", "动作")
    session_id = _registry.current_session_id()
    _check_throttle(session_id, "motion", MOTION_MIN_INTERVAL_S)
    await _dispatch(
        avatar_id=avatar_id, action="motion", capability_id=capability["id"]
    )
    _mark_throttle(session_id, "motion")
    return f"已下发：动作「{capability['name']}」"


async def avatar_clear_expression() -> str:
    """清除 AI 设置的表情（无能力参数，客户端 clearExpressions 恒可用时即注册）。"""
    avatar_id, _capabilities = _current()
    await _dispatch(avatar_id=avatar_id, action="clear_expressions", capability_id=None)
    return "已下发：清除表情"


# ---------------------------------------------------------------- 注册面


def _schema(name: str, description: str, names: list[str]) -> ToolSchema:
    """名字进 enum（≤32）；过多时降级字符串参数，描述里列前 40 个（零新工具）。"""
    if not names:
        parameters = {"type": "object", "properties": {}}
        return ToolSchema(name=name, description=description, parameters=parameters)
    if len(names) <= _ENUM_LIMIT:
        name_schema: dict = {"type": "string", "enum": list(names)}
        text = description
    else:
        preview = "、".join(names[:_DESCRIPTION_PREVIEW])
        name_schema = {"type": "string"}
        text = f"{description}（可用名字较多，前 {_DESCRIPTION_PREVIEW} 个：{preview}；不确定时先问用户）"
    parameters = {
        "type": "object",
        "properties": {"name": name_schema},
        "required": ["name"],
    }
    return ToolSchema(name=name, description=text, parameters=parameters)


def _unregister() -> None:
    for name in TOOL_NAMES:
        REGISTRY.pop(name, None)


def activate_avatar_tools(provider, dispatcher) -> None:
    """按当前能力条件注册（幂等）：无对应 kind 的工具不注册（模型不可见）。

    provider：() -> (avatar_id, capabilities)；dispatcher：下发给该会话全部连接，
    返回 False = 无连接。任一缺席 = 全部注销（声明式缺席）。
    """
    _SLOT["provider"] = provider
    _SLOT["dispatcher"] = dispatcher
    _SLOT["last"] = {}
    if not callable(provider) or dispatcher is None:
        _unregister()
        logger.info("avatar 形象工具不注册（能力读取或下发面缺席）")
        return
    try:
        _avatar_id, capabilities = provider()
    except Exception as exc:  # noqa: BLE001 — 能力读取故障 = 不注册（不炸启动）
        logger.warning("avatar 形象能力读取失败（工具不注册）：{!r}", exc)
        _unregister()
        return
    capabilities = [item for item in capabilities if isinstance(item, dict)]
    expression_names = [
        str(item["name"]) for item in capabilities
        if item.get("kind") == "expression_toggle"
        and item.get("supported") is not False and item.get("name")
    ]
    motion_names = [
        str(item["name"]) for item in capabilities
        if item.get("kind") == "action"
        and item.get("supported") is not False and item.get("name")
    ]
    has_clear = bool(expression_names) or any(
        item.get("kind") == "clear_expressions" and item.get("supported") is not False
        for item in capabilities
    ) or any(item.get("kind") == "expression_toggle" for item in capabilities)
    _unregister()
    if expression_names:
        REGISTRY[TOOL_SET_EXPRESSION] = ToolEntry(
            schema=_schema(
                TOOL_SET_EXPRESSION, _SET_EXPRESSION_DESCRIPTION, expression_names
            ),
            fn=avatar_set_expression,
        )
    if motion_names:
        REGISTRY[TOOL_PLAY_MOTION] = ToolEntry(
            schema=_schema(TOOL_PLAY_MOTION, _PLAY_MOTION_DESCRIPTION, motion_names),
            fn=avatar_play_motion,
        )
    if has_clear:
        REGISTRY[TOOL_CLEAR_EXPRESSION] = ToolEntry(
            schema=_schema(TOOL_CLEAR_EXPRESSION, _CLEAR_EXPRESSION_DESCRIPTION, []),
            fn=avatar_clear_expression,
        )
    if expression_names or motion_names or has_clear:
        logger.info(
            "avatar 形象工具已注册（表情 {} 个 / 动作 {} 个 / 清除 {}）",
            len(expression_names), len(motion_names), "有" if has_clear else "无",
        )
    else:
        logger.info("avatar 形象工具不注册（当前形象没有表情/动作能力）")


def deactivate_avatar_tools() -> None:
    """注销全部形象工具（无形象/无能力/装配缺席）：REGISTRY 缺席即能力缺席。幂等。"""
    _SLOT["provider"] = None
    _SLOT["dispatcher"] = None
    _SLOT["last"] = {}
    popped = [name for name in TOOL_NAMES if REGISTRY.pop(name, None) is not None]
    if popped:
        logger.info("avatar 形象工具已注销（能力缺席）：{}", ", ".join(popped))
