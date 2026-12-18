"""proactive/state.py ——节流状态：T0 事件流投影 ThrottleView。

持久化形态 = 事件流投影重建（留白）：节流状态不另设
状态文件——proactive_decision(approved=true) 行即「开过口」的事实，进程启动
rebuild(root) 全量重放、运行中 apply(event) 增量跟进；崩溃/重启后节流语义不丢
（「重启后不骚扰」），drop 后重放与线上一致。

口径：
- 只认 approved=true 且 reason_code=approved、source/topic_key 为非空串的行；
  拒绝行不进节流（拒绝不是打扰），形态残缺行跳过 + 日志；
- 开口时刻 = payload.decided_at（注入时钟落账值，时区感知）优先，缺席/非法
  回落 envelope ts——wall-clock 零混入（确定性）；
- 同 event_id 只计首现（窗口外重复行幂等， 同口径）；
- 状态内 fires 按 (时刻, event_id) 全序——重建与增量顺序无关、逐字段相等。
message(proactive=True) 的提醒/定时任务投递不计入：那是使用者约定的承诺，
不是自发开口（节流只管「自发主动」）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from pathlib import Path

from loguru import logger

from src.events import Event, is_unknown_event
from src.storage.reader import iter_events

_TYPE = "proactive_decision"


@dataclass(frozen=True)
class Fire:
    """一次已放行的主动开口（节流原子事实）。"""

    at: datetime
    source: str
    topic_key: str
    topic_text: str
    candidate_ref: str | None
    event_id: str


@dataclass(frozen=True)
class ThrottleState:
    """节流状态快照（不可变；decisions.decide 的输入）。fires 按时刻升序。"""

    fires: tuple[Fire, ...] = ()

    def fires_until(self, now: datetime) -> tuple[Fire, ...]:
        """now 及以前的开口（晚于 now 的视为尚未发生——历史时刻重放同口径）。"""
        return tuple(f for f in self.fires if f.at <= now)

    def last_fire(self, source: str, now: datetime) -> Fire | None:
        hits = [f for f in self.fires_until(now) if f.source == source]
        return hits[-1] if hits else None

    def approved_on(self, day: date, tz: tzinfo, now: datetime) -> int:
        """本地日 day 内（tz）截至 now 的放行次数。"""
        return sum(1 for f in self.fires_until(now) if f.at.astimezone(tz).date() == day)

    def snapshot(self, now: datetime) -> dict:
        """落账用的紧凑快照（proactive_decision.throttle_snapshot 可选键）。"""
        past = self.fires_until(now)
        last: dict[str, str] = {}
        for f in past:
            last[f.source] = f.at.isoformat()
        return {"fires_total": len(past), "last_fire": dict(sorted(last.items()))}


def _parse_aware(raw) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _fire_of(event: Event) -> Fire | None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    if payload.get("approved") is not True or payload.get("reason_code") != "approved":
        return None
    source, topic_key = payload.get("source"), payload.get("topic_key")
    if not isinstance(source, str) or not source or not isinstance(topic_key, str) or not topic_key:
        logger.warning("proactive_decision 放行行缺 source/topic_key，节流投影跳过")
        return None
    at = _parse_aware(payload.get("decided_at")) or _parse_aware(event.ts)
    if at is None:
        logger.warning("proactive_decision 放行行时刻不可解析，节流投影跳过")
        return None
    text = payload.get("topic_text")
    ref = payload.get("candidate_ref")
    return Fire(at=at, source=source, topic_key=topic_key,
                topic_text=text if isinstance(text, str) and text else topic_key,
                candidate_ref=ref if isinstance(ref, str) and ref else None,
                event_id=event.event_id)


class ThrottleView:
    """节流投影（进程内存态 + 事件流重建；无物化文件）。"""

    def __init__(self) -> None:
        self._fires: list[Fire] = []
        self._seen: set[str] = set()

    def rebuild(self, root: Path) -> None:
        """从 T0 全量重算（drop 后重放与线上一致 = ）。"""
        self._fires = []
        self._seen = set()
        for event in iter_events(Path(root)):
            self.apply(event)

    def apply(self, event: Event) -> bool:
        """增量消费一条事件；计入节流返回 True（非本类型/拒绝行/重复行 False）。"""
        if is_unknown_event(event) or event.type != _TYPE:
            return False
        if event.event_id in self._seen:
            return False
        self._seen.add(event.event_id)
        fire = _fire_of(event)
        if fire is None:
            return False
        self._fires.append(fire)
        self._fires.sort(key=lambda f: (f.at, f.event_id))
        return True

    def state(self) -> ThrottleState:
        return ThrottleState(fires=tuple(self._fires))

    def as_dict(self) -> dict:
        """逐字段可比形态（断言面）。"""
        return {"fires": [
            {"at": f.at.isoformat(), "source": f.source, "topic_key": f.topic_key,
             "topic_text": f.topic_text, "candidate_ref": f.candidate_ref, "event_id": f.event_id}
            for f in self._fires
        ]}
