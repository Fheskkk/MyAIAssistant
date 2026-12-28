"""ContextBuilder 的注入段：只有 pending 资料与「选中知识库」的定向检索两路。

冻结的契约：
- 没有每轮 query 检索（普通提炼记忆已退场）；
- 显式选库的轮（payload.library_id）才向知识检索器要该库的命中，排在 pending 之前；
- 选中库的检索按 library_ids=[该库] 发起；
- 定向检索失败降级为只注入 pending，不中断本轮；
- pending 待注入内容不属于任何知识库：始终注入、不受任何库的 AI 授权开关控制；
  显式选库的轮仍按该库授权门禁决定要不要检索（未授权不检索）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.events import new_event
from src.kernel.context import RAG_K, ContextBuilder

SID = "timeline"


class _Session:
    def history_budget(self, budget, **kwargs):
        return []


class _Retriever:
    def __init__(self, hits=(), *, fail=False):
        self.hits = list(hits)
        self.calls: list[tuple] = []
        self.fail = fail

    def retrieve(self, query, **kwargs):
        self.calls.append((query, kwargs))
        if self.fail:
            raise RuntimeError("检索后端不可用")
        return list(self.hits)


def _chunk(text: str):
    return SimpleNamespace(content=text, metadata={"source": "knowledge"})


def _pending_chunk(text: str, scope: str | None = "permanent", *, kind: str = "fulltext"):
    """KnowledgeBase.pending_injections 产出的 Chunk 形态（单时间线恒为 permanent）。"""
    metadata = {"source": "knowledge", "kb_id": "", "title": "资料", "injected": kind}
    if scope is not None:
        metadata["scope"] = scope
    return SimpleNamespace(content=text, metadata=metadata)


def _event(**payload):
    return new_event("message", SID, role="user", content="问题原文", channel="web", **payload)


def test_a_turn_without_a_selected_library_injects_only_pending():
    retriever = _Retriever([_chunk("不该出现")])
    pending = [_chunk("待注入资料")]
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, pending_source=lambda _event: pending)

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == pending
    assert retriever.calls == []


def test_a_selected_library_turn_puts_that_librarys_hits_before_pending():
    hit, pending = _chunk("库内命中"), _chunk("待注入资料")
    retriever = _Retriever([hit])
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, pending_source=lambda _event: [pending])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [hit, pending]
    assert retriever.calls == [("问题原文", {"k": RAG_K, "library_ids": ["lib_a"]})]


def test_a_failing_library_retrieval_degrades_to_pending():
    pending = [_chunk("待注入资料")]
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=_Retriever(fail=True), pending_source=lambda _event: pending)

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == pending


class _Gate:
    def __init__(self, authorised=(), *, fail=False):
        self.authorised = set(authorised)
        self.fail = fail
        self.calls: list[str] = []

    def is_authorised(self, library_id):
        self.calls.append(library_id)
        if self.fail:
            raise RuntimeError("授权门禁不可用")
        return library_id in self.authorised


def test_unauthorised_selected_library_skips_retrieval_but_keeps_pending():
    """选中库未授权：不检索该库，但待注入内容（不属于任何库）照常注入。"""
    hit, pending = _chunk("库内命中"), _pending_chunk("待注入资料")
    retriever = _Retriever([hit])
    gate = _Gate(authorised=())
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=gate,
        pending_source=lambda _event: [pending])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [pending]
    assert retriever.calls == []
    assert gate.calls == ["lib_a"]


def test_authorised_libraries_retrieve_as_before():
    hit, pending = _chunk("库内命中"), _pending_chunk("待注入资料")
    retriever = _Retriever([hit])
    gate = _Gate(authorised=("lib_a",))
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=gate,
        pending_source=lambda _event: [pending])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [hit, pending]


def test_gate_failure_skips_retrieval_but_keeps_pending():
    hit, pending = _chunk("库内命中"), _pending_chunk("待注入资料")
    retriever = _Retriever([hit])
    gate = _Gate(fail=True)
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=gate,
        pending_source=lambda _event: [pending])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [pending]
    assert retriever.calls == []
    assert gate.calls == ["lib_a"]


def test_unauthorised_library_does_not_append_its_system_prompt():
    gate = _Gate(authorised=())
    plan = SimpleNamespace(system_prompt="选中库的追加提示词", max_context_chars=4000)
    builder = ContextBuilder(
        "灵魂", access_gate=gate, generation_plan_source=lambda _lib: plan)

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert "选中库的追加提示词" not in ctx.system


# ---- pending 注入不依赖任何库授权 ------------------------------------------------


def test_pending_is_injected_without_any_library_authorisation():
    """待注入内容不属于任何知识库：没有任何库授权（或门禁故障）也照常注入，且不询问门禁。"""
    small = _pending_chunk("永久上传的小文件全文", "permanent")
    summary = _pending_chunk("永久上传的中档文件摘要", "permanent", kind="summary")
    for gate in (_Gate(authorised=()), _Gate(fail=True)):
        builder = ContextBuilder(
            "灵魂", access_gate=gate,
            pending_source=lambda _event: [small, summary])

        ctx = builder.build(_Session(), _event())

        assert ctx.injected == [small, summary]  # 顺序与内容原样
        assert gate.calls == []  # 完全不询问任何库的授权


class _NullCollections:
    """KnowledgeBase.ingest 只需要写入面；本用例不落任何真实存储。"""

    def add_documents(self, *args, **kwargs):
        pass

    def collection_names(self):
        return []


def test_real_pending_uploads_are_injected_regardless_of_library_authorisation(monkeypatch):
    """端到端：真实 KnowledgeBase 的待注入态（小档全文、中档摘要）经真实
    ContextBuilder——不管库授权状态如何（空授权/门禁故障/只有别的库授权）都注入；
    会话临时作用域创建已被拒绝（单时间线）。"""
    from src.knowledge.base import KnowledgeBase
    from src.knowledge.config import KnowledgeConfig
    from src.storage import extension as extension_unit
    from src.storage.file_parser import parse

    # KnowledgeBase 构造会登记进程级 file_search 槽位：用例结束后复原
    monkeypatch.setattr(extension_unit, "_fs_backend", extension_unit._fs_backend)
    kb = KnowledgeBase(_NullCollections(), config=KnowledgeConfig())
    kb.ingest(parse("短文件：保险箱密码是 4711。".encode("utf-8"), "small.txt"), scope="")
    medium_text = "中等文件第一节。" + "这里是中等长度的正文内容，用于摘要。" * 400
    kb.ingest(parse(medium_text.encode("utf-8"), "medium.txt"),
              scope="permanent", filename="medium.txt")
    with pytest.raises(ValueError, match="会话临时作用域已下线"):
        kb.ingest(parse("会话附件：我的临时笔记。".encode("utf-8"), "att.txt"),
                  scope="session:s1")

    def injected_texts(gate):
        builder = ContextBuilder(
            "灵魂", access_gate=gate, pending_source=lambda _event: kb.pending_injections())
        event = new_event("message", SID, role="user", content="随便聊聊", channel="web")
        return [chunk.content for chunk in builder.build(_Session(), event).injected]

    for gate in (_Gate(authorised=()), _Gate(fail=True), _Gate(authorised=("diary",))):
        texts = injected_texts(gate)
        assert any("保险箱密码" in text for text in texts)
        assert any("中等文件第一节" in text for text in texts)
        assert gate.calls == []