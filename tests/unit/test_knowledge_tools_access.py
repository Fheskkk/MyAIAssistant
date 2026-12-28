"""knowledge_search/knowledge_read 的授权过滤（src.main 后端 + src.tools.builtin 工具面）。

只用内存替身：不连 PostgreSQL。后端函数（_knowledge_search_backend/
_knowledge_read_backend）与挂在 storage/extension 槽位上的工具面分两段测试。
"""

from __future__ import annotations

import asyncio

import pytest

from src.storage import extension as extension_unit
from src.tools import builtin


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


@pytest.fixture
def isolated_extension_slots(monkeypatch):
    """槽位是模块级全局：在原值上复原，不污染其他用例。"""
    search = extension_unit._ks_backend
    read = extension_unit._kread_backend
    yield
    extension_unit._ks_backend = search
    extension_unit._kread_backend = read


def _chunk(doc_id, seq, *, library_id="default", filename="甲.txt", content="正文内容"):
    from types import SimpleNamespace

    return SimpleNamespace(
        content=content,
        metadata={"doc_id": doc_id, "seq": seq, "library_id": library_id, "filename": filename},
    )


class _Retriever:
    name = "pg_knowledge"

    def __init__(self, hits=()):
        self.hits = list(hits)
        self.calls: list[tuple] = []

    def retrieve(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return list(self.hits)


class _Access:
    def __init__(self, authorised=()):
        self.authorised = frozenset(authorised)

    def is_authorised(self, library_id):
        return library_id in self.authorised

    def authorised_ids(self):
        return self.authorised


# ---------------------------------------------------------------- _knowledge_search_backend


def test_search_without_library_id_only_queries_authorised_libraries(main_module):
    retriever = _Retriever([_chunk("d1", 0, library_id="lib_a")])
    access = _Access(authorised=("lib_a", "lib_b"))
    backend = main_module._knowledge_search_backend(retriever, access)

    result = backend("问题", 5, None)

    assert retriever.calls == [("问题", {"k": 5, "library_ids": ["lib_a", "lib_b"]})]
    assert "位置=d1#0" in result


def test_search_without_library_id_and_empty_authorised_set_skips_the_retriever(main_module):
    retriever = _Retriever([_chunk("d1", 0)])
    access = _Access(authorised=())
    backend = main_module._knowledge_search_backend(retriever, access)

    result = backend("问题", 5, None)

    assert retriever.calls == []
    assert result == "（没有检索到相关知识。）"


def test_search_with_unauthorised_explicit_library_id_skips_the_retriever(main_module):
    retriever = _Retriever([_chunk("d1", 0, library_id="lib_a")])
    access = _Access(authorised=("lib_b",))
    backend = main_module._knowledge_search_backend(retriever, access)

    result = backend("问题", 5, "lib_a")

    assert retriever.calls == []
    assert result == "（该知识库未授权 AI 访问；需要时请用户在「知识库」页打开授权。）"


def test_search_with_authorised_explicit_library_id_queries_only_that_library(main_module):
    retriever = _Retriever([_chunk("d1", 0, library_id="lib_a")])
    access = _Access(authorised=("lib_a", "lib_b"))
    backend = main_module._knowledge_search_backend(retriever, access)

    backend("问题", 5, "lib_a")

    assert retriever.calls == [("问题", {"k": 5, "library_ids": ["lib_a"]})]


def test_search_hit_header_uses_real_doc_id_and_seq(main_module):
    retriever = _Retriever([_chunk("kdoc_abc", 3, library_id="lib_a", filename="手册.md")])
    access = _Access(authorised=("lib_a",))
    backend = main_module._knowledge_search_backend(retriever, access)

    result = backend("问题", 5, "lib_a")

    assert "[1] 库=lib_a · 文件=手册.md · 位置=kdoc_abc#3" in result


# ----------------------------------------------------------------- _knowledge_read_backend


class _Store:
    def __init__(self, docs=None, windows=None, *, get_fail=False, window_fail=False):
        self.docs = docs or {}
        self.windows = windows or {}
        self.get_fail = get_fail
        self.window_fail = window_fail
        self.get_calls: list[str] = []
        self.window_calls: list[tuple] = []

    def get(self, doc_id):
        self.get_calls.append(doc_id)
        if self.get_fail:
            raise RuntimeError("pg down")
        return self.docs.get(doc_id)

    def read_window(self, doc_id, seq, *, direction="around", count=3):
        self.window_calls.append((doc_id, seq, direction, count))
        if self.window_fail:
            raise RuntimeError("pg down")
        return self.windows.get((doc_id, seq, direction, count))


def _window(doc_id="d1", library_id="lib_a", filename="甲.txt", chunks=(), total=3,
           before=False, after=False):
    return {
        "doc_id": doc_id, "library_id": library_id, "filename": filename,
        "chunk_count": total, "chunks": list(chunks),
        "has_more_before": before, "has_more_after": after,
    }


def test_read_backend_invalid_direction_is_explained(main_module):
    store = _Store()
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))
    result = backend("d1", 0, direction="sideways")
    assert "direction" in result
    assert store.get_calls == []  # 参数校验先于任何查询


