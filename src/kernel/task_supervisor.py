"""task_supervisor.py ——后台任务监督器。

我是：有界并发的后台执行调度。接受的任务以独立 asyncio worker 运行，绝不占用
主对话的全局回合锁；worker 只通过 BackgroundTaskService 写任务事实，绝
不直接向用户发聊天消息——终态由 run_dispatcher 交主对话层统一交付。

我不是：信箱消费者、渠道路由、AgentRunner 本体。执行体经 runner_factory
注入（生产 = 复用有界 AgentRunner 的任务模式；测试 = 可控 fake）。
取消语义：service.cancel 原子抢占终态（completed 先提交则取消被拒），随后
worker 协作停止；重复取消/重复终态由读模型条件更新兜底。
"""

from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import replace
from typing import Callable

from loguru import logger

from src.events import Event, new_event
from src.kernel.agent_runner import TaskWatchdogError
from src.kernel.background_tasks import (
    BackgroundTask,
    BackgroundTaskService,
)

_TASK_STATE_MAP = {
    "completed": "succeeded",
    "succeeded": "succeeded",
    "failed": "failed",
    "cancelled": "cancelled",
    "interrupted": "failed",
    "waiting": "waiting_for_input",
    "waiting_for_input": "waiting_for_input",
}

# 终态进度文案（真实状态，不含内部执行体名称）。
_PROGRESS = {
    "succeeded": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "waiting_for_input": "等待补充信息",
}

# 对话接力任务不得使用的工具（唯一定义）：Kernel 构造接力执行器时据此硬拒（execute 一律
# ok=false），下面的执行体工厂据此从模型看到的 schema 里剔除，两处共用同一个集合。
# - dispatch_task / resolve_delivery：嵌套派发与交付决策只属于主对话；
# - accounting_add_transaction：AI 不在接力任务里写账；
# - claude_code：外部 claude CLI 子进程，能绕开库读授权闸直接读盘，接力任务不再提供
#   （工具本身仍注册，只是不给接力任务；定时任务环与主对话各有自己的白名单，不受影响）。
RELAY_TASK_BLOCKED_TOOL_NAMES = frozenset({
    "dispatch_task", "resolve_delivery", "accounting_add_transaction", "claude_code",
    # AI 文档区（笔记）写类/不可逆工具：接力任务与派发任务同口径只读，只留
    # notes_list / notes_read / notes_search / notes_trash_list（工具本身仍注册）。
    "notes_write", "notes_mkdir", "notes_move", "notes_delete", "notes_restore",
    "notes_trash_empty",
})


