"""projections/intention_view.py ——IntentionView：统一意图模型的投影。

唯一事件源是 intention_created/updated/completed/cancelled；提醒触发留痕只消费
reminder.intention_ref。intention.json 是可删除、可从 T0 全量重建的唯一视图缓存。

本投影只服务待办/日程/目标（"安排"板块）；定时 LLM 任务是完全独立的实体
（006-scheduled-task-decouple），走 projections/scheduled_task_view.py，不
写 intention_* 事件，不出现在本投影任何渲染面。

状态机为 open → done | cancelled 单向，终态先到先得并保留条目；updated 只消费
已知字段，未知字段忽略。created_ts 取事件 ts，保证同一事件前缀的重放结果确定。
due_at 变更会重新武装 fired；reminder 采用两遍扫描， fired 不依赖流内先后，悬空
intention_ref 丢弃并记录日志。recur 供 kernel 的 direct 提醒 recur 重算分道使用。

渲染面：
- todo_view()：{open/done/cancelled/fired: [entry…]}，fired 是覆盖组；
- schedule_view(day)：due_at 落在指定日且 horizon ∈ {today,week} 的时间轴；
- goal_tree()：parent_id 链与叶占比递归进度，成环在 rebuild 时视图侧断开；
- today_view(day, budget_tokens=500)：当日时间轴与远期附注，按既定整段变体裁剪，
  空日或预算不足时返回空串；
- overview_view(now, limit=50)：只读总览（今天/接下来/已完成三区 + 截断标记，
  供 GET /intentions/overview；零落盘）。

条目不物理删除；parent_id 成环只在视图侧置 None，不改 T0 事实。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from loguru import logger

from src.common import crash_hook
from src.common.timeutil import SHANGHAI, as_aware
from src.events import Event, is_unknown_event
from src.storage.reader import iter_events

_INTENTION_CREATED = "intention_created"
_INTENTION_UPDATED = "intention_updated"
_INTENTION_TERMINAL = ("intention_completed", "intention_cancelled")

# updated changes 的已知字段白名单（只加不改演进规则：未知字段容忍忽略）。
# recur 进视图——kernel 消费分道按条目取 recur 做 direct 提醒重算判据；
# due_at 变更另有重武装语义（_consume_updated）。exec_mode/instruction/
# max_rounds 已随 scheduled_task_create 分离出去（006-scheduled-task-decouple），
# intention_create 不再写它们；历史事件可能仍带这三键，本投影不再读取
# （未知字段读侧容忍，只加不改，不抹历史事件本身）。
_KNOWN_CHANGE_FIELDS = ("title", "horizon", "due_at", "parent_id", "due_text", "recur")

# created 的意图面可选键（recur，None 省略序列化——payload 缺席即缺省
# 直通档，视图零感知）
_CREATED_OPTIONAL_FIELDS = ("due_at", "parent_id", "due_text", "recur")

# 日程视图的 horizon 出圈（month/year 不进日程面）
_SCHEDULE_HORIZONS = frozenset({"today", "week"})

# 分组键（todo_view 形态：分组 dict、组值为条目列表）
_GROUP_KEYS = ("open", "done", "cancelled", "fired")

# 今日视图：远期附注的 horizon 出圈（year/month 常驻注，不按日窗口）
_FAR_HORIZONS = frozenset({"year", "month"})

# 总览接口：每区条数缺省 50、上限 200（接口契约冻结；不分页，超出用 truncated 标记）
_OVERVIEW_LIMIT_DEFAULT = 50
_OVERVIEW_LIMIT_MAX = 200

# 总览「今天」区的 horizon 进圈（只有 today/week 的开放条目按当日 due 归今天）
_OVERVIEW_TODAY_HORIZONS = frozenset({"today", "week"})

# 总览「已完成」区（终态；条目永不物理删除，取消也在此区可见）
_OVERVIEW_CLOSED_STATUSES = frozenset({"done", "cancelled"})

# 总览「接下来」无 due_at 条目的 horizon 层级序（week → month → year；未知排最后）
_OVERVIEW_HORIZON_ORDER = {"week": 0, "month": 1, "year": 2}
_OVERVIEW_HORIZON_ORDER_MAX = len(_OVERVIEW_HORIZON_ORDER)

# 排序缺省时刻（created_ts 不可解析时排最前；与 aware 比较口径统一）
_OVERVIEW_FLOOR = datetime.min.replace(tzinfo=SHANGHAI)

# 今日视图默认预算（接口契约冻结：budget_tokens=500）
_TODAY_DEFAULT_BUDGET_TOKENS = 500

# 截日程描述档的行标题上限（字符）：超长标题保留头部 + 省略号——tail 丢失即
# 「日程已截」的可辨形态（裁剪序档位③的判别面）
_TODAY_LINE_TITLE_CAP = 36

# token 粗估（与 soul render_full 同款口径——1 char ≈ 1 token，
# 中文为主内容按字符上界估计，宁丢勿超；本地实现不跨单元 import soul/，
# 依赖边：projections 不依赖 soul）
def _estimate_tokens(text: str) -> int:
    return len(text)


def _today_line(due: datetime, entry: dict) -> str:
    """时间轴单行：- HH:MM 标题[（状态）]——open 无尾注，终态带补偿语义尾注。"""
    title = str(entry.get("title") or "")
    status = entry.get("status")
    if status == "done":
        title += "（已完成）"
    elif status == "cancelled":
        title += "（已取消）"
    return f"- {due:%H:%M} {title}"


def _cap_title(line: str) -> str:
    """截日程描述档：超长行标题截到上限 + 省略号（tail 丢失 = 「已截」形态）。"""
    marker = " …"
    body = line.rstrip()
    if len(body) <= _TODAY_LINE_TITLE_CAP:
        return line
    return body[:_TODAY_LINE_TITLE_CAP].rstrip() + marker


def _parse_iso(raw: object) -> datetime | None:
    """ISO 8601 串 → aware datetime（naive 按仓库时区惯例解释；非法 None）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return as_aware(datetime.fromisoformat(raw.strip()))
    except ValueError:
        return None


