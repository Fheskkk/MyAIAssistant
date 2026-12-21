"""AI 文档区工具面：注册、注入、权限矩阵（主对话可写 / 任务体只读）。"""

from __future__ import annotations

import asyncio

import pytest

from src.kernel import task_runner
from src.notes import NotesStore
from src.tools import builtin, families, notes_tools
from src.tools import registry as tools_registry


class _Storage:
    def __init__(self, root) -> None:
        self.root = str(root)
        self.events: list = []

    async def append(self, event) -> None:
        self.events.append(event)


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch):
    """ToolExecutor 构造会改 builtin 的进程级槽位：在副本上做，且复位笔记注入。"""
    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))
    yield
    notes_tools.bind(None)


@pytest.fixture
def store(tmp_path) -> NotesStore:
    store = NotesStore(tmp_path / "data")
    notes_tools.bind(store)
    return store


def _execute(executor, name, args, call_id="call_1"):
    return asyncio.run(executor.execute(call_id, name, args, "ses_x"))


def test_all_notes_tools_are_registered_with_descriptions():
    assert families.NOTES_TOOL_NAMES == frozenset({
        "notes_list", "notes_read", "notes_search", "notes_write", "notes_mkdir",
        "notes_move", "notes_delete", "notes_restore",
        "notes_trash_list", "notes_trash_empty",
    })
    assert families.NOTES_READ_TOOL_NAMES == frozenset({
        "notes_list", "notes_read", "notes_search", "notes_trash_list",
    })
    assert families.NOTES_READ_TOOL_NAMES <= families.NOTES_TOOL_NAMES
    assert families.NOTES_TOOL_NAMES <= set(tools_registry.REGISTRY)
    for name in families.NOTES_TOOL_NAMES:
        entry = tools_registry.REGISTRY[name]
        assert entry.schema.name == name
        assert "笔记" in entry.schema.description
        assert entry.schema.description.strip()


def test_unbound_store_degrades_to_ok_false(tmp_path):
    notes_tools.bind(None)
    executor = tools_registry.ToolExecutor(_Storage(tmp_path), whitelist=families.NOTES_TOOL_NAMES)
    event = _execute(executor, "notes_list", {})
    assert event.payload["ok"] is False
    assert "未接入" in event.payload["result"]


def test_write_read_list_through_the_executor(store, tmp_path):
    executor = tools_registry.ToolExecutor(
        _Storage(tmp_path), whitelist=families.NOTES_TOOL_NAMES)

    written = _execute(executor, "notes_write", {
        "path": "周报/2026-12.md", "content": "# 复盘\n正文", "mode": "create"})
    assert written.payload["ok"] is True, written.payload
    assert "已写入" in written.payload["result"]

    listing = _execute(executor, "notes_list", {"path": "周报"})
    assert "2026-12.md" in listing.payload["result"]

    read = _execute(executor, "notes_read", {"path": "周报/2026-12.md"})
    assert read.payload["ok"] is True
    assert "复盘" in read.payload["result"]

    created = _execute(executor, "notes_mkdir", {"path": "灵感"})
    assert "已创建目录" in created.payload["result"]

    moved = _execute(executor, "notes_move", {
        "from_path": "周报/2026-12.md", "to_path": "灵感/想法.md"})
    assert "已移动" in moved.payload["result"]

    deleted = _execute(executor, "notes_delete", {"path": "灵感/想法.md"})
    assert "回收站" in deleted.payload["result"]

    restored = _execute(executor, "notes_restore", {"path": "灵感/想法.md"})
    assert "已恢复" in restored.payload["result"]

    found = _execute(executor, "notes_search", {"query": "复盘"})
    assert found.payload["ok"] is True
    assert "灵感/想法.md:1:" in found.payload["result"]

    empty_confirm = _execute(executor, "notes_trash_empty", {})
    assert empty_confirm.payload["ok"] is False
    assert "未删除" in empty_confirm.payload["result"]


def test_path_traversal_is_rejected_not_ok(tmp_path, store):
    executor = tools_registry.ToolExecutor(
        _Storage(tmp_path), whitelist=families.NOTES_TOOL_NAMES)
    event = _execute(executor, "notes_write", {"path": "../../etc/x.md", "content": "x"})
    assert event.payload["ok"] is False
    # 拒绝文案固定、不含绝对路径
    assert "/etc" not in event.payload["result"]
    assert "路径" in event.payload["result"]


