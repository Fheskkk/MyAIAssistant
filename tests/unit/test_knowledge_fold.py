"""知识库检索/续读往返的历史折叠。

knowledge_search / knowledge_read 的结果回传同一个模型，体量可以很大（命中片段、单次最多约
6000 字的续读正文）。回复落账（轮边界）后，这两个工具的往返和回忆工具往返一样在历史视图里
折叠：命中头行、续读头行与 `[doc_id#seq]` 段落标记留着，正文换成一行再读提示；对话轮的工具轮
历史窗口放不下时，本轮较早的往返用同一个折叠函数换成临时副本。没有正文的输出（未命中、未授权、
未接入、失败与参数错误说明）原样保留。

输出文本一律由 src.main 的真实后端渲染（_knowledge_search_backend / _knowledge_read_backend），
版式漂移会直接让这里的断言失败。只用内存替身：不连 PostgreSQL，不读真实 data/。
"""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from src.events import new_event, validate_payload
from src.kernel.context import HISTORY_BUDGET_TOKENS, ContextBuilder
from src.llm.translate import translate
from src.projections.folded import FoldedSession
from src.storage import extension as extension_unit
from src.tools import builtin, recall_tools
from src.tools import registry as tools_registry

SID = "ses_kfold"
LIB = "lib_a"
NOTE = "（正文已折叠；需要时可用 knowledge_read 按 位置 再次阅读）"
RECALL_NOTE = "（原文已折叠；需要时可用 event_id 再次阅读）"
Q1, Q2, Q3 = "报销流程是什么？", "附件要不要盖章？", "那发票怎么办？"
SEARCH_CALL = ("knowledge_search", {"query": "报销流程", "k": 5})
READ_CALL = ("knowledge_read", {"doc_id": "kdoc_a", "seq": 4})
ALLOWED = SimpleNamespace(is_authorised=lambda _lib: True, authorised_ids=lambda: frozenset({LIB}))


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


@pytest.fixture
def knowledge_slots(monkeypatch):
    """ToolExecutor 构造会把 storage 绑进 builtin 运行时（在副本上进行）；知识后端槽位是
    模块级全局：先让 monkeypatch 记下原值，用例结束自动复原。"""
    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))
    monkeypatch.setattr(extension_unit, "_ks_backend", extension_unit._ks_backend)
    monkeypatch.setattr(extension_unit, "_kread_backend", extension_unit._kread_backend)


# ---------------------------------------------------------------- 真实后端 + 替身数据源


def _hit(doc_id, seq, *, library_id=LIB, filename="手册.md", content="命中片段"):
    return SimpleNamespace(content=content, metadata={
        "doc_id": doc_id, "seq": seq, "library_id": library_id, "filename": filename})


class _Retriever:
    """知识检索器替身：固定命中列表，真实 _knowledge_search_backend 把它渲染成头行 + 片段。"""

    def __init__(self, hits=()):
        self.hits = list(hits)

    def retrieve(self, query, **kwargs):
        return list(self.hits)


class _Store:
    """知识存储替身：任何 doc_id 都 ready；read_window 返回从 seq 起 `chunks` 段、每段 `chars`
    字的窗口，正文以 BODY_<doc_id>_<seq> 打头，便于断言正文是否还在。"""

    def __init__(self, chunks=3, chars=1000, total=12, docs=None):
        self.chunks, self.chars, self.total = chunks, chars, total
        self.docs = {} if docs is None else docs

    def get(self, doc_id):
        return self.docs.get(doc_id, {"status": "ready", "library_id": LIB})

    def read_window(self, doc_id, seq, *, direction="around", count=3):
        chunks = [{"seq": seq + n, "text": f"BODY_{doc_id}_{seq + n} " + "字" * self.chars}
                  for n in range(self.chunks)]
        return {"doc_id": doc_id, "library_id": LIB, "filename": "手册.md",
                "chunk_count": self.total, "chunks": chunks,
                "has_more_before": seq > 0, "has_more_after": True}


def _hits(doc_id, count, chars=0):
    """count 条命中，片段 `BODY_<doc_id>_<序号> ` 打头，补 chars 个字。"""
    return [_hit(doc_id, n, content=f"BODY_{doc_id}_{n} " + "字" * chars) for n in range(count)]


