"""ContextBuilder 的注入段：只有 pending 资料与「选中知识库」的定向检索两路。

冻结的契约：
- 没有每轮 query 检索（普通提炼记忆已退场）；
- 显式选库的轮（payload.library_id）才向知识检索器要该库的命中，排在 pending 之前；
- 选中库的检索按 library_ids=[该库] 发起；
- 定向检索失败降级为只注入 pending，不中断本轮；
- pending 有库授权门禁：本会话自己的附件（scope='session:<sid>'）
  不经门禁，其余条目（永久上传）属于 default 库，default 未授权或门禁判定失败时不注入。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.events import new_event
from src.kernel.context import RAG_K, ContextBuilder

SID = "ses_context_injection"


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


def _pending_chunk(text: str, scope: str | None, *, kind: str = "fulltext"):
    """KnowledgeBase.pending_injections 产出的 Chunk 形态（scope 为 'permanent' 或
    'session:<sid>'）；scope=None 表示来源没有带 scope 键。"""
    metadata = {"source": "knowledge", "kb_id": "", "title": "资料", "injected": kind}
    if scope is not None:
        metadata["scope"] = scope
    return SimpleNamespace(content=text, metadata=metadata)


def _attachment(text: str):
    """本会话（SID）自己的附件：待注入态里唯一不经库授权门禁的条目。"""
    return _pending_chunk(text, f"session:{SID}")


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
    """pending 是本会话自己的附件（scope='session:<sid>'）：不经库授权门禁，
    所以只询问选中库一次。"""
    hit, pending = _chunk("库内命中"), _attachment("待注入资料")
    retriever = _Retriever([hit])
    gate = _Gate(authorised=())
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=gate,
        pending_source=lambda _event: [pending])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [pending]
    assert retriever.calls == []
    assert gate.calls == ["lib_a"]


def test_authorised_selected_library_retrieves_as_before():
    hit, pending = _chunk("库内命中"), _attachment("待注入资料")
    retriever = _Retriever([hit])
    gate = _Gate(authorised=("lib_a",))
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=gate,
        pending_source=lambda _event: [pending])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [hit, pending]


def test_access_gate_failure_is_treated_as_unauthorised():
    hit, pending = _chunk("库内命中"), _attachment("待注入资料")
    retriever = _Retriever([hit])
    gate = _Gate(fail=True)
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=retriever, access_gate=gate,
        pending_source=lambda _event: [pending])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [pending]


def test_unauthorised_library_does_not_append_its_system_prompt():
    gate = _Gate(authorised=())
    plan = SimpleNamespace(system_prompt="选中库的追加提示词", max_context_chars=4000)
    builder = ContextBuilder(
        "灵魂", access_gate=gate, generation_plan_source=lambda _lib: plan)

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert "选中库的追加提示词" not in ctx.system


# ---- pending 注入与库授权 ---------------------------------------------------------
# pending 不只是会话附件：不带会话作用域的上传（scope='permanent'）的小档全文与
# 中/大档摘要同样在待注入态里，并注入每个会话；它们属于 default 库。default 库被
# 撤销授权后，这些条目不能再进模型调用；只有本会话自己的附件（scope='session:<sid>'）
# 不是库内容，不经授权门禁。


def test_permanent_pending_chunks_are_dropped_when_default_library_is_unauthorised():
    small = _pending_chunk("永久上传的小文件全文", "permanent")
    summary = _pending_chunk("永久上传的中档文件摘要", "permanent", kind="summary")
    attachment = _attachment("本会话附件")
    gate = _Gate(authorised=())
    builder = ContextBuilder(
        "灵魂", access_gate=gate,
        pending_source=lambda _event: [small, attachment, summary])

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == [attachment]
    assert gate.calls == ["default"]  # 只为 default 库询问一次门禁


def test_default_library_authorisation_keeps_the_permanent_pending_chunks():
    small = _pending_chunk("永久上传的小文件全文", "permanent")
    summary = _pending_chunk("永久上传的中档文件摘要", "permanent", kind="summary")
    attachment = _attachment("本会话附件")
    gate = _Gate(authorised=("default",))
    builder = ContextBuilder(
        "灵魂", access_gate=gate,
        pending_source=lambda _event: [small, attachment, summary])

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == [small, attachment, summary]  # 授权后顺序与内容原样


def test_gate_failure_drops_permanent_pending_chunks_but_keeps_this_sessions_attachment():
    small = _pending_chunk("永久上传的小文件全文", "permanent")
    attachment = _attachment("本会话附件")
    builder = ContextBuilder(
        "灵魂", access_gate=_Gate(fail=True),
        pending_source=lambda _event: [small, attachment])

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == [attachment]


def test_this_sessions_attachment_alone_never_consults_the_gate():
    attachment = _attachment("本会话附件")
    gate = _Gate(authorised=())
    builder = ContextBuilder(
        "灵魂", access_gate=gate, pending_source=lambda _event: [attachment])

    ctx = builder.build(_Session(), _event())

    assert ctx.injected == [attachment]
    assert gate.calls == []


@pytest.mark.parametrize("scope", ["permanent", "session:ses_other", "", None])
def test_a_pending_chunk_not_scoped_to_this_session_needs_the_default_library(scope):
    """条目作用域不是本会话（长期、别的会话、空值、缺 scope 键）一律按 default 库
    内容处理：来源不明不能当会话附件放行（失败关闭）。"""
    foreign = _pending_chunk("来源不是本会话的待注入资料", scope)
    denied = ContextBuilder(
        "灵魂", access_gate=_Gate(authorised=()), pending_source=lambda _event: [foreign])
    allowed = ContextBuilder(
        "灵魂", access_gate=_Gate(authorised=("default",)),
        pending_source=lambda _event: [foreign])

    assert denied.build(_Session(), _event()).injected == []
    assert allowed.build(_Session(), _event()).injected == [foreign]


def test_selected_library_authorisation_does_not_open_the_default_library_for_pending():
    hit = _chunk("库内命中")
    small = _pending_chunk("永久上传的小文件全文", "permanent")
    attachment = _attachment("本会话附件")
    gate = _Gate(authorised=("lib_a",))
    builder = ContextBuilder(
        "灵魂", knowledge_retriever=_Retriever([hit]), access_gate=gate,
        pending_source=lambda _event: [small, attachment])

    ctx = builder.build(_Session(), _event(library_id="lib_a"))

    assert ctx.injected == [hit, attachment]
    assert gate.calls == ["lib_a", "default"]


class _NullCollections:
    """KnowledgeBase.ingest 只需要写入面；本用例不落任何真实存储。"""

    def add_documents(self, *args, **kwargs):
        pass

    def collection_names(self):
        return []


def test_real_pending_uploads_follow_the_default_library_gate_in_every_session(monkeypatch):
    """端到端：真实 KnowledgeBase 的待注入态（不带作用域的小档全文、长期中档摘要、
    会话附件）经真实 ContextBuilder——default 库被撤销时，长期上传在本会话和别的
    会话里都不再注入，会话附件只在它自己的会话里可见；重新授权后长期上传恢复。
    同时钉住 pending_injections 的 metadata.scope 与门禁规则之间的契约。"""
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
    kb.ingest(parse("会话附件：我的临时笔记。".encode("utf-8"), "att.txt"), scope="session:s1")

    def injected_texts(gate, session_id):
        builder = ContextBuilder(
            "灵魂", access_gate=gate,
            pending_source=lambda event: kb.pending_injections(session_id=event.session_id))
        event = new_event("message", session_id, role="user", content="随便聊聊", channel="web")
        return [chunk.content for chunk in builder.build(_Session(), event).injected]

    revoked = _Gate(authorised=())
    for session_id in ("s1", "other"):
        texts = injected_texts(revoked, session_id)
        assert not any("保险箱密码" in text or "中等文件第一节" in text for text in texts)
    assert any("会话附件" in text for text in injected_texts(revoked, "s1"))
    assert not any("会话附件" in text for text in injected_texts(revoked, "other"))

    granted = _Gate(authorised=("default",))
    for session_id in ("s1", "other"):
        texts = injected_texts(granted, session_id)
        assert any("保险箱密码" in text for text in texts)
        assert any("中等文件第一节" in text for text in texts)
