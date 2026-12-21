"""kernel/proactive_ring.py —— 主动开口的唯一出口与提醒/周报消费。

分层（A5）：
- `ProactivePublisher`：**唯一**的主动消息落账面——append message(proactive=True)、
  置锚点（None = 系统级会话）、折入 proactive 折叠态、全渠广播与逐渠道回执。
  直通提醒、任务执行环、主动性编排三个生产者都只经这里开口；
- `ProactiveConsumer`：reminder / review_due 的消费判定（与用户轮同一条循环，
  不同 worker 并发、不取全局回合锁）——该不该发、发什么在这里一处决定，
  通过则交给 Publisher。

clock 只声明事实（reminder / review_due 事件），不触达渲染与广播；本模块不读
信箱、不扫事件流、不 import 任何具体渠道实现。依赖全部构造注入。
"""

from __future__ import annotations

import inspect
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from loguru import logger

from src.common import holidays as holidays_unit
from src.common import recurrence as recurrence_unit
from src.events import Event, new_event
from src.kernel.task_ring import TaskRing, parse_aware
from src.projections import folded

# 主动行为审查指令（主动行为需 LLM 审查——该不该发、
# 说什么一次完成；输出契约 = JSON 对象，llm.providers.review 按此解析）
_PROACTIVE_REVIEW_DIRECTIVE = (
    "【主动行为审查】当前消息是系统提醒（待办到期，非用户发言）。请审查是否"
    "应主动联系用户：\n"
    '- 不该打扰（用户正忙、提醒已过时、不值得打断）→ 输出 {"should_act": false}\n'
    '- 应当告知 → 输出 {"should_act": true, "reply": "<要主动发送的一句话>"}\n'
    "只输出 JSON 对象，不要输出其他任何文字。"
)

# 周期复盘审查指令（review_due 消费复用 handle_proactive 链路，
# 不开第二条主动消息管道——审查契约与 reminder 同型，仅指令面换复盘语境）
_WEEKLY_REVIEW_DIRECTIVE = (
    "【周期复盘审查】当前消息是每周复盘触发（review_due，period=week，非用户"
    "发言）。系统段已附本周意图复盘素材（完成率/目标进度/下周建议素材）。请"
    "审查是否应主动发送本周周报：\n"
    '- 不该发送（无素材、素材空洞、不值得打扰）→ 输出 {"should_act": false}\n'
    '- 应当发送 → 输出 {"should_act": true, "reply": "<周报：完成率+下周建议>"}\n'
    "只输出 JSON 对象，不要输出其他任何文字。"
)

# review_due 消费的 ask 文本（复盘触发的当前消息语义——RAG query 与审查上下文
# 的 user 轮载体；period 固定 week，值域见 events.REVIEW_PERIODS）
_WEEKLY_REVIEW_ASK = "（周期复盘触发：本周检视，请基于本周意图素材生成周报）"

# 迟到标注（字面措辞；recover 重入队的 reminder 携 late=True，
# 消费侧据此在审查上下文与消息载荷带标注）
_LATE_MARK = "迟到的提醒"
_LATE_REVIEW_NOTE = "（注意：这是一条迟到的提醒——已错过 fire_at，属于崩溃/停机后的补发场景。）"
_UNSET = object()


