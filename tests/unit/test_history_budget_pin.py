"""工具轮回传轮的历史窗口钉住。

回传轮里「正在回答的用户消息」已折进影子会话成为普通历史条目：连续几次大体量的回忆结果
会把它挤出 history_budget 的窗口，模型就不知道自己在回答什么。pin_event_id 让它不占预算、
必留，并让本轮较早的回忆往返在放不下时降级成折叠副本，而不是被丢弃（知识库往返用同一个
折叠函数，用例见 test_knowledge_fold.py；这里只守住折叠不了的输出照旧停止装箱）。

只用合成事件与折叠态，不依赖 Kernel；文件末尾是真实 ContextBuilder + translate 的组合用例。
"""

from __future__ import annotations

import copy

import pytest

from src.events import Event, new_event
from src.kernel.context import HISTORY_BUDGET_TOKENS, ContextBuilder
from src.llm.translate import translate
from src.projections.folded import FoldedMessage, FoldedSession

SID = "ses_pin"
QUESTION = "那次我们为什么决定改用方案B？"
FOLD_NOTE = "（原文已折叠；需要时可用 event_id 再次阅读）"


def _recall_output(tag, chars):
    """回忆工具输出：索引摘要 + 单独一行 ---- + 正文，总长恰好 chars。"""
    head = f"读取范围 {tag}；更早更晚都还有消息\n----\n[{tag}] 2026-12-02 10:00:00 AI\n"
    return head + "字" * (chars - len(head))


def _exchange(session, turn_ref, call_id, result_text, tool_name="conversation_read"):
    """按流序把一次工具往返 apply 进会话（同影子会话的做法），返回对应的历史条目。"""
    session.apply(new_event(
        "tool_call", SID, call_id=call_id, tool_name=tool_name, args={}, turn_ref=turn_ref))
    session.apply(new_event(
        "tool_result", SID, call_id=call_id, ok=True, result=result_text, turn_ref=turn_ref))
    return next(entry for entry in session.messages if entry.call_id == call_id)


def _session_in_flight(rounds, chars, *, older=0, tool_name="conversation_read"):
    """older 轮旧对话 → 用户问题 → rounds 次回忆往返（影子会话在回传轮的形态）。"""
    session = FoldedSession(SID)
    for index in range(older):
        session.apply(new_event(
            "message", SID, role="user", content=f"旧问题{index}", channel="web"))
        session.apply(new_event(
            "message", SID, role="assistant", content=f"旧回答{index}", channel="web",
            model="m"))
    asked = new_event("message", SID, role="user", content=QUESTION, channel="web")
    session.apply(asked)
    entries = [
        _exchange(session, asked.event_id, f"call_{n}", _recall_output(f"evt_{n}", chars),
                  tool_name)
        for n in range(rounds)
    ]
    return session, asked, entries


def _cost(entry):
    return len(entry.content) // 2


def _same(left, right):
    return len(left) == len(right) and all(a is b for a, b in zip(left, right))


def test_pinned_question_survives_a_tail_that_alone_fills_the_budget():
    session, asked, entries = _session_in_flight(rounds=6, chars=5900, older=2)

    plain = session.history_budget(HISTORY_BUDGET_TOKENS)
    pinned = session.history_budget(HISTORY_BUDGET_TOKENS, pin_event_id=asked.event_id)

    # 对照（修复前的行为）：两条整条往返就占满预算，问题和更早的历史全被挤出窗口
    assert all(entry.event_id != asked.event_id for entry in plain)
    # 钉住后：较早历史 → 问题 → 本轮往返，保持时间序
    at = [entry.event_id for entry in pinned].index(asked.event_id)
    assert [entry.content for entry in pinned[:at]] == [
        "旧问题0", "旧回答0", "旧问题1", "旧回答1"]
    tail = pinned[at + 1:]
    assert [entry.call_id for entry in tail] == [f"call_{n}" for n in range(6)]
    # 最新的两条整条保留（模型马上要读它们），更早的降级成折叠副本而不是被丢弃
    assert [bool(entry.tool_result.get("folded_recall")) for entry in tail] == (
        [True] * 4 + [False] * 2)
    assert tail[4] is entries[4] and tail[5] is entries[5]


