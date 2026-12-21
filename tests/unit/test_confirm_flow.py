"""高危动作确认流：提案登记 → 配对确认/拒绝 → 执行落账，以及观察缝与超时兜底。

只用合成数据；不读仓库 data/、不联网、不依赖 PostgreSQL。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.kernel.guardrails import ConfirmFlow


def _run(coro):
    return asyncio.run(coro)


def _flow(executed: list, observed: list, **kwargs) -> ConfirmFlow:
    async def executor(proposal):
        executed.append(proposal)
        return "ok"

    def observer(event: dict) -> None:
        observed.append(event)

    return ConfirmFlow(
        executors={"promote_to_permanent": executor, "dangerous_op": executor},
        observer=observer,
        **kwargs,
    )


def test_propose_notifies_observer_with_session_anchor():
    executed: list = []
    observed: list = []
    flow = _flow(executed, observed)

    async def scenario():
        pid = await flow.propose(
            "promote_to_permanent",
            {"session_id": "ses_1", "kb_id": "kb_1", "filename": "a.md"},
        )
        return pid

    pid = _run(scenario())

    assert pid.startswith("prop_")
    assert observed[0]["event"] == "proposed"
    assert observed[0]["proposal_id"] == pid
    assert observed[0]["session_id"] == "ses_1"
    assert observed[0]["scene"] == "promote_to_permanent"
    assert flow.proposals[pid]["status"] == "pending"


def test_confirm_executes_once_and_notifies_resolution():
    executed: list = []
    observed: list = []
    flow = _flow(executed, observed)

    async def scenario():
        pid = await flow.propose("promote_to_permanent", {"session_id": "ses_1"})
        first = await flow.confirm(pid, True)
        second = await flow.confirm(pid, True)   # 重复确认：幂等无效
        return pid, first, second

    pid, first, second = _run(scenario())

    assert (first, second) == (True, False)
    assert len(executed) == 1
    statuses = [e.get("status") for e in observed if e["event"] == "resolved"]
    assert statuses == ["executed"]
    assert flow.proposals[pid]["status"] == "executed"


def test_reject_never_executes_and_marks_rejected():
    executed: list = []
    observed: list = []
    flow = _flow(executed, observed)

    async def scenario():
        pid = await flow.propose("dangerous_op", {"session_id": "ses_2"})
        accepted = await flow.confirm(pid, False)
        return pid, accepted

    pid, accepted = _run(scenario())

    assert accepted is False
    assert executed == []
    assert flow.proposals[pid]["status"] == "rejected"
    assert [e["status"] for e in observed if e["event"] == "resolved"] == ["rejected"]


def test_unknown_proposal_is_consumed_as_unknown_without_execution():
    """显式提交配对不上的提案 id：不回对话环，回执 status=unknown，零执行零观察。"""
    executed: list = []
    observed: list = []
    flow = _flow(executed, observed)

    async def scenario():
        event = SimpleNamespace(payload={"value": {"proposal_id": "prop_missing",
                                                   "accepted": True}})
        outcome = await flow.resolve_event(event)
        boolean = await flow.handle_event(event)
        return outcome, boolean

    outcome, boolean = _run(scenario())

    assert outcome["consumed"] is True
    assert outcome["confirmation"]["status"] == "unknown"
    assert outcome["confirmation"]["transition"] is False
    assert outcome["error"] is None
    assert boolean is True
    assert executed == []
    assert observed == []


def test_non_confirmation_values_are_not_consumed():
    """普通按钮 value（非显式提案载荷）配对不上时仍归对话环。"""
    executed: list = []
    observed: list = []
    flow = _flow(executed, observed)

    async def scenario():
        event = SimpleNamespace(payload={"value": "普通按钮"})
        return await flow.resolve_event(event)

    outcome = _run(scenario())

    assert outcome["consumed"] is False
    assert outcome["confirmation"] is None


def test_duplicate_resolution_reports_no_transition():
    """重复确认：consumed（已消费）但 transition=False（状态机不跃迁）。"""
    executed: list = []
    observed: list = []
    flow = _flow(executed, observed)

    async def scenario():
        pid = await flow.propose("dangerous_op", {"session_id": "ses_dup"})
        first = await flow.resolve_event(SimpleNamespace(
            payload={"value": {"proposal_id": pid, "accepted": True}}))
        again = await flow.resolve_event(SimpleNamespace(
            payload={"value": {"proposal_id": pid, "accepted": True}}))
        return first, again

    first, again = _run(scenario())

    assert first["confirmation"]["status"] == "executed"
    assert first["confirmation"]["transition"] is True
    assert again["confirmation"]["status"] == "executed"
    assert again["confirmation"]["transition"] is False
    assert len(executed) == 1


def test_failed_execution_reports_failed_status_without_raising_resolve():
    """执行失败：resolve_event 回 status=failed + error，句柄缝仍原样上抛。"""
    def failing(_proposal):
        raise RuntimeError("boom")

    def build(observed: list) -> ConfirmFlow:
        return ConfirmFlow(executors={"dangerous_op": failing},
                           observer=lambda event: observed.append(event))

    async def resolve_scenario(observed: list):
        flow = build(observed)
        pid = await flow.propose("dangerous_op", {"session_id": "ses_fail"})
        event = SimpleNamespace(
            payload={"value": {"proposal_id": pid, "accepted": True}})
        return await flow.resolve_event(event)

    async def handle_scenario(observed: list):
        flow = build(observed)
        pid = await flow.propose("dangerous_op", {"session_id": "ses_fail"})
        event = SimpleNamespace(
            payload={"value": {"proposal_id": pid, "accepted": True}})
        try:
            await flow.handle_event(event)
        except RuntimeError as exc:
            return exc
        return None

    observed_a: list = []
    observed_b: list = []
    outcome = _run(resolve_scenario(observed_a))
    raised = _run(handle_scenario(observed_b))

    assert outcome["consumed"] is True
    assert outcome["confirmation"]["status"] == "failed"
    assert isinstance(outcome["error"], RuntimeError)
    assert isinstance(raised, RuntimeError)
    assert [e["status"] for e in observed_a if e["event"] == "resolved"] == ["failed"]


def test_handle_event_accepts_all_supported_envelopes():
    """三种信封都归一到同一条确认：POST /chat 归一形态、第三方原始形态、平铺形态。"""
    payloads = [
        {"value": {"proposal_id": None, "accepted": True}},
        {"value": {"proposal_id": None, "accepted": False}},
        {"proposal_id": None, "accepted": True},
    ]
    cases = [
        ("promote_to_permanent", True),
        ("promote_to_permanent", False),
        ("promote_to_permanent", True),
    ]

    for payload_tpl, (scene, verdict) in zip(payloads, cases):
        executed: list = []
        observed: list = []
        flow = _flow(executed, observed)

        async def scenario():
            pid = await flow.propose(scene, {"session_id": "ses_3"})
            payload = dict(payload_tpl)
            if "value" in payload:
                payload["value"] = {**payload["value"], "proposal_id": pid}
            else:
                payload["proposal_id"] = pid
            consumed = await flow.handle_event(SimpleNamespace(payload=payload))
            return pid, consumed

        pid, consumed = _run(scenario())
        assert consumed is True, payload_tpl
        assert flow.proposals[pid]["status"] == (
            "executed" if verdict else "rejected"
        ), payload_tpl
        assert bool(executed) is verdict


def test_expiry_timer_marks_expired_without_confirmation():
    executed: list = []
    observed: list = []
    flow = _flow(executed, observed, timeout=0.01)

    async def scenario():
        pid = await flow.propose("dangerous_op", {"session_id": "ses_4"})
        await asyncio.sleep(0.05)      # 越过确认窗口：后台计时器兜底
        late = await flow.confirm(pid, True)
        return pid, late

    pid, late = _run(scenario())

    assert late is False
    assert executed == []
    assert flow.proposals[pid]["status"] == "expired"
    assert [e["status"] for e in observed if e["event"] == "resolved"] == ["expired"]


def test_scene_without_executor_is_not_registered_and_returns_notice():
    executed: list = []
    observed: list = []
    flow = ConfirmFlow(executor=None, observer=lambda e: observed.append(e))

    async def scenario():
        return await flow.propose("config_change", {"session_id": "ses_5"})

    notice = _run(scenario())

    assert notice.startswith("场景未开通")
    assert flow.proposals == {}
    assert observed == []