class ProactiveInbox:
    """最近一条主动消息的只读回流源（A8，单时间线全局池）。

    主动消息落 `session_id=None` 的系统事件（与时间线同属一段上下文）；
    本类只让「下一条用户消息」在 system 段看到最近一条主动消息，便于接上刚才的话。

    - 进程内：`ProactivePublisher.publish` 成功后立即 `note(event)`；
    - 重启后：首次取用时懒扫描一次事件流（与 /continue 的最近摘要同款罕见读旁路）；
    - 同一条主动消息全局只注入一次（进程内记忆）；注入失败/无事件 = 空串，
      与未接线行为完全一致。
    """

    def __init__(self, storage, *, max_chars: int = 1_000) -> None:
        self._storage = storage
        self._max_chars = max(1, int(max_chars))
        self._latest = None
        self._scanned = False
        self._active: str = ""
        self._active_owner: object = _UNSET
        self._injected: set[str] = set()

    def note(self, event: Event) -> None:
        """记录刚发布的主动消息（进程内来源，零扫描）。"""
        self._latest = event
        self._scanned = True

    def _load_latest(self):
        """懒加载最近一条主动消息（只在进程内没有记录时扫描一次）。"""
        if self._scanned:
            return self._latest
        self._scanned = True
        root = getattr(self._storage, "root", None)
        if root is None:
            return None
        try:
            from pathlib import Path

            from src.storage.reader import iter_events

            latest = None
            for event in iter_events(Path(root)):
                payload = event.payload or {}
                if (event.type == "message"
                        and payload.get("role") == "assistant"
                        and payload.get("proactive")):
                    latest = event
            self._latest = latest
        except Exception as exc:  # noqa: BLE001 — 回流源失败 = 空注入（不炸对话）
            logger.warning("主动消息回流源扫描失败（按无主动消息处理）：{!r}", exc)
            self._latest = None
        return self._latest

    def begin_turn(self, session_id=None) -> None:
        """用户轮开始：取一次全局回流提示（同一条主动消息只注入一次）。

        回流提示绑定到开启它的用户轮来源标记（单时间线主轮为 timeline 常量），
        并发的主动行为审查（user 事件 session_id=None）读不到这份提示。
        """
        self._active = ""
        event = self._load_latest()
        if event is None:
            return
        if event.event_id in self._injected:
            return
        self._injected.add(event.event_id)
        content = str((event.payload or {}).get("content") or "").strip()
        if not content:
            return
        self._active_owner = session_id
        self._active = (
            "【你最近主动发给用户的话（只读参考，不是用户发言；用户可能正在回应它）】\n"
            + content[: self._max_chars]
        )

    def active_note(self, session_id=None) -> str:
        """本轮 system 段追加文本（只对开启它的那一轮可见；轮外/别人 = 空串）。"""
        if self._active_owner is _UNSET or session_id != self._active_owner:
            return ""
        return self._active

    def end_turn(self, session_id=None) -> None:
        """用户轮结束：清理本轮注入（不影响已记录的「已注入」事实）。"""
        if self._active_owner is not _UNSET and session_id != self._active_owner:
            return
        self._active = ""
        self._active_owner = _UNSET


class ProactivePublisher:
    """主动消息唯一出口：落账 → 置锚 → 折入唯一时间线折叠态 → 全渠广播 + 回执。"""

    def __init__(self, storage, sink, inbox: ProactiveInbox | None = None,
                 folded_session=None) -> None:
        self._storage = storage
        self._sink = sink
        self._inbox = inbox
        # 单时间线：主动消息与主对话共用一段折叠态（kernel 注入同一实例）；
        # 独立构造（测试）时自建一个空折叠态承接主动消息。
        self.fold = folded_session if folded_session is not None else \
            folded.FoldedSession(session_id=None)

    async def publish(self, content: str, *, model: str,
                      extra: dict | None = None) -> Event:
        """唯一落账面（payload 键序：基础键 → extra 追加键，与拆分前逐字一致）。"""
        payload: dict = {
            "role": "assistant",
            "content": content,
            "model": model,
            "channel": "terminal",
            "proactive": True,
        }
        if extra:
            payload.update(extra)
        event = new_event("message", None, **payload)
        await self._storage.append(event)  # 先落盘（事件流事实）
        if self._inbox is not None:
            self._inbox.note(event)  # A8 回流：下一轮用户会话只读可见
        # proactive 回执锚点先于渲染置位：None = 系统级会话键，
        # 广播各渠道回执同锚本轮 proactive assistant 事件（广播语义下
        # 锚点对账全渠同语义）；渲染前在位 = self 模式适配器终结 chunk
        # 冲刷时即可取得（无需挂起待补）。
        self._sink.set_anchor(None, event.event_id)
        self.fold.apply(event)  # 并入唯一时间线折叠态（主动消息与主对话连续）
        await self.render(content, payload.get("intention_ref"))
        return event

    async def render(self, content: str, intention_ref) -> None:
        """主动消息多渠道推送（接口契约"handle_proactive
        的 renderer 回调"）：proactive 无会话归属（session=None）→ 渠道
        维度缺省 = 注册表全渠广播（已注册渠道逐一送达）；注册表为空时
        回退缺省 renderer（冻结的终端渲染形态零影响）。final=True：单 chunk
        即完整消息，渲染消费者的卡片冲刷语义由 chunk 附着事实承载。

         回执粒度（错误与边界·广播分列）：每渠道独立 render + flush 检查点
        ——单渠道投递失败（如 web 零连接，flush 抛错）不落该渠道回执且不阻塞
        广播（未送达不是事实， 的广播推广）；成功渠道各落一条 delivery
        （channel 分列不塌缩，delivery_receipt=kernel 渠道；每条同锚本轮
        proactive assistant 事件——锚点已在 publish 渲染前置位）。"""
        chunk = SimpleNamespace(delta=content, call=None, final=True, proactive=True,
                                intention_ref=intention_ref)
        self._sink.annotate(chunk, None, None)
        registry = self._sink.registry
        if registry:
            for channel, consumer in list(registry.items()):
                delivered = True
                media_assets = None
                try:
                    await self._sink.render_via(consumer, chunk)
                    media_assets = await self._sink.flush_via(consumer, None)  # 广播面冲刷（投递检查点）
                except Exception as exc:  # noqa: BLE001 — 单渠道失败不阻塞广播
                    delivered = False
                    logger.warning(
                        "proactive 渠道投递失败（不落该渠道回执，广播继续，channel={}）：{!r}",
                        channel, exc,
                    )
                await self._sink.emit_kernel_receipt(
                    channel, None, delivered, media_assets)
        else:
            await self._sink.render_via(None, chunk)


