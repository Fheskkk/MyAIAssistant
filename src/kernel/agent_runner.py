"""agent_runner.py ——有界认知环（context → model → tool → observation → terminal）。

我是：一轮对话的执行器，只依赖 storage.append / LLM 鸭子面 / ContextBuilder /
工具执行边界。我不是：信箱消费者、频道路由器、T0 扫描器——不读 queue、不
iter_events、不扫描事件流；合成输入可直接驱动（测试即证）。

Kernel 仍是编排/触发/渠道路由：折叠态、影子历史、护栏、引用、渲染与确认流
经回调注入；本模块只拥有 while 循环、工具预算、停止信号与 assistant 落账。
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Callable

from loguru import logger

from src.events import Event, new_call_id, new_event
from src.llm import health as llm_health
from src.llm import telemetry as llm_telemetry

# 对话轮同轮工具调用上限（超出后注入提示并强制收尾）：
# 主对话要在同一轮里完成「检索 → 多次续读 → 作答」；任务环有自己的 budget 参数，不读本值。
MAX_TOOL_CALLS_PER_TURN = 8
MAX_CHAT_ATTEMPTS = 2
ERROR_REPLY_TEXT = "【系统提示】模型调用失败（已重试 1 次），本轮未能回答，请稍后重试。"
# 工具上限兜底回复（assistant 消息）的 system_notice 标记：这类消息是系统文案，不是 AI
# 回答，对话原文库按此标记排除（src/recall 摄取范围）。
TOOL_CAP_FALLBACK_NOTICE = "tool_cap_fallback"


def tool_cap_hint(budget: int, extension_tool: str | None = None) -> str:
    """工具上限提示（注入收尾轮 system 段尾）：次数取实际 budget，不写死。

    extension_tool 在场时追加一句延期入口（A8）：模型只有在理由充分时才能申请，
    是否批准归 AgentRunner（每轮一次）；缺席 = 任务环等无延期面，文案与旧版一致。
    """
    hint = (
        f"【系统指令】本轮对话的工具调用已达上限（{budget} 次）；除申请延期外，"
        "不再执行其他工具，请基于已获得的信息直接给出收尾回答。"
    )
    if extension_tool:
        hint += (
            f"如果确实还缺关键信息、不补齐就无法回答，可以调用一次 {extension_tool}"
            "（说明理由）申请增加 4 次工具预算；没有充分理由不要申请。"
        )
    return hint


def tool_cap_fallback_text(budget: int) -> str:
    """工具上限兜底落账文案：收尾轮仍要工具、且本轮没有任何可展示文本时使用。"""
    return f"【系统提示】本轮工具调用已达上限（{budget} 次），未能完成收尾生成，请稍后重试。"


# 默认上限对应的文案：AgentRunner 的 cap_hint / cap_fallback_text 以它们作缺省值，
# 取缺省时按实例自身 budget 重新生成
TOOL_CAP_HINT = tool_cap_hint(MAX_TOOL_CALLS_PER_TURN)
TOOL_CAP_FALLBACK_TEXT = tool_cap_fallback_text(MAX_TOOL_CALLS_PER_TURN)


class TaskWatchdogError(Exception):
    """程序看门终止执行；定时任务不启用此参数面。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def is_rejected_request(exc: BaseException) -> bool:
    """provider 明确拒收请求（HTTP 400）判定（既有内核口径）。"""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status == 400


def failure_event_fields(exc: BaseException) -> dict:
    """渠道错误的可观察字段（非渠道错误零字段）。"""
    if not llm_health.is_channel_error(exc):
        return {}
    fields = {
        "error_code": exc.error_code,
        "error_source": exc.error_source,
        "provider_code": exc.provider_code,
        "http_status": exc.http_status,
        "retryable": exc.retryable,
        "retry_at": exc.retry_at,
    }
    return {key: value for key, value in fields.items() if value is not None}


