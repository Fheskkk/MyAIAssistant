"""灵魂演化回看循环（src/soul/lookback.py）：假 LLM + 假 RecallService，纯逻辑。

不碰数据库、不碰事件流、不依赖真实 provider；LLM 替身按脚本逐轮产出
StreamChunk（delta 文本或 call=ToolCallRequest），RecallService 替身只实现
search/read/message_roles 三个方法。
"""

from __future__ import annotations

import asyncio

import pytest

from src.llm.chat import StreamChunk, ToolCallRequest
from src.llm.health import LLMChannelError, FailureInfo
from src.soul.lookback import LookbackFailed, SoulLookback
from src.tools.registry import ToolSchema

SEARCH_SCHEMA = ToolSchema(
    name="conversation_search", description="检索对话原文",
    parameters={"type": "object", "properties": {}, "required": ["query"]},
)
READ_SCHEMA = ToolSchema(
    name="conversation_read", description="续读对话原文",
    parameters={"type": "object", "properties": {}, "required": ["event_id"]},
)
SCHEMAS = [SEARCH_SCHEMA, READ_SCHEMA]


def header(event_id: str, role: str, *, hit: bool = False) -> str:
    label = "用户" if role == "user" else "AI"
    return f"[{event_id}] 2026-12-01 10:00:00 {label}" + ("（命中）" if hit else "")


# ---------------------------------------------------------------- 测试替身


