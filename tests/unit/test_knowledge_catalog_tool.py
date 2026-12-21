"""knowledge_libraries 目录工具：注册、授权过滤、截断与降级（服务端部分）。

覆盖四件事：
1. 工具已注册进 REGISTRY，Schema 无必填参数，描述里写明「不确定库时先看目录」；
2. 后端只列 `ai_access=true` 的库（授权口径仍来自 LibraryAccess，工具不越权），
   说明为空显示「（未填写）」；
3. 目录总长 ≤800 字符，超出按文档数/更新时间截断并注明「还有 N 个未显示」；
4. 无已授权库、库实体面缺席、后端异常都只回一句可解释说明，不编造库名。
另外守一条：加上目录工具后，`knowledge_search` 的命中仍带库名（库定位不丢）。

只用内存替身：不连 PostgreSQL，不读真实 data/。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.storage import extension as extension_unit
from src.tools import builtin, families
from src.tools import registry as tools_registry


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


@pytest.fixture
def isolated_extension_slots():
    """槽位是模块级全局：用例结束复原，不污染其他用例。"""
    original = extension_unit._klibs_backend
    yield
    extension_unit._klibs_backend = original


class _Service:
    """LibraryService 的最小读面替身：只实现 list_libraries。"""

    def __init__(self, rows, *, fail=False) -> None:
        self.rows = [dict(row) for row in rows]
        self.fail = fail
        self.calls: list = []

    def list_libraries(self, *, include_index=False, include_archived=False):
        self.calls.append((include_index, include_archived))
        if self.fail:
            raise RuntimeError("catalog down")
        return {"default_library_id": "default", "libraries": self.rows,
                "count": len(self.rows)}


def _row(library_id, *, name=None, description="", type_="text", ai_access=True,
         documents=0, updated_at="2026-12-18T00:00:00Z"):
    return {
        "library_id": library_id,
        "name": name or library_id,
        "description": description,
        "type": type_,
        "ai_access": ai_access,
        "index": {"state": "ready", "documents": documents},
        "updated_at": updated_at,
    }


# ---------------------------------------------------------------- 注册与描述


def test_tool_is_registered_without_required_parameters():
    entry = tools_registry.REGISTRY.get("knowledge_libraries")

    assert entry is not None
    assert entry.schema.parameters == {"type": "object", "properties": {}}
    assert "只返回 AI 访问已开启的库" in entry.schema.description


def test_tool_belongs_to_the_shared_knowledge_family():
    assert "knowledge_libraries" in families.KNOWLEDGE_TOOL_NAMES


def test_search_description_points_to_the_catalog_tool():
    description = tools_registry.REGISTRY["knowledge_search"].schema.description

    assert "knowledge_libraries" in description
    assert "先调用" in description
    assert "不指定库时在全部已授权库中查找" in description


def test_system_directives_mention_the_catalog_before_search():
    from src.kernel.context import SYSTEM_DIRECTIVES

    assert "knowledge_libraries" in SYSTEM_DIRECTIVES
    assert "不指定库时在所有已授权库中查找" in SYSTEM_DIRECTIVES


# ---------------------------------------------------------------- 权限过滤


def test_backend_lists_only_ai_access_libraries(main_module):
    service = _Service([
        _row("default", name="默认知识库", description="工作资料", documents=4),
        _row("diary", name="日记", ai_access=False, documents=99),
        _row("gallery", name="图库", type_="image", ai_access=False),
    ])
    backend = main_module._knowledge_libraries_backend(service)

    result = backend()

    assert "库=default" in result and "名称=默认知识库" in result
    assert "diary" not in result and "日记" not in result
    assert "gallery" not in result and "图库" not in result
    assert service.calls == [(True, False)]  # 目录要文档数，但只查一次列表


def test_backend_does_not_leak_unauthorised_names_even_when_descriptions_match(main_module):
    service = _Service([
        _row("secret", name="机密项目", description="投标底价", ai_access=False),
        _row("default", name="默认", description="公开资料"),
    ])

    result = main_module._knowledge_libraries_backend(service)()

    assert "机密项目" not in result and "投标底价" not in result
    assert "共 1 个" in result


def test_empty_description_is_marked_unfilled(main_module):
    service = _Service([_row("default", description="   ")])

    result = main_module._knowledge_libraries_backend(service)()

    assert "说明：（未填写）" in result


def test_catalog_reports_doc_count_type_and_update_date(main_module):
    service = _Service([_row("notes", name="笔记", type_="mixed", documents=12,
                             updated_at="2026-12-20T09:30:00Z")])

    result = main_module._knowledge_libraries_backend(service)()

    assert "库=notes" in result
    assert "类型=混合" in result
    assert "文档=12" in result
    assert "更新=2026-12-20" in result


# ---------------------------------------------------------------- 无库与降级


def test_no_authorised_library_returns_one_empty_sentence(main_module):
    service = _Service([_row("diary", ai_access=False)])

    result = main_module._knowledge_libraries_backend(service)()

    assert result == main_module._EMPTY_LIBRARY_CATALOG_TEXT
    assert "\n" not in result


def test_missing_service_degrades_without_inventing_libraries(main_module):
    result = main_module._knowledge_libraries_backend(None)()

    assert "未接入" in result and "不要编造" in result


def test_service_failure_degrades(main_module):
    result = main_module._knowledge_libraries_backend(_Service([], fail=True))()

    assert "失败" in result and "RuntimeError" in result


def test_tool_degrades_when_backend_slot_is_empty(isolated_extension_slots):
    extension_unit._klibs_backend = None

    result = builtin.knowledge_libraries()

    assert "未接入" in result


def test_tool_degrades_when_backend_raises(isolated_extension_slots):
    def boom():
        raise RuntimeError("boom")

    extension_unit.set_knowledge_libraries_backend(boom)

    result = builtin.knowledge_libraries()

    assert "失败" in result and "RuntimeError" in result


def test_tool_uses_the_registered_backend(isolated_extension_slots):
    calls: list = []

    def backend():
        calls.append("called")
        return "目录结果"

    extension_unit.set_knowledge_libraries_backend(backend)

    assert builtin.knowledge_libraries() == "目录结果"
    assert calls == ["called"]


# ---------------------------------------------------------------- 截断


def test_catalog_is_capped_at_800_chars_and_states_the_remainder(main_module):
    rows = [
        _row(f"lib_{index:02d}", name=f"库{index}", description="说" * 40,
             documents=index, updated_at=f"2026-12-{index:02d}T00:00:00Z")
        for index in range(1, 21)
    ]

    result = main_module._knowledge_libraries_backend(_Service(rows))()

    assert len(result) <= main_module.LIBRARY_CATALOG_BUDGET_CHARS
    assert "还有" in result and "个未显示" in result
    # 文档数多/更新的在前：lib_20 必须出现，最早、文档最少的末尾条目被截掉
    assert "库=lib_20" in result
    assert "库=lib_01" not in result
    shown = result.count("\n- 库=")
    hidden = 20 - shown
    assert f"还有 {hidden} 个未显示" in result


def test_catalog_that_fits_has_no_truncation_note(main_module):
    service = _Service([_row("default", description="短说明")])

    result = main_module._knowledge_libraries_backend(service)()

    assert "未显示" not in result
    assert len(result) <= main_module.LIBRARY_CATALOG_BUDGET_CHARS


def test_catalog_orders_by_doc_count_then_recent_update(main_module):
    service = _Service([
        _row("few_new", documents=1, updated_at="2026-12-20T00:00:00Z"),
        _row("many_old", documents=9, updated_at="2026-01-01T00:00:00Z"),
        _row("many_new", documents=9, updated_at="2026-12-19T00:00:00Z"),
    ])

    result = main_module._knowledge_libraries_backend(service)()

    order = [line.split("库=")[1].split(" ")[0] for line in result.splitlines()
             if line.startswith("- 库=")]
    assert order == ["many_new", "many_old", "few_new"]


def test_single_oversized_entry_is_trimmed_within_budget(main_module):
    """预算小到连一条都放不下时：裁掉说明尾部，仍保留库标识并给出剩余提示。"""
    rows = [{"library_id": "lib_long", "name": "长说明库", "description": "字" * 500,
             "type": "text", "doc_count": 1, "updated_at": "2026-12-20"}]

    result = main_module._render_library_catalog(rows, budget=120)

    assert len(result) <= 120
    assert "库=lib_long" in result
    assert "还有 1 个未显示" in result


# ---------------------------------------------------------------- 检索仍带库名


class _Retriever:
    def __init__(self, hits=()):
        self.hits = list(hits)

    def retrieve(self, query, **kwargs):
        return list(self.hits)


class _Access:
    def __init__(self, authorised=()):
        self.authorised = frozenset(authorised)

    def is_authorised(self, library_id):
        return library_id in self.authorised

    def authorised_ids(self):
        return self.authorised


def test_search_results_still_carry_the_library_name(main_module):
    chunk = SimpleNamespace(content="正文", metadata={
        "doc_id": "kdoc_1", "seq": 0, "library_id": "notes", "filename": "手册.md"})
    backend = main_module._knowledge_search_backend(
        _Retriever([chunk]), _Access(authorised=("notes",)))

    result = backend("问题", 5, None)

    assert "库=notes" in result and "文件=手册.md" in result
