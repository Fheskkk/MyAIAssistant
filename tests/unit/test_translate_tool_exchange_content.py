"""历史里工具往返的 assistant 消息不得带调用摘要文本。

冻结的契约：
- kind="tool" 且携带结构化 tool_call payload（folded 对真实工具事件必然如此）→
  渲染出的 assistant 消息 content 必须为空字符串，工具名/参数只经 tool_calls
  字段传递；不得把 f"{name}({arguments})" 这类调用摘要塞进 content。
  真实事故（2026-12-27 生产日志）：模型反复在历史里看到自己 content 字段写过
  "avatar_play_motion({...})" 这种格式，会在新一轮回复正文里模仿复述，
  甚至卡入重复解码循环，被语音原样念出来。
- tool 消息（role="tool"）仍携带结果原文，不受影响——回归锚。
- 降级形态（无 tool_call payload）保留 [工具往返] 文本标记，不受影响——回归锚。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.llm.translate import _TOOL_MARK, translate
from src.projections.folded import FoldedMessage


def _ctx(history):
    return SimpleNamespace(system="灵魂", history=history, injected=[], current=None)


def test_translate_tool_exchange_assistant_content_is_empty():
    entry = FoldedMessage(
        kind="tool", content="avatar_play_motion({\"name\": \"狗尾巴草打开\"}) → 已下发",
        ts="2026-12-27T19:41:32+08:00", call_id="call_1",
        tool_call={"call_id": "call_1", "tool_name": "avatar_play_motion",
                   "args": {"name": "狗尾巴草打开"}},
        tool_result={"call_id": "call_1", "ok": True, "result": "已下发：动作「狗尾巴草打开」"},
    )

    messages = translate(_ctx([entry]))

    assistant_msg, tool_msg = messages[-2], messages[-1]
    assert assistant_msg["role"] == "assistant"
    assert assistant_msg["content"] == ""
    # 调用名/参数只活在 tool_calls 结构化字段里，不泄漏进 content
    assert assistant_msg["tool_calls"][0]["function"]["name"] == "avatar_play_motion"
    assert "avatar_play_motion" not in (assistant_msg["content"] or "")
    # 结果原文仍完整传给模型（tool 消息不受影响）
    assert tool_msg == {
        "role": "tool", "tool_call_id": "call_1",
        "content": "已下发：动作「狗尾巴草打开」",
    }


def test_translate_degraded_tool_exchange_keeps_text_mark():
    entry = FoldedMessage(
        kind="tool", content="某工具往返的渲染文本",
        ts="2026-12-27T19:41:32+08:00",
    )

    messages = translate(_ctx([entry]))

    assert messages[-1] == {"role": "user", "content": _TOOL_MARK + "某工具往返的渲染文本"}