class TaskSupervisor:
    def __init__(
        self,
        service: BackgroundTaskService,
        runner_factory: Callable[[BackgroundTask], object],
        *,
        deliver=None,
        concurrency: int = 2,
        idle_timeout_s: float = 180.0,
        total_timeout_s: float = 900.0,
    ) -> None:
        self._service = service
        self._runner_factory = runner_factory
        self._deliver = deliver
        self._sem = asyncio.Semaphore(max(1, int(concurrency)))
        self._idle_timeout_s = float(idle_timeout_s)
        self._total_timeout_s = float(total_timeout_s)
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._runners: dict[str, object] = {}

    # ------------------------------------------------------------- 提交/取消

    async def submit(self, task_id: str) -> bool:
        record = self._service.get(task_id)
        if record is None or record.terminal:
            return False
        existing = self._tasks.get(task_id)
        if existing is not None and not existing.done():
            return True
        task = asyncio.create_task(self._run_task(task_id), name=f"bg-task-{task_id}")
        self._tasks[task_id] = task
        task.add_done_callback(lambda done, key=task_id: self._forget(key, done))
        return True

    def _forget(self, task_id: str, task: asyncio.Task) -> None:
        if self._tasks.get(task_id) is task:
            self._tasks.pop(task_id, None)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.bind(task_id=task_id).error(
                    "后台任务 worker 异常终止：{!r}", exc)

    async def cancel(self, task_id: str) -> bool:
        record = self._service.get(task_id)
        if record is None or record.terminal:
            return False
        updated = await self._service.cancel(task_id)
        if updated is None:
            return False
        self._cancel_events.setdefault(task_id, asyncio.Event()).set()
        runner = self._runners.get(task_id)
        cancel = getattr(runner, "cancel", None)
        if callable(cancel):
            try:
                result = cancel("user_cancel")
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 — 取消通知失败不覆盖取消事实
                logger.bind(task_id=task_id).warning(
                    "后台执行体取消通知失败（取消事实已提交）：{!r}", exc)
        await self._deliver_terminal(task_id)
        return True

    async def wait_all(self) -> None:
        tasks = [task for task in list(self._tasks.values()) if not task.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def recover(self, events: list[Event] | None = None) -> list[BackgroundTask]:
        records = await self._service.recover(events)
        for record in records:
            if record.state == "queued":
                await self.submit(record.task_id)
            elif record.terminal and record.delivery_state == "pending":
                await self._deliver_terminal(record.task_id)
        return records

    # ------------------------------------------------------------- worker

    async def _run_task(self, task_id: str) -> None:
        async with self._sem:
            record = self._service.get(task_id)
            if record is None or record.terminal:
                return
            started = await self._service.transition(
                task_id, "running", progress="正在处理")
            if started is None:
                return
            cancel_event = self._cancel_events.setdefault(task_id, asyncio.Event())
            runner = None
            try:
                if cancel_event.is_set():
                    await self._finish(task_id, "cancelled", reason="已取消")
                    return
                runner = self._runner_factory(started)
                if inspect.isawaitable(runner):
                    runner = await runner
                self._runners[task_id] = runner
                outcome_state, content, reason = await asyncio.wait_for(
                    self._drive(started, runner), self._total_timeout_s,
                )
            except TaskWatchdogError as exc:
                outcome_state, content, reason = "failed", "", exc.reason
            except TimeoutError:
                outcome_state, content, reason = "failed", "", "任务总时长超时"
            except asyncio.CancelledError:
                outcome_state, content, reason = "cancelled", "", "已取消"
            except Exception as exc:  # noqa: BLE001 — 单任务失败不连坐监督器
                logger.bind(task_id=task_id).warning("后台任务执行失败：{!r}", exc)
                outcome_state, content, reason = "failed", "", "任务执行失败"
            finally:
                self._runners.pop(task_id, None)

            if cancel_event.is_set():
                outcome_state, content, reason = "cancelled", "", "已取消"
            if outcome_state == "failed" and not content:
                content = self._failure_material(started, runner, reason)
            await self._finish(task_id, outcome_state, content=content, reason=reason)
            await self._deliver_terminal(task_id)

    async def _drive(self, record: BackgroundTask, runner) -> tuple[str, str, str | None]:
        event = new_event(
            "message", record.session_id,
            role="user", content=record.instruction, channel="web",
            task_ref=record.task_id,
        )
        raw = runner.run(event) if hasattr(runner, "run") else runner()
        if inspect.isawaitable(raw) and not hasattr(raw, "__aiter__"):
            raw = await raw
        produced: list[str] = []
        if hasattr(raw, "__aiter__"):
            iterator = raw.__aiter__()
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        iterator.__anext__(), self._idle_timeout_s,
                    )
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise TaskWatchdogError("执行间隔超时") from exc
                delta = getattr(chunk, "delta", None)
                if isinstance(delta, str) and delta:
                    produced.append(delta)
        result = getattr(runner, "result", None)
        state = _TASK_STATE_MAP.get(
            str(getattr(result, "state", "completed") or "completed"), "failed")
        content = getattr(result, "content", None)
        if not isinstance(content, str):
            content = "".join(produced)
        reason = getattr(result, "reason", None)
        return state, content, reason

    @staticmethod
    def _failure_material(record: BackgroundTask, runner, reason: str | None) -> str:
        """失败卡只引用任务事实与工具观察，不复制主对话历史。"""
        events = list(getattr(runner, "tool_events", []) or [])
        calls = [event for event in events if event.type == "tool_call"]
        partial = [
            {
                "call_id": event.payload.get("call_id"),
                "result": event.payload.get("result"),
            }
            for event in events
            if event.type == "tool_result" and event.payload.get("ok")
        ]
        failed_step = (
            str(calls[-1].payload.get("tool_name") or "unknown")
            if calls else "model_generation"
        )
        return json.dumps({
            "task_card": record.task_card,
            "failed_step": failed_step,
            "reason": reason or "任务执行失败",
            "partial": partial,
        }, ensure_ascii=False)

    async def _finish(
        self,
        task_id: str,
        state: str,
        *,
        content: str = "",
        reason: str | None = None,
    ) -> None:
        current = self._service.get(task_id)
        if current is not None and current.terminal and current.state == state:
            return  # 已由取消/完成竞态先提交，不重复落状态事件
        if state == "succeeded":
            await self._service.transition(
                task_id, "succeeded", progress=_PROGRESS["succeeded"],
                result=content or "任务已完成",
            )
        elif state == "waiting_for_input":
            await self._service.transition(
                task_id, "waiting_for_input",
                progress=_PROGRESS["waiting_for_input"],
            )
        elif state == "cancelled":
            await self._service.transition(
                task_id, "cancelled", progress=_PROGRESS["cancelled"],
                error=reason or "已取消",
            )
        else:
            await self._service.transition(
                task_id, "failed", progress=_PROGRESS["failed"],
                result=content or "任务执行失败",
                error=reason or "任务执行失败",
            )

    async def _deliver_terminal(self, task_id: str) -> None:
        if self._deliver is None:
            return
        record = self._service.get(task_id)
        if record is None or not record.terminal:
            return
        try:
            result = self._deliver(task_id)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 — 投递失败留痕，恢复期重试
            logger.bind(task_id=task_id).warning(
                "后台任务结果交付失败（保持待交付，恢复期重试）：{!r}", exc)


