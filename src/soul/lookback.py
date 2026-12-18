"""src/soul/lookback.py ——灵魂演化时的只读历史回看。

背景：灵魂演化每次只评估一个方面，材料只给当前批次的对话与日记；为避免只凭最近一次
表达下结论，评估调用可以额外用两个只读工具（conversation_search、conversation_read，
与主对话同一份服务、同一份工具说明）回看更早的相关历史，再输出改写方案。

我是：
- LookbackFailed：回看调用失败的统一异常，code 取
  {'provider_failed','timeout','no_output','unavailable'}，调用方据此降级或记账。
- LookbackOutcome：一次回看的结果——最终文本、经角色校验确认为用户消息的
  event_id、本次执行的工具调用次数、是否触发了预算耗尽的强制收尾。
- SoulLookback：小型有界循环，自己维护一个 translate.py 认识的鸭子 ctx
  （system/history/current/tools），不借用 AgentRunner、不经 ToolExecutor、不经
  工具注册表的执行路径——工具调用直接调 RecallService（asyncio.to_thread），
  不写任何 T0 事件，也不进入任何会话。

我不是：不改写灵魂文件、不做方案校验（归 operations.py）、不决定复核（归
review.py）、不猜材料格式（system/material 由调用方——SoulRefiner——组织）。
不 import src.kernel（soul 包与 kernel 包之间没有依赖边）。

证据校验：工具结果文本里出现的、看起来像头行的 event_id（reader.parse_header_event_ids）
必须再经 RecallService.message_roles 确认角色为 'user' 且该消息仍在可见时间线上，
才计入 user_event_ids——消息正文里模仿头行格式的一行不会被当作真实引用来源
（store 的 message_roles 只读权威的 conversation_chunks 表，不解析文本）。

预算与失败语义见 run() 与 _execute_tool_call 的文档字符串。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from loguru import logger

from src.llm import health as _llm_health
from src.recall.reader import parse_header_event_ids

_STOP_INSTRUCTION = (
    "\n\n【系统】回看预算已用完，不要再调用工具；请直接基于已掌握的信息输出方案 JSON。"
)


class LookbackFailed(Exception):
    """回看调用失败（调用方应降级为无回看单发，或按 code 记账）。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LookbackOutcome:
    """一次回看运行的结果。"""

    text: str
    user_event_ids: tuple[str, ...]
    tool_calls: int
    budget_exhausted: bool


@dataclass
class _HistoryEntry:
    """translate.py 认识的 history 条目鸭子面（kind='tool' 的结构化双层渲染）。"""

    kind: str
    content: str = ""
    call_id: str = ""
    tool_call: dict | None = None
    tool_result: dict | None = None


@dataclass
class _LookbackPrompt:
    """回看轮调用的鸭子 ctx（translate 认识的 system/history/current/tools 四面）。"""

    system: str
    history: list = field(default_factory=list)
    current: object = None
    tools: list = field(default_factory=list)