def _search_output(main, hits):
    return main._knowledge_search_backend(_Retriever(hits), ALLOWED)("报销", 5, None)


def _read_output(main, doc_id="kdoc_a", seq=4, **store_args):
    return main._knowledge_read_backend(_Store(**store_args), ALLOWED)(doc_id, seq, "around", 3)


# ---------------------------------------------------------------- 事件级用例的小工具


def _turn(call_id, tool_name, args, output, *, user=Q1):
    """一轮 user → 知识工具往返 → assistant 的事件序列（流序）。"""
    asked = new_event("message", SID, role="user", content=user, channel="web")
    call = new_event("tool_call", SID, call_id=call_id, tool_name=tool_name, args=args,
                     turn_ref=asked.event_id)
    result = new_event("tool_result", SID, call_id=call_id, ok=True, result=output,
                       turn_ref=asked.event_id)
    answer = new_event("message", SID, role="assistant", content="好的", channel="web",
                       model="fake-chat", turn_ref=asked.event_id)
    return [asked, call, result, answer]


def _replay(events):
    session = FoldedSession(SID)
    for event in events:
        session.apply(event)
    return session


def _tool_entries(session):
    return [message for message in session.messages if message.kind == "tool"]


def _search_case(main):
    output = _search_output(main, _hits("kdoc_a", 3, 400))
    kept = [f"[{n + 1}] 库=lib_a · 文件=手册.md · 位置=kdoc_a#{n}" for n in range(3)]
    return (*SEARCH_CALL, output, kept, [f"BODY_kdoc_a_{n}" for n in range(3)])


def _read_case(main):
    output = _read_output(main, chars=900)
    kept = ["库=lib_a · 文件=手册.md · 第 5–7 段，共 12 段", "前面还有内容。", "后面还有内容。",
            "[kdoc_a#4]", "[kdoc_a#5]", "[kdoc_a#6]"]
    return (*READ_CALL, output, kept, [f"BODY_kdoc_a_{n}" for n in (4, 5, 6)])


CASES = pytest.mark.parametrize("make_case", [_search_case, _read_case], ids=["search", "read"])


# ---------------------------------------------------------------- 轮边界折叠


@CASES
def test_history_round_knowledge_result_folds_to_locator_lines_at_the_turn_boundary(
    main_module, make_case
):
    tool_name, args, output, kept, bodies = make_case(main_module)
    asked, call, result, answer = _turn("call_1", tool_name, args, output)
    session = _replay([asked, call, result])

    entry = _tool_entries(session)[0]
    # 当轮（回复尚未落账）：往返原样保留，模型回传轮仍读得到正文
    assert entry.tool_result["result"] == output
    assert all(body in entry.content for body in bodies)
    assert "folded_knowledge" not in entry.tool_result

    session.apply(answer)  # 回复落账 = 轮边界

    entry = _tool_entries(session)[0]
    assert entry.tool_result["folded_knowledge"] is True
    assert entry.tool_result["result"] == "\n".join([*kept, NOTE])
    assert NOTE in entry.content and not any(body in entry.content for body in bodies)
    assert entry.tool_result["ok"] is True and entry.tool_result["call_id"] == "call_1"
    assert "folded_recall" not in entry.tool_result
    # 配对台账与磁盘事件逐字不变（视图层折叠）
    assert session.tool_pairs["call_1"].result["result"] == output
    assert result.payload["result"] == output


def test_read_fold_keeps_the_cap_line_so_the_shown_range_stays_explicit(main_module):
    output = _read_output(main_module, seq=0, chunks=4, chars=2000)  # 单次字数上限：只显示前两段
    assert output.endswith("（已达单次字数上限，只显示到第 2 段）")

    entry = _tool_entries(_replay(_turn("call_1", *READ_CALL, output)))[0]

    assert entry.tool_result["result"] == "\n".join([
        "库=lib_a · 文件=手册.md · 第 1–4 段，共 12 段", "后面还有内容。",
        "[kdoc_a#0]", "[kdoc_a#1]", "（已达单次字数上限，只显示到第 2 段）", NOTE])


