"""阅读进度投影单元测试（纯逻辑，合成数据）。

后半部分是 knowledge_status 工具后端的库授权闸
（src.main._knowledge_status_backend）：只用内存替身，不连 PostgreSQL。
"""

from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from src.knowledge.reading_status import build_diary_status, render_status
from src.storage import extension as extension_unit
from src.tools import builtin


class _FakeService:
    def __init__(self, items):
        self._items = items

    def list_all(self):
        return self._items


def test_build_diary_status_counts_and_buckets():
    svc = _FakeService([
        {"date": "2026-12-01", "ai_status": "read"},
        {"date": "2026-12-02", "ai_status": "unread"},
        {"date": "2026-12-03", "ai_status": "pending_reread"},
        {"date": "2026-12-04", "ai_status": "failed"},
    ])
    status = build_diary_status(svc)
    assert status["total"] == 4
    assert status["counts"] == {"unread": 1, "read": 1, "pending_reread": 1, "failed": 1}
    assert status["unread_dates"] == ["2026-12-02"]
    assert status["pending_reread_dates"] == ["2026-12-03"]
    assert status["failed_dates"] == ["2026-12-04"]
    assert status["fully_read"] is False


def test_fully_read_and_render():
    svc = _FakeService([{"date": "2026-12-01", "ai_status": "read"}])
    status = build_diary_status(svc)
    assert status["fully_read"] is True
    text = render_status(status)
    assert "已读 1" in text and "全部文档已读完" in text
    assert "灵魂演化" in text  # 日记的「已读」= 灵魂演化已读过，标题里要说明口径


def test_render_lists_pending():
    svc = _FakeService([{"date": "2026-12-02", "ai_status": "pending_reread"}])
    text = render_status(build_diary_status(svc))
    assert "待重读日期：2026-12-02" in text


def test_empty_library_not_fully_read():
    status = build_diary_status(_FakeService([]))
    assert status["total"] == 0 and status["fully_read"] is False


# ------------------------------------------------ knowledge_status 的库授权闸


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


@pytest.fixture
def restore_status_slot():
    """knowledge_status 后端槽位是模块级全局：用例结束后复原。"""
    previous = extension_unit._kstatus_backend
    yield
    extension_unit._kstatus_backend = previous


class _CountingService(_FakeService):
    def __init__(self, items):
        super().__init__(items)
        self.list_all_calls = 0

    def list_all(self):
        self.list_all_calls += 1
        return self._items


class _Access:
    def __init__(self, authorised=()):
        self.authorised = set(authorised)
        self.asked = []

    def is_authorised(self, library_id):
        self.asked.append(library_id)
        return library_id in self.authorised


class _RaisingAccess:
    def is_authorised(self, library_id):
        raise RuntimeError("授权记录读取失败")


_DIARY_ITEMS = [
    {"date": "2026-12-01", "ai_status": "read"},
    {"date": "2026-12-02", "ai_status": "unread"},
    {"date": "2026-12-03", "ai_status": "pending_reread"},
    {"date": "2026-12-04", "ai_status": "failed"},
]


def _assert_reveals_nothing(text, service):
    """未授权时既不能出现日期与计数，也不应该去读日记列表。"""
    for leaked in ("2026-12", "共 4 篇", "已读", "未读", "待重读", "处理失败"):
        assert leaked not in text
    assert service.list_all_calls == 0


def test_status_backend_reports_progress_when_the_diary_is_authorised(main_module):
    service = _CountingService(_DIARY_ITEMS)
    access = _Access({"diary"})

    text = main_module._knowledge_status_backend(service, access)()

    assert text == render_status(build_diary_status(service))
    assert "未读日期：2026-12-02" in text and "共 4 篇" in text
    assert access.asked == ["diary"]


def test_status_backend_gives_the_knowledge_search_sentence_when_not_authorised(main_module):
    service = _CountingService(_DIARY_ITEMS)

    text = main_module._knowledge_status_backend(service, _Access(()))()

    assert text == main_module._UNAUTHORISED_LIBRARY_TEXT
    # 与 knowledge_search 对未授权库返回的是同一句（检索器不会被调用）
    search = main_module._knowledge_search_backend(object(), _Access(()))
    assert text == search("任意", 5, "diary")
    _assert_reveals_nothing(text, service)


def test_status_backend_treats_a_raising_authorisation_check_as_not_authorised(main_module):
    service = _CountingService(_DIARY_ITEMS)

    text = main_module._knowledge_status_backend(service, _RaisingAccess())()

    assert text == main_module._UNAUTHORISED_LIBRARY_TEXT
    _assert_reveals_nothing(text, service)


def test_status_backend_without_an_access_object_fails_closed(main_module):
    service = _CountingService(_DIARY_ITEMS)

    text = main_module._knowledge_status_backend(service, None)()

    assert text == main_module._UNAUTHORISED_LIBRARY_TEXT
    _assert_reveals_nothing(text, service)


def test_status_backend_checks_authorisation_at_call_time(main_module):
    """同一个后端实例：授权与撤销都立即生效，不在装配时快照。"""
    service = _CountingService(_DIARY_ITEMS)
    access = _Access(())
    backend = main_module._knowledge_status_backend(service, access)

    assert backend() == main_module._UNAUTHORISED_LIBRARY_TEXT
    access.authorised.add("diary")
    assert "未读日期：2026-12-02" in backend()
    access.authorised.discard("diary")
    assert backend() == main_module._UNAUTHORISED_LIBRARY_TEXT


def test_knowledge_status_tool_goes_through_the_gated_backend(main_module, restore_status_slot):
    service = _CountingService(_DIARY_ITEMS)
    access = _Access(())
    extension_unit.set_knowledge_status_backend(
        main_module._knowledge_status_backend(service, access))

    assert builtin.knowledge_status() == main_module._UNAUTHORISED_LIBRARY_TEXT
    access.authorised.add("diary")
    assert "未读日期：2026-12-02" in builtin.knowledge_status()


def test_amain_registers_the_gated_backend_with_the_live_library_access(main_module):
    """_amain 无法在单测里整段运行：用 AST 钉住装配点——登记的必须是带授权闸的
    后端工厂（日记服务 + library_access），不能退回直接渲染的 lambda。"""
    tree = ast.parse(textwrap.dedent(inspect.getsource(main_module._amain)))
    registrations = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "set_knowledge_status_backend"
    ]

    assert len(registrations) == 1
    (backend_arg,) = registrations[0].args
    assert isinstance(backend_arg, ast.Call)
    assert getattr(backend_arg.func, "id", None) == "_knowledge_status_backend"
    assert [getattr(arg, "id", None) for arg in backend_arg.args] == [
        "diary_service", "library_access"]