class SoulLookback:
    """灵魂演化调用的只读历史回看（小型有界工具循环）。

    service_getter：零参可调用，返回当前绑定的 RecallService 或 None（延迟绑定——
    装配时 RecallService 可能还没建好，每次 run() 都重新取一次）。schemas：两个
    回看工具的 ToolSchema（conversation_search、conversation_read，来自注册表的
    同一份定义），调用方负责保证顺序与内容和主对话一致。
    """

    def __init__(self, service_getter, schemas, *, max_calls: int = 6,
                 max_chars: int = 30000, k_max: int = 5, count_max: int = 10,
                 step_timeout_s: float = 90.0, total_timeout_s: float = 300.0) -> None:
        self._service_getter = service_getter
        self._schemas = list(schemas)
        self._max_calls = max_calls
        self._max_chars = max_chars
        self._k_max = k_max
        self._count_max = count_max
        self._step_timeout_s = step_timeout_s
        self._total_timeout_s = total_timeout_s

    def available(self) -> bool:
        """服务已绑定且两个回看工具的 schema 都在场。"""
        return self._service_getter() is not None and len(self._schemas) >= 2

    async def run(self, llm, *, system: str, material: str,
                  exclude_event_ids: tuple[str, ...] = ()) -> LookbackOutcome:
        """跑一次有界的回看循环，返回最终文本与经校验的用户消息引用。

        每个模型轮次：collect 本轮的文本增量与工具调用请求；整轮包
        call_with_retry + asyncio.wait_for(step_timeout_s)。整个 run() 再包一层
        asyncio.wait_for(total_timeout_s)，超时统一转成 LookbackFailed('timeout')。
        没有工具调用的轮次结束循环，其文本即结果；空文本视为 LookbackFailed('no_output')。
        渠道暂停错误原样上抛（不转 LookbackFailed，调用方按既有口径处理）。
        service_getter() 在 run() 开始时返回 None → LookbackFailed('unavailable')。
        """
        if self._service_getter() is None:
            raise LookbackFailed("unavailable")
        deadline = time.monotonic() + self._total_timeout_s
        try:
            outcome = await asyncio.wait_for(
                self._run(llm, system=system, material=material,
                         exclude_event_ids=exclude_event_ids, deadline=deadline),
                timeout=self._total_timeout_s,
            )
        except asyncio.TimeoutError as exc:
            # 渠道暂停错误不会以 asyncio.TimeoutError 的形式到达这里：_step() 的
            # except Exception 分支已经把它原样上抛，这里只会收到真正的总超时。
            raise LookbackFailed("timeout") from exc
        logger.info(
            "灵魂回看完成：调用 {} 次，输出 {} 字，确认用户引用 {} 条，预算耗尽={}",
            outcome.tool_calls, len(outcome.text), len(outcome.user_event_ids),
            outcome.budget_exhausted,
        )
        return outcome

    async def _run(self, llm, *, system: str, material: str,
                   exclude_event_ids: tuple[str, ...], deadline: float) -> LookbackOutcome:
        history: list[_HistoryEntry] = [_HistoryEntry(kind="message", content=material)]
        verified_ids: dict[str, None] = {}
        pending_ids: dict[str, None] = {}
        remaining_chars = self._max_chars
        executed_calls = 0
        budget_exhausted = False
        final_system = system
        while True:
            exhausted_now = (
                executed_calls >= self._max_calls
                or remaining_chars <= 0
                or time.monotonic() + 5.0 >= deadline
            )
            tools = [] if exhausted_now else self._schemas
            turn_system = final_system + _STOP_INSTRUCTION if exhausted_now else final_system
            if exhausted_now:
                budget_exhausted = True
            ctx = _LookbackPrompt(system=turn_system, history=history, current=None, tools=tools)
            text, calls = await self._step(llm, ctx)
            # tools=[] 时请求体不带 tools 字段，模型没有工具可调；没有工具调用的轮次
            # （含预算耗尽后的强制收尾轮）结束循环，其文本即结果。
            if not calls:
                if not text.strip():
                    raise LookbackFailed("no_output")
                return LookbackOutcome(
                    text=text, user_event_ids=tuple(verified_ids),
                    tool_calls=executed_calls, budget_exhausted=budget_exhausted,
                )
            for call in calls:
                history.append(_HistoryEntry(
                    kind="tool", call_id=call.call_id,
                    tool_call={"call_id": call.call_id, "tool_name": call.tool_name, "args": call.args},
                ))
            for index, call in enumerate(calls):
                if exhausted_now or executed_calls >= self._max_calls:
                    result_text = "拒绝：本单元回看预算已用完（工具调用次数已达上限），请直接输出方案。"
                    ok = False
                else:
                    executed_calls += 1
                    ok, result_text = await self._execute_tool_call(call, exclude_event_ids)
                    for event_id in parse_header_event_ids(result_text):
                        if event_id not in verified_ids:
                            pending_ids.setdefault(event_id, None)
                    result_text = result_text[:remaining_chars] if remaining_chars > 0 else ""
                    remaining_chars -= len(result_text)
                entry = history[len(history) - len(calls) + index]
                entry.tool_result = {"result": result_text, "ok": ok}
            if executed_calls and pending_ids:
                # 只校验本轮新增的候选 id；校验失败时只丢弃本轮候选，已在更早轮次
                # 确认过的 verified_ids 不受影响。
                confirmed = await self._verify_user_ids(pending_ids)
                verified_ids.update(confirmed)
                pending_ids = {}

    async def _step(self, llm, ctx) -> tuple[str, list]:
        """一个模型轮次：collect 本轮文本增量与工具调用请求（整轮重试 + 单步超时）。

        call_with_retry 包住整轮 chat 流（渠道暂停原样上抛；其他失败转
        LookbackFailed('provider_failed')）；asyncio.wait_for(step_timeout_s) 包住
        整轮，超时转 LookbackFailed('timeout')（渠道暂停错误例外，原样上抛）。
        """
        async def _one_attempt() -> tuple[str, list]:
            pieces: list[str] = []
            calls: list = []
            async for chunk in llm.chat(ctx):
                delta = getattr(chunk, "delta", None)
                if isinstance(delta, str) and delta:
                    pieces.append(delta)
                call = getattr(chunk, "call", None)
                if call is not None:
                    calls.append(call)
            return "".join(pieces), calls

        try:
            return await asyncio.wait_for(
                _llm_health.call_with_retry(_one_attempt), timeout=self._step_timeout_s)
        except asyncio.TimeoutError as exc:
            # 渠道暂停错误不会以 asyncio.TimeoutError 的形式到达这里，真正的
            # 渠道暂停传播走下面的 except Exception 分支。
            raise LookbackFailed("timeout") from exc
        except Exception as exc:  # noqa: BLE001 — 渠道暂停例外，其余一律转失败码
            if _llm_health.is_channel_pause_error(exc):
                raise
            raise LookbackFailed("provider_failed") from exc

    async def _execute_tool_call(self, call, exclude_event_ids: tuple[str, ...]) -> tuple[bool, str]:
        """直接调 RecallService（asyncio.to_thread），不经 ToolExecutor/注册表执行路径，
        不写任何事件。未知工具名或参数非法返回可解释的 ok=False 文本，不抛异常。
        """
        service = self._service_getter()
        if service is None:
            return False, "回看服务已不可用，本次调用未执行。"
        name = str(getattr(call, "tool_name", "") or "")
        args = dict(getattr(call, "args", None) or {})
        try:
            if name == "conversation_search":
                k = _clamp(args.get("k"), 5, 1, self._k_max)
                result = await asyncio.to_thread(
                    service.search, args.get("query"), k,
                    since=args.get("since"), until=args.get("until"), role=args.get("role"),
                    exclude_event_ids=exclude_event_ids,
                )
            elif name == "conversation_read":
                count = _clamp(args.get("count"), 6, 1, self._count_max)
                result = await asyncio.to_thread(
                    service.read, args.get("event_id"),
                    args.get("direction") or "around", count, args.get("part") or 0,
                )
            else:
                return False, f"拒绝：未知工具 {name!r}（回看轮只认 conversation_search/conversation_read）。"
        except Exception as exc:  # noqa: BLE001 — 服务异常降级为可解释失败，不炸循环
            logger.warning("灵魂回看工具调用失败（降级说明）：{} {!r}", name, exc)
            return False, f"（回看调用失败：{exc.__class__.__name__}；请基于已掌握信息继续。）"
        return True, str(result)

    async def _verify_user_ids(self, candidate_ids: dict[str, None]) -> dict[str, None]:
        """用 RecallService.message_roles 校验候选 id 的真实角色，只保留确认为 user 的。

        调用方只传本轮新增的候选，不含更早轮次已确认的 id；校验失败（含服务
        中途变得不可用）时一律返回空字典，调用方据此只丢弃本轮候选，不影响
        更早轮次已确认的结果——未经校验的候选绝不能冒充已验证的用户证据。
        """
        service = self._service_getter()
        if service is None:
            # 服务运行中变得不可用：和异常分支一样保守丢弃本轮候选，绝不能把
            # 未经校验的候选 id 当成已确认的用户证据。
            logger.warning("灵魂回看引用角色校验时服务已不可用（本轮候选丢弃）")
            return {}
        try:
            roles = await asyncio.to_thread(service.message_roles, list(candidate_ids))
        except Exception as exc:  # noqa: BLE001 — 校验失败保守丢弃本轮候选，不冒充已验证
            logger.warning("灵魂回看引用角色校验失败（本轮候选丢弃）：{!r}", exc)
            return {}
        return {event_id: None for event_id in candidate_ids if roles.get(event_id) == "user"}


def _clamp(value, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))
