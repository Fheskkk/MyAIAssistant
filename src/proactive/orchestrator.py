"""proactive/orchestrator.py ——主动性编排。

我是：巡检节律（进程内常驻周期任务，main asyncio.create_task 族同形态）+ 单次
巡检全环——意图快照 → decisions.decide(now) → 每个判定落账 proactive_decision
（放行/拒绝都落）→ 放行则 task_runner 角色 LLM 造消息 → 既有消息族落账 + 渠道
投递（装配根注入的 deliver = kernel.deliver_proactive）。我不是：判定逻辑（唯一面
= decisions.decide）、渠道实现（既有感官面）、客户端构造（装配根经 make_client）。

写序（崩溃安全）：放行决策行先落盘、再调 LLM、再投递——任一步之后
崩溃，重启 ThrottleView 从 T0 重建即见该次「开过口」（硬跳过窗口内一律
cooldown_active），不重复发送；宁失话不扰人。LLM 失败/空回复/投递失败 → 追记一条
拒绝行（reason_code=budget_exhausted，details.failure 区分 llm_error /
empty_reply / delivery_error，details.decision_ref 指回放行行）；放行行仍计入节流
（失败不触发立即重试）。节律不中断：单次巡检异常只记日志。

出厂关闭（enabled=false）由装配根保证「任务不调度」（零事件零调用）；本类自身也
在 tick 入口二次守门（enabled=false 的 tick = 空操作）。

候选口径（v1）：IntentionView 开放态、无到期时刻的意图（有 due 的由 clock 到期
提醒负责，不双重打扰）；新鲜度锚 = created_ts。conversation 源在白名单内
但 v1 不供给候选（投影产物不足——如实登记，不伪造意图）。

本单元只 import events/common/storage 与 proactive 自身；意图视图、LLM
客户端、写入面、投递面全部构造注入（鸭子面）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from loguru import logger

from src.common.logging import log_llm_call
from src.events import Event
from src.proactive.contracts import (
    Candidate,
    Decision,
    DecisionContext,
    ProactivePolicy,
    ReasonCode,
    TriggerSource,
    new_decision_event,
)
from src.proactive.decisions import decide
from src.proactive.state import ThrottleView

# 主动消息造句指令（代码常量冻结——改模板 = 改代码 = 走评审）
PROACTIVE_SYSTEM_TEMPLATE = (
    "【系统指令】你是使用者的 AI 助手，现在主动开口（使用者没有发消息）。\n"
    "话题来源：{source}；话题：{topic}。\n"
    "用一两句自然、简短、不施压的话提起这个话题；不要虚构事实，不要说明你是被触发的。"
)


def _default_now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Shanghai"))


def _parse_aware(raw) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def intention_candidates(view) -> list[Candidate]:
    """IntentionView.todo_view()["open"] → 候选（source=intention）。

    跳过：有到期时刻的条目（clock 提醒职责）、标题缺席或 created_ts 不可解析的
    条目（不伪造意图）。视图读取失败 = 空候选（判定得 no_fresh_intent）。"""
    if view is None:
        return []
    try:
        groups = view.todo_view()
    except Exception as exc:  # noqa: BLE001 — 视图可丢缓存，下次巡检重读
        logger.warning("主动性巡检：意图视图读取失败（本次无候选）：{!r}", exc)
        return []
    out: list[Candidate] = []
    for entry in (groups or {}).get("open") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("due_at"):
            continue  # 有到期时刻 = clock 提醒职责（不双重打扰）
        ref = entry.get("id")
        title = str(entry.get("title") or "").strip()
        at = _parse_aware(entry.get("created_ts"))
        if not isinstance(ref, str) or not ref or not title or at is None:
            continue
        out.append(Candidate(ref=ref, source=TriggerSource.INTENTION.value,
                             topic_key=f"intention:{ref}", text=title, at=at))
    return out


class ProactiveOrchestrator:
    """主动性编排器（构造注入；run() = 巡检节律，tick() = 单次巡检）。

    writer：事件存储鸭子面（async append(event) + root）；intention_view：
    IntentionView 鸭子面（todo_view()）；llm：task_runner 角色客户端（LLMClient
    协议：model + async chat(ctx)；budget/timeout 由装配根工厂配置携带）；
    deliver：async (content, *, model, decision_ref) -> Event（kernel 投递面）；
    now / sleep：时钟与睡眠注入缝（测试零真实 sleep）。"""

    def __init__(self, writer, intention_view, llm,
                 deliver: Callable[..., Awaitable[Event]], *,
                 policy: ProactivePolicy, now: Callable[[], datetime] | None = None,
                 sleep: Callable[[float], Awaitable[None]] | None = None,
                 context: Callable[[], DecisionContext] | None = None,
                 llm_provider=None) -> None:
        self._writer = writer
        self._view = intention_view
        self._llm = llm
        # 可选活客户端解析器（装配根注入）：每次造句调用现取当前 task_runner 客户端，
        # 热载停用/改绑后不会再用启动期旧客户端（None = 固定 llm，兼容既有调用）。
        self._llm_provider = llm_provider
        self._deliver = deliver
        self.policy = policy
        self.now = now or _default_now
        self._sleep = sleep or asyncio.sleep
        self._context = context or DecisionContext
        self._throttle = ThrottleView()
        self._rebuilt = False

    def _llm_for_call(self):
        if self._llm_provider is not None:
            return self._llm_provider()
        return self._llm

    @property
    def interval_seconds(self) -> float:
        return float(self.policy.interval_minutes) * 60.0

    # ------------------------------------------------------------- 节律

    async def run(self) -> None:
        """巡检节律：tick → 间隔睡眠，永不正常返回（停机 = 装配根 cancel）。"""
        logger.info("主动性巡检启动：间隔 {:.0f} 分钟", self.policy.interval_minutes)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 巡检失败面不设限（节律存活）
                logger.warning("主动性巡检异常（下次巡检重试，节律存活）：{!r}", exc)
            await self._sleep(self.interval_seconds)

    # ------------------------------------------------------------- 单次巡检

    async def tick(self) -> Decision | None:
        """单次巡检全环；enabled=false → None（零判定零落账）。"""
        if not self.policy.enabled:
            return None
        if not self._rebuilt:
            # 节流状态 = T0 投影：首巡检全量重建（重启后不骚扰）；此后增量 apply
            self._throttle.rebuild(Path(self._writer.root))
            self._rebuilt = True
        now = self.now()
        candidates = intention_candidates(self._view)
        state = self._throttle.state()
        decision = decide(candidates, state, self._context(), now=now, policy=self.policy)
        topic_text = next((c.text for c in candidates if c.ref == decision.candidate_ref), None)
        event = new_decision_event(decision, now=now, topic_text=topic_text,
                                   throttle_snapshot=state.snapshot(now))
        await self._append(event)  # 放行行先于 LLM 落盘（崩溃安全写序）
        if not decision.approved:
            logger.bind(event_id=event.event_id).info(
                "主动性巡检拒绝：{}（候选 {} 条）", decision.reason_code.value, len(candidates))
            return decision
        await self._speak(decision, event, topic_text or decision.topic_key or "", now)
        return decision

    async def _append(self, event: Event) -> None:
        await self._writer.append(event)
        self._throttle.apply(event)

    async def _speak(self, decision: Decision, decision_event: Event, topic: str,
                     now: datetime) -> None:
        llm = self._llm_for_call()
        model = str(getattr(llm, "model", "") or "unknown")
        try:
            content = await self._compose(decision, decision_event, topic, llm)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 造句失败 = 追记拒绝（宁失话不扰人）
            await self._record_failure(decision, decision_event, now, "llm_error", exc)
            return
        if not content:
            await self._record_failure(decision, decision_event, now, "empty_reply", None)
            return
        try:
            message = await self._deliver(content, model=model,
                                          decision_ref=decision_event.event_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 投递失败：追记，放行行仍计节流（不重发）
            await self._record_failure(decision, decision_event, now, "delivery_error", exc)
            return
        logger.bind(event_id=decision_event.event_id,
                    message_id=getattr(message, "event_id", None)).info(
            "主动性巡检放行并投递：候选 {}", decision.candidate_ref)

    async def _compose(self, decision: Decision, decision_event: Event, topic: str,
                       llm=None) -> str:
        """task_runner 角色造句（流式拼接）。ctx 为 SemanticContext 鸭子面——不落 T0。"""
        client = llm if llm is not None else self._llm_for_call()
        ctx = SimpleNamespace(
            system=PROACTIVE_SYSTEM_TEMPLATE.format(source=decision.source, topic=topic),
            history=[], injected=[], tools=[], current_parts=[],
            current=SimpleNamespace(event_id=decision_event.event_id,
                                    payload={"role": "user", "content": topic}),
        )
        started = time.monotonic()
        parts: list[str] = []
        async for chunk in client.chat(ctx):
            delta = getattr(chunk, "delta", None)
            if isinstance(delta, str):
                parts.append(delta)
        log_llm_call(model=str(getattr(client, "model", "") or "unknown"),
                     session_id=None, event_id=decision_event.event_id, role="task_runner",
                     purpose="proactive", latency_ms=round((time.monotonic() - started) * 1000, 1),
                     completion_chars=sum(len(p) for p in parts))
        return "".join(parts).strip()

    async def _record_failure(self, decision: Decision, decision_event: Event, now: datetime,
                              failure: str, exc: Exception | None) -> None:
        logger.bind(event_id=decision_event.event_id).warning(
            "主动性放行后失败（{}，追记拒绝行，节流仍计本次）：{}", failure,
            exc.__class__.__name__ if exc is not None else "-")
        details = {"failure": failure, "decision_ref": decision_event.event_id}
        if exc is not None:
            details["error"] = exc.__class__.__name__  # 只记类名，不回显内容
        denial = Decision(False, ReasonCode.BUDGET_EXHAUSTED, decision.score, decision.source,
                          decision.topic_key, decision.candidate_ref, details=details)
        try:
            await self._append(new_decision_event(denial, now=now))
        except Exception as append_exc:  # noqa: BLE001 — 追记失败不连坐节律
            logger.warning("主动性失败追记落账失败：{!r}", append_exc)