def _iso_shanghai(raw: object) -> str | None:
    """ISO 串 → 固定 +08:00 的归一形态（不可解析 / 缺失 → None）。"""
    parsed = _parse_iso(raw)
    return parsed.astimezone(SHANGHAI).isoformat() if parsed is not None else None


def _optional_str(value: object) -> str | None:
    """可选字符串字段：非字符串（含缺席）→ None。"""
    return value if isinstance(value, str) else None


def _overview_snapshot(item_id: str, entry: dict) -> dict:
    """总览单条目：只回客户端可见字段白名单。

    cancel_reason 不返回——只读页面不需要。exec_mode 已随定时任务分离
    不再出现在本投影条目里（006-scheduled-task-decouple），本函数不再
    返回该键。due_at/created_ts 一律归一成 +08:00 ISO 串。
    """
    created = entry.get("created_ts")
    return {
        "id": item_id,
        "title": str(entry.get("title") or ""),
        "status": entry.get("status"),
        "horizon": entry.get("horizon"),
        "due_at": _iso_shanghai(entry.get("due_at")),
        "due_text": _optional_str(entry.get("due_text")),
        "recur": _optional_str(entry.get("recur")),
        "fired": bool(entry.get("fired")),
        "parent_id": _optional_str(entry.get("parent_id")),
        "created_ts": _iso_shanghai(created) or str(created or ""),
    }


def _break_parent_cycles(entries: dict[str, dict]) -> None:
    """parent_id 成环检测断环（防呆面：写入侧不校验，投影侧兜底）。

    逐链着色行走（iterative，防深链递归炸栈）；回边命中 = 环——环上条目的
    parent_id 视图侧置 None + 日志，条目本身保留可见（不物理删除）。悬空
    parent（父不在场）不算环，原样保留（goal_tree 按根处理）。确定性：行走
    序 = 条目插入序（T0 流序），同一前缀重放断环结果全等。
    """
    state: dict[str, int] = {}  # 0=未访 1=在栈 2=探明
    for start in list(entries):
        if state.get(start):
            continue
        chain: list[str] = []
        current = start
        while True:
            mark = state.get(current, 0)
            if mark == 2:
                break  # 已探明无环的子链
            if mark == 1:  # 回边 → 环：断环（环段全体 parent_id=None）
                cycle = chain[chain.index(current):]
                for node_id in cycle:
                    entries[node_id]["parent_id"] = None
                    logger.warning(
                        "intention 视图 parent_id 成环已断环（防呆，T0 事实不动，"
                        "条目保留可见）：{}", node_id,
                    )
                break
            state[current] = 1
            chain.append(current)
            parent = entries[current].get("parent_id")
            if not (isinstance(parent, str) and parent in entries):
                break  # 链尾：无父 / 悬空父
            current = parent
        for node_id in chain:
            state[node_id] = 2


