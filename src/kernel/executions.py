"""Execution ownership and explicit terminal facts for the complete-turn view."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from src.events import new_event
from src.storage import governance as durable
from src.storage.reader import iter_events


def latest(root):
    states = {}
    for event in iter_events(root):
        if event.type == 'turn_execution':
            states[event.payload['turn_ref']] = event
    return states


async def terminal_ref(writer, session_id, turn_ref, execution_ref, state,
                       reason=None, evidence=(), recovery_of=None):
    """以 turn_ref 直接写终态（启动恢复对账用，无 user 事件对象也可调用）。"""
    await writer.append(new_event('turn_execution', session_id, turn_ref=turn_ref,
        execution_ref=execution_ref, state=state, owner_ref=execution_ref, reason=reason,
        evidence_event_ids=list(evidence), recovery_of=recovery_of))


async def terminal(writer, user, execution_ref, state, reason=None, evidence=(), recovery_of=None):
    await terminal_ref(writer, user.session_id, user.event_id, execution_ref, state,
                       reason=reason, evidence=evidence, recovery_of=recovery_of)


@asynccontextmanager
async def execution(writer, user):
    # The per-turn lease proves the prior owner is inactive; recoverable execution
    # is retried, never abandoned merely because its process disconnected.
    async with durable.async_domain_lock(writer.root, 'execution-' + durable.digest(user.event_id)):
        prior = latest(writer.root).get(user.event_id)
        started = new_event('turn_execution', user.session_id, turn_ref=user.event_id,
            execution_ref='', state='started', owner_ref='', reason=None,
            evidence_event_ids=[], recovery_of=prior.payload['execution_ref'] if prior else None)
        started.payload.update(execution_ref=started.event_id, owner_ref=started.event_id)
        await writer.append(started)
        try:
            yield started.event_id
        except (asyncio.CancelledError, GeneratorExit):
            await asyncio.shield(terminal(writer, user, started.event_id, 'cancelled', 'execution_cancelled'))
            raise
        except BaseException:
            await terminal(writer, user, started.event_id, 'failed', 'execution_failed')
            raise


async def finish(writer, user, execution_ref, anchor, silent_reason=None):
    """写本轮终态并返回持久化 state（completed | failed）。"""
    if silent_reason is not None:
        await terminal(writer, user, execution_ref, 'completed', silent_reason)
        return 'completed'
    evidence = next((ev for ev in iter_events(writer.root) if ev.event_id == anchor), None)
    if evidence is not None and evidence.payload.get('execution_ref') == execution_ref:
        state, reason = 'completed', None
        if evidence.payload.get('execution_failed', False):
            state, reason = 'failed', 'provider_failed'
        elif evidence.payload.get('incomplete', False):
            # 未完成回复（停止/流中断已落账）：存活时 handle_message 自己写 cancelled 或
            # failed/stream_interrupted；走到这里只会是崩溃恢复——终态事件没来得及写，
            # 停止与流中断无法区分，按流中断收口，不能记成 completed。
            state, reason = 'failed', 'stream_interrupted'
        await terminal(writer, user, execution_ref, state, reason, [anchor])
        return state
    await terminal(writer, user, execution_ref, 'failed', 'generation_incomplete')
    return 'failed'


async def recover(writer, requeued):
    """Only finalize persisted completion evidence; resumable users stay open."""
    events = list(iter_events(writer.root))
    users = {ev.event_id: ev for ev in events if ev.type == 'message' and ev.payload.get('role') == 'user'}
    for turn_ref, event in latest(writer.root).items():
        if event.payload['state'] != 'started' or turn_ref not in users:
            continue
        try:
            with durable.domain_lock(writer.root, 'execution-' + durable.digest(turn_ref)):
                execution_ref = event.payload['execution_ref']
                replies = [ev for ev in events if ev.type == 'message' and ev.payload.get('role') == 'assistant'
                           and ev.payload.get('execution_ref') == execution_ref and ev.payload.get('turn_ref') == turn_ref]
                if replies:
                    await finish(writer, users[turn_ref], execution_ref, replies[-1].event_id)
                elif turn_ref not in requeued:
                    # No retry has been arranged: keep it open, not false abandoned.
                    requeued.add(turn_ref)
        except BlockingIOError:
            continue
