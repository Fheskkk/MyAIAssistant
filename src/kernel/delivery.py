"""kernel/delivery.py —— 对话接力交付（后台任务结果回主对话）。

我是：后台任务结果的领取/注入/结算（present / suppress / 回待交付）、沉默超时后
的接力交付轮（复用 AgentRunner，工具往返经影子会话回传）、交付事件派生与投影
应用。我不是：任务执行（task_supervisor/background_tasks）、主动开口
（proactive_ring）、对话轮（kernel）。

交付轮与用户轮共用全局回合锁（两次生成不交错）；渲染/回执走 ChannelSink，
注入检测走 kernel 注入的 guard 扫描缝，历史视图走 kernel 注入的只读视图缝。
依赖全部构造注入，本模块不读信箱、不扫事件流（启动扫描归 kernel.recover）。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from loguru import logger

from src.events import Event, new_event
from src.kernel.agent_runner import (
    MAX_TOOL_CALLS_PER_TURN,
    AgentRunner,
    RunHooks,
    tool_cap_hint,
)
from src.kernel.dialogue_tools import DIRECT_TOOL_NAMES
from src.projections import folded
from src.storage.reader import iter_events

# A8：会写 intention_* 事件的直调工具（交付轮写后刷新意图视图；list/文件只读不刷新）
_INTENTION_WRITE_TOOL_NAMES = frozenset({
    "intention_create", "intention_update", "intention_complete", "intention_cancel",
})

# 会写 scheduled_task_* 事件的直调工具（交付轮写后刷新定时任务视图，与
# intention 视图各自独立刷新；006-scheduled-task-decouple）。
_SCHEDULED_TASK_WRITE_TOOL_NAMES = frozenset({
    "scheduled_task_create", "scheduled_task_cancel",
})


def without_task_ref(event: Event) -> Event:
    """回传视图副本：payload 去掉 task_ref，原事件不动。

    接力交付轮的工具事件带 task_ref（AgentRunner 从触发事件复制），而折叠态对带
    task_ref 的 tool_call 不建历史条目——原事件 apply 进影子会话，模型就看不到
    自己刚执行的往返。副本只进影子；落盘事件逐字不变。"""
    if "task_ref" not in event.payload:
        return event
    return replace(event, payload={
        key: value for key, value in event.payload.items() if key != "task_ref"})


class DeliveryRing:
    """后台任务交付面（构造注入 storage/builder/dialogue tools/共享折叠态与单轮锁）。"""

    def __init__(self, storage, builder, dialogue_tools, sink, folded_session, lock,
                 history_view, guard_scan_chunks, guard_scan_tool_result,
                 llm_getter, service_getter, intention_refresh=None,
                 scheduled_task_refresh=None) -> None:
        self._storage = storage
        self._builder = builder
        self._dialogue_tools = dialogue_tools
        self._sink = sink
        self._folded = folded_session
        self._lock = lock
        self._history_view = history_view
        self._guard_scan_chunks = guard_scan_chunks
        self._guard_scan_tool_result = guard_scan_tool_result
        self._llm = llm_getter
        self._service = service_getter
        # A8：交付轮也能直调意图写工具——写后刷新意图视图（只读工具不刷新）
        self._intention_refresh = intention_refresh
        # 定时任务写工具同理（006-scheduled-task-decouple；None = 不接线）
        self._scheduled_task_refresh = scheduled_task_refresh

    # --------------------------------------------------------- 领取 / 结算

    async def claim_pending(self) -> list:
        """领取全部待交付的终态任务（单时间线：不再按会话过滤）。"""
        service = self._service()
        if service is None:
            return []
        claimed = []
        for record in service.list():
            if not record.terminal or record.delivery_state != "pending":
                continue
            if service.claim_delivery(record.task_id):
                claimed.append(service.get(record.task_id))
        return claimed

    @staticmethod
    def inject_deliveries(ctx, records: list) -> None:
        if not records:
            return
        chunks = []
        for record in records:
            body = {
                "task_id": record.task_id,
                "state": record.state,
                "task_card": record.task_card,
                "result": record.result,
                "error": record.error,
            }
            chunks.append(SimpleNamespace(
                content=json.dumps(body, ensure_ascii=False),
                metadata={"source": "task_result", "task_id": record.task_id},
            ))
        ctx.injected = list(getattr(ctx, "injected", []) or []) + chunks
        ctx.system = (
            f"{ctx.system}\n\n【系统指令】本轮有待交付任务结果。结合最新对话决定如何表达；"
            "呈现结果后对对应任务调用 resolve_delivery(decision='present')；"
            "结果已过期或无需再提时调用 resolve_delivery(decision='suppress', reason=...)。"
            "可以只处理交付而保持沉默。每个注入任务都要明确决策，不要复述固定模板。"
        )

    async def settle_deliveries(
        self, records: list, tool_events: list, reply: Event | None, *, completed: bool,
    ) -> None:
        if not records:
            return
        service = self._service()
        if service is None:
            return
        results = {
            str(event.payload.get("call_id")): event
            for event in tool_events if event.type == "tool_result"
        }
        resolved: set[str] = set()
        if completed:
            for call in tool_events:
                if call.type != "tool_call" or call.payload.get("tool_name") != "resolve_delivery":
                    continue
                result = results.get(str(call.payload.get("call_id")))
                if result is None or not result.payload.get("ok"):
                    continue
                try:
                    decision = json.loads(result.payload.get("result") or "{}")
                except ValueError:
                    continue
                task_id = str(decision.get("task_id") or "")
                if task_id not in {record.task_id for record in records}:
                    continue
                current = service.get(task_id)
                if current is None:
                    continue
                action = decision.get("decision")
                if action == "present" and reply is not None and reply.payload.get("content"):
                    updated = await service.transition(
                        task_id, current.state, delivery_state="delivered",
                        result_ref=reply.event_id,
                    )
                    self._apply_projection(updated)
                    resolved.add(task_id)
                elif action == "suppress":
                    updated = await service.transition(
                        task_id, current.state, delivery_state="suppressed",
                    )
                    self._apply_projection(updated)
                    resolved.add(task_id)
        for record in records:
            if record.task_id not in resolved:
                service.reset_delivery(record.task_id)

    def _apply_projection(self, record) -> None:
        if record is None:
            return
        self._folded.apply(new_event(
            "background_task", record.session_id,
            task_id=record.task_id, state=record.state,
            delivery_state=record.delivery_state, result_ref=record.result_ref,
        ))

    # --------------------------------------------------------- 交付事实派生

    def _delivery_events(self):
        root = getattr(self._storage, "root", None)
        if root is not None and Path(root).exists():
            try:
                yield from iter_events(Path(root))
                return
            except Exception as exc:  # noqa: BLE001 — 读面故障按内存事件兜底
                logger.warning("后台任务交付去重扫描失败（回退进程内事件）：{!r}", exc)
        for event in getattr(self._storage, "events", []) or []:
            yield event

    def delivered(self, task_id: str) -> bool:
        """只对账已有 present 决策的回复；未决策可见文本不关闭待交付。"""
        from src.kernel.background_tasks import BackgroundTaskService

        delivered = BackgroundTaskService.delivered_task_ids(
            list(self._delivery_events())
        )
        return task_id in delivered

    # --------------------------------------------------------- 沉默交付轮

    async def deliver(self, task) -> Event | None:
        """沉默交付与用户轮共用唯一轮锁，避免两次生成交错。"""
        async with self._lock:
            return await self._deliver_locked(task)

    async def _deliver_locked(self, task) -> Event | None:
        """沉默超时后的主对话交付轮；原材料由主模型决定呈现或丢弃。"""
        task_id = str(getattr(task, "task_id", "") or "")
        if not task_id or not getattr(task, "terminal", False):
            return None
        if self.delivered(task_id):
            return None
        service = self._service()
        if service is None:
            return None
        records = [task]
        for record in await self.claim_pending():
            if record.task_id != task_id:
                records.append(record)
        session_id = task.session_id
        session = self._folded
        history_view = self._history_view(session)
        event = new_event(
            "message", session_id, role="user", content="", channel="web",
            task_ref=task_id,
        )
        # 工具轮的 ctx 视图（影子会话，同主对话轮）：继承历史视图的条目与摘要，已执行的
        # 直调工具往返（账本、对话原文回忆、知识库检索）按流序补入——结果回传同一个模型的通道 = 影子
        # 历史。没有它，后续每一轮拿到的 ctx 都和首轮相同，模型看不到结果就重复调用，
        # 账本写入会重复执行。触发事件是空正文的合成消息，不入影子（没有「当前问题」）。
        shadow = folded.FoldedSession(session_id=session_id)
        shadow.messages.extend(history_view.messages)
        shadow.summary = session.summary

        def context_factory(tool_events):
            ctx = self._builder.build(
                shadow if tool_events else history_view, event, with_current=False)
            ctx.current = None
            ctx.current_vision_guard_flag = False
            return ctx

        async def prepare_context(ctx):
            self.inject_deliveries(ctx, records)
            await self._guard_scan_chunks(ctx)

        async def on_tool_round(call_event, result_event):
            # 交付轮的工具事件带 task_ref，折叠态不为它建历史条目：影子里 apply 去掉
            # task_ref 的副本（落盘事件不受影响）。注入检测点②同主对话轮：flag 副本只进
            # 回传视图。A8：意图写工具在交付轮也可直调，写后刷新视图；只读不刷新。
            shadow.apply(without_task_ref(call_event))
            shadow.apply(without_task_ref(
                await self._guard_scan_tool_result(result_event)))
            tool_name = call_event.payload.get("tool_name")
            if self._intention_refresh is not None and tool_name in _INTENTION_WRITE_TOOL_NAMES:
                try:
                    self._intention_refresh()
                except Exception as exc:  # noqa: BLE001 — 刷新失败不阻断交付
                    logger.warning("交付轮意图视图刷新失败（降级）：{!r}", exc)
            if (self._scheduled_task_refresh is not None
                    and tool_name in _SCHEDULED_TASK_WRITE_TOOL_NAMES):
                try:
                    self._scheduled_task_refresh()
                except Exception as exc:  # noqa: BLE001 — 刷新失败不阻断交付
                    logger.warning("交付轮定时任务视图刷新失败（降级）：{!r}", exc)

        reply_extra = {"task_ref": task_id, "task_state": task.state}
        runner = AgentRunner(
            self._storage,
            self._llm(),
            self._builder,
            self._dialogue_tools,
            budget=MAX_TOOL_CALLS_PER_TURN,
            cap_hint=tool_cap_hint(
                MAX_TOOL_CALLS_PER_TURN, "request_tool_extension"),
            extension_tool_name="request_tool_extension",
            extension_calls=4,
            stop_after_tools=True,
            continue_tool_names=DIRECT_TOOL_NAMES,
            allow_silent=True,
            # 交付轮没有用户在等回答：撞上工具上限又没有任何已展示文本时静默收尾（任务回到
            # 待交付，下次再交付），不落「已达上限」系统提示；对话轮仍保留兜底。
            cap_fallback_text=None,
            accumulate_rounds=True,
            reply_extra=reply_extra,
            context_factory=context_factory,
            hooks=RunHooks(prepare_context=prepare_context, on_tool_round=on_tool_round),
        )
        consumer = self._sink.registry.get("web")
        async for chunk in runner.run(event):
            self._sink.annotate(chunk, "web", session_id)
            await self._sink.render_via(consumer, chunk)
        reply = runner.result.reply
        await self.settle_deliveries(
            records, runner.tool_events, reply,
            completed=runner.result.state == "completed",
        )
        if reply is None:
            return None
        if runner.result.partial_reply is not None:
            # 后一轮零产出失败：未完成回复先入折叠态，错误提示随后（同对话轮）；交付按
            # 上面的 completed=False 结算，任务回到待交付
            session.apply(runner.result.partial_reply)
        session.apply(reply)
        self._sink.set_anchor(session_id, reply.event_id)
        try:
            await self._sink.flush_via(consumer, session_id)
        except Exception as exc:  # noqa: BLE001 — 投递检查点失败不撤销已落账事实
            logger.bind(task_id=task_id, session_id=session_id).warning(
                "接力交付渠道冲刷失败（消息已落账）：{!r}", exc)
        return reply


__all__ = ["DeliveryRing", "without_task_ref"]