def test_pinned_entry_is_free_even_when_it_alone_exceeds_the_budget():
    session = FoldedSession(SID)
    asked = new_event("message", SID, role="user", content="问" * 40_000, channel="web")
    session.apply(asked)  # 单独就占 20_000 token，远超 8_000 预算
    entries = [
        _exchange(session, asked.event_id, f"call_{n}", _recall_output(f"evt_{n}", 5900))
        for n in range(2)
    ]

    window = session.history_budget(HISTORY_BUDGET_TOKENS, pin_event_id=asked.event_id)

    # 问题必留且不占预算：本轮两条整条往返照样装得下
    assert window[0].event_id == asked.event_id
    assert _same(window[1:], entries)


def _entry(event_id, chars, *, kind="message"):
    return FoldedMessage(
        kind=kind, content="字" * chars, ts="2026-12-13T10:00:00+08:00", role="user",
        event_id=event_id)


def test_older_history_only_gets_the_budget_the_tail_left_and_keeps_the_stop_rule():
    session = FoldedSession(SID)
    session.messages = [
        _entry("evt_o1", 40), _entry("evt_o2", 40), _entry("evt_o3", 40),  # 各 20 token
        _entry("evt_q", 40),                                                 # 钉住的问题
        _entry("evt_t1", 120, kind="tool"),                                  # 本轮往返 60 token
    ]

    window = session.history_budget(100, pin_event_id="evt_q")

    # 本轮往返占 60，剩 40：较早历史装得下最新的两条，第三条装不下即停
    assert [entry.event_id for entry in window] == ["evt_o2", "evt_o3", "evt_q", "evt_t1"]
    # 对照：不钉住时问题自己要占 20，只剩 20，较早历史只装得下一条
    assert [entry.event_id for entry in session.history_budget(100)] == [
        "evt_o3", "evt_q", "evt_t1"]


def test_a_folded_copy_that_still_does_not_fit_stops_the_tail_without_holes():
    session, asked, entries = _session_in_flight(rounds=3, chars=5900)
    budget = _cost(entries[2]) + 1  # 只够最新一条整条往返，连折叠副本都放不下

    window = session.history_budget(budget, pin_event_id=asked.event_id)

    # 更早的往返不再装（窗口是连续后缀）：问题 + 最新一条
    assert [entry.event_id for entry in window][0] == asked.event_id
    assert _same(window[1:], [entries[2]])


@pytest.mark.parametrize(
    "tool_name",
    ["accounting_get_stats", "conversation_search", "knowledge_search", "knowledge_read"],
    ids=["non-recall-tool", "recall-output-without-separator",
         "knowledge-search-output-without-locators", "knowledge-read-output-without-locators"])
def test_tail_packing_stops_at_an_entry_that_cannot_be_folded(tool_name):
    session = FoldedSession(SID)
    asked = new_event("message", SID, role="user", content=QUESTION, channel="web")
    session.apply(asked)
    old = _exchange(session, asked.event_id, "call_old", _recall_output("evt_old", 5900))
    big = [
        _exchange(session, asked.event_id, f"call_big{n}", "字" * 7900, tool_name)
        for n in range(3)
    ]  # 每条约 3960 token，且没有可折叠的索引摘要

    window = session.history_budget(HISTORY_BUDGET_TOKENS, pin_event_id=asked.event_id)

    # 最新两条整条装满预算；第三条放不下又折叠不了：停止装箱，
    # 连更早、本来能折成副本的 old 也不再考虑——不留空洞
    assert window[0].event_id == asked.event_id
    assert _same(window[1:], big[1:])
    assert old not in window and big[0] not in window


