"""工具家族统一（A6）：知识工具单一来源，主对话与任务执行体同名同形。

守护三件事：
1. 知识工具名只有一份（`src/tools/families.py`），builtin / 主对话白名单 / 任务执行体
   白名单都从它取，不再各写一份；
2. 旧 `file_search` 工具名已下线，大文件检索统一为
   `knowledge_search(scope="files")`；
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
    assert families.KNOWLEDGE_TOOL_NAMES == frozenset({
        "knowledge_libraries", "knowledge_search", "knowledge_read"})
    # builtin 的常量就是家族源（不是第二份拷贝）
    assert builtin.KNOWLEDGE_TOOL_NAMES is families.KNOWLEDGE_TOOL_NAMES


def test_both_execution_bodies_whitelist_the_same_knowledge_tools(main_module):
    dialogue = main_module._dialogue_tool_whitelist()
    autonomous = task_runner.AUTONOMOUS_TOOL_WHITELIST

    assert families.KNOWLEDGE_TOOL_NAMES <= dialogue
    assert families.KNOWLEDGE_TOOL_NAMES <= autonomous
    assert families.NOTES_READ_TOOL_NAMES <= autonomous
    # 同一能力同一名字：知识家族与笔记只读之外只剩基础只读集
    assert (autonomous - families.KNOWLEDGE_TOOL_NAMES
            - families.NOTES_READ_TOOL_NAMES) == task_runner.AUTONOMOUS_BASE_TOOL_NAMES
    # 旧别名已下线：两个执行体都不再声明 file_search
    assert "file_search" not in autonomous
    assert "file_search" not in dialogue


def test_task_ring_exposes_only_the_current_knowledge_tools(
    monkeypatch, isolated_builtin_runtime
):
    monkeypatch.delitem(tools_registry.REGISTRY, "file_search", raising=False)
    executor = tools_registry.ToolExecutor(
        SimpleNamespace(root="/nonexistent/families"),
        whitelist=task_runner.AUTONOMOUS_TOOL_WHITELIST)

    names = {schema.name for schema in executor.render_schemas()}

    assert names == task_runner.AUTONOMOUS_TOOL_WHITELIST
    assert families.KNOWLEDGE_TOOL_NAMES <= names
    assert "file_search" not in names


def test_task_system_prompt_lists_the_shared_knowledge_tools():
    prompt = task_runner.render_task_system_prompt("喝水", "提醒我喝水", None)

    assert "knowledge_search" in prompt and "knowledge_read" in prompt
    assert "file_search" not in prompt


def test_file_search_tool_name_is_gone(monkeypatch):
    """旧工具名不再按需注册；同一能力只经 knowledge_search(scope=files)。"""
    monkeypatch.delitem(tools_registry.REGISTRY, "file_search", raising=False)

    assert not hasattr(builtin, "activate_file_search")
    assert not hasattr(builtin, "_file_search")
    assert "file_search" not in tools_registry.REGISTRY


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