def test_read_backend_invalid_count_is_explained(main_module):
    store = _Store()
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))
    assert "count" in backend("d1", 0, count=0)
    assert "count" in backend("d1", 0, count=9)


def test_read_backend_unknown_doc_says_not_found(main_module):
    store = _Store(docs={})
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))
    assert backend("ghost", 0) == "（没有找到这份资料。）"


def test_read_backend_non_ready_doc_says_not_found(main_module):
    store = _Store(docs={"d1": {"status": "failed", "library_id": "lib_a"}})
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))
    assert backend("d1", 0) == "（没有找到这份资料。）"


def test_read_backend_unauthorised_library_gives_the_same_sentence_as_search(main_module):
    store = _Store(docs={"d1": {"status": "ready", "library_id": "lib_a"}})
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_b",)))
    assert backend("d1", 0) == "（该知识库未授权 AI 访问；需要时请用户在「知识库」页打开授权。）"
    assert store.window_calls == []  # 未授权不读窗口


def test_read_backend_renders_header_hint_and_chunks(main_module):
    store = _Store(
        docs={"d1": {"status": "ready", "library_id": "lib_a"}},
        windows={("d1", 2, "around", 3): _window(
            chunks=[{"seq": 1, "text": "第二段"}, {"seq": 2, "text": "第三段"}, {"seq": 3, "text": "第四段"}],
            total=6, before=True, after=True,
        )},
    )
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))

    result = backend("d1", 2)

    assert "第 2–4 段，共 6 段" in result
    assert "前面还有内容。" in result and "后面还有内容。" in result
    assert "[d1#1]\n第二段" in result and "[d1#3]\n第四段" in result


def test_read_backend_window_none_after_known_doc_says_not_found(main_module):
    store = _Store(docs={"d1": {"status": "ready", "library_id": "lib_a"}},
                   windows={})
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))

    assert backend("d1", 999) == "（没有找到这份资料。）"


def test_read_backend_get_failure_degrades(main_module):
    store = _Store(get_fail=True)
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))
    result = backend("d1", 0)
    assert "失败" in result


def test_read_backend_window_failure_degrades(main_module):
    store = _Store(
        docs={"d1": {"status": "ready", "library_id": "lib_a"}}, window_fail=True,
    )
    backend = main_module._knowledge_read_backend(store, _Access(authorised=("lib_a",)))
    result = backend("d1", 0)
    assert "失败" in result


def test_render_knowledge_window_stops_at_6000_chars_and_states_the_range(main_module):
    chunks = [{"seq": i, "text": "字" * 2000} for i in range(4)]
    window = _window(chunks=chunks, total=4)

    result = main_module._render_knowledge_window(window)

    assert "[d1#0]" in result and "[d1#1]" in result
    assert "[d1#3]" not in result  # 累计超过 6000 字上限后不再追加
    assert "只显示到第" in result


# ----------------------------------------------------------------- 工具面（storage/extension 槽位）


def test_knowledge_search_tool_uses_the_registered_backend(isolated_extension_slots):
    calls = []

    def backend(query, k, library_id):
        calls.append((query, k, library_id))
        return "后端结果"

    extension_unit.set_knowledge_search_backend(backend)

    result = builtin.knowledge_search("问题", k=3, library_id="lib_a")

    assert result == "后端结果"
    assert calls == [("问题", 3, "lib_a")]


def test_knowledge_search_tool_degrades_when_backend_missing(isolated_extension_slots):
    extension_unit.set_knowledge_search_backend(None)
    extension_unit._ks_backend = None

    result = builtin.knowledge_search("问题")

    assert "未接入" in result


def test_knowledge_read_tool_uses_the_registered_backend(isolated_extension_slots):
    calls = []

    def backend(doc_id, seq, direction, count):
        calls.append((doc_id, seq, direction, count))
        return "续读结果"

    extension_unit.set_knowledge_read_backend(backend)

    result = builtin.knowledge_read("d1", 2, direction="after", count=5)

    assert result == "续读结果"
    assert calls == [("d1", 2, "after", 5)]


def test_knowledge_read_tool_degrades_when_backend_missing(isolated_extension_slots):
    extension_unit._kread_backend = None

    result = builtin.knowledge_read("d1", 0)

    assert "未接入" in result


def test_knowledge_read_tool_degrades_when_backend_raises(isolated_extension_slots):
    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    extension_unit.set_knowledge_read_backend(boom)

    result = builtin.knowledge_read("d1", 0)

    assert "失败" in result
