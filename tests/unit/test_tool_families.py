"""工具家族统一（A6）：知识工具单一来源，主对话与任务执行体同名同形。

守护三件事：
1. 知识工具名只有一份（`src/tools/families.py`），builtin / 主对话白名单 / 任务执行体
   白名单都从它取，不再各写一份；
2. `file_search` 仍是 `knowledge_search(scope="files")` 的兼容别名，注册时机不变
   （按需激活），主对话不提供该别名（避免同一能力两个名字）；
3. 任务执行体的模型可见工具面 = 白名单（含知识工具），仍是全只读。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.kernel import task_runner
from src.storage import extension as extension_unit
from src.tools import builtin, families
from src.tools import registry as tools_registry


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


@pytest.fixture
def isolated_builtin_runtime(monkeypatch):
    """ToolExecutor 构造会把 storage 绑进 builtin 运行时：在副本上进行，不污染其他用例。"""
    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))


def test_knowledge_tool_names_have_a_single_source():
    assert families.KNOWLEDGE_TOOL_NAMES == frozenset({"knowledge_search", "knowledge_read"})
    assert families.KNOWLEDGE_COMPAT_ALIAS_NAMES == frozenset({"file_search"})
    assert families.KNOWLEDGE_FAMILY_NAMES == (
        families.KNOWLEDGE_TOOL_NAMES | families.KNOWLEDGE_COMPAT_ALIAS_NAMES)
    # builtin 的常量就是家族源（不是第二份拷贝）
    assert builtin.KNOWLEDGE_TOOL_NAMES is families.KNOWLEDGE_TOOL_NAMES


def test_both_execution_bodies_whitelist_the_same_knowledge_tools(main_module):
    dialogue = main_module._dialogue_tool_whitelist()
    autonomous = task_runner.AUTONOMOUS_TOOL_WHITELIST

    assert families.KNOWLEDGE_TOOL_NAMES <= dialogue
    assert families.KNOWLEDGE_TOOL_NAMES <= autonomous
    # 同一能力同一名字：知识家族之外只剩基础只读集
    assert autonomous - families.KNOWLEDGE_FAMILY_NAMES == task_runner.AUTONOMOUS_BASE_TOOL_NAMES
    # 兼容别名只为旧提示词/旧白名单保留在任务执行体；主对话用 scope=files
    assert "file_search" in autonomous
    assert "file_search" not in dialogue


def test_task_ring_exposes_knowledge_tools_without_the_compat_alias_registered(
    monkeypatch, isolated_builtin_runtime
):
    """file_search 未按需注册时，知识工具仍然可见（白名单声明 ≠ 注册承诺）。"""
    monkeypatch.delitem(tools_registry.REGISTRY, "file_search", raising=False)
    executor = tools_registry.ToolExecutor(
        SimpleNamespace(root="/nonexistent/families"),
        whitelist=task_runner.AUTONOMOUS_TOOL_WHITELIST)

    names = {schema.name for schema in executor.render_schemas()}

    assert names == task_runner.AUTONOMOUS_TOOL_WHITELIST - {"file_search"}
    assert families.KNOWLEDGE_TOOL_NAMES <= names


def test_task_system_prompt_lists_the_shared_knowledge_tools():
    prompt = task_runner.render_task_system_prompt("喝水", "提醒我喝水", None)

    assert "knowledge_search" in prompt and "knowledge_read" in prompt
    assert "file_search" in prompt


def test_file_search_is_still_a_thin_alias_of_knowledge_search_files_scope(monkeypatch):
    calls = []

    def backend(query, doc_id):
        calls.append((query, doc_id))
        return "大文件命中"

    monkeypatch.setattr(extension_unit, "_fs_backend", extension_unit._fs_backend)
    extension_unit.set_file_search_backend(backend)

    assert builtin._file_search("报销", "doc_a") == "大文件命中"
    assert builtin._file_search("报销") == "大文件命中"
    assert calls == [("报销", "doc_a"), ("报销", None)]


def test_file_search_stays_on_demand_registered(monkeypatch):
    """注册时机不变：不在 import 时注册，只能经 activate_file_search 就位。"""
    monkeypatch.delitem(tools_registry.REGISTRY, "file_search", raising=False)

    assert "file_search" not in tools_registry.REGISTRY
    builtin.activate_file_search()
    try:
        assert "file_search" in tools_registry.REGISTRY
    finally:
        tools_registry.REGISTRY.pop("file_search", None)


class _ExecStorage:
    """ToolExecutor 的最小写入面（只记录 tool_result）。"""

    root = "/nonexistent/tool-families-exec"

    def __init__(self):
        self.events = []

    async def append(self, event):
        self.events.append(event)
        return len(self.events)


def test_both_executors_produce_the_same_result_for_the_same_knowledge_call(
    main_module, monkeypatch, isolated_builtin_runtime
):
    """同一段资料在两个执行体下走同一个工具实现：后端调用参数与结果形状逐字一致。"""
    calls = []

    def backend(query, k, library_id):
        calls.append(("search", query, k, library_id))
        return "命中 1 条：库=制度 · 文件=a.md · 位置=doc_a#2\n[doc_a#2]\n报销须三十日内提交。"

    monkeypatch.setattr(extension_unit, "_ks_backend", extension_unit._ks_backend)
    extension_unit.set_knowledge_search_backend(backend)

    async def run(whitelist):
        executor = tools_registry.ToolExecutor(_ExecStorage(), whitelist=whitelist)
        return await executor.execute(
            "call_1", "knowledge_search", {"query": "报销", "k": 3}, "ses_x")

    dialogue = asyncio.run(run(main_module._dialogue_tool_whitelist()))
    autonomous = asyncio.run(run(task_runner.AUTONOMOUS_TOOL_WHITELIST))

    assert dialogue.payload["result"] == autonomous.payload["result"]
    assert dialogue.payload["ok"] is True and autonomous.payload["ok"] is True
    assert calls == [("search", "报销", 3, None)] * 2