def _already_shown_text(shown: list[str], produced: list[str]) -> str:
    """已展示文本的拼接（无分隔，与客户端把各轮增量追加在同一气泡里的口径一致）。

    调用方必须保证 `produced` 不含已经折入 `shown` 的文本（折入后立即清空，
    见 run() 的 `shown.extend(produced)` 紧随其后的清空），否则会把同一段文本
    计入两次。"""
    return "".join(shown) + "".join(produced)


def normalize_args(call) -> dict:
    """工具调用请求的 args 归一（鸭子面；非 dict 降级空 dict）。"""
    import json

    raw = getattr(call, "args", None)
    if raw is None:
        raw = getattr(call, "arguments", None)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {"_raw": raw}
    return dict(raw) if isinstance(raw, dict) else {}


@dataclass
class RunResult:
    state: str = "running"  # completed | failed | interrupted | cancelled
    content: str = ""
    reply: Event | None = None
    reason: str | None = None
    rounds_used: int = 0  # 成功完成的 chat 轮数（任务环 rounds_used 的口径）
    failure: BaseException | None = None  # 最终失败异常（任务降级文案/排障用）
    # 后一轮零产出失败时，前序轮已展示文本落成的未完成回复（incomplete=True）。此时 reply 仍是
    # 紧随其后的 execution_failed 错误提示（回执锚点与终态证据都指向它）；其余情形恒为 None。
    partial_reply: Event | None = None


@dataclass
class RunHooks:
    """Kernel 编排面的注入缝（runner 不感知这些行为的业务语义）。"""

    prepare_context: Callable[[object], object] | None = None
    transform_chunk: Callable[[object], None] | None = None
    on_tool_round: Callable[[Event, Event], object] | None = None
    on_llm_failure: Callable[[BaseException, object], None] | None = None
    # 原生图片输出落盘缝（主对话模型自带生图）：images 列表 → 资产 id 列表。
    # 缺席 = 原生图片不落资产（行为退回纯文本）。
    save_images: Callable[[list], list[str]] | None = None


class RunHandle:
    """运行态句柄：Kernel 取消注册表与 runner 共享的唯一可变状态。"""

    def __init__(self, turn_ref: str, session_id: str | None) -> None:
        self.turn_ref = turn_ref
        self.session_id = session_id
        self.execution_ref: str | None = None
        self.state = "running"
        self.reason: str | None = None
        self.cancel_requested = False
        self.finalizing = False
        self.silent = False
        self.reply_event_id: str | None = None
        self._inflight: asyncio.Future | None = None

    @property
    def terminal(self) -> bool:
        return self.state in ("completed", "failed", "cancelled")

    def cancel(self, reason: str = "user_stop") -> bool:
        """同步接受停止请求：置信号并取消在途模型流（工具执行安全降级）。"""
        if self.terminal or self.cancel_requested or self.finalizing:
            return False
        self.cancel_requested = True
        self.reason = reason
        task = self._inflight
        if task is not None and not task.done():
            task.cancel()
        return True