def test_main_dialogue_can_write_but_task_body_is_read_only(store, tmp_path):
    dialogue = tools_registry.ToolExecutor(
        _Storage(tmp_path), whitelist=families.NOTES_TOOL_NAMES)
    dialogue_names = {schema.name for schema in dialogue.render_schemas()}
    assert families.NOTES_TOOL_NAMES <= dialogue_names
    assert "notes_trash_empty" in dialogue_names

    # 派发任务体：写类/不可逆工具进 blocked（模型可见面也被剔掉）
    blocked = families.NOTES_TOOL_NAMES - families.NOTES_READ_TOOL_NAMES
    assert "notes_trash_empty" in blocked
    task_executor = tools_registry.ToolExecutor(_Storage(tmp_path), blocked=blocked)
    visible = {schema.name for schema in task_executor.render_schemas()}
    assert visible & blocked == set()
    assert {"notes_list", "notes_read", "notes_search", "notes_trash_list"} <= visible

    event = _execute(task_executor, "notes_write", {"path": "a.md", "content": "x"})
    assert event.payload["ok"] is False
    assert "拒绝" in event.payload["result"]

    store.write("a.md", "正文关键词")
    search = _execute(task_executor, "notes_search", {"query": "关键词"})
    assert search.payload["ok"] is True
    assert "a.md:1:" in search.payload["result"]
    trash = _execute(task_executor, "notes_trash_list", {})
    assert trash.payload["ok"] is True
    empty = _execute(task_executor, "notes_trash_empty", {"confirm": True})
    assert empty.payload["ok"] is False
    assert "拒绝" in empty.payload["result"]


def test_autonomous_ring_only_exposes_read_only_notes(store, tmp_path):
    executor = tools_registry.ToolExecutor(
        _Storage(tmp_path), whitelist=task_runner.AUTONOMOUS_TOOL_WHITELIST)
    names = {schema.name for schema in executor.render_schemas()}
    assert {"notes_list", "notes_read", "notes_search", "notes_trash_list"} <= names
    assert names & (families.NOTES_TOOL_NAMES - families.NOTES_READ_TOOL_NAMES) == set()

    store.write("a.md", "正文")
    read = _execute(executor, "notes_read", {"path": "a.md"})
    assert read.payload["ok"] is True

    found = _execute(executor, "notes_search", {"query": "正文"})
    assert found.payload["ok"] is True
    assert "a.md:1:" in found.payload["result"]

    store.delete("a.md")
    trash = _execute(executor, "notes_trash_list", {})
    assert trash.payload["ok"] is True
    assert "a.md" in trash.payload["result"]

    refused = _execute(executor, "notes_write", {"path": "b.md", "content": "x"})
    assert refused.payload["ok"] is False
    assert "白名单" in refused.payload["result"]

    refused_empty = _execute(
        executor, "notes_trash_empty", {"confirm": True})
    assert refused_empty.payload["ok"] is False
    assert "白名单" in refused_empty.payload["result"]
    # 白名单拒绝的工具本体零触达：回收站记录仍在
    assert store._trash_records()


def test_trash_tools_through_executor(store, tmp_path):
    executor = tools_registry.ToolExecutor(
        _Storage(tmp_path), whitelist=families.NOTES_TOOL_NAMES)
    store.write("a.md", "内容")
    store.delete("a.md")

    listed = _execute(executor, "notes_trash_list", {})
    assert listed.payload["ok"] is True
    assert "a.md" in listed.payload["result"] and "剩余" in listed.payload["result"]

    refused = _execute(executor, "notes_trash_empty", {"confirm": False})
    assert refused.payload["ok"] is False
    assert "未删除" in refused.payload["result"]
    assert store._trash_records()
    for bad in ("true", 1, "yes", "on"):
        rejected = _execute(executor, "notes_trash_empty", {"confirm": bad})
        assert rejected.payload["ok"] is False
        assert "未删除" in rejected.payload["result"]
    assert store._trash_records()

    emptied = _execute(executor, "notes_trash_empty", {"confirm": True})
    assert emptied.payload["ok"] is True
    assert "已清空" in emptied.payload["result"]
    again = _execute(executor, "notes_trash_list", {})
    assert again.payload["result"] == "回收站是空的"
    restore = _execute(executor, "notes_restore", {"path": "a.md"})
    assert restore.payload["ok"] is False
    assert "没有这篇笔记" in restore.payload["result"]


def test_unexpected_store_exception_is_masked_from_model(store, tmp_path, monkeypatch):
    executor = tools_registry.ToolExecutor(
        _Storage(tmp_path), whitelist=families.NOTES_TOOL_NAMES)

    def boom(_path=""):
        raise RuntimeError("内部细节不应外泄")

    monkeypatch.setattr(store, "list_text", boom)
    event = _execute(executor, "notes_list", {})
    assert event.payload["ok"] is False
    assert event.payload["result"] == "笔记区暂时不可用，请稍后重试"
    assert "RuntimeError" not in event.payload["result"]
    assert "内部细节" not in event.payload["result"]


def test_search_and_trash_list_outputs_stay_under_result_limit(store, tmp_path):
    lines = "\n".join(f"关键字 {index} " + "x" * 80 for index in range(180))
    store.write("长文.md", lines)
    executor = tools_registry.ToolExecutor(
        _Storage(tmp_path), whitelist=families.NOTES_TOOL_NAMES)

    found = _execute(executor, "notes_search", {"query": "关键字"})
    assert found.payload["ok"] is True
    assert len(found.payload["result"]) < 8000

    store.delete("长文.md")
    listed = _execute(executor, "notes_trash_list", {})
    assert listed.payload["ok"] is True
    assert len(listed.payload["result"]) < 8000
