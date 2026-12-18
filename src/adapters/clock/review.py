"""adapters/clock/review.py ——周日复盘周期声明驱动。

判定窗 = 每周日 20:00（本地时区 HH:MM 精确匹配；周期 ≤60s 保证当分钟至少一轮
命中；窗外零声明）。窗内 append review_due(period="week") 并投信箱——只声明
不执行（周报生成归 kernel 消费面，clock 不得直接产出周报成品）。

幂等（同周只声明一次）：进程内周标记为主 + T0 事件扫描为跨重启持久兜底
（标记丢失——停机重启——后同周窗内再滴答，扫 T0 发现本周已有 review_due 即不
重声明）。声明失败不置标记（下一轮重试）；错过窗（停机）不补发——下周判定窗
重臂（周报迟发无意义）。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from loguru import logger

from src.adapters.clock.base import PeriodicDriver
from src.common.timeutil import SHANGHAI, as_aware
from src.events import new_event
from src.storage.reader import iter_events

# review_due 判定窗（每周日 20:00；机制复用 03:33 先例 = HH:MM 精确匹配）
_REVIEW_HHMM = "20:00"
_REVIEW_WEEKDAY = 6  # 周日（datetime.weekday()：周一=0 … 周日=6）


class ReviewDriver(PeriodicDriver):
    """周日复盘声明（Clock 组合的一个独立循环）。"""

    name = "clock.review"

    def __init__(self, storage, queue, *, interval: float, now) -> None:
        super().__init__(interval=interval, now=now)
        self._storage = storage
        self._queue = queue
        self._review_sunday = None  # 周标记（同周日不重声明；下周重臂）

    async def tick(self) -> None:
        now = as_aware(self.now())
        if now.strftime("%H:%M") != _REVIEW_HHMM or now.weekday() != _REVIEW_WEEKDAY:
            return
        sunday = now.date()
        if self._review_sunday == sunday:
            return
        if self._week_review_declared(Path(self._storage.root), sunday):
            self._review_sunday = sunday  # T0 已有本周声明（跨重启兜底面）——补标记
            return
        event = new_event("review_due", None, period="week")  # 系统级
        await self._storage.append(event)  # 先落盘（append 源序先于 put）
        self._review_sunday = sunday  # 周标记（append 成功后置位——失败下轮重试）
        await self._queue.put(event)   # 信箱派发（kernel 消费面生成周报）
        logger.bind(event_id=event.event_id).info(
            "clock 声明周期复盘（review_due period=week，只声明不执行）"
        )

    @staticmethod
    def _week_review_declared(root: Path, sunday: date) -> bool:
        """T0 扫描兜底：本周是否已有 review_due 声明（跨重启幂等的持久面）。

        周界 = ISO 周（周一首日——周日 20:00 的声明落本周日界内）。
        零命中 = 未声明（False）。"""
        iso_week = sunday.isocalendar()[:2]

        for event in iter_events(root):
            if event.type != "review_due":
                continue
            try:
                ts = as_aware(datetime.fromisoformat(str(event.ts)))
            except ValueError:
                continue
            if ts.astimezone(SHANGHAI).isocalendar()[:2] == iso_week:
                return True
        return False


__all__ = ["ReviewDriver"]