class IntentionView:
    """统一意图视图：{intention_id: entry}。

    条目字段：id / title / status(open|done|cancelled) / horizon /
    fired(None|True) / created_ts，以及可选的 due_at/parent_id/due_text/
    cancel_reason/recur/exec_mode/instruction/max_rounds。

    path 缺省时 rebuild 按数据根推导 <root>/data/intention.json。fresh-install
    空视图合法；缓存损坏或删除均可由全量重放重建。
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._root: Path | None = None
        self._entries: dict[str, dict] = {}

    # ------------------------------------------------------------- 投影主面

    def rebuild(self, root: Path) -> None:
        """从 T0 全量重算并物化 intention.json。"""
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
            if kind == _INTENTION_CREATED:
                self._consume_created(event, entries)
            elif kind == _INTENTION_UPDATED:
                self._consume_updated(event, entries)
            elif kind in _INTENTION_TERMINAL:
                self._consume_terminal(event, entries)
            elif kind == "reminder":
                reminders.append(event)  # 两遍扫描：fired 不依赖流内先后
        for reminder in reminders:
            self._consume_reminder(reminder, entries)
        _break_parent_cycles(entries)
        self._entries = entries
        self._flush()

    # ------------------------------------------------- 事件消费（rebuild 半步）

    @staticmethod
    def _consume_created(event: Event, entries: dict[str, dict]) -> None:
        """intention_created → 新条目（created_ts = 事件 ts，wall-clock 零混入）。"""
        payload = event.payload
        intention_id = payload.get("intention_id")
        if not isinstance(intention_id, str) or not intention_id:
            return
        entry = {
            "id": intention_id,
            "title": payload.get("title"),
            "horizon": payload.get("horizon"),
            "status": "open",
            "fired": None,
            "created_ts": event.ts,
        }
        for optional in _CREATED_OPTIONAL_FIELDS:
            if payload.get(optional) is not None:
                entry[optional] = payload.get(optional)
        entries[intention_id] = entry

    @staticmethod
    def _consume_updated(event: Event, entries: dict[str, dict]) -> None:
        """intention_updated → 已知字段集消费；未知字段容忍忽略（只加不改）；
        悬空引用丢弃 + 日志；created_ts/状态机不被触碰。"""
        payload = event.payload
        intention_id = payload.get("intention_id")
        entry = entries.get(intention_id) if isinstance(intention_id, str) else None
        if entry is None:
            logger.warning(
                "intention 视图：updated 悬空引用丢弃（intention_id={!r}，"
                " 全量扫描拦截）", intention_id,
            )
            return
        changes = payload.get("changes")
        if not isinstance(changes, dict):
            return
        for field in _KNOWN_CHANGE_FIELDS:
            if field in changes:
                entry[field] = changes[field]
        if "due_at" in changes:
            # 重算重武装（「fired 重新武装面」）：due_at 变更 =
            # 下一次 occurrence 的未来触发位——fired 清位后 clock 扫描重新声明
            # （重放序 = reminder(fired=True) → updated(due 前移，清位)，同一
            # 前缀重放结果确定——口径不变）。
            entry["fired"] = None

    @staticmethod
    def _consume_terminal(event: Event, entries: dict[str, dict]) -> None:
        """intention_completed/cancelled → 状态机迁移（open → done|cancelled
        单向，终态钉住）；cancelled 存 cancel_reason（补偿语义可追溯）；
        悬空引用丢弃 + 日志；条目永不删除。"""
        payload = event.payload
        intention_id = payload.get("intention_id")
        entry = entries.get(intention_id) if isinstance(intention_id, str) else None
        if entry is None:
            logger.warning(
                "intention 视图：{} 悬空引用丢弃（intention_id={!r}，"
                " 全量扫描拦截）", event.type, intention_id,
            )
            return
        if entry.get("status") != "open":
            return  # 终态钉住（先到先得，不复活不改写）
        if event.type == "intention_completed":
            entry["status"] = "done"
        else:
            entry["status"] = "cancelled"
            entry["cancel_reason"] = payload.get("reason")

    @staticmethod
    def _consume_reminder(event: Event, entries: dict[str, dict]) -> None:
        """reminder.intention_ref → fired；悬空引用不造条目。

        两遍扫描会重算 updated 的 fired 重武装，因此 fire_at 早于当前 due_at 的
        提醒属于历史 occurrence，不再把当前 occurrence 标成已触发。

        同一个 reminder 事件源被本投影和 ScheduledTaskView 共享
        （006-scheduled-task-decouple）：ref 是 sch_ 前缀时属于定时任务触发，
        不是本投影的悬空引用，静默忽略（不记警告噪音——两个投影各自只关心
        自己的那一半）；其余查不到的 ref 才是真正的悬空引用。
        """
        payload = event.payload
        ref = payload.get("intention_ref")
        if not isinstance(ref, str) or not ref:
            return
        entry = entries.get(ref)
        if entry is None:
            if not ref.startswith("sch_"):
                logger.warning(
                    "intention 视图：reminder 悬空引用丢弃（intention_ref={!r}，"
                    "不造幻影）", ref,
                )
            return
        fire = _parse_iso(payload.get("fire_at"))
        due = _parse_iso(entry.get("due_at"))
        if fire is not None and due is not None and fire < due:
            return
        entry["fired"] = True

    # ------------------------------------------------------------- 三视图

    def todo_view(self) -> dict:
        """待办面（形态：分组 dict）：{open/done/cancelled/fired: [entry…]}。

        各组值为条目 dict 列表（条目自带 id 键——fired 是覆盖组，fired 条目可
        同时在其状态组出现）；条目为浅拷贝（外部改动不渗透进内部状态）；
        组内序 = 条目插入序（T0 流序，重放确定——严格面）。"""
        groups: dict[str, list[dict]] = {key: [] for key in _GROUP_KEYS}
        for item_id, entry in self._entries.items():
            snap = dict(entry, id=item_id)
            status = snap.get("status")
            if status == "done":
                groups["done"].append(snap)
            elif status == "cancelled":
                groups["cancelled"].append(snap)
            else:
                groups["open"].append(snap)
            if snap.get("fired"):
                groups["fired"].append(snap)
        return groups

    def schedule_view(self, day: date) -> list:
        """日程面：due_at 落在指定日 ∧
        horizon ∈ {today,week} 的条目按时间轴排序返回（month/year、
        跨日、无 due_at 不混入）。日窗口按仓库时区归一后比对。"""
        scheduled: list[tuple[datetime, dict]] = []
        for item_id, entry in self._entries.items():
            if entry.get("horizon") not in _SCHEDULE_HORIZONS:
                continue
            due = _parse_iso(entry.get("due_at"))
            if due is None or due.astimezone(SHANGHAI).date() != day:
                continue
            scheduled.append((due, dict(entry, id=item_id)))
        scheduled.sort(key=lambda pair: pair[0])
        return [entry for _, entry in scheduled]

    def overview_view(self, now: datetime,
                      limit: int = _OVERVIEW_LIMIT_DEFAULT) -> dict:
        """总览面（第五渲染面）：今天 / 接下来 / 已完成三区 + 截断标记，纯读。

        分区口径（服务端唯一口径，日界按 Asia/Shanghai）：
        - 今天：open ∧ horizon ∈ {today,week} ∧ due_at 落在今日；或 open ∧
          horizon=today ∧ due_at 缺失/不可解析（AI 只写「今天」时条目仍在）；
        - 接下来：其余 open 条目（月/年目标无 due_at 时是常驻目标，落这里）；
        - 已完成：done/cancelled（条目永不物理删除，取消也在此区可见）。

        排序：今天先有 due_at 按时间升序、无时间的按 created_ts 升序在后；接下来
        先有 due_at 按时间升序（已过期仍 open 的排最前），再按 horizon 层级
        week → month → year、同层 created_ts 升序；已完成按 created_ts 降序
        （事件没有关闭时刻，v1 只能按创建时间倒序）。同日同时刻再按 id 升序，
        保证同一事件前缀两次调用结果全等。

        每区各自应用 limit（钳到 1..200）；totals 是截断前总数，truncated 表示该
        区是否被截断。纯读面：不改内部状态、不调用 _flush（零落盘）。
        """
        today = as_aware(now).astimezone(SHANGHAI).date()
        cap = max(1, min(int(limit), _OVERVIEW_LIMIT_MAX))
        today_due: list[tuple[datetime, datetime, str, dict]] = []
        today_undated: list[tuple[datetime, str, dict]] = []
        upcoming_due: list[tuple[datetime, datetime, str, dict]] = []
        upcoming_undated: list[tuple[int, datetime, str, dict]] = []
        done: list[tuple[datetime, str, dict]] = []
        for item_id, entry in self._entries.items():
            created = _parse_iso(entry.get("created_ts")) or _OVERVIEW_FLOOR
            status = entry.get("status")
            if status in _OVERVIEW_CLOSED_STATUSES:
                done.append((created, item_id, _overview_snapshot(item_id, entry)))
                continue
            if status != "open":
                continue
            due = _parse_iso(entry.get("due_at"))
            horizon = entry.get("horizon")
            in_today = (
                (due is not None and horizon in _OVERVIEW_TODAY_HORIZONS
                 and due.astimezone(SHANGHAI).date() == today)
                or (due is None and horizon == "today")
            )
            snap = _overview_snapshot(item_id, entry)
            if in_today:
                if due is None:
                    today_undated.append((created, item_id, snap))
                else:
                    today_due.append((due, created, item_id, snap))
            elif due is None:
                layer = _OVERVIEW_HORIZON_ORDER.get(horizon, _OVERVIEW_HORIZON_ORDER_MAX)
                upcoming_undated.append((layer, created, item_id, snap))
            else:
                upcoming_due.append((due, created, item_id, snap))

        today_due.sort(key=lambda row: (row[0], row[1], row[2]))
        today_undated.sort(key=lambda row: (row[0], row[1]))
        upcoming_due.sort(key=lambda row: (row[0], row[1], row[2]))
        upcoming_undated.sort(key=lambda row: (row[0], row[1], row[2]))
        # 已完成：先按 (created_ts, id) 升序，再稳定地按 created_ts 降序——同刻
        # 条目保持 id 升序（Python sort 稳定，免去对 datetime 取负）。
        done.sort(key=lambda row: (row[0], row[1]))
        done.sort(key=lambda row: row[0], reverse=True)

        rows = {
            "today": ([row[3] for row in today_due]
                      + [row[2] for row in today_undated]),
            "upcoming": ([row[3] for row in upcoming_due]
                         + [row[3] for row in upcoming_undated]),
            "done": [row[2] for row in done],
        }
        sections: dict[str, list[dict]] = {}
        totals: dict[str, int] = {}
        truncated: dict[str, bool] = {}
        for key, items in rows.items():
            sections[key] = items[:cap]
            totals[key] = len(items)
            truncated[key] = len(items) > cap
        return {
            "today": today.isoformat(),
            "sections": sections,
            "totals": totals,
            "truncated": truncated,
        }

    def today_view(self, day: date, budget_tokens: int = _TODAY_DEFAULT_BUDGET_TOKENS) -> str:
        """今日视图（第四渲染面； 接口契约）：当日待办（open）+
        当日日程（时间轴）+ 远期 horizon 附注，超预算按裁剪序截断。

        时间轴口径与 schedule_view 同源（due_at 落指定日 ∧ horizon ∈
        {today,week}，按仓库时区归一），但**全状态**混排——open 行无尾注，
        done/cancelled 行带（已完成）/（已取消）尾注（补偿语义可见，裁剪序
        「先砍已完成/已取消」的判别对象）。远期附注 = horizon ∈ {year,month}
        的 open 条目（长期目标的常驻注，不按日窗口、无 due 也渲染）。

        预算硬上限：estimate_tokens（1 char ≈ 1 token，与 soul render_full
        同款）超限必裁。裁剪序（冻结序 + 规格未命名的后置档位）：
        ①完整 → ②去已完成/已取消 → ③去远期附注 → ④截日程描述（行标题上限）
        → ⑤仅今日待办（week 日程行整体让位）→ ⑥空串。整段变体贪心：取首个
        estimate ≤ 预算的变体；全裁尽/空日返回空串（空视图不占预算——无占位
        文案，注入面据此零注入）。纯读面：不改内部状态、零落盘。
        """
        if isinstance(day, datetime):
            day = day.date()
        timeline: list[tuple[datetime, dict]] = []
        far: list[str] = []
        for _item_id, entry in self._entries.items():
            horizon = entry.get("horizon")
            if horizon in _FAR_HORIZONS:
                if entry.get("status") == "open":  # 远期附注只挂开放目标
                    title = str(entry.get("title") or "")
                    if title:
                        far.append(f"- {title}")
                continue
            if horizon not in _SCHEDULE_HORIZONS:
                continue
            due = _parse_iso(entry.get("due_at"))
            if due is None or due.astimezone(SHANGHAI).date() != day:
                continue
            timeline.append((due, entry))
        timeline.sort(key=lambda pair: pair[0])
        if not timeline and not far:
            return ""  # 空日：空视图不占预算（无占位文案）

        weekday = "周" + "一二三四五六日"[day.weekday()]
        header = f"【今日视图】{day:%m月%d日} {weekday}"
        lines_all = [_today_line(due, entry) for due, entry in timeline]
        lines_open = [_today_line(due, entry) for due, entry in timeline
                      if entry.get("status") == "open"]
        lines_today_open = [
            _today_line(due, entry) for due, entry in timeline
            if entry.get("status") == "open" and entry.get("horizon") == "today"
        ]

        def _render(lines: list[str], far_section: list[str],
                    *, cap: bool = False) -> str:
            if cap:
                lines = [_cap_title(line) for line in lines]
            sections = [header, *lines]
            if far_section:
                sections.extend(["远期：", *far_section])
            return "\n".join(sections) + "\n"

        # 裁剪序变体（整段贪心，序 = 先砍已完成/已取消 → 再砍远期附注 →
        # 最后截日程描述 → 之后才是砍日程行/砍待办——规格未命名的后置档位）
        variants = (
            _render(lines_all, far),
            _render(lines_open, far),
            _render(lines_open, []),
            _render(lines_open, [], cap=True),
            _render(lines_today_open, [], cap=True),
            "",
        )
        budget = int(budget_tokens)
        for variant in variants[:-1]:
            if _estimate_tokens(variant) <= budget:
                return variant
        return variants[-1]

    def goal_tree(self) -> dict:
        """目标树面：parent_id 链 + 进度聚合（纯函数——同一前缀重放
        全等）。形态：扁平 {id: node}，node 携 id/title/horizon/status/
        parent_id/children(直接子项 id 表)/progress。

        进度公式（叶占比递归）：无子节点 done=1 否则 0；有子节点 = 直接子项
        进度均值（口径，"子项完成率向上汇总"）。悬空 parent 视为根；
        成环已由 rebuild 断环兜底（memo 另防理论环）。"""
        children: dict[str, list[str]] = {}
        for item_id, entry in self._entries.items():
            parent = entry.get("parent_id")
            if isinstance(parent, str) and parent in self._entries:
                children.setdefault(parent, []).append(item_id)
        memo: dict[str, float] = {}

        def _progress(node_id: str) -> float:
            if node_id in memo:
                return memo[node_id]
            kids = children.get(node_id) or []
            if not kids:
                value = 1.0 if self._entries[node_id].get("status") == "done" else 0.0
            else:
                value = sum(_progress(kid) for kid in kids) / len(kids)
            memo[node_id] = value
            return value

        tree: dict[str, dict] = {}
        for item_id, entry in self._entries.items():
            tree[item_id] = {
                "id": item_id,
                "title": entry.get("title"),
                "horizon": entry.get("horizon"),
                "status": entry.get("status"),
                "parent_id": entry.get("parent_id"),
                "children": list(children.get(item_id) or []),
                "progress": _progress(item_id),
            }
        return tree

    # ------------------------------------------------------------- 闭环与物化

    def mark_fired(self, ref: str) -> None:
        """reminder 消费后按 intention_id 置位；未知引用静默忽略。"""
        entry = self._entries.get(ref)
        if entry is None:
            return
        entry["fired"] = True
        self._flush()

    def _cache_path(self) -> Path | None:
        """物化路径：构造 path 优先，缺省 = <数据根>/data/intention.json。"""
        if self._path is not None:
            return self._path
        if self._root is not None:
            return self._root / "data" / "intention.json"
        return None

    def _flush(self) -> None:
        """物化视图缓存（intention.json 是唯一落盘物；损坏/删除均可 rebuild
        重算）。路径未定（未 rebuild 的 mark_fired 形态）静默跳过。"""
        path = self._cache_path()
        if path is None:
            return
        #  仿真缝（生产 no-op）：视图缓存物化之前（素材事件恒已落 T0）
        crash_hook._crash_hook("mid_projection", kind="intention", path=path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self._entries, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