class AgentRunner:
    """有界单轮执行器。

    构造参数保持鸭子面；`context_factory(tool_events) -> ctx` 由调用方提供
    （Kernel 用影子历史组装，测试用合成上下文）。运行期不读任何外部事实源。

    任务模式 = 同一 Runner 的入口参数：`budget_unit="tool_rounds"`（按
    工具轮计数）、`cap_hint=TASK_FINAL_NOTICE`、`persist_reply=False`（不落
    assistant chat 轮，终态交调用方解析）。Runner 本身仍不读信箱、不扫事件流、
    不做渠道路由。

    落账正文：`accumulate_rounds=False`（缺省，任务环）只取
    最后一个 chat 轮的文本；`accumulate_rounds=True`（主对话与接力交付）落账
    本轮所有已成功完成的 chat 轮已展示文本的拼接（无分隔——客户端把各轮增量追加
    在同一气泡里），保证「用户看到的 = 事件流里的 assistant 正文」。

    工具上限文案：`cap_hint` / `cap_fallback_text` 取模块默认值时按本实例
    budget 生成次数（默认值对应 MAX_TOOL_CALLS_PER_TURN）；显式传入其他文本
    （任务环）或 `cap_fallback_text=None`（不落兜底）原样生效。
    """

    def __init__(
        self,
        storage,
        llm,
        context_builder,
        tools,
        *,
        budget: int = MAX_TOOL_CALLS_PER_TURN,
        budget_unit: str = "tool_calls",
        cap_hint: str = TOOL_CAP_HINT,
        cap_fallback_text: str | None = TOOL_CAP_FALLBACK_TEXT,
        extension_tool_name: str | None = None,
        extension_calls: int = 4,
        persist_reply: bool = True,
        handle: RunHandle | None = None,
        context_factory=None,
        hooks: RunHooks | None = None,
        prior_tool_events=None,
        execution_ref: str | None = None,
        max_chat_attempts: int = MAX_CHAT_ATTEMPTS,
        stop_after_tools: bool = False,
        continue_tool_names: frozenset[str] | set[str] | None = None,
        allow_silent: bool = False,
        reply_extra: dict | None = None,
        step_timeout_s: float | None = None,
        repeat_limit: int | None = None,
        accumulate_rounds: bool = False,
        prepare_context=None,
        transform_chunk=None,
        on_tool_round=None,
        on_llm_failure=None,
    ) -> None:
        if budget_unit not in ("tool_calls", "tool_rounds"):
            raise ValueError(
                f"budget_unit 非法: {budget_unit!r}（合法: tool_calls / tool_rounds）"
            )
        self._storage = storage
        self._llm = llm
        self._builder = context_builder
        self._tools = tools
        self._budget = max(0, int(budget))
        self._budget_unit = budget_unit
        # 默认文案随实际 budget 生成；显式传入的其他文本/None 原样保留
        self._cap_hint = tool_cap_hint(self._budget) if cap_hint == TOOL_CAP_HINT else cap_hint
        self._cap_fallback_text = (
            tool_cap_fallback_text(self._budget)
            if cap_fallback_text == TOOL_CAP_FALLBACK_TEXT else cap_fallback_text
        )
        self._persist_reply = persist_reply
        # A8 预算延期：extension_tool_name 在场时，本 runner 识别该工具名并只批准
        # 一次「本轮 +extension_calls 次」；None = 不提供延期（任务环缺省，行为不变）。
        self._extension_tool_name = str(extension_tool_name or "") or None
        self._extension_calls = max(0, int(extension_calls))
        self._extended = False
        self._accumulate_rounds = bool(accumulate_rounds)
        self._hooks = hooks or RunHooks(
            prepare_context=prepare_context,
            transform_chunk=transform_chunk,
            on_tool_round=on_tool_round,
            on_llm_failure=on_llm_failure,
        )
        self._context_factory = context_factory
        self.execution_ref = execution_ref
        self.handle = handle or RunHandle(turn_ref="", session_id=None)
        self.tool_events: list[Event] = list(prior_tool_events or [])
        self.result = RunResult()
        self._event: Event | None = None
        self._max_chat_attempts = max(1, int(max_chat_attempts))
        self._stop_after_tools = bool(stop_after_tools)
        self._continue_tool_names = frozenset(continue_tool_names or ())
        self._allow_silent = bool(allow_silent)
        self._reply_extra = dict(reply_extra or {})
        self._step_timeout_s = step_timeout_s
        self._repeat_limit = repeat_limit
        self._last_fingerprint: str | None = None
        self._repeat_count = 0
        self._inflight: asyncio.Future | None = None

    # ------------------------------------------------------------- 停止面

    async def cancel(self, reason: str = "user_stop") -> bool:
        return self.handle.cancel(reason)

    # ------------------------------------------------------------- 主环

    async def run(self, event: Event):
        """异步迭代产出模型 chunk；终止事实写入 storage / self.result。"""
        self._event = event
        if not self.handle.turn_ref:
            self.handle.turn_ref = event.event_id
        if not self.handle.session_id:
            self.handle.session_id = event.session_id
        if self.execution_ref is None:
            self.execution_ref = self.handle.execution_ref

        model = str(getattr(self._llm, "model", "") or "unknown")
        channel = str(event.payload.get("channel") or "web")
        tool_events = self.tool_events
        executed = sum(1 for item in tool_events if item.type == "tool_call")
        tool_rounds = 0
        rounds_used = 0
        forced_wrapup = False
        # accumulate_rounds：各已成功 chat 轮的已展示文本（按流序，落账时无分隔拼接）
        shown: list[str] = []
        # 原生图片输出（主对话模型自带生图）：与展示文本同口径跨轮累积
        shown_images: list[dict] = []

        try:
            while True:
                if self.handle.cancel_requested:
                    # 本轮尚未开始取新 delta：只有此前已成功的轮次（shown）可能非空
                    # （首次迭代时 produced 尚未声明，不能在此引用）。
                    await self._finish_cancelled("".join(shown))
                    return

                used = executed if self._budget_unit == "tool_calls" else tool_rounds
                final_round = used >= self._budget
                ctx = self._build_context(tool_events)
                prepare = self._hooks.prepare_context
                if prepare is not None:
                    result = prepare(ctx)
                    if asyncio.iscoroutine(result):
                        await result
                if final_round and self._cap_hint:
                    ctx.system = f"{ctx.system}\n\n{self._cap_hint}"

                produced: list[str] = []
                produced_images: list[dict] = []
                calls: list = []
                failure: BaseException | None = None
                attempt = 0
                while True:
                    attempt += 1
                    produced, produced_images, calls, failure = [], [], [], None
                    iterator = None
                    retry_ctx = (llm_health.retry_session() if attempt > 1
                                 else contextlib.nullcontext())
                    try:
                        with retry_ctx:
                            iterator = self._llm.chat(ctx).__aiter__()
                            while True:
                                if self.handle.cancel_requested:
                                    await self._close_iterator(iterator)
                                    # 本轮流式中途取消：produced 是当前在途轮已产出的增量，
                                    # 未折入 shown（折入只发生在整轮成功之后）。
                                    await self._finish_cancelled(
                                        _already_shown_text(shown, produced))
                                    return
                                try:
                                    # 遥测锚点只包住单次 __anext__（不跨 yield 悬挂
                                    # contextvar token——异步生成器恢复上下文可能不同）
                                    with llm_telemetry.call_scope(
                                            session_id=event.session_id,
                                            event_id=event.event_id, attempt=attempt):
                                        chunk = await self._with_step_timeout(
                                            self._next(iterator))
                                except StopAsyncIteration:
                                    break
                                call = getattr(chunk, "call", None)
                                if call is not None:
                                    calls.append(call)
                                delta = getattr(chunk, "delta", None)
                                if isinstance(delta, str) and delta:
                                    produced.append(delta)
                                chunk_images = getattr(chunk, "images", None)
                                if isinstance(chunk_images, list):
                                    produced_images.extend(
                                        dict(item) for item in chunk_images
                                        if isinstance(item, dict) and item.get("data_b64")
                                    )
                                transform = self._hooks.transform_chunk
                                if transform is not None:
                                    transform(chunk)
                                yield chunk
                    except asyncio.CancelledError:
                        if self.handle.cancel_requested:
                            # 同上：异步取消落在在途流式读取上，produced 未折入 shown。
                            await self._finish_cancelled(
                                _already_shown_text(shown, produced))
                            return
                        raise
                    except TaskWatchdogError:
                        raise
                    except Exception as exc:  # noqa: BLE001 — provider 异常面不设限
                        failure = exc
                    finally:
                        await self._close_iterator(iterator)

                    if failure is None:
                        rounds_used += 1
                        self.result.rounds_used = rounds_used
                        if self._accumulate_rounds:
                            # 重试只发生在零产出时（见下），失败尝试不会进入 shown
                            shown.extend(produced)
                            # 已折入 shown：清空，使本轮之后的每个取消检查点都能统一
                            # 调用 _already_shown_text(shown, produced) 而不会把这段
                            # 文本重复计入（未完成回复落账一致性）。
                            produced = []
                            shown_images.extend(produced_images)
                            produced_images = []
                        break
                    if (
                        not produced
                        and getattr(ctx, "current_parts", None)
                        and is_rejected_request(failure)
                    ):
                        ctx.current_parts = []
                        hook = self._hooks.on_llm_failure
                        if hook is not None:
                            hook(failure, ctx)
                    if produced:
                        text = _already_shown_text(shown, produced)
                        reply = await self._persist_partial_reply(text)
                        if reply is not None:
                            logger.bind(
                                event_id=event.event_id, session_id=event.session_id
                            ).warning(
                                "LLM 流式中断，已产出 {} 段按未完成回复落账（incomplete=True）：{}",
                                len(produced), failure,
                            )
                        else:
                            logger.bind(
                                event_id=event.event_id, session_id=event.session_id
                            ).warning(
                                "LLM 流式中断，已产出 {} 段丢弃不落账，待恢复机制重入队：{}",
                                len(produced), failure,
                            )
                        self.result = RunResult(
                            state="interrupted", reason="stream_interrupted",
                            rounds_used=rounds_used, reply=reply,
                        )
                        self.handle.state = "interrupted"
                        return
                    retryable = llm_health.is_retryable_failure(failure)
                    max_attempts = llm_health.retry_budget(
                        failure, default=self._max_chat_attempts)
                    if attempt >= max_attempts or not retryable:
                        retried = attempt - 1
                        reply_text = llm_health.failure_reply(
                            failure, default=ERROR_REPLY_TEXT, retried=retried)
                        reason_text = (f"已重试 {retried} 次" if retried
                                       else ("不可重试" if not retryable else "未重试"))
                        logger.bind(
                            event_id=event.event_id, session_id=event.session_id
                        ).error(
                            "LLM 调用失败（{}），错误消息落账：{}",
                            reason_text, failure,
                        )
                        if self.handle.cancel_requested:
                            # 只在 not produced 分支才会走到这里（见上方 if produced: return）：
                            # 本轮没有已产出文本，只有此前轮次（shown）可能非空。
                            await self._finish_cancelled("".join(shown))
                            return
                        self.handle.finalizing = True
                        if not self._persist_reply:
                            self.result = RunResult(
                                state="failed", content="", reason="provider_failed",
                                rounds_used=rounds_used, failure=failure,
                            )
                            self.handle.state = "failed"
                            return
                        # 前序轮已向用户展示过文本（accumulate_rounds 的 shown，空白不算），
                        # 本轮零产出失败：先把已展示文本按未完成回复落账，错误提示紧随其后，
                        # 用户在客户端看到的两条消息与事件流一致（用户决定）。
                        # 未完成回复只是这一轮的前半段：本轮的锚点、终态证据与 result.reply
                        # 仍是下面的错误提示（崩溃落在两次落账之间时，恢复按最后一条回复，
                        # 即这条未完成回复，收口为 failed/stream_interrupted）。
                        partial_reply = await self._persist_partial_reply("".join(shown))
                        if partial_reply is not None:
                            logger.bind(
                                event_id=event.event_id, session_id=event.session_id
                            ).warning(
                                "LLM 后续轮零产出失败，前序轮已展示文本按未完成回复落账"
                                "（incomplete=True）后落错误提示：{}", failure,
                            )
                        error_event = new_event(
                            "message",
                            event.session_id,
                            role="assistant",
                            content=reply_text,
                            turn_ref=event.event_id,
                            execution_ref=self.execution_ref,
                            execution_failed=True,
                            model=model,
                            channel=channel,
                            **failure_event_fields(failure),
                        )
                        await self._storage.append(error_event)
                        self.handle.reply_event_id = error_event.event_id
                        self.result = RunResult(
                            state="failed", content=reply_text,
                            reply=error_event, reason="provider_failed",
                            rounds_used=rounds_used, failure=failure,
                            partial_reply=partial_reply,
                        )
                        self.handle.state = "failed"
                        return
                    delay = llm_health.retry_delay(failure, attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    logger.bind(
                        event_id=event.event_id, session_id=event.session_id
                    ).warning(
                        "LLM 调用失败（第 {} 次），重试 {}/{}：{}",
                        attempt, attempt, max_attempts - 1, failure,
                    )

                if self.handle.cancel_requested:
                    # 本轮 chat 已成功并折入 shown（produced 随之清空）：直接用 shown，
                    # 不会把刚折入的文本重复计入。
                    await self._finish_cancelled("".join(shown))
                    return
                if not calls:
                    break
                extension_requested = bool(self._extension_tool_name) and any(
                    self._call_name(call) == self._extension_tool_name for call in calls)
                if final_round and not (extension_requested and not self._extended):
                    # 预算已耗尽：不再执行任何工具（终态轮仍要工具 = 无合法终态，
                    # 交调用方按任务降级口径裁决；对话轮沿用强制收尾兜底）。
                    # A8 例外：延期工具尚未用过且本轮明确申请 → 放行这一次执行。
                    forced_wrapup = True
                    break

                newly_executed = 0
                all_calls_can_continue = bool(calls)
                for call in calls:
                    tool_name = self._call_name(call)
                    if self._budget_unit == "tool_calls" and executed >= self._budget:
                        if not (self._extension_tool_name
                                and tool_name == self._extension_tool_name
                                and not self._extended):
                            logger.bind(
                                event_id=event.event_id, session_id=event.session_id
                            ).warning(
                                "同轮工具调用超过上限 {}，拒绝执行（不落 tool_call 半条）",
                                self._budget,
                            )
                            continue
                    if self.handle.cancel_requested:
                        # 同上：本轮 chat 文本已折入 shown，工具尚未执行——直接用 shown。
                        await self._finish_cancelled("".join(shown))
                        return
                    if self._budget_unit == "tool_calls":
                        executed += 1
                    newly_executed += 1
                    if tool_name not in self._continue_tool_names:
                        all_calls_can_continue = False
                    self._check_action_fingerprint(call)
                    call_event, result_event = await self._run_tool_call(call, event)
                    tool_events.append(call_event)
                    tool_events.append(result_event)
                    if (self._extension_tool_name
                            and tool_name == self._extension_tool_name
                            and not self._extended
                            and self._extension_granted(result_event)):
                        self._extended = True
                        self._budget += self._extension_calls
                        logger.bind(
                            event_id=event.event_id, session_id=event.session_id
                        ).info(
                            "本轮工具预算延期获批：+{} 次（新上限 {}）",
                            self._extension_calls, self._budget,
                        )
                    hook = self._hooks.on_tool_round
                    if hook is not None:
                        result = hook(call_event, result_event)
                        if asyncio.iscoroutine(result):
                            await result
                    if self.handle.cancel_requested:
                        # 工具结果已落账：停止生效但不重复工具效果；本轮之前已展示的
                        # 文本（shown）若非空，仍按未完成回复落账。
                        await self._finish_cancelled("".join(shown))
                        return
                if newly_executed and self._budget_unit == "tool_rounds":
                    tool_rounds += 1
                if newly_executed and self._stop_after_tools and not all_calls_can_continue:
                    break
                if newly_executed == 0:
                    forced_wrapup = True
                    break

            if self.handle.cancel_requested:
                # 工具轮全部结束，尚未落收尾回复：shown 已含本轮全部已成功文本。
                await self._finish_cancelled("".join(shown))
                return
            content = "".join(shown if self._accumulate_rounds else produced)
            final_images = list(shown_images if self._accumulate_rounds else produced_images)
            reply_extra = dict(self._reply_extra)
            if not content and forced_wrapup and self._cap_fallback_text:
                content = self._cap_fallback_text
                # 系统兜底文案不是 AI 回答：标记后对话原文库不收录
                reply_extra["system_notice"] = TOOL_CAP_FALLBACK_NOTICE
            if not content and not final_images and self._allow_silent:
                self.handle.silent = True
                self.handle.reason = "model_silent"
                self.handle.state = "completed"
                self.result = RunResult(
                    state="completed", content="", reason="model_silent",
                    rounds_used=rounds_used,
                )
                return
            # 回复开始落账后不再接受停止（避免 cancelled + assistant 并存的矛盾终态）
            self.handle.finalizing = True
            if not self._persist_reply:
                self.handle.state = "completed"
                self.result = RunResult(
                    state="completed", content=content, rounds_used=rounds_used,
                )
                return
            if final_images and self._hooks.save_images is not None:
                try:
                    asset_ids = self._hooks.save_images(final_images) or []
                except Exception as exc:  # noqa: BLE001 — 落盘失败不连坐回复主路
                    logger.bind(
                        event_id=event.event_id, session_id=event.session_id
                    ).warning("原生图片输出落盘失败（只落文本回复）：{!r}", exc)
                    asset_ids = []
                if asset_ids:
                    reply_extra["assets"] = list(asset_ids)
                    reply_extra["asset_kind"] = "image"
            reply = new_event(
                "message",
                event.session_id,
                role="assistant",
                content=content,
                model=model,
                channel=channel,
                turn_ref=event.event_id,
                execution_ref=self.execution_ref,
                **reply_extra,
            )
            await self._storage.append(reply)
            self.handle.reply_event_id = reply.event_id
            self.handle.state = "completed"
            self.result = RunResult(
                state="completed", content=content, reply=reply,
                rounds_used=rounds_used,
            )
        except asyncio.CancelledError:
            if self.handle.cancel_requested:
                # 外层兜底：走到这里时本轮未完成的在途文本已在更内层的取消检查点
                # 处理过（它们各自 return），这里只覆盖罕见的"取消发生在两个检查点
                # 之间"的边界——shown 是当前已知最新的已完成轮文本集合。
                await self._finish_cancelled("".join(shown))
                return
            raise

    # ------------------------------------------------------------- 内部

    def _build_context(self, tool_events: list[Event]):
        if self._context_factory is not None:
            return self._context_factory(tool_events)
        return self._builder.build(tool_events, self._event)

    @staticmethod
    def _call_name(call) -> str:
        """工具调用请求的工具名（鸭子面：tool_name 优先，其次 name）。"""
        return str(getattr(call, "tool_name", None)
                   or getattr(call, "name", "") or "")

    @staticmethod
    def _extension_granted(result_event: Event) -> bool:
        """延期是否真正获批：看延期工具返回文本的前缀（拒绝分支不带该标记）。"""
        text = str((result_event.payload or {}).get("result") or "")
        return "已批准" in text

    async def _with_step_timeout(self, awaitable):
        if self._step_timeout_s is None:
            return await awaitable
        try:
            return await asyncio.wait_for(awaitable, self._step_timeout_s)
        except TimeoutError as exc:
            raise TaskWatchdogError("单步执行超时") from exc

    def _check_action_fingerprint(self, call) -> None:
        if self._repeat_limit is None:
            return
        import json

        name = str(getattr(call, "tool_name", None) or getattr(call, "name", "") or "")
        fingerprint = json.dumps(
            [name, normalize_args(call)], ensure_ascii=False, sort_keys=True, default=str,
        )
        self._repeat_count = (
            self._repeat_count + 1 if fingerprint == self._last_fingerprint else 1
        )
        self._last_fingerprint = fingerprint
        if self._repeat_count >= self._repeat_limit:
            raise TaskWatchdogError(f"同一动作连续重复 {self._repeat_count} 次")

    async def _next(self, iterator):
        task = asyncio.ensure_future(iterator.__anext__())
        self._inflight = task
        self.handle._inflight = task
        try:
            return await task
        finally:
            if self._inflight is task:
                self._inflight = None
            if self.handle._inflight is task:
                self.handle._inflight = None

    @staticmethod
    async def _close_iterator(iterator) -> None:
        if iterator is None:
            return
        close = getattr(iterator, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except (RuntimeError, StopAsyncIteration):
            pass
        except Exception:  # noqa: BLE001 — 关闭失败不覆盖主终止事实
            pass

    async def _run_tool_call(self, call, event: Event) -> tuple[Event, Event]:
        tool_name = str(getattr(call, "tool_name", None) or getattr(call, "name", "") or "")
        call_id = getattr(call, "call_id", None)
        if not (isinstance(call_id, str) and call_id.startswith("call_")):
            call_id = new_call_id()
        final_args = self._tools.prepare_args(tool_name, normalize_args(call))
        call_event = new_event(
            "tool_call",
            event.session_id,
            call_id=call_id,
            tool_name=tool_name,
            args=final_args,
            turn_ref=event.event_id,
            execution_ref=self.execution_ref,
            task_ref=event.payload.get("task_ref"),
        )
        await self._storage.append(call_event)
        execute_args = dict(
            call_id=call_id,
            tool_name=tool_name,
            args=final_args,
            session_id=event.session_id,
            turn_ref=event.event_id,
            execution_ref=self.execution_ref,
        )
        if event.payload.get("task_ref"):
            execute_args["task_ref"] = event.payload["task_ref"]
        try:
            result_event = await self._with_step_timeout(self._tools.execute(**execute_args))
        except (TaskWatchdogError, asyncio.CancelledError) as exc:
            reason = exc.reason if isinstance(exc, TaskWatchdogError) else "执行被取消"
            result_event = new_event(
                "tool_result", event.session_id, call_id=call_id, ok=False,
                result=reason, turn_ref=event.event_id,
                execution_ref=self.execution_ref,
                task_ref=event.payload.get("task_ref"),
            )
            await self._storage.append(result_event)
            self.tool_events.extend([call_event, result_event])
            raise
        return call_event, result_event

    def _build_partial_reply_event(self, content: str) -> Event:
        """未完成回复事件：字段形状与正常回复一致，只加 incomplete=True；
        绝不带 system_notice / execution_failed。"""
        event = self._event
        model = str(getattr(self._llm, "model", "") or "unknown")
        channel = str(event.payload.get("channel") or "web")
        return new_event(
            "message",
            event.session_id,
            role="assistant",
            content=content,
            model=model,
            channel=channel,
            turn_ref=event.event_id,
            execution_ref=self.execution_ref,
            incomplete=True,
            **dict(self._reply_extra),
        )

    async def _persist_partial_reply(self, text: str) -> Event | None:
        """已展示文本非空、且本 runner 落账未完成回复（主对话/交付轮）时落一条
        assistant message（incomplete=True）；否则不落账（今天的行为）。"""
        if not text.strip() or not (self._persist_reply and self._accumulate_rounds):
            return None
        reply = self._build_partial_reply_event(text)
        await self._storage.append(reply)
        self.handle.reply_event_id = reply.event_id
        return reply

    async def _finish_cancelled(self, text: str = "") -> None:
        reason = self.handle.reason or "user_stop"
        reply = await self._persist_partial_reply(text)
        self.handle.state = "cancelled"
        self.result = RunResult(state="cancelled", reason=reason, reply=reply)