def _bodyless_cases(main):
    """真实后端与工具层产出的、没有正文的说明文本：(工具名, 参数, 输出)。"""
    refuse = SimpleNamespace(is_authorised=lambda _lib: False, authorised_ids=lambda: frozenset())
    failed_doc = _Store(docs={"kdoc_a": {"status": "failed", "library_id": LIB}})

    def search(retriever, access=ALLOWED, library_id=None):
        return main._knowledge_search_backend(retriever, access)("报销", 5, library_id)

    def read(store, access=ALLOWED, direction="around", count=3):
        return main._knowledge_read_backend(store, access)("kdoc_a", 4, direction, count)

    def broken(*_args):
        raise RuntimeError("pg down")

    cases = [
        (*SEARCH_CALL, search(_Retriever())),                                   # 未命中
        (*SEARCH_CALL, search(_Retriever(_hits("kdoc_a", 1)), refuse, LIB)),    # 未授权
        (*READ_CALL, read(failed_doc)), (*READ_CALL, read(_Store(), refuse)),   # 无此资料 / 未授权
        (*READ_CALL, read(_Store(), direction="sideways")),                     # 参数错误
        (*READ_CALL, read(_Store(), count=0)),
        (*READ_CALL, read(_Store(chunks=0))),                                   # 窗口内无相邻段
    ]
    for backend in (None, broken):  # 未接入 / 后端失败：工具层的降级说明
        extension_unit.set_knowledge_search_backend(backend)
        extension_unit.set_knowledge_read_backend(backend)
        cases += [(*SEARCH_CALL, builtin.knowledge_search("报销")),
                  (*READ_CALL, builtin.knowledge_read("kdoc_a", 4))]
    return cases


def test_outputs_without_a_body_stay_unfolded_and_unflagged(main_module, knowledge_slots):
    cases = _bodyless_cases(main_module)

    assert len(cases) == 11  # 没有被悄悄缩短
    for index, (tool_name, args, output) in enumerate(cases):
        entry = _tool_entries(_replay(_turn(f"call_{index}", tool_name, args, output)))[0]

        assert entry.tool_result["result"] == output, output
        assert "folded_knowledge" not in entry.tool_result and output in entry.content


def test_other_tools_with_locator_looking_output_stay_unfolded(main_module):
    output = _search_output(main_module, _hits("kdoc_a", 3, 400))

    entry = _tool_entries(_replay(_turn("call_1", "web_search", {"query": "x"}, output)))[0]

    assert entry.tool_result["result"] == output and "folded_knowledge" not in entry.tool_result


def test_knowledge_fold_is_idempotent_and_deterministic_across_replays(main_module):
    first = _turn("call_1", *SEARCH_CALL, _search_output(main_module, _hits("kdoc_a", 3, 400)))
    second = _turn("call_2", *READ_CALL, _read_output(main_module), user=Q2)
    session = _replay(first)

    session.apply(first[3])  # 回复被重复投递：event_id 去重
    for event in second:     # 后续轮边界再次触发折叠
        session.apply(event)

    entries = _tool_entries(session)
    assert [entry.tool_result["result"].count(NOTE) for entry in entries] == [1, 1]
    assert [entry.tool_result["folded_knowledge"] for entry in entries] == [True, True]
    # 同一事件序列重放两次，序列化结果全等
    assert _replay(first + second).to_dict() == _replay(first + second).to_dict() == session.to_dict()


def test_recall_and_knowledge_results_fold_side_by_side_with_their_own_flags(main_module):
    recall_head = "读取范围 evt_a 至 evt_b；更早更晚都还有消息"
    recall_output = f"{recall_head}\n----\n[evt_a] 2026-12-02 09:58 AI\nRECALL_BODY\n"
    first = _turn("call_1", "conversation_read", {"event_id": "evt_a"}, recall_output)
    second = _turn("call_2", *READ_CALL, _read_output(main_module), user=Q2)

    recall_entry, knowledge_entry = _tool_entries(_replay(first + second))

    assert recall_entry.tool_result["result"] == f"{recall_head}\n{RECALL_NOTE}"
    assert recall_entry.tool_result["folded_recall"] is True
    assert "folded_knowledge" not in recall_entry.tool_result
    assert knowledge_entry.tool_result["folded_knowledge"] is True
    assert "folded_recall" not in knowledge_entry.tool_result


