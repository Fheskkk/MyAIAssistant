"""llm/chat.py ——LLM 调用出口的数据契约：StreamChunk / ToolCallRequest /
ReviewDecision。

 我是：调用环的流式交付单位定义——provider
无关（哪家 API 的流都被归一成 delta 序列）。我不是：调用实现（providers.py
持有协议与真实客户端）、也不是翻译（translate.py）。

StreamChunk（契约）：delta=文本增量；call=工具调用请求（模型发起工具调用时由
provider 产出）。纯工具调用的块 delta=None。

ToolCallRequest（接入）：call_id 缺省即生成（arch call_ 前缀，
default_factory 每请求唯一——kernel 边界再做前缀归一，双保险）；字段未冻结
面（只冻结类型名），字段带默认值（kwargs/位置序稳定）。

ReviewDecision（接入， 契约 decision.should_act）：主动行为审查
（该不该发、说什么）的输出单位——llm.review(ctx) 的返回形态。真实客户端经
parse_review_decision 从模型 JSON 输出解析；kernel 直接读取 should_act 与 reply。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from src.events import new_call_id


@dataclass
class ToolCallRequest:
    """一次工具调用请求（call_id 缺省即生成，arch ID 规范）。"""

    call_id: str = field(default_factory=new_call_id)
    tool_name: str = ""
    args: dict = field(default_factory=dict)


@dataclass
class StreamChunk:
    """流式交付单位：文本增量填 delta，工具调用请求填 call，图片输出填 images。

    原生图片输出（主对话模型自带生图）：images 每项为
    ``{"data_b64": str, "media_type": str}``（OpenAI 兼容回包里的 data URL 解码后
    的形态），与文本/工具调用可同时出现。
    """

    delta: str | None = None
    call: ToolCallRequest | None = None
    images: list[dict] | None = None


@dataclass
class ReviewDecision:
    """主动行为审查决定（decision.should_act / 决定文本）。

    should_act=False = 安静（不主动打扰）；True 时 reply = 要主动发送的文本。
    """

    should_act: bool
    reply: str = ""


def parse_review_decision(text: str) -> ReviewDecision:
    """模型审查输出 → ReviewDecision（JSON 对象契约 + 降级保守安静）。

    输出契约（kernel 侧审查提示词约定）：{"should_act": bool, "reply": str}。
    解析容错沿用提炼管道同款思路：```json 围栏剥离 + 括号截取；整体解析失败
    或 should_act 缺失 → 保守安静（should_act=False，宁失话不扰人——主动消息
    的失败方向），原文本进 reply 备查（日志与遥测面）。
    """
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = "\n".join(
            line for line in raw.split("\n") if not line.strip().startswith("```")
        ).strip()
    candidate, start, end = raw, raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        candidate = raw[start : end + 1]
    try:
        obj = json.loads(candidate)
    except ValueError:
        return ReviewDecision(should_act=False, reply=raw)  # 保守安静，原文备查
    if not isinstance(obj, dict):
        return ReviewDecision(should_act=False, reply=raw)
    should = obj.get("should_act")
    reply = obj.get("reply")
    return ReviewDecision(
        should_act=bool(should) if isinstance(should, bool) else False,
        reply=str(reply) if isinstance(reply, str) else "",
    )
