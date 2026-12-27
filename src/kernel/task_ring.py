"""kernel/task_ring.py —— 受限任务执行环（定时 LLM 任务 reminder 的消费体）。

我是：条目取数（意图/定时任务两个视图，entry_source() 判别归属）、只读
工具白名单执行器（懒建单例）、有界 AgentRunner 驱动（budget_unit=
tool_rounds、persist_reply=False）、终态裁决（SKIP/MESSAGE/degraded）、
task_decision 落账（幂等键 = (intention_ref, fire_at)，字段名延续沿用，
定时任务场景下存 task_id）、recur 重算（两个视图各自独立的合法重算点：
recalc_due 服务 intention 的 direct 半边，recalc_scheduled_task_due 服务
定时任务，006-scheduled-task-decouple）。我不是：是否开口的判定
（proactive_ring 一处判定）、主动消息落账与广播（ProactivePublisher 唯一
出口）、对话轮（kernel）。

依赖全部构造注入：storage、context builder、主执行器（继承 roots/base/
access_policy）、发布出口、意图/定时任务视图取数缝、chat/task LLM 取数缝、
视图刷新缝。本模块不 import kernel、不读信箱、不扫事件流（恢复扫描归
kernel.recover）。
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from loguru import logger

from src.common import holidays as holidays_unit
from src.common import recurrence as recurrence_unit
from src.events import Event, new_event
from src.kernel import task_runner as task_runner_unit
from src.kernel.agent_runner import AgentRunner
from src.kernel.context import HISTORY_BUDGET_TOKENS, SemanticContext
from src.llm import health as llm_health
from src.projections import folded
from src.tools import registry as tools_registry

# 任务执行环 chat 尝试上限（task_runner 失败重试 1 次仍败 →
# 降级链；与对话轮 agent_runner.MAX_CHAT_ATTEMPTS 同值但独立常量——两处循环互不耦合，红线）
_TASK_CHAT_ATTEMPTS = 2
# 任务环降级通告（永不静默——双崩/模型失败 → 含 title 的
# 机械降级消息推送，title = 「上周三为什么没叫我」的可定位锚）
_TASK_DEGRADED_TEXT = (
    "【定时任务降级】任务「{title}」本轮未能产出终态（{detail}），"
    "已按永不静默口径降级通告，请人工关注或稍后重试。"
)


def parse_aware(raw: object) -> datetime | None:
    """ISO 串 → aware datetime（naive 按固定北京时区解释；非法 None）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=ZoneInfo("Asia/Shanghai"))


