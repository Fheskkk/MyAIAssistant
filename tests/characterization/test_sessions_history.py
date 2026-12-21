"""会话折叠与历史窗口基线。

冻结的行为（单时间线）：
- 一个服务端只有一段折叠上下文：所有 message（不同来源标记/历史 ses_*/session_id NULL）
  都折入同一个折叠态，session_id 不参与聚合；
- tool_call/tool_result 以 call_id 配对成一条 tool 历史条目；
- context_compressed 用摘要替换旧史，摘要恒居历史头部；
- history_budget 从最新往回装，首个装不下即停（不留空洞）；
- event_id 去重保证重复 apply 幂等。
"""

from __future__ import annotations

from src.projections.folded import FoldedSession

TS1 = "2026-01-02T09:00:00+08:00"
TS2 = "2026-01-02T09:01:00+08:00"
TS3 = "2026-01-02T09:02:00+08:00"
TS4 = "2026-01-02T09:03:00+08:00"
TS5 = "2026-01-02T09:04:00+08:00"


def test_messages_from_every_source_fold_into_single_timeline(make_event):
    session = FoldedSession("timeline")

    own = make_event("evt_own", "message", "ses_a", TS1, role="user", content="旧会话消息", channel="web")
    other = make_event("evt_other", "message", "ses_b", TS2, role="user", content="另一来源消息", channel="web")
    proactive = make_event(
        "evt_proactive", "message", None, TS3,
        role="assistant", content="主动消息", model="m", channel="terminal", proactive=True,
    )
    session.apply(own)
    session.apply(other)
    session.apply(proactive)

    assert [m.content for m in session.messages] == ["旧会话消息", "另一来源消息", "主动消息"]
    assert [m.role for m in session.messages] == ["user", "user", "assistant"]


def test_tool_pair_is_one_history_entry(make_event):
    session = FoldedSession("ses_a")
    call = make_event(
        "evt_call", "tool_call", "ses_a", TS1,
        call_id="call_1", tool_name="fake_tool", args={"title": "买牛奶"},
    )
    result = make_event(
        "evt_result", "tool_result", "ses_a", TS2,
        call_id="call_1", ok=True, result="已记录",
    )

    session.apply(call)
    session.apply(result)

    assert len(session.messages) == 1
    entry = session.messages[0]
    assert entry.kind == "tool"
    assert entry.call_id == "call_1"
    assert "fake_tool" in entry.content
    assert "→ 已记录" in entry.content
    assert entry.tool_result == result.payload


def test_compression_keeps_summary_head_and_budget_stops_at_first_overflow(make_event):
    session = FoldedSession("ses_a")
    session.apply(make_event("evt_u1", "message", "ses_a", TS1, role="user", content="a" * 8, channel="web"))
    session.apply(make_event("evt_a1", "message", "ses_a", TS2, role="assistant", content="b" * 8, model="m", channel="web"))
    session.apply(
        make_event(
            "evt_cmp", "context_compressed", "ses_a", TS3,
            kept_until=TS2, summary_ref="摘要内容",
        )
    )
    session.apply(make_event("evt_u2", "message", "ses_a", TS4, role="user", content="c" * 10, channel="web"))
    session.apply(make_event("evt_a2", "message", "ses_a", TS5, role="assistant", content="d" * 10, model="m", channel="web"))

    window = session.history_budget(10)

    assert [m.kind for m in window] == ["summary", "message", "message"]
    assert [m.content for m in window] == ["摘要内容", "c" * 10, "d" * 10]
    assert session.summary == "摘要内容"


def test_apply_is_idempotent_by_event_id(make_event):
    session = FoldedSession("ses_a")
    event = make_event("evt_u1", "message", "ses_a", TS1, role="user", content="只出现一次", channel="web")

    session.apply(event)
    session.apply(event)

    assert [m.content for m in session.messages] == ["只出现一次"]


# ------------------------------------------------ incomplete 标记


def test_apply_message_carries_incomplete_flag_into_folded_message(make_event):
    session = FoldedSession("ses_a")
    session.apply(make_event(
        "evt_a1", "message", "ses_a", TS1,
        role="assistant", content="部分", model="m", channel="web", incomplete=True,
    ))
    session.apply(make_event(
        "evt_a2", "message", "ses_a", TS2,
        role="assistant", content="完整", model="m", channel="web",
    ))

    assert session.messages[0].incomplete is True
    assert session.messages[1].incomplete is False  # 缺键默认 False
