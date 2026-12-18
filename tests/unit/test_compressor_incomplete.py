"""上下文压缩与未完成回复。

压缩把滚动历史里最旧的一段交给摘要模型。被停止或中断的 assistant 回复（折叠态条目
incomplete=True）落在这一段里时，必须继续带「回复未完成」标记：摘要模型把残篇当成已讲完
的回答，摘要就会写成「助手已经完整解释」，之后每一轮都继承这个错误。

只用合成事件与内存替身：不连 PostgreSQL，不读真实 data/。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.events import new_event
from src.kernel.compressor import _KEEP_RECENT_TOKENS, _SUMMARY_DIRECTIVE, ContextCompressor
from src.projections import folded as folded_unit

SID = "ses_compress"
# token 粗估 = 字数 // 2：这条恰好占满保留窗，排在它之前的条目全部落进候选段（被摘要的那一段）
FILLER = "字" * (2 * _KEEP_RECENT_TOKENS)
COMPLETE_ANSWER = "报销分三步：提交、审批、打款。"
CUT_ANSWER = "有三个原因：第一，材料不全；第二"
INCOMPLETE_LINE = f"[assistant（回复未完成，被中途打断）] {CUT_ANSWER}"


class CaptureLLM:
    """摘要模型替身：记录收到的上下文，返回固定摘要。"""

    model = "fake-compress"

    def __init__(self):
        self.contexts = []

    async def chat(self, ctx):
        self.contexts.append(ctx)
        yield SimpleNamespace(delta="摘要", call=None)


def _session(exchanges):
    """exchanges：[(提问, 回答, 回答是否未完成)]，按顺序经折叠规则 apply 进会话。"""
    session = folded_unit.FoldedSession(session_id=SID)
    for question, answer, incomplete in exchanges:
        asked = new_event("message", SID, role="user", content=question, channel="web")
        extra = {"incomplete": True} if incomplete else {}
        session.apply(asked)
        session.apply(new_event(
            "message", SID, role="assistant", content=answer, model="m", channel="web",
            turn_ref=asked.event_id, **extra))
    return session


def _compress(session):
    """压缩一次，返回摘要模型收到的上下文。"""
    llm = CaptureLLM()
    appended = []

    async def append(event):
        appended.append(event)

    assert asyncio.run(ContextCompressor(llm).compress(SID, session, append)) is True
    assert len(llm.contexts) == 1 and len(appended) == 1
    return llm.contexts[0]


def test_compress_labels_an_incomplete_assistant_reply_for_the_summariser():
    session = _session([
        ("介绍一下报销流程", COMPLETE_ANSWER, False),
        ("为什么会被退回", CUT_ANSWER, True),
        ("继续", FILLER, False),  # 占满保留窗：上面两轮都进候选段
    ])

    ctx = _compress(session)

    lines = ctx.history[0].content.split("\n")
    # 残篇带标记，角色仍是 assistant（摘要模型知道这是助手说过的话，只是没说完）
    assert INCOMPLETE_LINE in lines
    # 完整回答与用户发言的渲染不变：标记只落在未完成回复上
    assert f"[assistant] {COMPLETE_ANSWER}" in lines
    assert "[user] 为什么会被退回" in lines
    assert sum("回复未完成" in line for line in lines) == 1


def test_compress_directive_warns_about_cut_off_replies_only_when_one_is_being_summarised():
    cut_off_in_segment = _session([
        ("为什么会被退回", CUT_ANSWER, True),
        ("继续", FILLER, False),
    ])
    complete_only = _session([
        ("介绍一下报销流程", COMPLETE_ANSWER, False),
        ("继续", FILLER, False),
    ])
    # 残篇在保留窗里（本次不被摘要）：指令与渲染都不受影响
    cut_off_kept = _session([
        ("介绍一下报销流程", COMPLETE_ANSWER, False),
        ("为什么会被退回", FILLER, True),
    ])

    warned = _compress(cut_off_in_segment).system
    plain = [_compress(complete_only), _compress(cut_off_kept)]

    assert warned.startswith(_SUMMARY_DIRECTIVE) and warned != _SUMMARY_DIRECTIVE
    assert "回复未完成" in warned
    for ctx in plain:
        assert ctx.system == _SUMMARY_DIRECTIVE  # 没有残篇时指令逐字不变
        assert "回复未完成" not in ctx.history[0].content