def test_pinned_window_never_mutates_shadow_entries_or_the_pair_ledger():
    session, asked, entries = _session_in_flight(rounds=6, chars=5900, older=1)
    before = copy.deepcopy(session.to_dict())
    snapshots = [(entry, entry.content, entry.tool_result) for entry in entries]

    window = session.history_budget(HISTORY_BUDGET_TOKENS, pin_event_id=asked.event_id)

    copies = [entry for entry in window
              if entry.kind == "tool" and entry.tool_result.get("folded_recall")]
    assert len(copies) == 4  # 场景确实产生了折叠副本
    # 副本是另建的对象；影子条目、其 tool_result、配对台账和序列化面都没有任何变化
    assert not any(copy_ is entry for copy_ in copies for entry in entries)
    assert session.to_dict() == before
    for entry, content, result in snapshots:
        assert entry.content == content and entry.tool_result is result
        assert "folded_recall" not in result and FOLD_NOTE not in result["result"]
        assert "folded_recall" not in session.tool_pairs[entry.call_id].result
    # 副本带的是折叠后的索引摘要，不带正文
    assert all(FOLD_NOTE in copy_.content and "字字字" not in copy_.content for copy_ in copies)


@pytest.mark.parametrize("budget", [0, 5, 400, 3000, HISTORY_BUDGET_TOKENS])
def test_pin_none_or_unknown_equals_the_plain_call_and_the_summary_stays_first(budget):
    session, asked, _entries = _session_in_flight(rounds=3, chars=2000, older=3)
    session.apply(Event(
        event_id="evt_cmp", ts="2026-12-13T10:00:00+08:00", version=1,
        type="context_compressed", session_id=SID,
        payload={"kept_until": "2000-01-01T00:00:00+08:00", "summary_ref": "摘要正文"}))
    expected = session.history_budget(budget)

    for pin in (None, "evt_missing", "evt_cmp", ""):  # evt_cmp 是摘要条目：不在非摘要条目里
        assert _same(session.history_budget(budget, pin_event_id=pin), expected)

    pinned = session.history_budget(budget, pin_event_id=asked.event_id)
    assert pinned[0].kind == "summary" and pinned[0].content == "摘要正文"
    assert sum(1 for entry in pinned if entry.kind == "summary") == 1


def test_a_pin_on_the_last_entry_has_an_empty_tail():
    session, asked, _entries = _session_in_flight(rounds=0, chars=0, older=2)

    window = session.history_budget(HISTORY_BUDGET_TOKENS, pin_event_id=asked.event_id)

    assert [entry.content for entry in window] == [
        "旧问题0", "旧回答0", "旧问题1", "旧回答1", QUESTION]


# ---------------------------------------------------------------- ContextBuilder 接线


def test_return_round_context_keeps_the_user_question_after_six_large_recall_results():
    session, asked, _entries = _session_in_flight(rounds=6, chars=5900, older=3)
    builder = ContextBuilder("灵魂")

    ctx = builder.build(session, asked, with_current=False)
    messages = translate(ctx)

    # 问题还在，角色是 user，并且排在所有工具往返之前
    question_at = next(index for index, message in enumerate(messages)
                       if message["role"] == "user" and message["content"] == QUESTION)
    tool_at = next(index for index, message in enumerate(messages) if message["role"] == "tool")
    assert question_at < tool_at
    assert ctx.current is None  # 回传轮不会在往返之后把问题再渲染一次
    # 六次往返一条没丢：最新两条整条，更早的只剩索引摘要
    tool_messages = [message for message in messages if message["role"] == "tool"]
    assert len(tool_messages) == 6
    assert [FOLD_NOTE in message["content"] for message in tool_messages] == (
        [True] * 4 + [False] * 2)
    assert "字" * 100 in tool_messages[-1]["content"]
