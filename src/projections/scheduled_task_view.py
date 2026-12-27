"""projections/scheduled_task_view.py ——ScheduledTaskView：定时 LLM 任务的独立投影。

与 IntentionView（projections/intention_view.py）并列、互不借用：定时任务是和
"待办/日程/目标"完全独立的实体，不写 intention_* 事件，不出现在 IntentionView
的任何渲染面（安排总览页、今日上下文注入、周复盘素材……）。本投影只服务
TaskRing 与 Clock 的到期扫描，没有"安排"那种面向用户的展示面。

唯一事件源是 scheduled_task_created/rescheduled/cancelled；触发留痕只消费
reminder.intention_ref（字段名延续沿用，定时任务场景下存的是 task_id，见
events.py task_decision 校验注释）。scheduled_tasks.json 是可删除、可从 T0
全量重建的唯一视图缓存，与 intention.json 各自独立、互不混写。

状态机为 open → cancelled 单向（没有 done——定时任务是周期性的，没有"完成"
语义，只有"取消"）；due_at 变更会重新武装 fired（同 IntentionView 先例）；
reminder 采用两遍扫描，fired 不依赖流内先后。

渲染/读取面：
- entries()：{open: [entry…]}，供 TaskRing.entry() 按 task_id 查找；
- due_scan(now)：到期判定需要的全部条目（未终态、未 fired、due_at 已到），
  供 Clock 到期扫描；
- mark_fired(task_id)：reminder 消费后置位。

条目不物理删除。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from loguru import logger

from src.common import crash_hook
from src.common.timeutil import SHANGHAI, as_aware
from src.events import Event, is_unknown_event
from src.storage.reader import iter_events

_SCHEDULED_TASK_CREATED = "scheduled_task_created"
_SCHEDULED_TASK_RESCHEDULED = "scheduled_task_rescheduled"
_SCHEDULED_TASK_CANCELLED = "scheduled_task_cancelled"

# created 的可选键（recur/max_rounds，None 省略序列化——payload 缺席即
# 缺省直通档，视图零感知，同 IntentionView 先例）。
_CREATED_OPTIONAL_FIELDS = ("recur", "max_rounds")

# 分组键（entries() 形态：分组 dict，组值为条目列表）
_GROUP_KEYS = ("open", "cancelled", "fired")


def _parse_iso(raw: object) -> datetime | None:
    """ISO 8601 串 → aware datetime（naive 按仓库时区惯例解释；非法 None）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return as_aware(datetime.fromisoformat(raw.strip()))
    except ValueError:
        return None