# ---------------------------------------------------------------- 工具轮历史窗口的折叠回退


def _big_search(main, n):
    return ("knowledge_search", {"query": f"报销{n}", "k": 5},
            _search_output(main, _hits(f"kdoc_s{n}", 5, 1100)))  # 约 2900 token


def _big_read(main, n):
    return ("knowledge_read", {"doc_id": f"kdoc_r{n}", "seq": 4},
            _read_output(main, f"kdoc_r{n}", chunks=2, chars=2900))  # 约 2900 token


def _exchanges(main, kind):
    makers = {"search": [_big_search], "read": [_big_read], "mixed": [_big_search, _big_read]}[kind]
    return [makers[n % len(makers)](main, n) for n in range(5)]


def _in_flight(exchanges, *, older=0):
    """older 轮旧对话 → 用户问题 → 每条 exchange 一次往返（影子会话在回传轮的形态）。"""
    session = FoldedSession(SID)
    for index in range(older):
        session.apply(new_event(
            "message", SID, role="user", content=f"旧问题{index}", channel="web"))
        session.apply(new_event(
            "message", SID, role="assistant", content=f"旧回答{index}", channel="web", model="m"))
    asked = new_event("message", SID, role="user", content=Q1, channel="web")
    session.apply(asked)
    for number, (tool_name, args, output) in enumerate(exchanges):
        call_id = f"call_{number}"
        session.apply(new_event("tool_call", SID, call_id=call_id, tool_name=tool_name,
                                args=args, turn_ref=asked.event_id))
        session.apply(new_event("tool_result", SID, call_id=call_id, ok=True, result=output,
                                turn_ref=asked.event_id))
    entries = [message for message in session.messages if message.kind == "tool"]
    return session, asked, entries


KINDS = pytest.mark.parametrize("kind", ["search", "read", "mixed"])


@KINDS
def test_pinned_tail_replaces_older_knowledge_results_with_folded_copies(main_module, kind):
    session, asked, entries = _in_flight(_exchanges(main_module, kind), older=2)
    before = copy.deepcopy(session.to_dict())

    plain = session.history_budget(HISTORY_BUDGET_TOKENS)
    window = session.history_budget(HISTORY_BUDGET_TOKENS, pin_event_id=asked.event_id)

    # 对照（修复前的行为）：不钉住时只装得下最新两条整条往返，问题与更早的历史都被挤出窗口
    assert all(entry.event_id != asked.event_id for entry in plain)
    at = [entry.event_id for entry in window].index(asked.event_id)
    assert [entry.content for entry in window[:at]] == ["旧问题0", "旧回答0", "旧问题1", "旧回答1"]
    tail = window[at + 1:]
    assert [entry.call_id for entry in tail] == [f"call_{n}" for n in range(5)]  # 往返一条没丢
    flags = [bool(entry.tool_result.get("folded_knowledge")) for entry in tail]
    assert flags == [True] * 3 + [False] * 2  # 最新两条整条，更早的退成定位行
    assert tail[3] is entries[3] and tail[4] is entries[4]
    assert all(NOTE in entry.content for entry in tail[:3])
    assert session.to_dict() == before  # 副本只存在于返回值里：影子条目与配对台账都没有被改写


def test_the_fallback_copy_keeps_the_injection_warning_of_a_guard_flagged_result(main_module):
    from src.kernel.kernel import _TOOL_RESULT_WARNING  # 回传视图里被 flag 的结果带这行警告

    exchanges = [(name, args, _TOOL_RESULT_WARNING + output)
                 for name, args, output in _exchanges(main_module, "read")[:3]]
    session, asked, _entries = _in_flight(exchanges)

    window = session.history_budget(HISTORY_BUDGET_TOKENS, pin_event_id=asked.event_id)

    first = next(entry for entry in window if entry.call_id == "call_0")
    assert first.tool_result["folded_knowledge"] is True
    assert first.tool_result["result"].startswith(_TOOL_RESULT_WARNING)


# ---------------------------------------------------------------- 真实 Kernel + ContextBuilder + translate


class MemoryStorage:
    root = "/nonexistent/knowledge-fold"

    def __init__(self):
        self.events = []

    async def append(self, event):
        validate_payload(event.type, event.payload)
        self.events.append(event)