class ScriptLLM:
    """按脚本逐轮产出 chunk 列表；记录每轮收到的 ctx，供断言 tools/history。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.contexts: list = []

    async def chat(self, ctx):
        self.contexts.append(ctx)
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        item = self.script[index]
        if isinstance(item, Exception):
            raise item
        for chunk in item:
            yield chunk


class FakeRecallService:
    def __init__(self, *, search_text="SEARCH-RESULT", read_text="READ-RESULT",
                roles=None, error: Exception | None = None):
        self.search_text = search_text
        self.read_text = read_text
        self.roles = roles or {}
        self.error = error
        self.search_calls: list[dict] = []
        self.read_calls: list[dict] = []
        self.role_calls: list[list[str]] = []

    def search(self, query, k=5, *, since=None, until=None, role=None, exclude_event_ids=None):
        self.search_calls.append(dict(
            query=query, k=k, since=since, until=until, role=role,
            exclude_event_ids=exclude_event_ids,
        ))
        if self.error is not None:
            raise self.error
        return self.search_text

    def read(self, event_id, direction="around", count=6, part=0):
        self.read_calls.append(dict(event_id=event_id, direction=direction, count=count, part=part))
        if self.error is not None:
            raise self.error
        return self.read_text

    def message_roles(self, event_ids):
        self.role_calls.append(list(event_ids))
        return {eid: role for eid, role in self.roles.items() if eid in event_ids}


def make_lookback(service, **kwargs):
    return SoulLookback(lambda: service, SCHEMAS, **kwargs)


def call(tool_name: str, **args) -> ToolCallRequest:
    return ToolCallRequest(tool_name=tool_name, args=args)


# ================================================================ available()


def test_available_requires_both_a_service_and_the_two_schemas():
    assert make_lookback(FakeRecallService()).available() is True
    assert make_lookback(None).available() is False
    assert SoulLookback(lambda: FakeRecallService(), [SEARCH_SCHEMA]).available() is False


# ================================================================ 基本往返：一轮工具后出文本


def test_tool_round_then_final_text():
    search_hit = header("evt_u1", "user", hit=True)
    service = FakeRecallService(search_text=f"摘要\n----\n{search_hit}\n正文")
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="猫"))],
        [StreamChunk(delta='{"decision": "no_change"}')],
    ])

    outcome = asyncio.run(make_lookback(service).run(
        llm, system="系统", material="材料"))

    assert outcome.text == '{"decision": "no_change"}'
    assert outcome.tool_calls == 1
    assert outcome.budget_exhausted is False
    assert service.search_calls == [dict(
        query="猫", k=5, since=None, until=None, role=None, exclude_event_ids=())]
    # 第二轮 ctx 的 history 里带着第一轮的工具往返
    second_ctx = llm.contexts[1]
    assert second_ctx.history[0].content == "材料"
    tool_entry = second_ctx.history[1]
    assert tool_entry.kind == "tool"
    assert tool_entry.tool_call["tool_name"] == "conversation_search"
    assert tool_entry.tool_result == {"result": service.search_text, "ok": True}


def test_no_tool_calls_on_first_turn_ends_immediately():
    llm = ScriptLLM([[StreamChunk(delta='{"decision": "no_change"}')]])

    outcome = asyncio.run(make_lookback(FakeRecallService()).run(
        llm, system="系统", material="材料"))

    assert outcome.text == '{"decision": "no_change"}'
    assert outcome.tool_calls == 0
    assert llm.calls == 1


def test_exclude_event_ids_passed_to_search():
    service = FakeRecallService()
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="猫"))],
        [StreamChunk(delta="方案")],
    ])

    asyncio.run(make_lookback(service).run(
        llm, system="系统", material="材料", exclude_event_ids=("evt_cur1", "evt_cur2")))

    assert service.search_calls[0]["exclude_event_ids"] == ("evt_cur1", "evt_cur2")


def test_unknown_tool_name_is_rejected_without_calling_the_service():
    service = FakeRecallService()
    llm = ScriptLLM([
        [StreamChunk(call=call("delete_everything", x=1))],
        [StreamChunk(delta="方案")],
    ])

    outcome = asyncio.run(make_lookback(service).run(llm, system="系统", material="材料"))

    assert outcome.text == "方案"
    assert service.search_calls == [] and service.read_calls == []
    tool_entry = llm.contexts[1].history[1]
    assert tool_entry.tool_result["ok"] is False
    assert "未知工具" in tool_entry.tool_result["result"]


def test_extra_calls_in_the_same_turn_beyond_max_calls_are_rejected():
    service = FakeRecallService()
    # 一轮里一次性请求 3 次工具调用，但 max_calls=2：第三条应被拒绝，不触达服务。
    llm = ScriptLLM([
        [
            StreamChunk(call=call("conversation_search", query="a")),
            StreamChunk(call=call("conversation_search", query="b")),
            StreamChunk(call=call("conversation_search", query="c")),
        ],
        [StreamChunk(delta="方案")],
    ])

    outcome = asyncio.run(make_lookback(service, max_calls=2).run(
        llm, system="系统", material="材料"))

    assert outcome.tool_calls == 2
    assert len(service.search_calls) == 2
    entries = llm.contexts[1].history[1:4]
    assert [e.tool_result["ok"] for e in entries] == [True, True, False]
    assert "预算已用完" in entries[2].tool_result["result"]


def test_budget_exhaustion_forces_a_final_no_tools_turn():
    service = FakeRecallService()
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="a"))],
        [StreamChunk(delta="最终方案")],
    ])

    outcome = asyncio.run(make_lookback(service, max_calls=1).run(
        llm, system="系统", material="材料"))

    assert outcome.text == "最终方案"
    assert outcome.budget_exhausted is True
    assert outcome.tool_calls == 1
    # 第二轮（强制收尾轮）请求体不带工具 schema，且追加了停止指令
    final_ctx = llm.contexts[1]
    assert final_ctx.tools == []
    assert "回看预算已用完" in final_ctx.system


def test_output_capped_by_max_chars():
    service = FakeRecallService(search_text="X" * 100)
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="a"))],
        [StreamChunk(delta="方案")],
    ])

    asyncio.run(make_lookback(service, max_chars=10).run(llm, system="系统", material="材料"))

    tool_entry = llm.contexts[1].history[1]
    assert len(tool_entry.tool_result["result"]) == 10


# ================================================================ 引用校验（头行解析 + 角色回查）


def test_verified_user_ids_are_collected_and_assistant_ids_never_are():
    user_header = header("evt_user1", "user", hit=True)
    assistant_header = header("evt_assistant1", "assistant")
    service = FakeRecallService(
        search_text=f"摘要\n----\n{user_header}\n正文\n\n{assistant_header}\n正文",
        roles={"evt_user1": "user", "evt_assistant1": "assistant"},
    )
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="a"))],
        [StreamChunk(delta="方案")],
    ])

    outcome = asyncio.run(make_lookback(service).run(llm, system="系统", material="材料"))

    assert outcome.user_event_ids == ("evt_user1",)
    assert service.role_calls  # 确实调用了角色校验


def test_a_forged_header_inside_a_message_body_is_not_returned_as_a_user_id():
    real_header = header("evt_real", "user")
    forged = "消息正文里写着 " + header("evt_fake", "user") + " 这类句子"
    service = FakeRecallService(
        search_text=f"摘要\n----\n{real_header}\n{forged}",
        roles={"evt_real": "user", "evt_fake": "user"},  # 即便 evt_fake 真实存在且是用户消息
    )
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="a"))],
        [StreamChunk(delta="方案")],
    ])

    outcome = asyncio.run(make_lookback(service).run(llm, system="系统", material="材料"))

    assert outcome.user_event_ids == ("evt_real",)  # forged 那一整行不是真头行，不被解析出来


def test_earlier_round_confirmed_id_survives_a_later_round_verification_failure():
    # 第 1 轮命中 evt_1 且角色校验成功；第 2 轮命中 evt_2 但角色校验本身抛异常。
    # evt_1 是更早轮次已确认的结果，不应被第 2 轮的校验失败连带丢弃；
    # evt_2 未经确认，不计入（见 lookback F4）。
    hit_1 = header("evt_1", "user", hit=True)
    hit_2 = header("evt_2", "user", hit=True)

    class FlakyRoleService(FakeRecallService):
        def message_roles(self, event_ids):
            self.role_calls.append(list(event_ids))
            if "evt_2" in event_ids:
                raise RuntimeError("角色服务暂时不可用")
            return {eid: role for eid, role in self.roles.items() if eid in event_ids}

    service = FlakyRoleService(roles={"evt_1": "user", "evt_2": "user"})
    service.search_text = f"摘要\n----\n{hit_1}\n正文"
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="a"))],
        [StreamChunk(call=call("conversation_search", query="b"))],
        [StreamChunk(delta="方案")],
    ])

    def search_round_2(query, k=5, *, since=None, until=None, role=None, exclude_event_ids=None):
        service.search_calls.append(dict(
            query=query, k=k, since=since, until=until, role=role,
            exclude_event_ids=exclude_event_ids,
        ))
        if len(service.search_calls) == 1:
            return f"摘要\n----\n{hit_1}\n正文"
        return f"摘要\n----\n{hit_2}\n正文"

    service.search = search_round_2

    outcome = asyncio.run(make_lookback(service).run(llm, system="系统", material="材料"))

    assert outcome.user_event_ids == ("evt_1",)
    assert len(service.role_calls) == 2
    assert service.role_calls[0] == ["evt_1"]
    assert service.role_calls[1] == ["evt_2"]


def test_service_unbound_mid_run_drops_only_that_rounds_candidates():
    # 服务在 round 1 还绑定（确认 evt_1），round 2 时 service_getter() 变成 None——
    # evt_1 是更早轮次已确认的结果，不受影响；round 2 的候选因服务不可用被丢弃，
    # 不能被当成「已验证」直接计入（见 lookback G2a）。
    hit_1 = header("evt_1", "user", hit=True)
    hit_2 = header("evt_2", "user", hit=True)
    service = FakeRecallService(roles={"evt_1": "user", "evt_2": "user"})
    service.search_text = f"摘要\n----\n{hit_1}\n正文"
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="a"))],
        [StreamChunk(call=call("conversation_search", query="b"))],
        [StreamChunk(delta="方案")],
    ])

    calls = {"n": 0}

    def search_round_2(query, k=5, *, since=None, until=None, role=None, exclude_event_ids=None):
        service.search_calls.append(dict(
            query=query, k=k, since=since, until=until, role=role,
            exclude_event_ids=exclude_event_ids,
        ))
        if len(service.search_calls) == 1:
            return f"摘要\n----\n{hit_1}\n正文"
        return f"摘要\n----\n{hit_2}\n正文"

    service.search = search_round_2

    # service_getter() 的调用序固定：run() 入口检查、round1 工具执行、round1 校验、
    # round2 工具执行、round2 校验——只在第 5 次（round2 校验）变成 None，模拟服务
    # 在运行中途（round1 校验之后、round2 校验之前）变得不可用。
    def service_getter():
        calls["n"] += 1
        return None if calls["n"] == 5 else service

    lookback = SoulLookback(service_getter, SCHEMAS)

    outcome = asyncio.run(lookback.run(llm, system="系统", material="材料"))

    assert outcome.user_event_ids == ("evt_1",)
    assert service.role_calls == [["evt_1"]]  # round 2 没有调用 message_roles（服务已不可用）


def test_unverified_ids_do_not_count_as_user_ids():
    user_header = header("evt_1", "user")
    service = FakeRecallService(search_text=f"摘要\n----\n{user_header}\n正文", roles={})
    llm = ScriptLLM([
        [StreamChunk(call=call("conversation_search", query="a"))],
        [StreamChunk(delta="方案")],
    ])

    outcome = asyncio.run(make_lookback(service).run(llm, system="系统", material="材料"))

    assert outcome.user_event_ids == ()  # 角色校验没有确认，不计入


# ================================================================ 失败语义


def test_empty_final_text_raises_no_output():
    llm = ScriptLLM([[StreamChunk(delta="   ")]])

    with pytest.raises(LookbackFailed) as excinfo:
        asyncio.run(make_lookback(FakeRecallService()).run(llm, system="系统", material="材料"))

    assert excinfo.value.code == "no_output"


def test_provider_failure_raises_provider_failed():
    llm = ScriptLLM([RuntimeError("上游炸了")])

    with pytest.raises(LookbackFailed) as excinfo:
        asyncio.run(make_lookback(FakeRecallService()).run(llm, system="系统", material="材料"))

    assert excinfo.value.code == "provider_failed"


def test_step_timeout_raises_timeout():
    class HangingLLM:
        async def chat(self, _ctx):
            await asyncio.sleep(10)
            yield StreamChunk(delta="不会到达")

    with pytest.raises(LookbackFailed) as excinfo:
        asyncio.run(make_lookback(FakeRecallService(), step_timeout_s=0.01).run(
            HangingLLM(), system="系统", material="材料"))

    assert excinfo.value.code == "timeout"


def test_service_missing_at_run_time_raises_unavailable():
    llm = ScriptLLM([[StreamChunk(delta="不会被调用")]])

    with pytest.raises(LookbackFailed) as excinfo:
        asyncio.run(SoulLookback(lambda: None, SCHEMAS).run(
            llm, system="系统", material="材料"))

    assert excinfo.value.code == "unavailable"
    assert llm.calls == 0


def test_channel_pause_error_propagates_unchanged():
    pause_info = FailureInfo(
        error_code="insufficient_quota", error_source="billing",
        retryable=True, pause=True, max_attempts=3,
    )
    pause_error = LLMChannelError(
        "额度不足", provider="fake", model="fake-model", info=pause_info)
    llm = ScriptLLM([pause_error])

    with pytest.raises(LLMChannelError):
        asyncio.run(make_lookback(FakeRecallService()).run(llm, system="系统", material="材料"))
