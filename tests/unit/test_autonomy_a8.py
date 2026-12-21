"""A8 自主性改进：直调白名单、主动消息回流、零点击召回、摘要模型。

全部使用合成数据与 tmp_path，不读真实 data、不联网、不依赖 PG。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.common.chunk import Chunk
from src.events import new_event
from src.kernel import dialogue_tools
from src.kernel.context import ContextBuilder
from src.kernel.proactive_ring import ProactiveInbox
from src.knowledge.base import KnowledgeBase
from src.knowledge.config import KnowledgeConfig
from src.knowledge.summary import ModelSummaryRefiner
from src.retrieval.config import load_retrieval_config
from src.tools import builtin

SID = "ses_a8"


class _Session:
    def history_budget(self, budget, **kwargs):
        return []


class _Retriever:
    def __init__(self, hits=(), *, fail=False):
        self.hits = list(hits)
        self.calls = []
        self.fail = fail

    def retrieve(self, query, **kwargs):
        self.calls.append((query, kwargs))
        if self.fail:
            raise RuntimeError("检索不可用")
        return list(self.hits)


class _Gate:
    def __init__(self, authorised=(), *, fail=False):
        self.authorised = set(authorised)
        self.fail = fail

    def authorised_ids(self):
        if self.fail:
            raise RuntimeError("授权记录不可读")
        return frozenset(self.authorised)

    def is_authorised(self, library_id):
        return library_id in self.authorised


def _event(**payload):
    return new_event("message", SID, role="user", content="报销怎么走", channel="web", **payload)


def _chunk(text):
    return Chunk(content=text, metadata={"source": "knowledge", "filename": "制度.md"})


# ------------------------------------------------------------ 工具白名单与常量

def test_a8_tool_families_are_single_sourced_and_direct():
    assert builtin.INTENTION_TOOL_NAMES == frozenset({
        "intention_create", "intention_update", "intention_complete",
        "intention_cancel", "intention_list",
    })
    assert builtin.FILE_READ_TOOL_NAMES == frozenset({"read_file", "list_files"})
    assert builtin.BUDGET_TOOL_NAMES == frozenset({"request_tool_extension"})
    # 直调集合包含新增三类；只读集合不含写意图四件（工具轮后要刷新意图视图）
    assert builtin.INTENTION_TOOL_NAMES <= dialogue_tools.DIRECT_TOOL_NAMES
    assert builtin.FILE_READ_TOOL_NAMES <= dialogue_tools.DIRECT_TOOL_NAMES
    assert builtin.BUDGET_TOOL_NAMES <= dialogue_tools.DIRECT_TOOL_NAMES
    assert "intention_list" in dialogue_tools.READ_ONLY_DIRECT_TOOL_NAMES
    assert "intention_create" not in dialogue_tools.READ_ONLY_DIRECT_TOOL_NAMES
    # 写与高危仍不在只读集合（cancel/year-month 由工具内部确认流兜底）
    assert "intention_cancel" not in dialogue_tools.READ_ONLY_DIRECT_TOOL_NAMES


# ------------------------------------------------------------- 主动消息回流

def test_proactive_inbox_injects_the_latest_message_once_globally():
    """单时间线：主动消息回流是全局池，同一条主动消息只注入一次（不再按会话各一次）。"""
    inbox = ProactiveInbox(SimpleNamespace(root=None))
    event = new_event("message", None, role="assistant",
                      content="记得下午三点开会", proactive=True)
    inbox.note(event)

    inbox.begin_turn()
    note = inbox.active_note()
    assert "记得下午三点开会" in note
    assert "不是用户发言" in note

    # 同一条主动消息全局只注入一次（下一轮不再重复）
    inbox.end_turn()
    inbox.begin_turn()
    assert inbox.active_note() == ""
    inbox.end_turn()


def test_proactive_note_does_not_leak_into_concurrent_review_context():
    """用户轮进行中并发的主动审查（session_id=None）不能读到用户回流提示。"""
    from src.kernel.proactive_ring import ProactiveConsumer
    from src.projections.folded import FoldedSession

    inbox = ProactiveInbox(SimpleNamespace(root=None))
    inbox.note(new_event("message", None, role="assistant",
                         content="记得下午三点开会", proactive=True))
    inbox.begin_turn(SID)

    assert "记得下午三点开会" in inbox.active_note(SID)
    assert inbox.active_note(None) == ""
    assert inbox.active_note("other") == ""

    builder = ContextBuilder("灵魂", proactive_source=inbox.active_note)
    publisher = SimpleNamespace(fold=FoldedSession("timeline"))
    consumer = ProactiveConsumer(
        None, builder, publisher, None, lambda: None, lambda: None)
    reminder = SimpleNamespace(event_id="evt_reminder", payload={})
    review_ctx = consumer._review_context(reminder, "提醒到期", False)
    assert "记得下午三点开会" not in review_ctx.system

    user_ctx = builder.build(FoldedSession("timeline"), _event())
    assert "记得下午三点开会" in user_ctx.system

    inbox.end_turn("other")
    assert "记得下午三点开会" in inbox.active_note(SID)
    inbox.end_turn(SID)
    assert inbox.active_note(SID) == ""


def test_context_builder_appends_proactive_note_to_system_only():
    builder = ContextBuilder("灵魂", proactive_source=lambda sid: "刚提醒过用户开会")
    ctx = builder.build(_Session(), _event())

    assert "刚提醒过用户开会" in ctx.system
    assert ctx.injected == []  # 只进 system，不冒充参考资料/历史


def test_context_builder_without_proactive_source_is_unchanged():
    ctx = ContextBuilder("灵魂").build(_Session(), _event())

    assert "刚提醒过用户开会" not in ctx.system


# ------------------------------------------------------------- 零点击召回

def test_zero_click_recall_is_off_by_default():
    retriever = _Retriever([_chunk("不该出现")])
    builder = ContextBuilder("灵魂", knowledge_retriever=retriever,
                             access_gate=_Gate({"default"}))

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == []
    assert retriever.calls == []


def test_zero_click_recall_only_uses_authorised_libraries():
    hit = _chunk("报销须三十日内提交")
    retriever = _Retriever([hit])
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=_Gate({"default", "notes"}),
        auto_recall=True, auto_recall_k=2)

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == [hit]
    assert retriever.calls == [("报销怎么走", {"k": 2, "library_ids": ["default", "notes"]})]


def test_zero_click_recall_without_authorisation_never_queries_the_retriever():
    retriever = _Retriever([_chunk("不该出现")])
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=_Gate(()),
        auto_recall=True)

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == [] and retriever.calls == []


def test_zero_click_recall_failure_degrades_to_empty():
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=_Retriever(fail=True),
        access_gate=_Gate({"default"}), auto_recall=True)

    assert builder.build(_Session(), _event()).injected == []


def test_explicit_library_selection_keeps_the_old_directed_path():
    hit = _chunk("选中库命中")
    retriever = _Retriever([hit])
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=_Gate({"lib_a"}),
        auto_recall=True)

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [hit]
    assert retriever.calls == [("报销怎么走", {"k": 5, "library_ids": ["lib_a"]})]


# --------------------------------------------------------------- 摘要模型

class _NullCollections:
    def add_documents(self, *args, **kwargs):
        pass

    def collection_names(self):
        return []


def test_refine_pending_summary_replaces_only_the_summary_entry(monkeypatch):
    from src.storage import extension as extension_unit

    # KnowledgeBase 构造会登记进程级 file_search 槽位：用例结束后复原
    monkeypatch.setattr(extension_unit, "_fs_backend", extension_unit._fs_backend)
    kb = KnowledgeBase(_NullCollections(), config=KnowledgeConfig())
    medium = "第一段。" + "这里是中档资料的正文内容，用于生成摘要。" * 400
    kb.ingest(SimpleNamespace(text=medium, title="制度", sections=[("制度", medium)]),
              scope="permanent", filename="制度.md")

    assert kb.refine_pending_summary("制度", "【资料】制度\n- 报销：三十日内提交")
    injected = kb.pending_injections()
    assert any("三十日内提交" in chunk.content for chunk in injected)
    assert not kb.refine_pending_summary("不存在", "不替换")


class _FakeLLM:
    model = "fake-compress"

    def __init__(self, pieces=("【资料】制度", "\n- 报销：三十日内"), *, fail=False):
        self.pieces = pieces
        self.fail = fail

    async def chat(self, ctx):
        if self.fail:
            raise RuntimeError("模型不可用")
        for piece in self.pieces:
            yield SimpleNamespace(delta=piece, call=None)


def test_model_summary_refiner_returns_streamed_text_or_none():
    async def run(llm):
        return await ModelSummaryRefiner(llm).refine("制度", "正文内容")

    assert asyncio.run(run(_FakeLLM())) == "【资料】制度\n- 报销：三十日内"
    assert asyncio.run(run(_FakeLLM(fail=True))) is None
    assert asyncio.run(ModelSummaryRefiner(None).refine("制度", "正文")) is None


# --------------------------------------------------------------- 配置开关

def test_auto_recall_config_defaults_off_and_reads_overrides(tmp_path):
    tracked = tmp_path / "memory.yaml"
    local = tmp_path / "memory.local.yaml"
    tracked.write_text("config_version: 1\nretrieval: {}\n", encoding="utf-8")
    local.write_text(
        "config_version: 1\nretrieval:\n  auto_recall: true\n  auto_recall_k: 2\n",
        encoding="utf-8")

    default = load_retrieval_config(tracked_path=tracked, local_path=tmp_path / "missing.yaml")
    assert default.auto_recall is False and default.auto_recall_k == 3

    merged = load_retrieval_config(tracked_path=tracked, local_path=local)
    assert merged.auto_recall is True and merged.auto_recall_k == 2