class NullRenderer:
    def render(self, _chunk):
        return None


class ActualTools:
    """接力实际执行器替身：主对话不得经它执行任何工具。"""

    def render_schemas(self):
        return []

    def prepare_args(self, _name, args):
        return dict(args)

    async def execute(self, **_kwargs):
        raise AssertionError("主对话不得同步执行实际工具")


class ScriptedLLM:
    """按脚本逐次 chat 调用产出 chunk，并记录每次调用看到的消息数组（translate(ctx) 的结果）。"""

    model = "fake-chat"

    def __init__(self, script):
        self.script, self.seen = list(script), []

    async def chat(self, ctx):
        self.seen.append(translate(ctx))
        for chunk in self.script[len(self.seen) - 1]:
            yield chunk


def _delta(text):
    return SimpleNamespace(delta=text, call=None)


def _call(tool_name, call_id, args):
    return SimpleNamespace(
        delta="", call=SimpleNamespace(tool_name=tool_name, call_id=call_id, args=args))


def _run_dialogue(main, script, questions):
    """生产形态的主对话执行器（白名单取自 main）+ 真实 ContextBuilder/translate + 脚本化模型：
    依次处理 questions（同一个 Kernel、同一个折叠态），返回 (storage, llm)。"""
    from src.kernel.kernel import Kernel

    async def scenario():
        storage, llm = MemoryStorage(), ScriptedLLM(script)
        dialogue_tools = tools_registry.ToolExecutor(
            storage, whitelist=main._dialogue_tool_whitelist())
        kernel = Kernel(storage, asyncio.Queue(), llm, ContextBuilder("灵魂"), NullRenderer(),
                        tools=ActualTools(), dialogue_tools=dialogue_tools)
        for text in questions:
            event = new_event("message", SID, role="user", content=text, channel="web")
            async for _chunk in kernel._handle_message_body(event):
                pass
        return storage, llm

    return asyncio.run(scenario())


def test_in_flight_question_and_every_earlier_result_stay_in_context_across_large_reads(
    main_module, knowledge_slots
):
    extension_unit.set_knowledge_read_backend(
        main_module._knowledge_read_backend(_Store(chunks=1, chars=7000), ALLOWED))
    rounds = 5
    script = [[_call("knowledge_read", f"call_r{n}", {"doc_id": "kdoc_a", "seq": n})]
              for n in range(1, rounds + 1)] + [[_delta("最终回答。")]]

    storage, llm = _run_dialogue(main_module, script, [Q1])

    assert len(llm.seen) == rounds + 1
    for messages in llm.seen:  # 每次模型调用都还看得到正在回答的问题，且是 user 角色
        assert [m["content"] for m in messages if m["role"] == "user"] == [Q1]
    for number, messages in enumerate(llm.seen[1:], start=1):
        tools = [m["content"] for m in messages if m["role"] == "tool"]
        assert len(tools) == number  # 往返一条没丢（修复前较早的结果会被挤出窗口）
        assert f"BODY_kdoc_a_{number}" in tools[-1] and NOTE not in tools[-1]
        # 窗口放不下时，较早的结果在回传视图里退成定位行；最新两条整条保留
        assert [NOTE in text for text in tools] == [True] * max(number - 2, 0) + [False] * min(number, 2)
    # 落盘事件逐字保留正文（折叠只发生在回传视图的副本里）
    persisted = [e.payload["result"] for e in storage.events if e.type == "tool_result"]
    assert len(persisted) == rounds
    assert all(NOTE not in text and f"BODY_kdoc_a_{n}" in text
               for n, text in enumerate(persisted, start=1))


KNOWLEDGE_CALLS = [
    _call("knowledge_search", "call_s1", {"query": "报销流程", "k": 5}),
    *[_call("knowledge_read", f"call_r{n}", {"doc_id": f"kdoc_r{n}", "seq": 4}) for n in (1, 2, 3)],
]
RECALL_CALLS = [
    _call("conversation_search", "call_s1", {"query": "报销"}),
    *[_call("conversation_read", f"call_r{n}", {"event_id": f"evt_{n}"}) for n in (1, 2, 3)],
]