class ScheduledTaskView:
    """定时 LLM 任务的独立投影：{task_id: entry}。

    条目字段：id / title / instruction / due_at / status(open|cancelled) /
    fired(None|True) / created_ts，以及可选的 recur/max_rounds。

    path 缺省时 rebuild 按数据根推导 <root>/data/scheduled_tasks.json。
    fresh-install 空视图合法；缓存损坏或删除均可由全量重放重建。
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._root: Path | None = None
        self._entries: dict[str, dict] = {}

    # ------------------------------------------------------------- 投影主面

    def rebuild(self, root: Path) -> None:
        """从 T0 全量重算并物化 scheduled_tasks.json。"""
        root = Path(root)
        self._root = root
        entries: dict[str, dict] = {}
        reminders: list[Event] = []
        seen: set[str] = set()  # event_id 幂等键：重复事件行只消费首现
        for event in iter_events(root):
            if is_unknown_event(event):
                continue
            if event.event_id in seen:
                continue
            seen.add(event.event_id)
            kind = event.type
            if kind == _SCHEDULED_TASK_CREATED:
                self._consume_created(event, entries)
            elif kind == _SCHEDULED_TASK_RESCHEDULED:
                self._consume_rescheduled(event, entries)
            elif kind == _SCHEDULED_TASK_CANCELLED:
                self._consume_cancelled(event, entries)
            elif kind == "reminder":
                reminders.append(event)  # 两遍扫描：fired 不依赖流内先后
        for reminder in reminders:
            self._consume_reminder(reminder, entries)
        self._entries = entries
        self._flush()

    # ------------------------------------------------- 事件消费（rebuild 半步）

    @staticmethod
    def _consume_created(event: Event, entries: dict[str, dict]) -> None:
        """scheduled_task_created → 新条目（created_ts = 事件 ts，
        wall-clock 零混入；悬空引用不适用——本事件总是新建条目）。

        同一 task_id 二次 created 视为悬空重复（防呆，not a legal retry
        path——创建工具只会生成一次，实际触发只应是重放场景），后出现的
        created 事件覆盖先前条目（append-only 重放的确定性：同一前缀重放
        结果全等，口径同 intention_created 先例不做去重告警——T0 正常不
        会产生同 task_id 的两条 created，若出现属于写者缺陷，视图不隐藏
        这个事实，直接覆盖并让后续消费基于最新一条）。
        """
        payload = event.payload
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return
        entry = {
            "id": task_id,
            "title": payload.get("title"),
            "instruction": payload.get("instruction"),
            "due_at": payload.get("due_at"),
            "status": "open",
            "fired": None,
            "created_ts": event.ts,
        }
        for optional in _CREATED_OPTIONAL_FIELDS:
            if payload.get(optional) is not None:
                entry[optional] = payload.get(optional)
        entries[task_id] = entry

    @staticmethod
    def _consume_rescheduled(event: Event, entries: dict[str, dict]) -> None:
        """scheduled_task_rescheduled → 推进 due_at 并重武装 fired（唯一合法
        重算点）；悬空引用丢弃 + 日志。"""
        payload = event.payload
        task_id = payload.get("task_id")
        entry = entries.get(task_id) if isinstance(task_id, str) else None
        if entry is None:
            logger.warning(
                "定时任务视图：rescheduled 悬空引用丢弃（task_id={!r}，"
                " 全量扫描拦截）", task_id,
            )
            return
        entry["due_at"] = payload.get("due_at")
        # 重算重武装：下一次 occurrence 的未来触发位——fired 清位后 clock
        # 扫描重新声明（同 IntentionView._consume_updated 的 due_at 分支）。
        entry["fired"] = None

    @staticmethod
    def _consume_cancelled(event: Event, entries: dict[str, dict]) -> None:
        """scheduled_task_cancelled → 状态机迁移（open → cancelled 单向，
        终态钉住）；悬空引用丢弃 + 日志；条目永不删除。"""
        payload = event.payload
        task_id = payload.get("task_id")
        entry = entries.get(task_id) if isinstance(task_id, str) else None
        if entry is None:
            logger.warning(
                "定时任务视图：cancelled 悬空引用丢弃（task_id={!r}，"
                " 全量扫描拦截）", task_id,
            )
            return
        if entry.get("status") != "open":
            return  # 终态钉住（先到先得，不复活不改写）
        entry["status"] = "cancelled"
        entry["cancel_reason"] = payload.get("reason")

    @staticmethod
    def _consume_reminder(event: Event, entries: dict[str, dict]) -> None:
        """reminder.intention_ref → fired；悬空引用不造条目（字段名延续
        沿用 reminder 事件既有 schema，本投影场景下存的是 task_id）。

        两遍扫描会重算 rescheduled 的 fired 重武装，因此 fire_at 早于当前
        due_at 的提醒属于历史 occurrence，不再把当前 occurrence 标成已触发。
        不属于本投影的 reminder（ref 不在 entries 里，例如 intention 提醒）
        不记日志——悬空判定只在"看起来像定时任务触发但找不到条目"时才有
        意义，而两个投影共享同一个 reminder 事件源，大量 ref 天然不在本
        投影里，不是异常，不应告警噪音。
        """
        payload = event.payload
        ref = payload.get("intention_ref")
        if not isinstance(ref, str) or not ref:
            return
        entry = entries.get(ref)
        if entry is None:
            return  # 不是本投影的任务（intention 提醒或未知引用）：静默忽略
        fire = _parse_iso(payload.get("fire_at"))
        due = _parse_iso(entry.get("due_at"))
        if fire is not None and due is not None and fire < due:
            return
        entry["fired"] = True

    # ------------------------------------------------------------- 读取面

    def entries(self) -> dict:
        """分组面（形态同 IntentionView.todo_view）：
        {open/cancelled/fired: [entry…]}，fired 是覆盖组。

        供 TaskRing.entry() 按 task_id 遍历查找，以及 Clock 到期扫描读取。
        条目为浅拷贝（外部改动不渗透进内部状态）；组内序 = 条目插入序
        （T0 流序，重放确定）。"""
        groups: dict[str, list[dict]] = {key: [] for key in _GROUP_KEYS}
        for item_id, entry in self._entries.items():
            snap = dict(entry, id=item_id)
            if snap.get("status") == "cancelled":
                groups["cancelled"].append(snap)
            else:
                groups["open"].append(snap)
            if snap.get("fired"):
                groups["fired"].append(snap)
        return groups

    # ------------------------------------------------------------- 闭环与物化

    def mark_fired(self, ref: str) -> None:
        """reminder 消费后按 task_id 置位；未知引用静默忽略。"""
        entry = self._entries.get(ref)
        if entry is None:
            return
        entry["fired"] = True
        self._flush()

    def _cache_path(self) -> Path | None:
        """物化路径：构造 path 优先，缺省 = <数据根>/data/scheduled_tasks.json
        （与 intention.json 各自独立的文件，互不混写）。"""
        if self._path is not None:
            return self._path
        if self._root is not None:
            return self._root / "data" / "scheduled_tasks.json"
        return None

    def _flush(self) -> None:
        """物化视图缓存（scheduled_tasks.json 是唯一落盘物；损坏/删除均可
        rebuild 重算）。路径未定（未 rebuild 的 mark_fired 形态）静默跳过。"""
        path = self._cache_path()
        if path is None:
            return
        #  仿真缝（生产 no-op）：视图缓存物化之前（素材事件恒已落 T0）
        crash_hook._crash_hook("mid_projection", kind="scheduled_task", path=path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self._entries, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


__all__ = ["ScheduledTaskView"]