class TaskRing:
    """受限任务执行环（构造注入全部依赖；进程内台账随实例消亡）。"""

    def __init__(self, storage, builder, main_tools, publisher,
                 intention_view_getter, chat_llm_getter, task_llm_getter,
                 refresh_view, scheduled_task_view_getter=None,
                 refresh_scheduled_task_view=None) -> None:
        self._storage = storage
        self._builder = builder
        self._main_tools = main_tools
        self._publisher = publisher
        self._intention_view = intention_view_getter
        self._chat_llm = chat_llm_getter
        self._task_llm = task_llm_getter
        self._refresh_view = refresh_view
        # 定时 LLM 任务独立视图取数/刷新缝（006-scheduled-task-decouple；
        # 缺席 = 全部按 intention 半边处理，等价于分离前的行为）。
        self._scheduled_task_view = scheduled_task_view_getter
        self._refresh_scheduled_task_view = refresh_scheduled_task_view
        # 自主白名单 ToolExecutor（懒建单例）；(intention_ref, fire_at) 幂等台账。
        self._ring_tools = None
        self._decision_keys: set[tuple[str, str]] = set()

    # ------------------------------------------------------------- 幂等台账

    @property
    def decision_keys(self) -> set[tuple[str, str]]:
        return self._decision_keys

    def load_decision_keys(self, root: Path) -> None:
        """T0 扫描 task_decision 幂等台账（recover 时点——扫描只属于启动时刻，
        运行期增量归 append_decision）。"""
        keys: set[tuple[str, str]] = set()
        from src.storage.reader import iter_events

        for scanned in iter_events(root):
            if scanned.type != "task_decision":
                continue
            ref = scanned.payload.get("intention_ref")
            if isinstance(ref, str) and ref:
                keys.add((ref, str(scanned.payload.get("fire_at") or "")))
        self._decision_keys = keys

    def has_decision(self, intention_ref: str, fire_at: str) -> bool:
        return (intention_ref, str(fire_at or "")) in self._decision_keys

    # ------------------------------------------------------------- 取数面

    @staticmethod
    def _find_entry(view, ref: str) -> dict | None:
        """按 id 在视图分组里线性查找（两个视图同一鸭子协议：
        todo_view()/entries() 返回 {分组: [条目…]}，条目自带 id 键）。"""
        try:
            grouped = view.todo_view() if hasattr(view, "todo_view") else view.entries()
        except Exception as exc:  # noqa: BLE001 — 投影失败面不设限（降级直通档）
            logger.warning("视图读取失败（降级缺省直通档）：{}", exc)
            return None
        for group in (grouped or {}).values():
            if not isinstance(group, (list, tuple)):
                continue
            for item in group:
                if isinstance(item, dict) and item.get("id") == ref:
                    return item
        return None

    def entry(self, intention_ref) -> dict | None:
        """条目取数（分道判据：status/recur/instruction/max_rounds）。
        先查定时任务视图，查不到再查意图视图（006-scheduled-task-decouple：
        两个视图各自是权威，ID 前缀 sch_/int_ 不会撞，顺序只影响极端情况下
        的查找开销，不影响正确性）。两个视图都缺席（未接线）/查不到 = None
        → 缺省直通档。"""
        if not isinstance(intention_ref, str) or not intention_ref:
            return None
        scheduled_view = self._scheduled_task_view() if self._scheduled_task_view else None
        if scheduled_view is not None:
            found = self._find_entry(scheduled_view, intention_ref)
            if found is not None:
                return found
        view = self._intention_view()
        if view is None:
            return None
        return self._find_entry(view, intention_ref)

    def entry_source(self, intention_ref) -> str | None:
        """条目归属哪个视图："scheduled_task" / "intention" / None（两个
        视图都查不到）。供 proactive_ring 分流判据（取代已分离的
        exec_mode 字段——定时任务条目本身就没有 exec_mode，归属视图即
        分流依据）。"""
        if not isinstance(intention_ref, str) or not intention_ref:
            return None
        scheduled_view = self._scheduled_task_view() if self._scheduled_task_view else None
        if scheduled_view is not None and self._find_entry(scheduled_view, intention_ref) is not None:
            return "scheduled_task"
        view = self._intention_view()
        if view is not None and self._find_entry(view, intention_ref) is not None:
            return "intention"
        return None

    def tools(self):
        """自主白名单 ToolExecutor（懒建单例）：whitelist=只读白名单（基础只读 +
        知识家族，来源 task_runner.AUTONOMOUS_TOOL_WHITELIST；红线——写类工具零放行）。
        缺省面（对话轮 executor）零行为差。白名单外调用在 execute 内 ok=false 硬拒
        （结果回模型并留 tool_result）。

        roots/base/access_policy 必须继承主执行器（对话轮 executor）：每个执行器
        在 execute() 期间读自己构造时记下的文件作用域（registry.current_file_scope），
        与其它执行器的构造顺序无关；若不继承、按缺省（相对存储根目录的 data/、
        diary/，零访问闸）装配，定时任务执行环的 read_file/list_files 就读不到
        主执行器能读到的已授权目录。"""
        tools = self._ring_tools
        if tools is None:
            tools = tools_registry.ToolExecutor(
                self._storage,
                allowed_roots=getattr(self._main_tools, "_roots", None),
                base=getattr(self._main_tools, "_base", None),
                whitelist=task_runner_unit.AUTONOMOUS_TOOL_WHITELIST,
                access_policy=getattr(self._main_tools, "_access_policy", None),
            )
            self._ring_tools = tools
        return tools

    # ------------------------------------------------------------- 执行环

    async def run(self, event: Event, entry: dict, intention_ref: str,
                  fire_dt, holiday_tables) -> None:
        """定时 LLM 任务执行环（接口契约）：受限 agent 循环 → 终态裁决 →
        落账（message(proactive) / task_decision）→ 按 recur 重算（唯一合法
        重算点的定时任务半边，写 scheduled_task_rescheduled——调用方
        （proactive_ring）只在 entry_source() == "scheduled_task" 时才会
        走到这里，006-scheduled-task-decouple）。整体异常走降级链（错误与
        边界：永不静默）。"""
        title = str(entry.get("title") or event.payload.get("text") or intention_ref)
        instruction = str(entry.get("instruction") or "")
        max_rounds = task_runner_unit.clamp_max_rounds(entry.get("max_rounds"))
        llm = self._task_llm() or self._chat_llm()
        logger.bind(event_id=event.event_id, intention_ref=intention_ref).info(
            "受限任务执行环启动：{}（max_rounds={}，task_runner={}）",
            title, max_rounds,
            "task_llm" if self._task_llm() is not None else "chat 回落",
        )
        started = time.monotonic()
        try:
            outcome = await self._loop(
                llm, event, title, instruction, max_rounds, fire_dt, holiday_tables,
            )
        except Exception as exc:  # noqa: BLE001 — 整体异常 → 降级链（同型）
            logger.bind(event_id=event.event_id, intention_ref=intention_ref).warning(
                "任务执行环整体异常（机械降级，永不静默）：{!r}", exc,
            )
            outcome = {
                "verdict": "degraded", "text": "", "reason": None,
                "rounds_used": 0, "detail": f"执行环整体异常：{exc!r}",
            }
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        verdict = outcome["verdict"]
        result_event: Event | None = None
        if verdict == "message":
            result_event = await self._push_message(intention_ref, outcome["text"])
        elif verdict == "degraded":
            result_event = await self._push_message(
                intention_ref,
                _TASK_DEGRADED_TEXT.format(title=title,
                                           detail=outcome.get("detail") or "未知"),
            )
        # skip → 零推送（message/renderer 双面）
        await self.append_decision(
            intention_ref, verdict, outcome["rounds_used"],
            str(event.payload.get("fire_at") or ""),
            reason=outcome.get("reason"), summary=outcome.get("summary"),
            model=str(getattr(llm, "model", "") or "unknown"),
            max_rounds=max_rounds,
            result_ref=result_event.event_id if result_event is not None else None,
            triggered_at=event.ts, duration_ms=duration_ms,
        )
        await self.recalc_scheduled_task_due(intention_ref, entry, fire_dt, holiday_tables)

    async def _loop(self, llm, event: Event, title: str, instruction: str,
                    max_rounds: int, fire_dt, holiday_tables) -> dict:
        """受限任务环驱动器（复用有界 AgentRunner）：ctx 组装（任务
        系统提示词 + 影子会话历史）→ chat（重试 1 次）→ 白名单工具轮或终态 →
        达预算注入终态通告收尾。返回
        {verdict, text, reason, summary, rounds_used, detail}。

        与对话轮的差异全部经 Runner 入口参数注入：budget_unit=tool_rounds
        （工具轮机械计数，max_rounds 钳制在前）、cap_hint=TASK_FINAL_NOTICE、
        persist_reply=False（任务环不落 assistant chat 轮，MESSAGE/降级推送归
        run）、只读白名单 executor。Runner 本身不读信箱、不扫事件流、
        不做渠道路由，任务模式同样成立。"""
        holidays, workdays = holiday_tables or (frozenset(), frozenset())
        system = task_runner_unit.render_task_system_prompt(
            title, instruction, fire_dt, holidays, workdays,
        )
        tools = self.tools()
        schemas = [
            schema for schema in (tools.render_schemas() or [])
            if str(getattr(schema, "name", "") or "")
            in task_runner_unit.AUTONOMOUS_TOOL_WHITELIST
        ]
        # 影子会话（对话轮同机制）：ask 事件先入影子，工具往返按流序补入——
        # result 回传通道 = 影子历史（降级回执回传模型的信息基础）。
        shadow = folded.FoldedSession(session_id=None)
        shadow.apply(new_event("message", None, role="user",
                               content=f"（定时任务触发：{title}）", channel="web"))
        applied = 0

        def context_factory(tool_events):
            """Runner 每轮以累计工具事件组装 ctx；影子按事件流序增量补入。"""
            nonlocal applied
            while applied < len(tool_events):
                shadow.apply(tool_events[applied])
                applied += 1
            return SemanticContext(
                system=system,
                history=shadow.history_budget(HISTORY_BUDGET_TOKENS),
                injected=[],
                tools=schemas,
                current=None,  # ask 已在影子历史（回传轮不重渲染当前消息）
            )

        runner = AgentRunner(
            self._storage,
            llm,
            self._builder,
            tools,
            budget=max_rounds,
            budget_unit="tool_rounds",
            cap_hint=task_runner_unit.TASK_FINAL_NOTICE,
            cap_fallback_text=None,
            persist_reply=False,
            context_factory=context_factory,
            max_chat_attempts=_TASK_CHAT_ATTEMPTS,
        )
        async for _chunk in runner.run(event):
            pass

        result = runner.result
        rounds_used = result.rounds_used
        if result.state == "failed":
            failure = getattr(result, "failure", None)
            if llm_health.is_channel_error(failure):
                detail = f"{failure.info.label}（{failure.error_code}）"
            else:
                detail = (f"task_runner 模型调用失败（已重试 "
                          f"{_TASK_CHAT_ATTEMPTS - 1} 次）")
            return {
                "verdict": "degraded", "text": "", "reason": None,
                "rounds_used": rounds_used, "detail": detail,
            }
        if result.state != "completed":
            return {
                "verdict": "degraded", "text": "", "reason": None,
                "rounds_used": rounds_used,
                "detail": f"任务执行环未完成（state={result.state}）",
            }
        terminal = task_runner_unit.parse_task_terminal(result.content)
        if terminal is None:
            # 收尾轮仍无合法终态形态（含仍要工具/空输出）→ 机械降级，永不静默
            return {
                "verdict": "degraded", "text": "", "reason": None,
                "rounds_used": rounds_used,
                "detail": "预算已用尽且收尾轮未产出合法终态（SKIP/MESSAGE）",
            }
        verdict, payload_text = terminal
        return {
            "verdict": verdict, "text": payload_text,
            "reason": payload_text if verdict == "skip" else None,
            "summary": None if verdict == "skip" else payload_text[:200],
            "rounds_used": rounds_used,
        }

    async def _push_message(self, intention_ref: str, content: str) -> Event:
        """任务环 MESSAGE/降级消息推送：proactive 消息只携带 intention_ref；
        落账/广播/回执走唯一出口（ProactivePublisher）。"""
        llm = self._task_llm() or self._chat_llm()
        model = str(getattr(llm, "model", "") or "unknown")
        return await self._publisher.publish(
            content, model=model, extra={"intention_ref": intention_ref},
        )

    async def append_decision(self, intention_ref: str, verdict: str,
                              rounds_used: int, fire_at: str,
                              reason=None, summary=None, *, model=None,
                              max_rounds=None, result_ref=None,
                              triggered_at=None, duration_ms=None) -> None:
        """task_decision 落账（llm 档执行裁决的留痕面；幂等键 = (intention_ref,
        fire_at)——落账即入进程内台账，二次消费前置短路的 依据）。

         观测面追加可选键：model / max_rounds / result_ref / triggered_at /
        duration_ms（供 /monitor/tasks 读面展示真实模型与预算；不携带 prompt、
        instruction、context 等私有输入）。"""
        payload: dict = {
            "intention_ref": intention_ref,
            "verdict": verdict,
            "rounds_used": rounds_used,
            "fire_at": fire_at,
        }
        if reason:
            payload["reason"] = reason
        if summary:
            payload["summary"] = summary
        if model:
            payload["model"] = model
        if max_rounds is not None:
            payload["max_rounds"] = max_rounds
        if result_ref:
            payload["result_ref"] = result_ref
        if triggered_at:
            payload["triggered_at"] = triggered_at
        if duration_ms is not None:
            payload["duration_ms"] = duration_ms
        decision = new_event("task_decision", None, **payload)
        await self._storage.append(decision)
        self._decision_keys.add((intention_ref, fire_at))
        logger.bind(event_id=decision.event_id, intention_ref=intention_ref).info(
            "task_decision 已落账：verdict={} rounds_used={} fire_at={}",
            verdict, rounds_used, fire_at,
        )

    @staticmethod
    def _next_occurrence_or_none(ref: str, recur, fire_dt, holiday_tables):
        """下一次触发时刻（两半边共用）：停机错过的不逐个补跑，直接推到将来；
        非法规则（创建闸已拦）→ 记警告并返回 None（不重算不猜）。"""
        holidays, workdays = holiday_tables or (frozenset(), frozenset())
        now_dt = datetime.now(ZoneInfo("Asia/Shanghai"))
        nxt = recurrence_unit.next_occurrence(
            recur, fire_dt, holidays=holidays, workdays=workdays,
        )
        while nxt is not None and nxt <= now_dt:
            nxt = recurrence_unit.next_occurrence(
                recur, nxt, holidays=holidays, workdays=workdays,
            )
        if nxt is None:
            logger.warning("recur 规则非法，重算跳过（不猜不补）：ref={} recur={!r}",
                           ref, recur)
        return nxt

    @staticmethod
    def _causal_ts(fire_dt: datetime) -> str:
        """因果单调 ts（两半边共用）：重算是触发事实的直接后继——事件逻辑
        时刻取 max(墙钟, fire_at)，保证重放序恒落在其修订的条目/提醒之后
        （视图消费 updated/rescheduled 时条目必已在场，悬空引用不可能因 ts
        倒挂产生；生产态 fire_at ≤ 墙钟，此取值 ≡ 墙钟，零行为差）。"""
        now_dt = datetime.now(ZoneInfo("Asia/Shanghai"))
        ts_dt = fire_dt if fire_dt > now_dt else now_dt
        return ts_dt.isoformat()

    async def recalc_due(self, intention_ref, entry, fire_dt, holiday_tables) -> None:
        """意图 recur 重算落账（唯一合法重算点的 intention 半边——append
        intention_updated(due_at=下一 occurrence)，零直接改视图文件）。幂等
        防线：条目 due_at 已晚于本次 fire_at = 已推进（重算重复执行零双
        推进）。定时 LLM 任务的 recur 重算走 recalc_scheduled_task_due
        （写 scheduled_task_rescheduled，不污染 intention_updated）。"""
        recur = (entry or {}).get("recur")
        if not recur or fire_dt is None:
            return
        current_due = parse_aware((entry or {}).get("due_at"))
        if current_due is not None and current_due > fire_dt:
            return  # 已推进（幂等：视图 due 晚于本次触发 = 重算已完成）
        nxt = self._next_occurrence_or_none(intention_ref, recur, fire_dt, holiday_tables)
        if nxt is None:
            return
        base = new_event(
            "intention_updated",
            None,
            intention_id=intention_ref,
            changes={"due_at": nxt.isoformat()},
        )
        updated = Event(
            event_id=base.event_id,
            ts=self._causal_ts(fire_dt),
            version=base.version,
            type=base.type,
            session_id=base.session_id,
            payload=base.payload,
        )
        await self._storage.append(updated)
        logger.bind(event_id=updated.event_id, intention_ref=intention_ref).info(
            "意图重算落账：due_at → {}（recur={}，下一 occurrence）",
            nxt.isoformat(), recur,
        )
        self._refresh_view()  # 投影接线：重算即刷新（fired 重武装随之生效）

    async def recalc_scheduled_task_due(self, task_id, entry, fire_dt, holiday_tables) -> None:
        """定时 LLM 任务 recur 重算落账（唯一合法重算点的定时任务半边——
        append scheduled_task_rescheduled(due_at=下一 occurrence)，与
        recalc_due 互相独立，不写 intention_updated、不刷新 IntentionView）。
        逻辑与 recalc_due 完全对称，只是写入的事件类型与刷新的视图不同
        （006-scheduled-task-decouple）。"""
        recur = (entry or {}).get("recur")
        if not recur or fire_dt is None:
            return
        current_due = parse_aware((entry or {}).get("due_at"))
        if current_due is not None and current_due > fire_dt:
            return  # 已推进（幂等：视图 due 晚于本次触发 = 重算已完成）
        nxt = self._next_occurrence_or_none(task_id, recur, fire_dt, holiday_tables)
        if nxt is None:
            return
        base = new_event(
            "scheduled_task_rescheduled",
            None,
            task_id=task_id,
            due_at=nxt.isoformat(),
        )
        rescheduled = Event(
            event_id=base.event_id,
            ts=self._causal_ts(fire_dt),
            version=base.version,
            type=base.type,
            session_id=base.session_id,
            payload=base.payload,
        )
        await self._storage.append(rescheduled)
        logger.bind(event_id=rescheduled.event_id, task_id=task_id).info(
            "定时任务重算落账：due_at → {}（recur={}，下一 occurrence）",
            nxt.isoformat(), recur,
        )
        if self._refresh_scheduled_task_view is not None:
            self._refresh_scheduled_task_view()  # 刷新即 fired 重武装生效

    # ------------------------------------------------------------- 启动补跑

    def dangling_reminders(self, reminders, proactive_refs) -> list[Event]:
        """recover 4' 判定：过期（fire_at ≤ 当下）且未消费（其后无同 intention_ref 的
        proactive）→ 迟到补发队列。事件身份/载荷原样 + late=True 标注（同
        event_id 保 _handled 去重——recover 与 run 步的二次扫描不双发）。

         扩展：intention 提醒的 llm 档消费 = task_decision（skip 无
        proactive 留痕）——(intention_ref, fire_at) 幂等键命中即视为已消费
        （悬空提醒补发不误伤 skip 终态，「上周三为什么没叫我」可回溯不污染）。"""
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        late: list[Event] = []
        for position, event in reminders:
            fire_at = parse_aware(event.payload.get("fire_at"))
            if fire_at is None or fire_at > now:
                continue  # 未到期（「已过期」条件失守即跳过——双边界之一）
            intention_ref = event.payload.get("intention_ref")
            if isinstance(intention_ref, str) and intention_ref:
                fire_key = str(event.payload.get("fire_at") or "")
                if (intention_ref, fire_key) in self._decision_keys:
                    continue  # llm 档已裁决（决策即消费凭证——recover 面）
            ref_key = str(intention_ref or "")
            if any(ref == ref_key and later > position
                   for later, ref in proactive_refs):
                continue  # 已消费（「无后续 proactive」条件失守——双边界之二）
            late.append(
                Event(
                    event_id=event.event_id,
                    ts=event.ts,
                    version=event.version,
                    type=event.type,
                    session_id=event.session_id,
                    payload={**event.payload, "late": True},
                )
            )
        return late


__all__ = ["TaskRing", "parse_aware"]
