"""common/recurrence.py ——recur 重算纯函数（唯一合法重算点的算法核）。

我是：纯计算（无 I/O 无时钟——fire_dt 由调用方给，holidays/workdays 两表由
holidays loader 给）。我不是：事件落账（intention_updated 的 append 归 kernel）、
不是日历表装载（common/holidays.py）。

规则集 = 白名单五形态冻结（红线：不做全量 rrule）：
- daily                次日
- workday              下一工作日（weekday<5 且不在 holidays；在 workdays 的周末算工作日）
- weekly:<N>[,<N>...]  下一 weekday ∈ {N} 的日期（N=0..6，周一=0）
- monthly:<D>          下一「D 日」，月尾钳制（D > 当月天数 → 钳到月末）
- yearly:<MM-DD>       下一「MM-DD」，平年钳制（02-29 遇非闰年 → 钳 02-28）

「下一 occurrence」口径（规格错误与边界「due_at 已过去 + recur 在场：立即按规则
推下一未来 occurrence（不补发历史）」）：严格晚于 fire_dt 日历日的首个触发日，
时刻沿用 fire_dt（时区/时分秒不动——fire_at 是触发事实的时间载体）。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

# 年度/月度重算的防御性搜索上限（正常 1-2 步命中；上限防非法输入死循环）
_YEAR_SCAN_LIMIT = 8
_MONTH_SCAN_LIMIT = 36


def is_workday(day: date, holidays=(), workdays=()) -> bool:
    """工作日判定（日历事实数据优先）：
    workdays 表命中（调休补班）→ 是；holidays 表命中（法定假日）→ 否；
    两表皆空 = 纯周末语义（weekday<5 为工作日；文件缺席同语义，loader 兜底）。"""
    if day in workdays:
        return True
    if day in holidays:
        return False
    return day.weekday() < 5


def _month_last_day(year: int, month: int) -> int:
    """当月天数（纯函数；次月一日回退一天 = 月末）。"""
    if month == 12:
        return 31
    return (date(year, month + 1, 1) - timedelta(days=1)).day


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def next_occurrence(recur: object, fire_dt: datetime,
                    holidays=(), workdays=()) -> datetime | None:
    """recur 规则的下一 occurrence（严格晚于 fire_dt 的首个触发日，时刻沿用）。

    fire_dt：本次触发的 fire_at（aware/naive 皆容忍——日期运算与 tz 无关，
    replace 保留原 tzinfo）。非法规则/非法输入 → None（创建闸已拦非法形态，
    本函数是消费侧的机械防御——拒绝即不重算，不猜不补）。
    """
    if not isinstance(recur, str) or not isinstance(fire_dt, datetime):
        return None
    fire_date = fire_dt.date()
    holidays = frozenset(holidays or ())
    workdays = frozenset(workdays or ())

    target: date | None = None
    if recur == "daily":
        target = fire_date + timedelta(days=1)
    elif recur == "workday":
        cursor = fire_date + timedelta(days=1)
        while not is_workday(cursor, holidays, workdays):
            cursor += timedelta(days=1)
        target = cursor
    elif recur.startswith("weekly:"):
        try:
            days = {int(part) for part in recur.split(":", 1)[1].split(",")}
        except ValueError:
            return None
        if not days or any(d < 0 or d > 6 for d in days):
            return None
        cursor = fire_date + timedelta(days=1)
        while cursor.weekday() not in days:
            cursor += timedelta(days=1)
        target = cursor
    elif recur.startswith("monthly:"):
        try:
            dom = int(recur.split(":", 1)[1])
        except ValueError:
            return None
        if dom < 1 or dom > 31:
            return None
        year, month = fire_date.year, fire_date.month
        for _ in range(_MONTH_SCAN_LIMIT):
            # 月尾钳制：D 超当月天数 → 钳到月末（monthly:31 遇 2 月 → 月末）
            cand = date(year, month, min(dom, _month_last_day(year, month)))
            if cand > fire_date:
                target = cand
                break
            year, month = _next_month(year, month)
    elif recur.startswith("yearly:"):
        try:
            mm_text, dd_text = recur.split(":", 1)[1].split("-", 1)
            mm, dd = int(mm_text), int(dd_text)
        except ValueError:
            return None
        if not (1 <= mm <= 12 and 1 <= dd <= 31):
            return None
        for year in range(fire_date.year, fire_date.year + _YEAR_SCAN_LIMIT):
            # 平年钳制：02-29 遇非闰年 → 钳 02-28（min 天然承担——2 月平年 28 天）
            cand = date(year, mm, min(dd, _month_last_day(year, mm)))
            if cand > fire_date:
                target = cand
                break
    if target is None:
        return None
    return fire_dt.replace(year=target.year, month=target.month, day=target.day)