def _cross_turn_script(calls):
    """三轮：第一轮直接作答；第二轮依次发起 calls（每次一轮模型调用）后作答；第三轮直接作答。"""
    return [[_delta("A1")], *[[call] for call in calls], [_delta("A2")], [_delta("A3")]]


def test_next_turn_prompt_keeps_earlier_questions_after_a_heavy_knowledge_turn(
    main_module, knowledge_slots
):
    extension_unit.set_knowledge_search_backend(  # 约 2500 字
        main_module._knowledge_search_backend(_Retriever(_hits("kdoc_s", 5, 450)), ALLOWED))
    extension_unit.set_knowledge_read_backend(  # 每次约 5000 字
        main_module._knowledge_read_backend(_Store(chunks=2, chars=2500), ALLOWED))

    storage, llm = _run_dialogue(
        main_module, _cross_turn_script(KNOWLEDGE_CALLS), [Q1, Q2, Q3])

    assert len(llm.seen) == 7  # 一轮 + 五次 + 一轮；第三轮只有一次模型调用
    prompt = llm.seen[-1]
    # 修复前这里只剩 Q3：四条原样的知识结果把两条更早的提问和第一次回答挤出了窗口
    assert [m["content"] for m in prompt if m["role"] == "user"] == [Q1, Q2, Q3]
    assert [m["content"] for m in prompt
            if m["role"] == "assistant" and "tool_calls" not in m] == ["A1", "A2"]
    tools = [m["content"] for m in prompt if m["role"] == "tool"]
    assert len(tools) == 4 and all(text.endswith(NOTE) for text in tools)
    assert [line for line in tools[0].split("\n") if line.startswith("[")] == [
        f"[{n + 1}] 库=lib_a · 文件=手册.md · 位置=kdoc_s#{n}" for n in range(5)]
    for number, text in enumerate(tools[1:], start=1):
        assert text.split("\n") == [
            "库=lib_a · 文件=手册.md · 第 5–6 段，共 12 段", "前面还有内容。", "后面还有内容。",
            f"[kdoc_r{number}#4]", f"[kdoc_r{number}#5]", NOTE]
    assert "BODY_" not in json.dumps(prompt, ensure_ascii=False)
    # 落盘事件逐字保留正文
    persisted = [e.payload["result"] for e in storage.events if e.type == "tool_result"]
    assert len(persisted) == 4 and all("BODY_" in text and NOTE not in text for text in persisted)


class _RecallService:
    """回忆服务替身：每次返回带 `----` 分隔行的大体量输出（与知识用例同量级，约 5000 字）。"""

    def __init__(self):
        self.count = 0

    def _output(self):
        self.count += 1
        return (f"读取范围 evt_{self.count}\n----\n[evt_{self.count}] 2026-12-02 AI\n"
                f"RBODY_{self.count} " + "字" * 4900)

    def search(self, query, k=5, *, since=None, until=None, role=None, exclude_event_ids=None):
        return self._output()

    def read(self, event_id, direction="around", count=6, part=0):
        return self._output()


def test_recall_control_next_turn_prompt_stays_as_it_was(main_module, monkeypatch, knowledge_slots):
    monkeypatch.setitem(recall_tools._RUNTIME, "service", _RecallService())

    _storage, llm = _run_dialogue(main_module, _cross_turn_script(RECALL_CALLS), [Q1, Q2, Q3])

    prompt = llm.seen[-1]
    assert [m["content"] for m in prompt if m["role"] == "user"] == [Q1, Q2, Q3]
    tools = [m["content"] for m in prompt if m["role"] == "tool"]
    assert [text.split("\n") for text in tools] == [
        [f"读取范围 evt_{n}", RECALL_NOTE] for n in (1, 2, 3, 4)]


def test_a_no_hit_result_reaches_the_next_turn_prompt_verbatim(main_module, knowledge_slots):
    extension_unit.set_knowledge_search_backend(
        main_module._knowledge_search_backend(_Retriever(), ALLOWED))
    script = [[KNOWLEDGE_CALLS[0]], [_delta("A1")], [_delta("A2")]]

    _storage, llm = _run_dialogue(main_module, script, [Q1, Q2])

    tools = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
    assert tools == ["（没有检索到相关知识。）"]
    assert [m["content"] for m in llm.seen[-1] if m["role"] == "user"] == [Q1, Q2]
