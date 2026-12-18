"""主对话 system 段的当前日期行。

回忆工具的 since/until 与账本的业务日期都要模型按北京时间填写，但 system 段没有任何日期
来源（今日视图在空日渲染为空）。ContextBuilder.build 在 SYSTEM_DIRECTIVES 之后追加一行
「当前日期（北京时间）：YYYY-MM-DD 星期X」；只有日期，同一天内 system 前缀保持不变。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.common.timeutil import SHANGHAI
from src.events import new_event
from src.kernel import context as context_module
from src.kernel.context import SYSTEM_DIRECTIVES, ContextBuilder
from src.llm.translate import translate
from src.projections.folded import FoldedSession

SID = "ses_date"
NOON = datetime(2026, 12, 13, 12, 0, tzinfo=SHANGHAI)  # 2026-12-13 是星期日
DATE_LINE = "当前日期（北京时间）：2026-12-13 星期日"


def _event(**extra):
    return new_event("message", SID, role="user", content="上周三聊了什么", channel="web", **extra)


def _system(builder, **kwargs):
    return builder.build(FoldedSession(SID), _event(), **kwargs).system


def test_date_line_precedes_the_today_view_and_the_library_prompt():
    seen_days = []

    def today_view(day, budget):
        seen_days.append(day)
        return "【今日】喝水提醒"

    plan = SimpleNamespace(system_prompt="库提示词")
    builder = ContextBuilder(
        "灵魂文本", today_source=SimpleNamespace(today_view=today_view),
        generation_plan_source=lambda library_id: plan, now=lambda: NOON)
    event = _event(library_id="lib_1")

    system = builder.build(FoldedSession(SID), event).system

    assert system == (
        f"灵魂文本\n\n{SYSTEM_DIRECTIVES}\n\n{DATE_LINE}\n\n【今日】喝水提醒\n\n库提示词")
    assert seen_days == [date(2026, 12, 13)]  # 今日视图与日期行用的是同一次时间读数


def test_date_line_is_present_on_return_rounds_and_in_the_translated_system_message():
    builder = ContextBuilder("灵魂文本", now=lambda: NOON)
    session, event = FoldedSession(SID), _event()
    session.apply(event)

    first = builder.build(session, event)
    returned = builder.build(session, event, with_current=False)

    assert first.system == returned.system
    assert translate(returned)[0] == {"role": "system", "content": returned.system}
    assert DATE_LINE in translate(returned)[0]["content"]


def test_same_day_prefix_is_stable_and_the_next_day_changes_it():
    morning = datetime(2026, 12, 13, 0, 0, 1, tzinfo=SHANGHAI)
    night = datetime(2026, 12, 13, 23, 59, 59, tzinfo=SHANGHAI)
    tomorrow = night + timedelta(seconds=2)

    systems = [_system(ContextBuilder("灵魂", now=lambda at=at: at))
               for at in (morning, night, tomorrow)]

    assert systems[0] == systems[1]  # 不含时刻：缓存友好
    assert systems[2] != systems[1]
    assert systems[2].endswith("当前日期（北京时间）：2026-12-14 星期一")


@pytest.mark.parametrize("offset,name", list(enumerate("一二三四五六日")))
def test_weekday_names_cover_the_whole_week(offset, name):
    monday = datetime(2026, 12, 7, 9, 0, tzinfo=SHANGHAI)

    system = _system(ContextBuilder("灵魂", now=lambda: monday + timedelta(days=offset)))

    assert system.endswith(f"当前日期（北京时间）：2026-12-{7 + offset:02d} 星期{name}")


def test_clock_readings_are_converted_to_beijing_time():
    utc_evening = datetime(2026, 12, 12, 17, 30, tzinfo=timezone.utc)  # 北京时间 12-13 01:30
    naive = datetime(2026, 12, 13, 8, 0)  # 无时区：按北京时间解释

    assert _system(ContextBuilder("灵魂", now=lambda: utc_evening)).endswith(DATE_LINE)
    assert _system(ContextBuilder("灵魂", now=lambda: naive)).endswith(DATE_LINE)


def test_default_clock_is_the_beijing_clock_and_can_be_monkeypatched(monkeypatch):
    builder = ContextBuilder("灵魂")  # 不注入时钟：走真实北京时间
    assert re.search(
        r"当前日期（北京时间）：\d{4}-\d{2}-\d{2} 星期[一二三四五六日]$", _system(builder))

    monkeypatch.setattr(context_module, "_beijing_now", lambda: NOON)  # 构造之后替换也生效

    assert _system(builder).endswith(DATE_LINE)
