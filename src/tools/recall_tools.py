"""对话原文工具适配层：只做参数/结果转换，业务规则归 RecallService。

主对话按需检索、续读用户可见的历史对话原文（只含用户消息和展示给用户的回复）。
服务由装配根注入（bind）；缺席时返回明确的降级说明，失败时返回可解释的失败说明，
都不抛异常、不编造结果，也不 fallback 到别的数据源。工具函数是 async，服务调用经
asyncio.to_thread 放进线程池，避免数据库与 embedding 的同步 I/O 阻塞事件循环。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from src.tools.registry import REGISTRY, current_turn_ref, tool

_RUNTIME: dict = {}

RECALL_TOOL_NAMES = frozenset({"conversation_search", "conversation_read"})

_UNBOUND_TEXT = (
    "（对话原文检索未接入：当前无法查询历史对话原文；请基于当前对话回答，不要编造。）"
)

_READING_RULES = (
    "阅读规则：孤立的一句话常常不足以判断，需要时用结果里的 event_id 调用 conversation_read "
    "续读前后文；找原因多向前读，找结果或变化多向后读，具体方向由你判断；"
    "问题跨越很长的时间时，换检索词或加 since/until 时间范围重新检索，不要沿时间线扫读全部历史；"
    "历史原文只证明当时说过什么，不等于现在仍然有效；证据不足时说明不确定，不要猜测补全缺失的过程。"
)

_SEARCH_DESCRIPTION = (
    "检索与用户的历史对话原文，用于回忆过去聊过什么、当时怎么说的、约定过什么。"
    "只含用户消息和你展示给用户的回复，不含工具调用过程、任务内部过程和系统提示；只读。"
    "参数：query（检索词或自然语言问题，必填）；k（返回消息条数 1–10，默认 5）；"
    "since、until（可选，北京时间的 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM:SS；since 含、until 不含，"
    "纯日期的 until 表示到该日结束）；role（可选，user 或 assistant，只查某一方的消息）。"
    "返回：先是索引摘要（开头注明时间为北京时间，列出各段的范围、命中消息和 event_id），再是正文；"
    "每条消息的头行为 [event_id] 时间 用户|AI，命中的消息末尾标注“（命中）”，"
    "每条命中消息附带时间线上紧邻的前一条和后一条消息。结果里的 event_id 可交给 conversation_read 续读。"
    + _READING_RULES
)

_READ_DESCRIPTION = (
    "以 event_id 为锚点续读历史对话原文（只含用户消息和你展示给用户的回复，不含工具调用过程和系统提示）；只读。"
    "event_id 来自 conversation_search 或本工具的结果。参数：event_id（必填）；"
    "direction：before（锚点之前 count 条，不含锚点）、after（锚点之后 count 条，不含锚点）、"
    "around（锚点居中，含锚点共 count 条，默认）、message（读锚点这条长消息从第 part 段起的内容）；"
    "count（条数 1–20，默认 6）；part（direction=message 时的起始段号，从 0 起，默认 0）。"
    "返回实际读取范围（首尾 event_id 与时间）以及更早、更晚是否还有消息；单次输出有字数上限，"
    "达到上限时停在消息边界并说明可从哪条继续；过长的消息默认只显示一部分，"
    "用 direction=message 分段读全文。"
    + _READING_RULES
)


def bind(*, service=None) -> None:
    """注入（或解除）对话原文服务；可重复调用，None 表示解除。"""
    if service is None:
        _RUNTIME.pop("service", None)
    else:
        _RUNTIME["service"] = service


def bound_service():
    """当前绑定的 RecallService；未绑定返回 None（随 bind() 的最近一次调用变化）。"""
    return _RUNTIME.get("service")


def soul_lookback_schemas() -> list:
    """灵魂回看用的两个只读工具 schema（conversation_search、conversation_read）。

    取自注册表的同一份定义（与主对话看到的措辞逐字一致，不另造描述）；注册表里
    缺某个工具时跳过它（理论上不会发生，@tool 装饰器已在模块导入时注册两者）。
    """
    return [
        entry.schema for name in sorted(RECALL_TOOL_NAMES)
        if (entry := REGISTRY.get(name)) is not None
    ]


async def _call(tool_name: str, method: str, *args, **kwargs) -> str:
    """调用服务方法；服务缺席或失败时返回降级文案，不让异常炸掉对话轮。"""
    service = _RUNTIME.get("service")
    if service is None:
        logger.warning("{} 服务缺席（对话原文库未装配），降级说明文案", tool_name)
        return _UNBOUND_TEXT
    try:
        return str(await asyncio.to_thread(getattr(service, method), *args, **kwargs))
    except Exception as exc:  # noqa: BLE001 — 检索失败 = 可解释降级（不炸轮）
        logger.warning("{} 失败（降级说明）：{!r}", tool_name, exc)
        return f"（对话原文检索失败：{exc.__class__.__name__}；请勿编造检索结果。）"


@tool(
    "conversation_search",
    _SEARCH_DESCRIPTION,
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索词或自然语言问题"},
            "k": {"type": "integer", "minimum": 1, "maximum": 10},
            "since": {"type": "string", "description": "起始时间（含），北京时间，如 2026-12-01 或 2026-12-01T09:30:00"},
            "until": {"type": "string", "description": "截止时间（不含），北京时间；纯日期表示到该日结束"},
            "role": {"type": "string", "enum": ["user", "assistant"]},
        },
        "required": ["query"],
    },
)
async def conversation_search(query: str, k: int = 5, since: str | None = None,
                              until: str | None = None, role: str | None = None) -> str:
    # 触发本轮的用户提问在检索前已落账，不是“过去的对话”：排除它，免得它占掉一个 k 名额。
    # 在协程里读取并显式传给服务（服务不依赖工具注册表的上下文）；没有当前轮时不传该参数。
    turn_ref = current_turn_ref()
    extra = {"exclude_event_ids": (turn_ref,)} if turn_ref else {}
    return await _call("conversation_search", "search", query, k,
                       since=since, until=until, role=role, **extra)


@tool(
    "conversation_read",
    _READ_DESCRIPTION,
    {
        "type": "object",
        "properties": {
            "event_id": {"type": "string", "description": "锚点消息的 event_id，来自检索或续读结果"},
            "direction": {"type": "string", "enum": ["before", "after", "around", "message"]},
            "count": {"type": "integer", "minimum": 1, "maximum": 20},
            "part": {"type": "integer", "minimum": 0},
        },
        "required": ["event_id"],
    },
)
async def conversation_read(event_id: str, direction: str = "around", count: int = 6,
                            part: int = 0) -> str:
    return await _call("conversation_read", "read", event_id, direction, count, part)