class ProactiveConsumer:
    """reminder / review_due 消费判定（“是否发、发什么”唯一判定处）。"""

    def __init__(self, storage, builder, publisher: ProactivePublisher,
                 task_ring: TaskRing, intention_view_getter, llm_getter) -> None:
        self._storage = storage
        self._builder = builder
        self._publisher = publisher
        self._task_ring = task_ring
        self._intention_view = intention_view_getter
        self._llm = llm_getter

    async def handle(self, event: Event) -> None:
        """reminder 消费闭环（接口契约）：

        reminder → ContextBuilder（以提醒原文为当前消息——辐条② RAG 辐条以此
        为 query 实时重检）→ llm.review（该不该发、说什么一次完成）→
        decision.should_act → 通过则 publisher.publish（session_id=None 系统级
        会话，不进用户会话折叠态）+ 全渠广播 → 拒绝则安静。

        消费语义与发不发解耦：无论决定如何，IntentionView 消费侧置位 fired
        （与 clock 声明侧并集，幂等无害）——同 intention_ref 只发一次。审查失败 =
        安静 + 日志（主动消息的失败方向：宁失话不扰人）。late 标注（recover
        补发场景）：审查上下文与消息载荷携带「迟到的提醒」。

        review_due 周期复盘同链路消费——复盘上下文组装（本周 intention
        完成率/目标进度/下周建议素材，来自 IntentionView 三视图）→ llm.review
        审查该不该发 → 通过则 message(proactive=True, review="weekly") 落账 +
        全渠渲染推送；拒绝安静。review_due 无条目归属，周报载荷不带 intention_ref。

        reminder 消费分道：
        - 终态意图（done/cancelled）的悬空 reminder → 零触发零重算零 decision；
        - workday recur 开火日命中 holidays（或周末未调休）→ 日历直达裁决：
          零 LLM 零推送零 decision + 静默重算；
        - exec_mode=llm → 受限任务执行环（TaskRing）：task_decision
          幂等键 (intention_ref, fire_at) 命中即短路；
        - direct（含 exec_mode 缺省）→ 既有 proactive 链逐字不变，recur 在场时
          消费后重算。
        """
        payload = event.payload
        is_review = event.type == "review_due"  # 周期复盘（period=week）
        text = _WEEKLY_REVIEW_ASK if is_review else str(payload.get("text") or "")
        intention_ref = payload.get("intention_ref")
        late = bool(payload.get("late"))
        llm = self._llm()
        model = str(getattr(llm, "model", "") or "unknown")

        # 分道前取数（intention 提醒限定；视图缺席 = 缺省直通档）。holiday 两表仅
        # recur 在场时装载（按次读——覆盖层/出厂默认的装载优先级每次生效）。
        entry = self._task_ring.entry(intention_ref) if intention_ref else None
        fire_dt = parse_aware(payload.get("fire_at")) if intention_ref else None
        recur = (entry or {}).get("recur")
        holiday_tables = None
        if recur:
            holiday_tables = holidays_unit.load_holiday_tables(
                getattr(self._storage, "root", None)
            )
        if entry is not None and not is_review:
            if entry.get("status") in ("done", "cancelled"):
                logger.bind(event_id=event.event_id, intention_ref=intention_ref).info(
                    "终态意图（status={}）的悬空 reminder：零触发零重算零 decision"
                    "（终态语义延续）", entry.get("status"),
                )
                return
            if recur == "workday" and fire_dt is not None and holiday_tables is not None:
                fire_day = fire_dt.astimezone(ZoneInfo("Asia/Shanghai")).date()
                if not recurrence_unit.is_workday(fire_day, *holiday_tables):
                    logger.bind(event_id=event.event_id, intention_ref=intention_ref).info(
                        "workday 意图开火日 {} 非工作日（节假日/周末）：静默跳过"
                        "（零 LLM 零推送零 decision）并重算到下一 occurrence", fire_day,
                    )
                    await self._task_ring.recalc_due(
                        intention_ref, entry, fire_dt, holiday_tables)
                    return
            if (entry.get("exec_mode") or "direct") == "llm":
                fire_key = str(payload.get("fire_at") or "")
                if self._task_ring.has_decision(intention_ref, fire_key):
                    logger.bind(event_id=event.event_id, intention_ref=intention_ref).info(
                        "task_decision 幂等命中（同 (intention_ref, fire_at) 已裁决）："
                        "循环不重跑不重推送不重算"
                    )
                    return
                # 消费侧置位先于执行环（fired 声明/消费并集口径；环内重算刷新
                # 视图时经重放判别重武装——置位不残留到下一 occurrence）
                self._mark_fired(intention_ref)
                await self._task_ring.run(
                    event, entry, intention_ref, fire_dt, holiday_tables)
                return

        should_act, reply = False, ""
        try:
            decision = await llm.review(
                self._review_context(event, text, late, review=is_review)
            )
            should_act, reply = decision.should_act, decision.reply
        except Exception as exc:  # noqa: BLE001 — 审查失败面不设限（安静 + 日志）
            logger.bind(event_id=event.event_id, intention_ref=intention_ref).warning(
                "主动行为审查失败（安静收尾，fired 照常置位）：{}", exc
            )
        if should_act:
            content = reply
            if late and not content.startswith(_LATE_MARK):
                content = f"{_LATE_MARK}：{content}"  # 迟到标注可达（content 通道）
            extra: dict = {}
            if is_review:
                extra["review"] = "weekly"
            else:
                extra["intention_ref"] = intention_ref
            if late:  # 迟到标注第二落点（payload 通道，同语义交 消费）
                extra["late"] = True
                extra["late_note"] = _LATE_MARK
            await self._publisher.publish(content, model=model, extra=extra)
            logger.bind(event_id=event.event_id, intention_ref=intention_ref).info(
                "主动消息已推送（proactive，session={}）：{}",
                "None/weekly" if is_review else "None", content,
            )
        else:
            logger.bind(event_id=event.event_id, intention_ref=intention_ref).info(
                "主动行为审查拒绝（安静，不落 message 事件）"
            )
        self._mark_fired(intention_ref)  # 消费侧置位（与声明侧并集）
        # direct 档（含 exec_mode 缺省）recur 在场 → 消费后重算（唯一合法
        # 重算点的 direct 半边——纯提醒每日重复；llm 档重算归 TaskRing.run）
        if recur and fire_dt is not None:
            await self._task_ring.recalc_due(
                intention_ref, entry, fire_dt, holiday_tables)

    async def deliver(self, content: str, *, model: str, decision_ref: str) -> Event:
        """主动性编排投递面（复用既有消息族与渠道面）：
        message(proactive=True, decision_ref=放行决策 event_id) 落账 → proactive
        折叠态 → 全渠渲染广播。不带 intention_ref：编排消息不是提醒消费凭证
        （replay.proactive_refs 据 decision_ref 排除，悬空提醒补发不被误伤）。
        判定/造句归调用方（装配根注入的 proactive 编排），本方法只落账与投递。"""
        event = await self._publisher.publish(
            content, model=model, extra={"decision_ref": decision_ref})
        logger.bind(event_id=event.event_id, decision_ref=decision_ref).info(
            "主动性编排推送（proactive，session=None）：{}", content,
        )
        return event

    def _review_context(self, event: Event, text: str, late: bool,
                        *, review: bool = False):
        """审查上下文组装：提醒原文为当前消息（RAG query）+ 系统级会话折叠态
        （跨提醒连续）+ 审查指令（system 段尾追加，与 agent_runner.TOOL_CAP_HINT 同落点）。

         review 面：review_due 消费时 ctx.system 先附复盘素材
        （IntentionView 三视图——本周完成率/目标进度/下周建议素材，投影是唯一
        数据源），再附周期复盘审查指令（当刻视图快照语义：素材组装一次性读
        投影，接受分钟级陈旧， 错误边界）。"""
        ask = new_event("message", None, role="user", content=text, channel="terminal")
        # 主动审查不是用户轮：显式禁止主动消息回流注入（即使与用户轮并发）
        build = self._builder.build
        try:
            accepts = "with_proactive" in inspect.signature(build).parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in inspect.signature(build).parameters.values()
            )
        except (TypeError, ValueError):
            accepts = False
        ctx = (build(self._publisher.fold, ask, with_proactive=False)
               if accepts else build(self._publisher.fold, ask))
        if review:
            material = self._weekly_review_material()
            if material:
                ctx.system = f"{ctx.system}\n\n{material}"
            directive = _WEEKLY_REVIEW_DIRECTIVE
        else:
            directive = _PROACTIVE_REVIEW_DIRECTIVE
        if late:
            directive = f"{directive}\n{_LATE_REVIEW_NOTE}"  # 迟到标注（审查上下文通道）
        ctx.system = f"{ctx.system}\n\n{directive}"
        logger.bind(event_id=event.event_id).debug("主动行为审查上下文已组装")
        return ctx

    def _weekly_review_material(self) -> str:
        """复盘素材组装（来自 IntentionView 三视图——投影是
        唯一数据源）：本周完成率（week horizon 条目 done/(done+open)）+ 目标
        进度（goal_tree 聚合）+ 下周建议素材（开放条目 title + 当日日程）。
        投影缺席（未接线）= 空素材（审查指令仍在，素材空洞由审查面裁量）；
        投影失败降级 + 日志（素材是审查输入不是主路，消费不中断）。"""
        view = self._intention_view()
        if view is None:
            return ""
        try:
            lines: list[str] = ["【本周意图复盘素材】"]
            groups = view.todo_view()
            week_done = [e for e in groups.get("done") or []
                         if e.get("horizon") == "week"]
            week_open = [e for e in groups.get("open") or []
                         if e.get("horizon") == "week"]
            total = len(week_done) + len(week_open)
            if total:
                rate = len(week_done) / total
                lines.append(
                    f"- 本周完成率：{rate:.2f}（{len(week_done)}/{total}）"
                )
            if week_done:
                lines.append("- 本周已完成：" + "；".join(
                    str(e.get("title") or e.get("id") or "")
                    for e in week_done))
            if week_open:
                lines.append("- 开放中（下周建议素材）：" + "；".join(
                    str(e.get("title") or e.get("id") or "")
                    for e in week_open))
            tree = view.goal_tree()
            roots = [node for node in tree.values() if not node.get("parent_id")]
            if roots:
                lines.append("- 目标树进度：" + "；".join(
                    f"{node.get('title') or node.get('id')}（{node.get('progress', 0):.0%}）"
                    for node in roots))
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
            schedule = view.schedule_view(today)
            if schedule:
                lines.append("- 今日日程：" + "；".join(
                    str(e.get("title") or e.get("id") or "")
                    for e in schedule))
            return "\n".join(lines)
        except Exception as exc:  # noqa: BLE001 — 投影失败面不设限（素材降级）
            logger.warning("复盘素材组装失败（降级为空素材，审查面裁量）：{}", exc)
            return ""

    def _mark_fired(self, intention_ref) -> None:
        """消费侧只更新 IntentionView；失败不阻断提醒消费。"""
        view = self._intention_view()
        if view is None or not isinstance(intention_ref, str) or not intention_ref:
            return
        try:
            view.mark_fired(intention_ref)
        except Exception as exc:  # noqa: BLE001 — 声明侧与 T0 重放兜底
            logger.warning("视图 fired 消费侧置位失败（降级）：{}", exc)


__all__ = ["ProactiveInbox", "ProactivePublisher", "ProactiveConsumer"]