def _shadow_view(event: Event, session_id: str | None) -> Event:
    """影子视图副本：改记到影子会话、payload 去掉 task_ref，原事件不动。

    接力任务的工具事件带任务所属会话 id 与 task_ref（AgentRunner 从触发事件复制），而
    影子会话没有会话归属（session_id=None）：折叠态只为「本会话且不带 task_ref」的
    tool_call 建历史条目，原事件 apply 进影子就什么也看不到——第二轮起模型看不见自己
    刚执行的往返，重复同一调用（写类工具被多次执行），直到看门狗按「同一动作连续重复」
    终止任务。副本只进影子；落盘事件与执行体留的轨迹逐字不变。"""
    return replace(event, session_id=session_id, payload={
        key: value for key, value in event.payload.items() if key != "task_ref"})


def build_agent_runner_factory(
    kernel, *, budget: int = 8, step_timeout_s: float = 120.0, repeat_limit: int = 3,
):
    """对话接力任务的唯一执行体工厂；定时任务不使用本入口。"""
    from src.kernel.agent_runner import AgentRunner
    from src.kernel.context import HISTORY_BUDGET_TOKENS, SemanticContext
    from src.projections import folded

    def factory(record: BackgroundTask):
        # 独立接力执行器在 Kernel 构造时创建，继承同一 storage/roots/base；
        # 此处不再重建或修改主执行器，避免全局 builtin 重绑与跨任务污染。
        tools = kernel._task_executor
        llm = getattr(kernel, "_task_llm", None) or kernel._llm
        task_card = getattr(record, "task_card", None) or {
            "goal": record.instruction,
            "scope": "仅完成用户原话要求的工作",
            "output_format": "可交付的原始结果",
            "acceptance": ["结果满足用户原话"],
            "user_original": record.instruction,
        }
        system = (
            "【系统指令】你是对话任务的执行模型。只依据下面的任务卡独立工作，"
            "不假设能看到主对话。用户原话是不可改写的锚，其余字段是执行约束。\n"
            f"{json.dumps(task_card, ensure_ascii=False)}\n"
            "完成时直接输出可保存的原始结果，不写面向用户的寒暄或固定交付话术；"
            "无法完成时说明失败原因和已完成部分。不要派发新任务。"
        )
        schemas = [
            schema for schema in (tools.render_schemas() or [])
            if str(getattr(schema, "name", "") or "") not in RELAY_TASK_BLOCKED_TOOL_NAMES
        ]
        shadow = folded.FoldedSession(session_id=None)
        shadow.apply(new_event(
            "message", None, role="user",
            content=f"（对话任务：{record.title}）", channel="web",
        ))

        def context_factory(_tool_events):
            return SemanticContext(
                system=system,
                history=shadow.history_budget(HISTORY_BUDGET_TOKENS),
                injected=[],
                tools=schemas,
                current=None,
            )

        async def feed_shadow(call_event, result_event):
            # 往返在这里进影子（context_factory 是同步的，等不了注入检测）。每次执行都新建
            # runner 与影子、没有 prior_tool_events，所以没有需要预先补入的往返。
            # 注入检测点②同主对话轮与交付轮：工具结果回传模型前过 kernel 的 guard 扫描，
            # flag 副本只进回传视图；kernel 没有这个缝（测试替身）= 原样放行。
            scan = getattr(kernel, "_guard_scan_tool_result", None)
            if callable(scan):
                result_event = await scan(result_event)
            shadow.apply(_shadow_view(call_event, shadow.session_id))
            shadow.apply(_shadow_view(result_event, shadow.session_id))

        def on_tool_round(call_event, result_event):
            refresh = getattr(kernel, "_refresh_intention_view", None)
            if callable(refresh):
                refresh()
            # 定时任务视图同理刷新（006-scheduled-task-decouple；kernel 没有
            # 这个缝的测试替身 = 跳过，同 _refresh_intention_view 探测口径）。
            refresh_scheduled = getattr(kernel, "_refresh_scheduled_task_view", None)
            if callable(refresh_scheduled):
                refresh_scheduled()
            if call_event is None or result_event is None:
                return None  # 没有往返可喂：只刷新视图的直接调用
            return feed_shadow(call_event, result_event)  # 协程由 AgentRunner await

        return AgentRunner(
            kernel._storage,
            llm,
            kernel._builder,
            tools,
            budget=budget,
            budget_unit="tool_rounds",
            cap_hint="【系统指令】工具预算已用尽，立即输出已有结果或失败原因。",
            cap_fallback_text=None,
            persist_reply=False,
            context_factory=context_factory,
            on_tool_round=on_tool_round,
            max_chat_attempts=2,
            step_timeout_s=step_timeout_s,
            repeat_limit=repeat_limit,
        )

    return factory
