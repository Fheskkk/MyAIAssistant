"""common/timeutil.py ——时间归一化共用面：due 解析（parse_due）与 due_at 的
ISO 严闸（normalize_due_ts）。

解析逻辑单点落 common：projections 与 tools 都不得依赖 adapters（依赖边：
tools = events, storage, common），clock 与 tools 经本模块取得同一套判定。

两个入口的分工：
- parse_due（宽）：clock 对 intention.due_at 的解析——ISO 优先，模糊串尽力
  归一，失败 None（不触发、不炸心跳）。intention_create 经严闸写入 ISO，但
  intention_update 的 changes.due_at 不经严闸，可能留下模糊串，所以 clock 侧
  用宽解析。
- normalize_due_ts（严）：intention_create 的 due_at 机器形态闸——只认 ISO 8601
  （模型在创建时把相对表述解析为绝对时间的契约面），自由文本 → None。工具
  层据此拒绝（提示补全）。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# 仓库时区惯例（与 events._now_iso 同源：固定北京时区，不依赖系统 TZ/容器环境）
SHANGHAI = ZoneInfo("Asia/Shanghai")

_WEEKDAY_TEXTS: tuple[tuple[str, int], ...] = (
    ("周一", 0), ("周二", 1), ("周三", 2), ("周四", 3), ("周五", 4), ("周六", 5),
    ("周日", 6), ("周天", 6),
    ("星期一", 0), ("星期二", 1), ("星期三", 2), ("星期四", 3), ("星期五", 4),
    ("星期六", 5), ("星期日", 6), ("星期天", 6),
)
_TIME_RE = re.compile(r"(\d{1,2})[:：](\d{2})")


def as_aware(dt: datetime) -> datetime:
    """naive → 北京时区补齐（ISO 种子若缺 tzinfo，按仓库时区惯例解释）。"""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=SHANGHAI)


def parse_due(raw: object, now: datetime) -> datetime | None:
    """intention.due_at → aware datetime（可比对形态，None = 不可判定不触发）。

    容忍双形态：ISO 串（naive 按北京时区解释）优先；模糊串（「今天 09:00」
    「周四 09:00」「明天 8:30」、裸「09:00」）尽力归一；解析失败返回 None
    （跳过该条，写日志由调用方负责——不炸心跳）。
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        return as_aware(datetime.fromisoformat(text))
    except ValueError:
        pass
    match = _TIME_RE.search(text)
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    day = now.date()
    if "后天" in text:
        day += timedelta(days=2)
    elif "明天" in text:
        day += timedelta(days=1)
    elif not any(marker in text for marker in ("今天", "今早", "今晚")):
        weekday = _weekday_of(text)
        if weekday is not None:
            delta = (weekday - now.weekday()) % 7
            if delta == 0 and (now.hour, now.minute) >= (hour, minute):
                delta = 7  # 本周已过该时刻 → 下周（「到期」语义不提前）
            day += timedelta(days=delta)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=SHANGHAI)


def _weekday_of(text: str) -> int | None:
    """「周X/星期X」→ 0..6；无命中 None。"""
    for marker, weekday in _WEEKDAY_TEXTS:
        if marker in text:
            return weekday
    return None


def normalize_due_ts(raw: object) -> str | None:
    """due_at 的 ISO 归一化（时间契约的机器形态闸）。

    ISO 8601 串 → aware（naive 按北京时区补齐、异 offset 统一 astimezone 北京）
    的 isoformat 归一形态；缺省/自由文本/不可解析 → None。判定与展示的分离：
    归一化值是 clock 的可比对面（parse_due 的 ISO 分支恒命中），None 是工具层
    拒绝的判据（单一真值源）。
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return as_aware(datetime.fromisoformat(raw.strip())).astimezone(
            SHANGHAI
        ).isoformat()
    except ValueError:
        return None
