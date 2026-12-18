"""proactive/contracts.py ——主动性决策层契约面。

我是：reason code 枚举（六枚，契约面——新增枚举值 = 契约面改动，登记规格）、
触发源白名单（桌面感知/热搜源禁止——红线的机械承载）、候选/上下文/
策略/判定结果的数据形态，以及 proactive_decision 事件的 payload 构造面。
我不是：判定逻辑（decisions）、节流状态（state）、配置文件读取（config）。

reason code 词面单一真值源 = events.PROACTIVE_REASON_CODES（events 是契约单元；
本枚举与之逐值相等，测试对账）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.events import PROACTIVE_REASON_CODES, Event, new_event

# 策略版本：判定口径（检查顺序/打分公式）变化时升位，随每条 proactive_decision
# 落账（复盘时区分「哪一版规则说的不」）。
POLICY_VERSION = 1


class ReasonCode(str, Enum):
    """判定原因码（v1 最小集）。"""

    APPROVED = "approved"                    # 放行
    COOLDOWN_ACTIVE = "cooldown_active"      # 同源硬跳过窗口内 / 近期话题重复
    SOURCE_DECAYED = "source_decayed"        # 同源近期频繁触发，衰减后分数不足
    QUIET_HOURS = "quiet_hours"              # 安静时段窗口内 / 手动勿扰
    NO_FRESH_INTENT = "no_fresh_intent"      # 无候选或候选皆陈旧
    BUDGET_EXHAUSTED = "budget_exhausted"    # 当日放行次数已达上限


assert {c.value for c in ReasonCode} == PROACTIVE_REASON_CODES  # 契约单一真值源对账


class TriggerSource(str, Enum):
    """触发源白名单——限于既有感官与事件流投影产物（裁剪约束）。

    桌面感知（屏幕/窗口/idle）与热搜/新闻抓取明确否决：不在白名单 = 构造即拒。"""

    INTENTION = "intention"        # 意图投影（IntentionView：待办/日程/目标）
    CONVERSATION = "conversation"  # 既有对话感官（web/飞书/语音）里未尽的话头


TRIGGER_SOURCES: frozenset[str] = frozenset(s.value for s in TriggerSource)


def _require_aware(value: datetime, what: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what} 必须是时区感知的 datetime：{value!r}")


@dataclass(frozen=True)
class Candidate:
    """一条「有话可说」的候选（编排层由意图投影快照映射而来）。

    at = 新鲜度锚点（意图创建/最近更新时刻，aware）；text = 话题语料（防重复用，
    空则以 topic_key 代之）。"""

    ref: str
    source: str
    topic_key: str
    text: str
    at: datetime

    def __post_init__(self) -> None:
        if self.source not in TRIGGER_SOURCES:
            raise ValueError(f"触发源不在白名单：{self.source!r}（合法: {sorted(TRIGGER_SOURCES)}）")
        if not isinstance(self.ref, str) or not self.ref:
            raise ValueError("Candidate.ref 必须是非空字符串")
        if not isinstance(self.topic_key, str) or not self.topic_key:
            raise ValueError("Candidate.topic_key 必须是非空字符串")
        _require_aware(self.at, "Candidate.at")


@dataclass(frozen=True)
class DecisionContext:
    """当前上下文。dnd = 手动勿扰（安静时段的手动触发面）。"""

    dnd: bool = False


def parse_quiet_window(text: str) -> tuple[int, int]:
    """"HH:MM-HH:MM" → (起始分钟, 结束分钟)；左闭右开， > 止 = 跨午夜； == 止拒绝。"""
    if not isinstance(text, str):
        raise ValueError(f"安静时段必须是 HH:MM-HH:MM 字符串：{text!r}")
    try:
        head, tail = text.split("-")
        bounds = []
        for part in (head, tail):
            hh, mm = part.strip().split(":")
            h, m = int(hh), int(mm)
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError
            bounds.append(h * 60 + m)
    except ValueError:
        raise ValueError(f"安静时段格式非法：{text!r}（应为 HH:MM-HH:MM）") from None
    if bounds[0] == bounds[1]:
        raise ValueError(f"安静时段起止相同：{text!r}")
    return bounds[0], bounds[1]


def _is_number(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def _valid_timezone(v) -> bool:
    if not isinstance(v, str) or not v:
        return False
    try:
        ZoneInfo(v)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def _valid_quiet_hours(v) -> bool:
    if not isinstance(v, (list, tuple)):
        return False
    try:
        for item in v:
            parse_quiet_window(item)
    except ValueError:
        return False
    return True


# 策略键域（装载器逐键校验同源；config_lifecycle 体检复刻同口径）
POLICY_CHECKS = {
    "enabled": lambda v: isinstance(v, bool),
    "timezone": _valid_timezone,
    "quiet_hours": _valid_quiet_hours,
    "half_life_days": lambda v: _is_number(v) and v > 0,
    "hard_skip_hours": lambda v: _is_number(v) and v >= 0,
    "forget_probability": lambda v: _is_number(v) and 0 <= v <= 1,
    "min_score": lambda v: _is_number(v) and 0 <= v <= 1,
    "fresh_floor": lambda v: _is_number(v) and 0 <= v <= 1,
    "max_per_day": lambda v: not isinstance(v, bool) and isinstance(v, int) and v >= 0,
    "topic_window_hours": lambda v: _is_number(v) and v >= 0,
    "topic_similarity": lambda v: _is_number(v) and 0 < v <= 1,
    "interval_minutes": lambda v: _is_number(v) and v >= 1,
}


@dataclass(frozen=True)
class ProactivePolicy:
    """节流/判定参数（出厂默认 = configs/proactive.yaml 同值；默认偏保守）。"""

    enabled: bool = False # 编排开关（消费；出厂关闭——打扰红线）
    timezone: str = "Asia/Shanghai"    # 安静时段/当日上限的本地时区（get_time 同口径）
    quiet_hours: tuple[str, ...] = ()  # 出厂默认 = 无限制；例 ("23:00-08:00",)
    half_life_days: float = 3.0        # 源级半衰期（同源疲劳 + 意图新鲜度）
    hard_skip_hours: float = 5.0       # 同源硬跳过窗口
    forget_probability: float = 0.05   # 按源遗忘概率（确定性抽签，见 decisions.forget_draw）
    min_score: float = 0.4             # 放行分数下限（新鲜度 ÷ (1 + 疲劳)）
    fresh_floor: float = 0.5           # 意图新鲜度下限（0.5 = 一个半衰期）
    max_per_day: int = 3               # 本地日放行上限
    topic_window_hours: float = 72.0   # 话题防重复滚动窗口
    topic_similarity: float = 0.5      # 话题相似度拦截阈值（BM25 自归一相似度）
    interval_minutes: float = 10.0 # 巡检间隔（编排节律；≥ 1 分钟）

    def __post_init__(self) -> None:
        object.__setattr__(self, "quiet_hours", tuple(self.quiet_hours))
        bad = [k for k, ok in POLICY_CHECKS.items() if not ok(getattr(self, k))]
        if bad:
            raise ValueError(f"ProactivePolicy 非法键：{bad}")


@dataclass(frozen=True)
class Decision:
    """判定结果（approved + reason_code，余为复盘明细）。"""

    approved: bool
    reason_code: ReasonCode
    score: float = 0.0
    source: str | None = None
    topic_key: str | None = None
    candidate_ref: str | None = None
    cooldown_until: datetime | None = None
    details: dict = field(default_factory=dict)


def decision_payload(decision: Decision, *, now: datetime, topic_text: str | None = None,
                     throttle_snapshot: dict | None = None,
                     policy_version: int = POLICY_VERSION) -> dict:
    """Decision → proactive_decision payload（必填 approved/reason_code，余为可选键）。"""
    _require_aware(now, "now")
    payload: dict = {
        "approved": bool(decision.approved),
        "reason_code": ReasonCode(decision.reason_code).value,
        "decided_at": now.isoformat(),
        "policy_version": policy_version,
        "score": float(decision.score),
    }
    for key in ("source", "topic_key", "candidate_ref"):
        value = getattr(decision, key)
        if value is not None:
            payload[key] = value
    if topic_text:
        payload["topic_text"] = topic_text
    if decision.cooldown_until is not None:
        payload["cooldown_until"] = decision.cooldown_until.isoformat()
    if decision.details:
        payload["details"] = dict(decision.details)
    if throttle_snapshot is not None:
        payload["throttle_snapshot"] = dict(throttle_snapshot)
    return payload


def new_decision_event(decision: Decision, *, now: datetime, session_id: str | None = None,
                       topic_text: str | None = None, throttle_snapshot: dict | None = None) -> Event:
    """构造 proactive_decision 事件（构造侧校验；写入归调用方 编排——放行/拒绝都落账）。"""
    return new_event("proactive_decision", session_id,
                     **decision_payload(decision, now=now, topic_text=topic_text,
                                        throttle_snapshot=throttle_snapshot))
