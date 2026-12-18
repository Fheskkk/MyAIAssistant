"""对话原文库接线：装配降级、主对话白名单、轮内续跑（对话轮与交付轮的
工具结果回传，含交付轮的注入检测、影子继承历史与工具上限静默收尾）、历史折叠、回传轮不丢
正在回答的问题、时钟后台同步与 /memory/status 可选键。

只用合成数据与内存替身：不连 PostgreSQL、不读真实 data/。回忆服务一律用替身，本文件只
依赖 recall 包与工具层公开的名字和常量，不依赖其内部实现。
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from loguru import logger

from src.common.timeutil import SHANGHAI
from src.events import new_event, validate_payload
from src.kernel.context import ContextBuilder
from src.llm.translate import translate
from src.projections.conversations import message_view
from src.projections.folded import FoldedSession
from src.recall import types as recall_types
from src.recall.scope import visible_text
from src.storage import extension as extension_unit
from tests._memory_event_store import MemoryEventStore
from src.storage.reader import iter_events
from src.tools import accounting_tools, builtin, recall_tools
from src.tools import registry as tools_registry

SEPARATOR = recall_types.INDEX_SEPARATOR
FOLD_NOTE = "（原文已折叠；需要时可用 event_id 再次阅读）"
BODY = "BODY_MARKER 上周三你说想去杭州，预算八千。"
SEARCH_HEAD = "时间均为北京时间；命中 1 条：evt_hit"
SEARCH_OUTPUT = f"{SEARCH_HEAD}\n{SEPARATOR}\n[evt_hit] 2026-12-02 10:00 用户\n{BODY}\n"
READ_HEAD = "读取范围 evt_a 至 evt_b；更早更晚都还有消息"
READ_OUTPUT = f"{READ_HEAD}\n{SEPARATOR}\n[evt_a] 2026-12-02 09:58 AI\n{BODY}\n"


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


@pytest.fixture
def isolated_builtin_runtime(monkeypatch):
    """ToolExecutor 构造会把 storage 绑进 builtin 运行时：在副本上进行，不污染其他用例。"""
    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))


class MemoryStorage:
    root = "/nonexistent/recall-wiring"

    def __init__(self):
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


# ---------------------------------------------------------------- 常量与白名单

def test_dialogue_executor_renders_recall_schemas_but_not_other_actual_tools(
    main_module, isolated_builtin_runtime
):
    executor = tools_registry.ToolExecutor(
        MemoryStorage(), whitelist=main_module._dialogue_tool_whitelist())

    names = {schema.name for schema in executor.render_schemas()}

    assert recall_tools.RECALL_TOOL_NAMES <= names
    assert builtin.KNOWLEDGE_TOOL_NAMES <= names
    assert names <= main_module._dialogue_tool_whitelist()
    # A8：意图与只读文件进入主对话直调；联网搜索/写入类仍只走 dispatch_task
    assert "web_search" not in names
    assert {"intention_list", "read_file", "list_files"} <= names


def test_every_direct_dialogue_tool_is_a_continue_tool_of_the_kernel_runners(main_module):
    from src.kernel.kernel import _DIRECT_TOOL_NAMES

    # 白名单里除两个控制动作外都是直调工具：结果必须回传同一个模型继续生成，所以对话轮与
    # 接力交付轮的 runner 都要把它们列为「继续」工具。漏掉一个，该工具一执行本轮就收尾：
    # 结果没人读取，用户没有得到回答（知识工具就这样漏过一次）。
    control_actions = {"dispatch_task", "resolve_delivery"}

    assert main_module._dialogue_tool_whitelist() - control_actions == _DIRECT_TOOL_NAMES


def test_system_directives_forbid_pretending_to_rename_on_request():
    from src.kernel.context import SYSTEM_DIRECTIVES

    assert "改名" in SYSTEM_DIRECTIVES
    assert "设置" in SYSTEM_DIRECTIVES


# ---------------------------------------------------------------- 历史折叠（FoldedSession）

SID = "ses_fold"


def _recall_turn(call_id, tool_name, output, *, user="上周三聊了什么"):
    """一轮 user → 回忆工具往返 → assistant 的事件序列（流序）。"""
    asked = new_event("message", SID, role="user", content=user, channel="web")
    call = new_event(
        "tool_call", SID, call_id=call_id, tool_name=tool_name,
        args={"query": "杭州"}, turn_ref=asked.event_id)
    result = new_event(
        "tool_result", SID, call_id=call_id, ok=True, result=output,
        turn_ref=asked.event_id)
    answer = new_event(
        "message", SID, role="assistant", content="好的", channel="web",
        model="fake-chat", turn_ref=asked.event_id)
    return [asked, call, result, answer]


def _replay(events):
    session = FoldedSession(SID)
    for event in events:
        session.apply(event)
    return session


def _tool_entries(session):
    return [message for message in session.messages if message.kind == "tool"]


@pytest.mark.parametrize("tool_name,output,head", [
    ("conversation_search", SEARCH_OUTPUT, SEARCH_HEAD),
    ("conversation_read", READ_OUTPUT, READ_HEAD),
], ids=["search", "read"])
def test_history_round_recall_result_folds_to_index_summary_at_the_turn_boundary(
    tool_name, output, head
):
    asked, call, result, answer = _recall_turn("call_1", tool_name, output)
    session = _replay([asked, call, result])

    entry = _tool_entries(session)[0]
    # 当轮（回复尚未落账）：往返原样保留，模型回传轮仍读得到全文
    assert entry.tool_result["result"] == output
    assert BODY in entry.content
    assert "folded_recall" not in entry.tool_result

    session.apply(answer)  # 回复落账 = 轮边界

    entry = _tool_entries(session)[0]
    assert entry.tool_result["folded_recall"] is True
    assert entry.tool_result["result"] == f"{head}\n{FOLD_NOTE}"
    assert BODY not in entry.content and FOLD_NOTE in entry.content
    assert entry.tool_result["ok"] is True and entry.tool_result["call_id"] == "call_1"
    # 配对台账与磁盘事件逐字不变（视图层折叠）
    assert session.tool_pairs["call_1"].result["result"] == output
    assert result.payload["result"] == output


def test_recall_fold_is_idempotent_and_deterministic_across_replays():
    first = _recall_turn("call_1", "conversation_search", SEARCH_OUTPUT)
    second = _recall_turn("call_2", "conversation_read", READ_OUTPUT, user="再读一下")
    session = _replay(first)

    session.apply(first[3])  # 回复被重复投递：event_id 去重
    for event in second:     # 后续轮边界再次触发折叠
        session.apply(event)
    session._fold_recall_exchanges()
    session._fold_recall_exchanges()

    entries = _tool_entries(session)
    assert [entry.tool_result["result"].count(FOLD_NOTE) for entry in entries] == [1, 1]
    assert [entry.tool_result["result"] for entry in entries] == [
        f"{SEARCH_HEAD}\n{FOLD_NOTE}", f"{READ_HEAD}\n{FOLD_NOTE}"]
    # 同一事件序列重放两次，序列化结果全等
    assert _replay(first + second).to_dict() == _replay(first + second).to_dict() == session.to_dict()


def test_outputs_without_a_separator_line_and_other_tools_stay_unfolded():
    unbound = "（对话原文检索未接入：当前无法查询历史对话原文；请基于当前对话回答，不要编造。）"
    cases = [
        ("conversation_search", unbound),
        ("conversation_read", f"摘要里出现 {SEPARATOR} 但不是单独一行\n正文"),
        ("web_search", SEARCH_OUTPUT),  # 非回忆工具：即便输出里恰好有分隔行也不折叠
    ]
    for index, (tool_name, output) in enumerate(cases):
        session = _replay(_recall_turn(f"call_{index}", tool_name, output))

        entry = _tool_entries(session)[0]
        assert entry.tool_result["result"] == output
        assert "folded_recall" not in entry.tool_result
        assert output in entry.content


def test_only_the_first_separator_line_cuts_and_surrounding_blanks_are_tolerated():
    output = f"摘要第一行\n摘要第二行（evt_x）\n{SEPARATOR}\n正文\n{SEPARATOR}\n用户自己写的分隔线之后"
    padded = f"摘要\n  {SEPARATOR}  \n正文"

    entry = _tool_entries(_replay(_recall_turn("call_1", "conversation_read", output)))[0]
    assert entry.tool_result["result"] == f"摘要第一行\n摘要第二行（evt_x）\n{FOLD_NOTE}"

    entry = _tool_entries(_replay(_recall_turn("call_2", "conversation_search", padded)))[0]
    assert entry.tool_result["result"] == f"摘要\n{FOLD_NOTE}"


# ---------------------------------------------------------------- 主对话轮：续跑、累计落账、折叠


class RecallServiceStub:
    """回忆服务替身：返回带索引摘要分隔行的固定输出，并记录调用。"""

    def __init__(self):
        self.calls = []

    def search(self, query, k=5, *, since=None, until=None, role=None,
               exclude_event_ids=None):
        self.calls.append(("search", query))
        return SEARCH_OUTPUT

    def read(self, event_id, direction="around", count=6, part=0):
        self.calls.append(("read", event_id, direction))
        return READ_OUTPUT

    def status(self):
        return {"messages": 1}


class RoundsLLM:
    """按脚本逐轮产出 chunk（脚本耗尽后重复最后一轮）。"""

    model = "fake-chat"

    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.calls = 0

    async def chat(self, _ctx):
        chunks = self.rounds[min(self.calls, len(self.rounds) - 1)]
        self.calls += 1
        for chunk in chunks:
            yield chunk


class RecordingBuilder:
    """记录每次组装时历史里各条目的渲染文本：断言当轮往返不折叠、历史轮往返已折叠。"""

    def __init__(self):
        self.builds = []

    def build(self, session, event, with_current=True):
        self.builds.append([entry.content for entry in session.messages])
        return SimpleNamespace(
            system="system", history=list(session.messages), injected=[], tools=[],
            current=event if with_current else None, current_parts=[],
        )


class ActualTools:
    """接力实际执行器替身：主对话不得经它执行任何工具。"""

    def render_schemas(self):
        return []

    def prepare_args(self, _name, args):
        return dict(args)

    async def execute(self, **_kwargs):
        raise AssertionError("主对话不得同步执行实际工具")


class NullRenderer:
    def render(self, _chunk):
        return None


def _delta(text):
    return SimpleNamespace(delta=text, call=None)


def _call(tool_name, call_id, args):
    return SimpleNamespace(
        delta="", call=SimpleNamespace(tool_name=tool_name, call_id=call_id, args=args))


@pytest.fixture
def recall_service(monkeypatch, isolated_builtin_runtime):
    service = RecallServiceStub()
    monkeypatch.setitem(recall_tools._RUNTIME, "service", service)
    return service


# 知识工具：每个工具的调用参数、落到后端的参数、替身输出里的标记
KNOWLEDGE_TOOL_ARGS = {
    "knowledge_search": {"query": "报销流程", "k": 3},
    "knowledge_read": {"doc_id": "doc_a", "seq": 2},
}
KNOWLEDGE_BACKEND_CALL = {
    "knowledge_search": ("search", "报销流程", 3, None),
    "knowledge_read": ("read", "doc_a", 2, "around", 3),
}
KNOWLEDGE_RESULT_MARK = {
    "knowledge_search": "SEARCH_RESULT_MARK",
    "knowledge_read": "READ_RESULT_MARK",
}


class KnowledgeBackendStub:
    """知识后端替身（storage.extension 槽位）：返回带标记的固定文本，并记录落到后端的参数。"""

    def __init__(self):
        self.calls = []

    def search(self, query, k, library_id):
        self.calls.append(("search", query, k, library_id))
        return ("命中 1 条：库=制度 位置=doc_a#2\n"
                f"{KNOWLEDGE_RESULT_MARK['knowledge_search']} 报销须在三十日内提交。")

    def read(self, doc_id, seq, direction, count):
        self.calls.append(("read", doc_id, seq, direction, count))
        return f"doc_a#1-3\n{KNOWLEDGE_RESULT_MARK['knowledge_read']} 附件需加盖部门章。"


@pytest.fixture
def knowledge_backend(monkeypatch, isolated_builtin_runtime):
    """槽位是模块级全局：先让 monkeypatch 记下原值（用例结束自动复原），再登记替身。"""
    stub = KnowledgeBackendStub()
    monkeypatch.setattr(extension_unit, "_ks_backend", extension_unit._ks_backend)
    monkeypatch.setattr(extension_unit, "_kread_backend", extension_unit._kread_backend)
    extension_unit.set_knowledge_search_backend(stub.search)
    extension_unit.set_knowledge_read_backend(stub.read)
    return stub


def _kernel(storage, llm, builder, main_module, renderer=None, **kernel_kwargs):
    """生产形态的主对话执行器（白名单取自 main）+ 替身 LLM/上下文。"""
    from src.kernel.kernel import Kernel

    dialogue_tools = tools_registry.ToolExecutor(
        storage, whitelist=main_module._dialogue_tool_whitelist())
    return Kernel(
        storage, asyncio.Queue(), llm, builder, renderer or NullRenderer(),
        tools=ActualTools(), dialogue_tools=dialogue_tools, **kernel_kwargs)


def test_dialogue_turn_continues_after_recall_tools_and_persists_all_round_text(
    recall_service, main_module
):
    async def scenario():
        storage = MemoryStorage()
        llm = RoundsLLM([
            [_delta("我先翻一下记录。"),
             _call("conversation_search", "call_s1", {"query": "上周三"})],
            [_delta("找到一条，再读上下文。"),
             _call("conversation_read", "call_r1", {"event_id": "evt_hit"})],
            [_delta("上周三你说想去杭州。")],
            [_delta("不客气。")],  # 第二个用户轮
        ])
        builder = RecordingBuilder()
        kernel = _kernel(storage, llm, builder, main_module)
        first = new_event(
            "message", "ses_recall", role="user", content="上周三我们聊了什么", channel="web")
        chunks = [chunk async for chunk in kernel._handle_message_body(first)]
        first_turn_builds = len(builder.builds)
        second = new_event("message", "ses_recall", role="user", content="谢谢", channel="web")
        async for _chunk in kernel._handle_message_body(second):
            pass
        return storage, llm, builder, kernel, chunks, first_turn_builds

    storage, llm, builder, kernel, chunks, first_turn_builds = asyncio.run(scenario())

    expected = "我先翻一下记录。找到一条，再读上下文。上周三你说想去杭州。"
    assert llm.calls == 4  # 第一轮三次模型调用（两次回忆后续跑）+ 第二轮一次
    assert recall_service.calls == [("search", "上周三"), ("read", "evt_hit", "around")]
    # 用户看到的 = 事件流里的 assistant 正文：各轮已展示文本无分隔拼接
    assert "".join(chunk.delta for chunk in chunks if getattr(chunk, "delta", None)) == expected
    assert [event.type for event in storage.events] == [
        "tool_call", "tool_result", "tool_call", "tool_result", "message", "message"]
    assert storage.events[4].payload["content"] == expected
    assert "system_notice" not in storage.events[4].payload
    # 当轮往返不折叠：回传轮的影子历史仍带回忆全文
    assert BODY in "\n".join(builder.builds[1]) and BODY in "\n".join(builder.builds[2])
    # 历史轮往返折叠：下一轮组装时只剩索引摘要 + 再读提示
    history = "\n".join(builder.builds[first_turn_builds])
    assert BODY not in history
    assert FOLD_NOTE in history and "evt_hit" in history
    # 磁盘事件与配对台账逐字保留全文
    assert [event.payload["result"] for event in storage.events
            if event.type == "tool_result"] == [SEARCH_OUTPUT, READ_OUTPUT]
    assert kernel._folded["ses_recall"].tool_pairs["call_s1"].result["result"] == SEARCH_OUTPUT


# ---------------------------------------------------------------- 知识工具：对话轮与交付轮同样续跑
# 知识工具（knowledge_search / knowledge_read）和回忆工具一样是主对话直调的只读工具：结果必须回传
# 同一个模型继续生成。runner 的「继续」集合漏掉它们时，工具一执行本轮就收尾（用户没有得到回答）。

KNOWLEDGE_ROUNDS = pytest.mark.parametrize(
    "tool_names",
    [["knowledge_search"], ["knowledge_read"], ["knowledge_search", "knowledge_read"]],
    ids=["search", "read", "search-then-read"],
)


def _knowledge_rounds(tool_names, closing_round):
    """每次知识调用一轮（先说一句，再发起调用），最后一轮收尾。"""
    rounds = [
        [_delta(f"第{index}步。"),
         _call(name, f"call_k{index}", dict(KNOWLEDGE_TOOL_ARGS[name]))]
        for index, name in enumerate(tool_names, 1)
    ]
    return rounds + [closing_round]


def _assert_knowledge_results_reached_the_model(builder, tool_names):
    # 第 n+1 次组装（回传轮）的影子历史里，已经带着前 n 次知识调用的返回文本
    for count, built in enumerate(builder.builds[1:], 1):
        history = "\n".join(built)
        assert all(KNOWLEDGE_RESULT_MARK[name] in history for name in tool_names[:count])


@KNOWLEDGE_ROUNDS
def test_dialogue_turn_continues_after_knowledge_tools_and_persists_all_round_text(
    knowledge_backend, main_module, tool_names
):
    async def scenario():
        storage = MemoryStorage()
        llm = RoundsLLM(_knowledge_rounds(tool_names, [_delta("报销须三十日内提交。")]))
        builder = RecordingBuilder()
        kernel = _kernel(storage, llm, builder, main_module)
        event = new_event(
            "message", "ses_know", role="user", content="报销怎么走", channel="web")
        chunks = [chunk async for chunk in kernel._handle_message_body(event)]
        return storage, llm, builder, chunks

    storage, llm, builder, chunks = asyncio.run(scenario())

    expected = "".join(f"第{n}步。" for n in range(1, len(tool_names) + 1)) + "报销须三十日内提交。"
    assert llm.calls == len(tool_names) + 1  # 每次知识调用后回传同一个模型续跑，再收尾
    assert knowledge_backend.calls == [KNOWLEDGE_BACKEND_CALL[name] for name in tool_names]
    assert "".join(chunk.delta for chunk in chunks if getattr(chunk, "delta", None)) == expected
    assert [event.type for event in storage.events] == (
        ["tool_call", "tool_result"] * len(tool_names) + ["message"])
    assert storage.events[-1].payload["content"] == expected
    assert "system_notice" not in storage.events[-1].payload
    _assert_knowledge_results_reached_the_model(builder, tool_names)


@KNOWLEDGE_ROUNDS
def test_delivery_turn_continues_after_knowledge_tools_and_accumulates_round_text(
    knowledge_backend, main_module, monkeypatch, tool_names
):
    async def scenario():
        from src.kernel.background_tasks import BackgroundTaskService, InMemoryTaskStore

        storage = MemoryStorage()
        service = BackgroundTaskService(InMemoryTaskStore(), storage)
        record = await service.create(
            session_id="ses_relay", instruction="查报销", user_original="帮我查报销流程")
        await service.transition(record.task_id, "running")
        await service.transition(
            record.task_id, "succeeded", result="查到的原始结果", progress="已完成")
        assert service.claim_delivery(record.task_id) is True
        monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
        llm = RoundsLLM(_knowledge_rounds(tool_names, [
            _delta("资料核对完了。"),
            _call("resolve_delivery", "call_resolve", {
                "task_id": record.task_id, "decision": "present", "reason": ""})]))
        builder = RecordingBuilder()
        kernel = _kernel(storage, llm, builder, main_module)
        kernel.task_service = service
        reply = await kernel.deliver_background_task(service.get(record.task_id))
        return service, record, llm, builder, reply

    service, record, llm, builder, reply = asyncio.run(scenario())

    # 知识结果回传同一个模型续跑，最后由 resolve_delivery 收口；resolve_delivery 没有被漏掉
    assert llm.calls == len(tool_names) + 1
    assert knowledge_backend.calls == [KNOWLEDGE_BACKEND_CALL[name] for name in tool_names]
    assert reply.payload["content"] == (
        "".join(f"第{n}步。" for n in range(1, len(tool_names) + 1)) + "资料核对完了。")
    assert reply.payload["task_ref"] == record.task_id
    assert service.get(record.task_id).delivery_state == "delivered"
    _assert_knowledge_results_reached_the_model(builder, tool_names)


# ---------------------------------------------------------------- 交付轮：工具结果回传同一个模型
# 上面的交付用例用的 RoundsLLM 不看 ctx，所以交付轮「结果没回传」的缺陷（后续每一轮的上下文
# 都和首轮相同）没被发现。下面的用例用真实 ContextBuilder + translate，替身模型只在看得见
# 工具结果时才收口，看不见就重复调用——和真实模型在结果没回传时的表现一致。

LEDGER_MARK = "LEDGER_SAVED_MARK"


class LedgerStub:
    """账本服务替身：记录每次写入。"""

    def __init__(self):
        self.rows = []

    def list_categories(self, rtype=None):
        return [{"id": "c1", "parent_id": "p", "name": "x"}]

    def create_transaction(self, body):
        self.rows.append(dict(body))
        return {"id": f"tx_{len(self.rows)}", "saved": True, "marker": LEDGER_MARK}


def _tool_messages(messages, marker):
    return [m for m in messages
            if m.get("role") == "tool" and marker in str(m.get("content"))]


class ReactiveLLM:
    """看得见带 marker 的工具结果才收口（输出 finish）；看不见就再发起同一次工具调用。"""

    model = "fake-chat"

    def __init__(self, marker, first_call, finish):
        self.marker = marker
        self.first_call = first_call
        self.finish = finish
        self.seen = []  # 每次模型调用所见的 translate(ctx)

    async def chat(self, ctx):
        messages = translate(ctx)
        self.seen.append(messages)
        if _tool_messages(messages, self.marker):
            for chunk in self.finish:
                yield chunk
            return
        tool_name, args = self.first_call
        yield _delta("我先查一下。")
        yield _call(tool_name, f"call_t{len(self.seen)}", dict(args))


def _resolve(task_id):
    return _call("resolve_delivery", "call_resolve", {
        "task_id": task_id, "decision": "present", "reason": ""})


async def _run_delivery(main_module, monkeypatch, make_llm, *, prepare=None, **kernel_kwargs):
    """生产形态的交付轮：真实 Kernel、ContextBuilder、translate 与主对话执行器，服务是替身。

    prepare(kernel) 在交付前调用（预置会话历史、替换刷新钩子等）；其余关键字参数交给 Kernel
    构造（renderer、guard 等）。"""
    from src.kernel.background_tasks import BackgroundTaskService, InMemoryTaskStore

    storage = MemoryStorage()
    service = BackgroundTaskService(InMemoryTaskStore(), storage)
    record = await service.create(
        session_id="ses_relay", instruction="查版本", user_original="帮我查版本")
    await service.transition(record.task_id, "running")
    await service.transition(
        record.task_id, "succeeded", result="查到的原始结果", progress="已完成")
    assert service.claim_delivery(record.task_id) is True
    monkeypatch.setitem(builtin._RUNTIME, "task_service", service)
    llm = make_llm(record.task_id)
    kernel = _kernel(
        storage, llm, ContextBuilder("灵魂"), main_module, **kernel_kwargs)
    kernel.task_service = service
    if prepare is not None:
        prepare(kernel)
    reply = await kernel.deliver_background_task(service.get(record.task_id))
    return storage, service, record, llm, reply


def test_delivery_turn_feeds_the_recall_result_back_to_the_same_model(
    recall_service, main_module, monkeypatch
):
    def make_llm(task_id):
        return ReactiveLLM(
            BODY, ("conversation_search", {"query": "版本"}),
            [_delta("查完了，差异是接口调整。"), _resolve(task_id)])

    storage, service, record, llm, reply = asyncio.run(
        _run_delivery(main_module, monkeypatch, make_llm))

    # 第二次模型调用看得到第一次检索的结果并收口：检索只执行一次，不重复到上限
    assert len(llm.seen) == 2
    assert recall_service.calls == [("search", "版本")]
    first, second = llm.seen
    assert not [m for m in first if m.get("role") == "tool"]
    assert not [m for m in second if m.get("role") == "user"]  # 交付轮没有用户问题：不会凭空冒出一条
    results = _tool_messages(second, BODY)
    assert len(results) == 1
    # 协议序列完整：assistant(tool_calls) 与 tool 消息按 call_id 配对
    calls = [call for m in second if m.get("role") == "assistant"
             for call in m.get("tool_calls") or []]
    assert [(call["function"]["name"], call["id"]) for call in calls] == [
        ("conversation_search", results[0]["tool_call_id"])]
    # 待交付的任务结果在每一轮的上下文里都在
    assert all(any("查到的原始结果" in str(m.get("content")) for m in messages)
               for messages in llm.seen)
    # 收口：交付完成；正文是各轮已展示文本的拼接，没有兜底
    assert service.get(record.task_id).delivery_state == "delivered"
    assert reply.payload["content"] == "我先查一下。查完了，差异是接口调整。"
    assert "system_notice" not in reply.payload
    # 落盘的工具事件逐字保留 task_ref（影子里去掉 task_ref 的只是副本）
    tool_events = [e for e in storage.events if e.type in ("tool_call", "tool_result")]
    assert [e.type for e in tool_events] == ["tool_call", "tool_result"] * 2
    assert {e.payload.get("task_ref") for e in tool_events} == {record.task_id}


def test_delivery_turn_write_tool_runs_exactly_once_and_the_model_sees_its_result(
    main_module, monkeypatch, isolated_builtin_runtime
):
    ledger = LedgerStub()
    monkeypatch.setitem(accounting_tools._RUNTIME, "service", ledger)
    args = {"type": "EXPENSE", "amount": "25.80", "category_id": "c1",
            "date": "2026-12-13", "note": "午饭"}

    def make_llm(task_id):
        return ReactiveLLM(
            LEDGER_MARK, ("accounting_add_transaction", args),
            [_delta("已记下。"), _resolve(task_id)])

    storage, service, record, llm, reply = asyncio.run(
        _run_delivery(main_module, monkeypatch, make_llm))

    # 结果回传后模型收口：账本只写一次（结果看不见时会写满 8 次，没有幂等键）
    assert [row["amount"] for row in ledger.rows] == ["25.80"]
    assert len(llm.seen) == 2
    assert len(_tool_messages(llm.seen[1], LEDGER_MARK)) == 1
    assert service.get(record.task_id).delivery_state == "delivered"
    assert reply.payload["content"] == "我先查一下。已记下。"
    assert "system_notice" not in reply.payload


class RecordingRenderer:
    """渠道渲染替身：记录所有交付到渠道的文本增量。"""

    def __init__(self):
        self.deltas = []

    def render(self, chunk):
        delta = getattr(chunk, "delta", None)
        if delta:
            self.deltas.append(delta)


class EndlessRecallLLM:
    """只发起回忆工具调用、从不给文本：必然撞上同轮工具调用上限。"""

    model = "fake-chat"

    def __init__(self):
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        yield _call("conversation_search", f"call_l{self.calls}", {"query": "x"})


def test_capped_delivery_turn_without_text_ends_silently_and_the_delivery_stays_pending(
    recall_service, main_module, monkeypatch
):
    from src.kernel.agent_runner import MAX_TOOL_CALLS_PER_TURN

    renderer = RecordingRenderer()

    storage, service, record, llm, reply = asyncio.run(_run_delivery(
        main_module, monkeypatch, lambda _task_id: EndlessRecallLLM(), renderer=renderer))

    # 撞上同轮上限：上限内的回忆都执行了，收尾轮仍然要工具
    assert len(recall_service.calls) == MAX_TOOL_CALLS_PER_TURN
    assert llm.calls == MAX_TOOL_CALLS_PER_TURN + 1
    # 交付轮没有用户在等回答：不落「已达上限」系统提示，渠道也没有收到任何文本
    assert reply is None
    assert not [e for e in storage.events
                if e.type == "message" and e.payload.get("role") == "assistant"]
    assert renderer.deltas == []
    # 任务没有被决策：回到待交付，之后仍可再交付
    assert service.get(record.task_id).delivery_state == "pending"


def test_capped_dialogue_turn_without_text_still_persists_the_fallback_notice(
    recall_service, main_module
):
    from src.kernel.agent_runner import MAX_TOOL_CALLS_PER_TURN, tool_cap_fallback_text

    async def scenario():
        storage = MemoryStorage()
        kernel = _kernel(storage, EndlessRecallLLM(), RecordingBuilder(), main_module)
        event = new_event(
            "message", "ses_capped", role="user", content="回忆一下", channel="web")
        async for _chunk in kernel._handle_message_body(event):
            pass
        return storage

    storage = asyncio.run(scenario())

    # 对话轮有用户在等：兜底提示照旧落账，并带系统文案标记（对话原文库据此不收录）
    replies = [e for e in storage.events if e.type == "message"]
    assert [e.payload["role"] for e in replies] == ["assistant"]
    assert replies[0].payload["content"] == tool_cap_fallback_text(MAX_TOOL_CALLS_PER_TURN)
    assert replies[0].payload["system_notice"] == "tool_cap_fallback"


# ---------------------------------------------------------------- 后一轮失败：已展示文本不丢
# 前一轮已向用户展示文本、后一轮零产出失败且重试耗尽时：已展示文本
# 先按未完成回复落账，execution_failed 错误提示紧随其后。两条都折入折叠态（实时折叠 = 事件流重放），
# 下一轮的提示词里两条都在；对话轮终态仍是 failed/provider_failed，交付轮的任务回到待交付。


class ScriptedLLM:
    """按调用次序逐项产出（脚本耗尽后重复最后一项）：异常实例 = 该次调用零产出失败，其余项
    是 chunk 列表。记录每次调用收到的 translate(ctx)，用来断言下一轮的提示词。"""

    model = "fake-chat"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.seen = []

    async def chat(self, ctx):
        self.seen.append(translate(ctx))
        item = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        for chunk in item:
            yield chunk


SHOWN_THEN_TOOL = [
    _delta("我去翻记录。"), _call("conversation_search", "call_s1", {"query": "杭州"})]


def _message_entries(session):
    return [(m.event_id, m.role, m.content, m.incomplete)
            for m in session.messages if m.kind == "message"]


def test_dialogue_turn_failing_after_shown_text_persists_the_incomplete_reply_then_the_notice(
    recall_service, main_module, data_root
):
    sid = "ses_later_fail"

    async def scenario():
        writer = MemoryEventStore(data_root)
        llm = ScriptedLLM([
            SHOWN_THEN_TOOL,
            RuntimeError("断流"),  # 第二轮：首次尝试与重试都零产出失败
            RuntimeError("断流"),
            [_delta("好的，直接回答。")],  # 下一个用户轮
        ])
        kernel = _kernel(writer, llm, ContextBuilder("灵魂"), main_module)
        states, hooked = [], []
        kernel.register_run_state_hook(
            lambda _sid, _turn, state, _execution=None: states.append(state))
        kernel.register_post_reply_hook(lambda _sid, text, ref: hooked.append((text, ref)))
        first = new_event(
            "message", sid, role="user", content="上周三我们聊了什么", channel="web")
        await writer.append(first)
        chunks = [chunk async for chunk in kernel.handle_message(first)]
        after_first = (llm.calls, kernel._round_anchors.get(sid), list(hooked))
        second = new_event("message", sid, role="user", content="那你直接说吧", channel="web")
        await writer.append(second)
        async for _chunk in kernel.handle_message(second):
            pass
        restarted = _kernel(
            MemoryEventStore(data_root), ScriptedLLM([[]]), ContextBuilder("灵魂"), main_module)
        await restarted.recover()  # 重启：快照缺席，全量重放
        return kernel, first, chunks, states, hooked, llm, after_first, restarted

    kernel, first, chunks, states, hooked, llm, after_first, restarted = asyncio.run(scenario())
    first_turn_calls, anchor, hooked_after_first = after_first

    # 用户看到的文本只有第一轮那句；第二轮用满两次尝试后失败
    assert "".join(c.delta for c in chunks if getattr(c, "delta", None)) == "我去翻记录。"
    assert first_turn_calls == 3
    turn = [e for e in iter_events(data_root) if e.payload.get("turn_ref") == first.event_id]
    assert [e.type for e in turn] == [
        "turn_execution", "tool_call", "tool_result", "message", "message", "turn_execution"]
    partial, notice, terminal = turn[3], turn[4], turn[5]
    # 同一次执行：started 事实、未完成回复、错误提示与终态共用一个 execution_ref，轮锚点是用户消息。
    # 崩溃恢复靠回复上的 execution_ref 认出这一轮已经有回复（见下面的崩溃窗口用例）。
    refs = {e.payload.get("execution_ref") for e in (turn[0], partial, notice, terminal)}
    assert len(refs) == 1 and None not in refs
    assert partial.payload["turn_ref"] == first.event_id
    assert partial.payload["content"] == "我去翻记录。"
    assert partial.payload["incomplete"] is True
    assert "system_notice" not in partial.payload and "execution_failed" not in partial.payload
    assert notice.payload["execution_failed"] is True and "incomplete" not in notice.payload
    # GET /history 的消息视图
    assert message_view(partial)["incomplete"] is True
    assert "execution_failed" not in message_view(partial)
    assert message_view(notice)["execution_failed"] is True
    assert "incomplete" not in message_view(notice)
    # 对话原文库：收录未完成回复，不收录错误提示
    assert visible_text(partial) == "我去翻记录。" and visible_text(notice) is None
    # 终态：failed/provider_failed，证据与回执锚点仍是错误提示；后置钩子只跟完成的轮
    assert (terminal.payload["state"], terminal.payload["reason"]) == ("failed", "provider_failed")
    assert terminal.payload["evidence_event_ids"] == [notice.event_id]
    assert states == ["failed", "completed"]
    assert anchor == notice.event_id
    assert hooked_after_first == [] and [text for text, _ref in hooked] == ["好的，直接回答。"]
    # 折叠态：实时折叠与事件流重放逐字段全等（两条回复按流序都在）
    session = kernel._folded[sid]
    assert session.to_dict() == FoldedSession.rebuild(data_root, sid).to_dict()
    assert session.to_dict() == restarted._folded[sid].to_dict()  # 启动恢复的重放口径也一致
    assert [(role, incomplete) for _id, role, _text, incomplete in _message_entries(session)][:3] == [
        ("user", False), ("assistant", True), ("assistant", False)]
    # 下一轮的提示词：带标记的未完成回复，再是错误提示，最后是新问题
    tail = [(m["role"], m["content"]) for m in llm.seen[first_turn_calls]
            if m["role"] != "system"][-3:]
    assert tail[0][0] == "assistant" and tail[0][1].startswith("【回复未完成")
    assert tail[0][1].endswith("我去翻记录。")
    assert tail[1] == ("assistant", notice.payload["content"])
    assert tail[2] == ("user", "那你直接说吧")


def test_delivery_turn_failing_after_shown_text_persists_the_incomplete_reply_then_the_notice(
    recall_service, main_module, monkeypatch
):
    holder = []

    storage, service, record, llm, reply = asyncio.run(_run_delivery(
        main_module, monkeypatch,
        lambda _task_id: ScriptedLLM([SHOWN_THEN_TOOL, RuntimeError("断流")]),
        prepare=holder.append))
    kernel = holder[0]

    assert llm.calls == 3  # 首轮 + 第二轮的两次尝试
    persisted = [e for e in storage.events if e.type != "background_task"]
    assert [e.type for e in persisted] == ["tool_call", "tool_result", "message", "message"]
    partial, notice = persisted[2], persisted[3]
    assert reply is notice  # 交付轮的返回值与本轮锚点都是错误提示
    assert partial.payload["content"] == "我去翻记录。"
    assert partial.payload["incomplete"] is True
    assert partial.payload["task_ref"] == record.task_id  # 与交付回复同形，带任务引用
    assert "system_notice" not in partial.payload and "execution_failed" not in partial.payload
    assert notice.payload["execution_failed"] is True
    assert "task_ref" not in notice.payload and "incomplete" not in notice.payload
    # 交付没有完成：没有 present 决策，任务回到待交付（事件流对账同样不算已交付）
    assert service.get(record.task_id).delivery_state == "pending"
    assert kernel.background_task_delivered(record.task_id) is False
    assert kernel._round_anchors["ses_relay"] == notice.event_id
    # 折叠态：两条回复按流序入会话，与事件流重放一致
    replayed = FoldedSession("ses_relay")
    for event in persisted:
        if event.type == "message":
            replayed.apply(event)
    expected = [
        (partial.event_id, "assistant", "我去翻记录。", True),
        (notice.event_id, "assistant", notice.payload["content"], False),
    ]
    assert _message_entries(kernel._folded["ses_relay"]) == _message_entries(replayed) == expected


def test_a_crash_between_the_incomplete_reply_and_the_notice_closes_the_turn_without_a_retry(
    recall_service, main_module, data_root, tmp_path
):
    """崩溃落在两次落账之间：未完成回复已落盘，错误提示与终态事实还没落。重启恢复按最后一条回复
    把这一轮收口为 failed/stream_interrupted（证据是这条未完成回复），不重新入队、不重新生成。
    恢复靠回复上的 execution_ref 认出这一轮已有回复：要用真实 runner 落的未完成回复来验，
    手搓事件的恢复用例看不出它漏带这个字段。"""

    async def scenario():
        writer = MemoryEventStore(data_root)
        llm = ScriptedLLM([SHOWN_THEN_TOOL, RuntimeError("断流"), RuntimeError("断流")])
        kernel = _kernel(writer, llm, ContextBuilder("灵魂"), main_module)
        first = new_event(
            "message", "ses_later_crash", role="user", content="上周三我们聊了什么", channel="web")
        await writer.append(first)
        async for _chunk in kernel.handle_message(first):
            pass
        # 崩溃现场：去掉错误提示和 started 之后的终态事实，其余照原样写进另一个数据根
        surviving = [
            e for e in iter_events(data_root)
            if not (e.type == "message" and e.payload.get("execution_failed"))
            and not (e.type == "turn_execution" and e.payload["state"] != "started")]
        crashed_root = tmp_path / "crashed"
        crashed_root.mkdir()
        crashed = MemoryEventStore(crashed_root)
        for event in surviving:
            await crashed.append(event)
        restarted = _kernel(
            MemoryEventStore(crashed_root), ScriptedLLM([[_delta("不应作答")]]),
            ContextBuilder("灵魂"), main_module)
        await restarted.recover()
        return surviving, crashed_root, restarted

    surviving, crashed_root, restarted = asyncio.run(scenario())

    partial = next(e for e in surviving if e.type == "message" and e.payload.get("incomplete"))
    facts = [e for e in iter_events(crashed_root) if e.type == "turn_execution"]
    assert restarted._queue.qsize() == 0  # 没有按悬空对话重新入队
    assert [e.payload["state"] for e in facts] == ["started", "failed"]
    assert facts[-1].payload["reason"] == "stream_interrupted"
    assert facts[-1].payload["evidence_event_ids"] == [partial.event_id]


class StopDuringPartialAppend(MemoryEventStore):
    """落未完成回复的那一刻（append 返回之前）发起停止请求，记录 kernel.cancel 的返回值。"""

    kernel = None

    def __init__(self, root):
        super().__init__(root)
        self.cancel_results = []

    async def append(self, event):
        if self.kernel is not None and event.type == "message" and event.payload.get("incomplete"):
            self.cancel_results.append(self.kernel.cancel(event.session_id))
        return await super().append(event)


def test_a_stop_request_during_the_incomplete_reply_append_is_refused(
    recall_service, main_module, data_root
):
    """收口（先落未完成回复，再落错误提示）一开始就不再接受停止：finalizing 在两次落账之前置位。
    落未完成回复的那一刻到达的停止请求被拒绝（None），这一轮不会既「已取消」又落一条错误提示，
    终态仍是 failed/provider_failed。"""

    async def scenario():
        writer = StopDuringPartialAppend(data_root)
        llm = ScriptedLLM([SHOWN_THEN_TOOL, RuntimeError("断流"), RuntimeError("断流")])
        kernel = _kernel(writer, llm, ContextBuilder("灵魂"), main_module)
        writer.kernel = kernel
        states = []
        kernel.register_run_state_hook(
            lambda _sid, _turn, state, _execution=None: states.append(state))
        first = new_event(
            "message", "ses_later_stop", role="user", content="上周三我们聊了什么", channel="web")
        await writer.append(first)
        async for _chunk in kernel.handle_message(first):
            pass
        return writer, states

    writer, states = asyncio.run(scenario())

    terminal = [e for e in iter_events(data_root) if e.type == "turn_execution"][-1]
    assert writer.cancel_results == [None]  # 恰好一次，被拒绝：这一轮已经在收口
    assert states == ["failed"]
    assert (terminal.payload["state"], terminal.payload["reason"]) == ("failed", "provider_failed")


class FlagGuard:
    """注入检测替身：把每个工具结果都判为 flag。"""

    def scan(self, _text):
        return "flag"


def _recall_then_resolve(task_id):
    return ReactiveLLM(
        BODY, ("conversation_search", {"query": "版本"}),
        [_delta("好。"), _resolve(task_id)])


def test_delivery_turn_guard_flagged_copy_reaches_the_model_but_not_the_disk(
    recall_service, main_module, monkeypatch
):
    from src.kernel.kernel import _TOOL_RESULT_WARNING

    storage, service, record, llm, reply = asyncio.run(_run_delivery(
        main_module, monkeypatch, _recall_then_resolve, guard=FlagGuard()))

    # 注入检测点②：回传视图里的工具结果头部带警告行，原文仍在其后；检索只执行一次
    assert len(llm.seen) == 2 and recall_service.calls == [("search", "版本")]
    results = _tool_messages(llm.seen[1], BODY)
    assert [m["content"] for m in results] == [_TOOL_RESULT_WARNING + SEARCH_OUTPUT]
    # 落盘的 tool_result 不带警告行，仍带 task_ref
    persisted = [e for e in storage.events if e.type == "tool_result"]
    assert all(_TOOL_RESULT_WARNING not in e.payload["result"] for e in persisted)
    assert [e.payload["result"] for e in persisted
            if BODY in e.payload["result"]] == [SEARCH_OUTPUT]
    assert {e.payload.get("task_ref") for e in persisted} == {record.task_id}
    assert service.get(record.task_id).delivery_state == "delivered"


def test_delivery_shadow_inherits_history_and_the_summary_once_and_hides_the_open_round(
    recall_service, main_module, monkeypatch
):
    sid = "ses_relay"  # _run_delivery 建的任务所属会话
    dangling = new_event("message", sid, role="user", content="悬空未决问题", channel="web")

    def prepare(kernel):
        session = kernel._folded.setdefault(sid, FoldedSession(sid))
        for index in range(2):
            session.apply(new_event(
                "message", sid, role="user", content=f"旧问题{index}", channel="web"))
            session.apply(new_event(
                "message", sid, role="assistant", content=f"旧回答{index}",
                channel="web", model="fake-chat"))
        session.apply(new_event(
            "context_compressed", sid, kept_until="2000-01-01T00:00:00+08:00",
            summary_ref="SUMMARY_MARK"))
        session.apply(dangling)  # 未决轮：折叠态保留，ctx 历史视图剔除
        kernel._open_round_events.add(dangling.event_id)

    _storage, _service, _record, llm, _reply = asyncio.run(_run_delivery(
        main_module, monkeypatch, _recall_then_resolve, prepare=prepare))

    assert len(llm.seen) == 2
    for messages in llm.seen:  # 首轮（历史视图）与回传轮（影子）看到的历史一致
        texts = [str(m.get("content")) for m in messages]
        assert sum("SUMMARY_MARK" in text for text in texts) == 1  # 压缩摘要恰好一次
        assert sum("旧问题0" in text for text in texts) == 1
        assert sum("旧回答1" in text for text in texts) == 1
        assert sum("悬空未决问题" in text for text in texts) == 0  # 未决轮条目每一轮都不可见


# ---------------------------------------------------------------- 主对话轮：待办视图刷新与问题钉住


class LargeRecallStub:
    """每次返回约 5900 字的回忆输出（接近 6000 字的单次上限），正文首尾带编号标记。"""

    def __init__(self):
        self.count = 0

    def _output(self):
        self.count += 1
        head = f"读取范围 evt_{self.count}\n{SEPARATOR}\n[evt_{self.count}] 2026-12-02 AI\n"
        body = f"START_{self.count} " + "字" * (5900 - len(head) - 30) + f" END_{self.count}"
        return head + body

    def search(self, query, k=5, *, since=None, until=None, role=None,
               exclude_event_ids=None):
        return self._output()

    def read(self, event_id, direction="around", count=6, part=0):
        return self._output()

    def status(self):
        return {}


def test_in_flight_question_stays_in_context_across_many_large_recall_results(
    main_module, monkeypatch, isolated_builtin_runtime
):
    monkeypatch.setitem(recall_tools._RUNTIME, "service", LargeRecallStub())
    question = "那次我们为什么决定改用方案B？"
    rounds = 6

    class ManyRecallsLLM:
        model = "fake-chat"

        def __init__(self):
            self.seen = []

        async def chat(self, ctx):
            self.seen.append(translate(ctx))
            if len(self.seen) <= rounds:
                yield _call("conversation_read", f"call_r{len(self.seen)}", {"event_id": "evt_x"})
            else:
                yield _delta("最终回答。")

    async def scenario():
        storage, llm = MemoryStorage(), ManyRecallsLLM()
        kernel = _kernel(storage, llm, ContextBuilder("灵魂"), main_module)
        event = new_event("message", "ses_big", role="user", content=question, channel="web")
        async for _chunk in kernel._handle_message_body(event):
            pass
        return storage, llm

    storage, llm = asyncio.run(scenario())

    assert len(llm.seen) == rounds + 1
    for messages in llm.seen:  # 每次模型调用都还看得到正在回答的问题，且是 user 角色
        assert [m["content"] for m in messages if m["role"] == "user"] == [question]
    for number, messages in enumerate(llm.seen[1:], start=1):
        tool_messages = [m for m in messages if m["role"] == "tool"]
        assert len(tool_messages) == number  # 往返一条没丢
        assert f"END_{number}" in tool_messages[-1]["content"]  # 刚拿到的结果整条在场
    # 窗口放不下时，较早的回忆结果在回传视图里退成索引摘要，而不是把问题挤掉
    last = [m for m in llm.seen[-1] if m["role"] == "tool"]
    assert [FOLD_NOTE in m["content"] for m in last] == [True] * 4 + [False] * 2
    # 落盘事件逐字保留全文（折叠只发生在回传视图的副本里）
    persisted = [e.payload["result"] for e in storage.events if e.type == "tool_result"]
    assert len(persisted) == rounds
    assert all(FOLD_NOTE not in text and f"END_{n}" in text
               for n, text in enumerate(persisted, start=1))


# ---------------------------------------------------------------- 时钟后台同步


def _clock(recall_sync=None):
    from src.adapters.clock import Clock

    # 12:00 不在夜间/周报判定窗；intention_view 缺席 = 提醒驱动零动作。
    # 原文索引同步是独立驱动，本组用例只关心它的 tick 行为。
    return Clock(
        SimpleNamespace(root="/nonexistent/recall-clock"), asyncio.Queue(), None,
        now=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=SHANGHAI), recall_sync=recall_sync)


def test_clock_runs_recall_sync_in_a_worker_thread_without_blocking_the_heartbeat():
    async def scenario():
        started, release = threading.Event(), threading.Event()
        seen = []

        def sync():
            seen.append(threading.get_ident())
            started.set()
            release.wait(5)
            return {"processed_messages": 0}

        clock = _clock(sync)
        try:
            await asyncio.wait_for(clock.tick(), timeout=2)  # 心跳不等同步完成
            assert await asyncio.to_thread(started.wait, 2)
            still_running = not clock._recall.task.done()
        finally:
            release.set()
        await clock._recall.task
        return seen, still_running

    seen, still_running = asyncio.run(scenario())

    assert still_running is True
    assert seen and seen[0] != threading.get_ident()  # 同步在工作线程，不占事件循环


def test_clock_does_not_reenter_recall_sync_while_the_previous_run_is_unfinished():
    async def scenario():
        started, release = threading.Event(), threading.Event()
        calls = []

        def sync():
            calls.append(1)
            started.set()
            release.wait(5)
            return {}

        clock = _clock(sync)
        try:
            await clock.tick()
            assert await asyncio.to_thread(started.wait, 2)
            await clock.tick()
            await clock.tick()
            during = len(calls)
        finally:
            release.set()
        await clock._recall.task
        await clock.tick()
        await clock._recall.task
        return during, len(calls)

    during, total = asyncio.run(scenario())

    assert during == 1  # 上一次未完成：后续滴答跳过，不重入不堆积
    assert total == 2   # 完成后下一滴答照常再起


def test_clock_recall_sync_failure_is_only_logged_and_retried_on_the_next_tick():
    async def scenario():
        calls = []

        def sync():
            calls.append(1)
            raise RuntimeError("pg down")

        clock = _clock(sync)
        await clock.tick()
        await clock._recall.task
        handled = clock._recall.task.exception() is None  # 异常在任务内消化，不外溢
        await clock.tick()  # 心跳存活，下一滴答重试
        await clock._recall.task
        return handled, len(calls)

    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        handled, total = asyncio.run(scenario())
    finally:
        logger.remove(sink)

    assert handled is True and total == 2
    assert any("对话原文索引同步失败" in message for message in messages)


def test_clock_without_recall_sync_does_nothing_until_the_assembly_root_injects_one():
    async def scenario():
        threads = []

        async def sync():
            threads.append(threading.get_ident())
            return {}

        clock = _clock(None)
        await clock.tick()
        untouched = clock._recall.task is None
        clock.recall_sync = sync  # Clock 由 assembly 构造，装配根在构造后注入
        await clock.tick()
        await clock._recall.task
        return untouched, threads

    untouched, threads = asyncio.run(scenario())

    assert untouched is True
    assert threads == [threading.get_ident()]  # 协程形态直接在事件循环里执行


def test_heartbeat_sync_only_tries_the_index_lock_once_and_hands_back_the_report(main_module):
    calls = []

    def sync(**kwargs):
        calls.append(kwargs)
        return {"skipped": "busy"}

    heartbeat = main_module._recall_heartbeat_sync(SimpleNamespace(sync=sync))

    # 锁被另一个进程占着（例如正在重建）时直接跳过，不让工作线程在 PG advisory lock 上长等
    assert heartbeat() == {"skipped": "busy"}
    assert calls == [{"blocking": False}]


# ---------------------------------------------------------------- /memory/status 可选键


def test_memory_status_exposes_conversation_index_only_when_a_source_is_wired(
    tmp_path, monkeypatch
):
    from fastapi.testclient import TestClient

    from src.adapters.web import WebAdapter

    monkeypatch.setattr("src.storage.pg_event_store.postgres_config", lambda: None)
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    client = TestClient(adapter.app)

    baseline = client.get("/memory/status")
    assert baseline.status_code == 200
    assert baseline.json() == {}  # 未装配 = 不出该键；普通记忆已退役，没有其他键

    status = {"messages": 3, "chunks": 4, "vectors": 4, "missing_vectors": 0,
              "cursor": 9, "latest_message_seq": 9, "pending_messages": False}
    adapter.conversation_index_source = lambda: dict(status)
    wired = client.get("/memory/status").json()
    assert wired == {"conversation_index": status}  # 状态卡只剩对话原文索引（无 counts/cursors）

    def broken():
        raise RuntimeError("pg down")

    for source in (broken, lambda: "不是映射"):
        adapter.conversation_index_source = source
        response = client.get("/memory/status")
        assert response.status_code == 200  # 状态面故障不拖垮只读端点
        assert response.json() == {}


# ---------------------------------------------------------------- main 装配与降级


def test_build_recall_runtime_assembles_the_chain_and_binds_the_tools(main_module, monkeypatch):
    from src.recall import indexer as recall_indexer
    from src.recall import search as recall_search
    from src.recall import service as recall_service
    from src.recall import store as recall_store

    built = {}

    class FakeStore:
        def __init__(self, dsn, *, schema="public"):
            built["store"] = self
            self.dsn, self.schema = dsn, schema

    class FakeIndexer:
        def __init__(self, store, embedder=None, **_options):
            built["indexer"] = self
            self.store, self.embedder = store, embedder

    class FakeRetriever:
        def __init__(self, store, indexer, **_options):
            built["retriever"] = self
            self.store, self.indexer = store, indexer

    class FakeService:
        def __init__(self, store, indexer, retriever):
            built["service"] = self
            self.parts = (store, indexer, retriever)

    monkeypatch.setattr(recall_store, "PgConversationStore", FakeStore)
    monkeypatch.setattr(recall_indexer, "ConversationIndexer", FakeIndexer)
    monkeypatch.setattr(recall_search, "ConversationRetriever", FakeRetriever)
    monkeypatch.setattr(recall_service, "RecallService", FakeService)
    monkeypatch.setitem(recall_tools._RUNTIME, "service", None)  # 记录原状，用例结束自动还原
    embedder = object()

    service, indexer = main_module._build_recall_runtime(
        SimpleNamespace(dsn="postgresql://u:p@h/db", schema="s1"), embedder)

    store = built["store"]
    assert (store.dsn, store.schema) == ("postgresql://u:p@h/db", "s1")
    assert service is built["service"] and indexer is built["indexer"]
    assert indexer.store is store and indexer.embedder is embedder
    assert built["retriever"].store is store and built["retriever"].indexer is indexer
    assert service.parts == (store, indexer, built["retriever"])
    assert recall_tools._RUNTIME["service"] is service  # 工具已绑定服务


def test_build_recall_runtime_failure_only_degrades_and_never_leaks_the_dsn(
    main_module, monkeypatch
):
    from src.recall import store as recall_store

    def unreachable(*_args, **_kwargs):
        raise RuntimeError("connect failed postgresql://user:s3cret@127.0.0.1:55432/app")

    monkeypatch.setattr(recall_store, "PgConversationStore", unreachable)
    monkeypatch.setitem(recall_tools._RUNTIME, "service", None)
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        result = main_module._build_recall_runtime(
            SimpleNamespace(dsn="postgresql://u:p@h/db", schema="public"), object())
    finally:
        logger.remove(sink)

    assert result == (None, None)  # 只降级：不抛出、不阻断启动
    assert any("对话原文库装配失败" in message for message in messages)
    assert not any("s3cret" in message for message in messages)
    # 工具保持未接入：返回说明文案而不是编造结果
    assert "未接入" in asyncio.run(recall_tools.conversation_search(query="上周三"))


def _hot_swap_cells(indexer, old):
    return {"bridge": SimpleNamespace(merged_document=lambda: {}), "reranker": None,
            "embedding": old, "recall_indexer": indexer}


def test_embedding_hot_swap_swaps_the_recall_indexer_embedder(main_module, monkeypatch):
    old, new = SimpleNamespace(model="m-old"), SimpleNamespace(model="m-new")
    swapped = []
    monkeypatch.setattr(main_module, "_build_embedding_client", lambda pa=None: new)
    cells = _hot_swap_cells(SimpleNamespace(set_embedder=swapped.append), old)

    main_module._sync_retrieval_enhancers(cells)
    assert swapped == [new] and cells["embedding"] is new

    main_module._sync_retrieval_enhancers(cells)  # 模型没变：不重复换入
    assert swapped == [new]


def test_recall_embedder_swap_failure_does_not_undo_the_embedding_swap(main_module, monkeypatch):
    old, new = SimpleNamespace(model="m-old"), SimpleNamespace(model="m-new")

    def broken(_client):
        raise RuntimeError("boom")

    monkeypatch.setattr(main_module, "_build_embedding_client", lambda pa=None: new)
    cells = _hot_swap_cells(SimpleNamespace(set_embedder=broken), old)

    main_module._sync_retrieval_enhancers(cells)

    assert cells["embedding"] is new  # embedding 槽位照常换入
    main_module._swap_recall_embedder({}, new)  # 槽位缺席（原文库装配降级）= 无事


def test_wire_multichannel_sensory_hands_the_index_status_source_to_the_web_adapter(
    main_module, monkeypatch
):
    from src.adapters import web as web_unit

    class FakeWeb:
        def __init__(self, *_args, **_kwargs):
            pass

    monkeypatch.setenv("ASSISTANT_ENABLE_WEB", "1")
    monkeypatch.delenv("ASSISTANT_ENABLE_FEISHU", raising=False)
    monkeypatch.setattr(web_unit, "WebAdapter", FakeWeb)
    for name in ("_load_speech_params", "_load_asr_params", "_load_companion_config",
                 "_proactive_status_source", "_resolve_web_static_dir"):
        monkeypatch.setattr(main_module, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_module, "_load_web_params", lambda: {})

    def status():
        return {"messages": 1}

    def wire(**extra):
        pairs, _factories = main_module._wire_multichannel_sensory(
            SimpleNamespace(root="/nonexistent"), asyncio.Queue(), SimpleNamespace(),
            SimpleNamespace(), tts_client=None, asr_client=None, **extra)
        return dict(pairs)["web"]

    assert wire(conversation_index_status=status).conversation_index_source is status
    assert getattr(wire(), "conversation_index_source", None) is None  # 原文库降级：不注入


@pytest.mark.parametrize("missing", [0, 3], ids=["complete", "missing-vectors"])
def test_reindex_cli_rebuilds_once_on_the_server_storage_and_prints_the_report(
    main_module, monkeypatch, capsys, missing
):
    from src.recall import indexer as recall_indexer
    from src.recall import store as recall_store
    from src.storage import config as storage_config

    embedder = object()
    created = {}

    class FakeStore:
        def __init__(self, dsn, *, schema="public"):
            created["store"] = (dsn, schema)

    class FakeIndexer:
        def __init__(self, _store, embedder=None, **_options):
            created["indexer"] = self
            self.embedder, self.rebuilds = embedder, 0

        def rebuild(self):
            self.rebuilds += 1
            return {"processed_messages": 12, "written_chunks": 15,
                    "embedded": 15 - missing, "retired_vectors": 0, "cursor": 99}

        def status(self):
            return {"messages": 12, "chunks": 15, "vectors": 15 - missing,
                    "missing_vectors": missing, "embedding_model": "m-new"}

    for name in ("_check_runtime_profile", "_preflight_config_versions",
                 "setup_logging", "_load_dotenv"):
        monkeypatch.setattr(main_module, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(storage_config, "apply_storage_defaults", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        storage_config, "resolve_storage_config",
        lambda *_args, **_kwargs: SimpleNamespace(dsn="postgresql://u:p@h/db", schema="s1"))
    monkeypatch.setattr(main_module, "_build_embedding_client", lambda pa=None: embedder)
    monkeypatch.setattr(recall_store, "PgConversationStore", FakeStore)
    monkeypatch.setattr(recall_indexer, "ConversationIndexer", FakeIndexer)

    main_module._reindex_conversations_once()

    output = capsys.readouterr().out
    assert created["store"] == ("postgresql://u:p@h/db", "s1")
    assert created["indexer"].embedder is embedder and created["indexer"].rebuilds == 1
    assert "处理消息 12 条" in output and "写入 15 段" in output
    assert f"向量 {15 - missing} 条" in output
    assert ("缺少向量" in output) is bool(missing)  # 只有缺向量时才提示服务进程会继续补


def test_main_dispatches_the_reindex_flag_without_starting_the_server(main_module, monkeypatch):
    called = []
    monkeypatch.setattr(main_module, "_reindex_conversations_once", lambda: called.append("reindex"))
    monkeypatch.setattr(main_module, "_amain", lambda: pytest.fail("不应启动服务主循环"))

    main_module.main(["--reindex-conversations"])

    assert called == ["reindex"]


def test_relay_task_runner_keeps_its_own_budget_and_never_accumulates_rounds():
    from src.kernel.task_supervisor import build_agent_runner_factory

    kernel = SimpleNamespace(
        _task_executor=SimpleNamespace(render_schemas=lambda: []), _task_llm=None,
        _llm=SimpleNamespace(model="fake"), _storage=MemoryStorage(),
        _builder=SimpleNamespace(), _refresh_intention_view=lambda: None)
    record = SimpleNamespace(title="版本差异", instruction="查版本", task_card=None)

    runner = build_agent_runner_factory(kernel, budget=3)(record)

    # 接力任务环不读主对话的 8 次上限，也不累计各轮文本（终态正文只取最后一轮）
    assert runner._budget == 3 and runner._budget_unit == "tool_rounds"
    assert runner._cap_fallback_text is None
    assert runner._accumulate_rounds is False
