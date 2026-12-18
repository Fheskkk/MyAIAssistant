"""对话原文工具与服务层：注册与 schema、未绑定/异常降级、参数夹取、since/until 解析。

服务层用假 indexer、假 retriever 与（需要真实组装时）极小的内存时间线；工具层用假服务。
全部是合成数据，不碰数据库与网络。
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from loguru import logger

from src.recall import reader as reader_module
from src.recall.service import RecallService, parse_time
from src.recall.types import (
    INDEX_SEPARATOR,
    READ_DIRECTIONS,
    READ_MAX_COUNT,
    ROLES,
    SEARCH_DEFAULT_K,
    SEARCH_MAX_K,
    TimelineEntry,
)
from src.tools import builtin, recall_tools
from src.tools.recall_tools import RECALL_TOOL_NAMES
from src.tools.registry import REGISTRY, ToolExecutor

CST = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _unbind_after_each_test():
    recall_tools.bind(service=None)
    yield
    recall_tools.bind(service=None)


@pytest.fixture(autouse=True)
def _isolate_builtin_runtime(monkeypatch):
    """ToolExecutor 构造会把数据根与 writer 绑进 builtin 的全局槽位：本文件的改动不外泄。"""
    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))


@pytest.fixture
def logged_warnings():
    messages: list[str] = []
    handler = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    yield messages
    logger.remove(handler)


# ============================================================ 注册与 schema


def test_conversation_search_schema():
    schema = REGISTRY["conversation_search"].schema.parameters

    assert schema["type"] == "object"
    assert schema["required"] == ["query"]
    assert set(schema["properties"]) == {"query", "k", "since", "until", "role"}
    assert schema["properties"]["query"]["type"] == "string"
    assert schema["properties"]["k"] == {"type": "integer", "minimum": 1, "maximum": SEARCH_MAX_K}
    assert schema["properties"]["since"]["type"] == "string"
    assert schema["properties"]["until"]["type"] == "string"
    assert schema["properties"]["role"] == {"type": "string", "enum": list(ROLES)}


def test_conversation_read_schema():
    schema = REGISTRY["conversation_read"].schema.parameters

    assert schema["type"] == "object"
    assert schema["required"] == ["event_id"]
    assert set(schema["properties"]) == {"event_id", "direction", "count", "part"}
    assert schema["properties"]["event_id"]["type"] == "string"
    assert schema["properties"]["direction"] == {"type": "string", "enum": list(READ_DIRECTIONS)}
    assert schema["properties"]["count"] == {"type": "integer", "minimum": 1, "maximum": READ_MAX_COUNT}
    assert schema["properties"]["part"] == {"type": "integer", "minimum": 0}


def test_descriptions_state_scope_event_id_handoff_and_the_reading_rules():
    search = REGISTRY["conversation_search"].schema.description
    read = REGISTRY["conversation_read"].schema.description

    for text in (search, read):
        assert "只含用户消息和你展示给用户的回复" in text
        assert "工具调用过程" in text and "系统提示" in text
        assert "event_id" in text and "conversation_read" in text
        assert "不要沿时间线扫读全部历史" in text  # 大跨度换检索词或加时间范围
        assert "找原因多向前读，找结果或变化多向后读" in text
        assert "只证明当时说过什么" in text
        assert "说明不确定" in text and "不要猜测补全" in text
    assert "结果里的 event_id 可交给 conversation_read 续读" in search
    assert "since" in search and "北京时间" in search
    assert "direction=message" in read


def test_soul_lookback_schemas_returns_the_same_registered_schemas():
    schemas = recall_tools.soul_lookback_schemas()

    assert {schema.name for schema in schemas} == set(RECALL_TOOL_NAMES)
    for schema in schemas:
        assert schema is REGISTRY[schema.name].schema  # 同一份定义，不另造描述


def test_bound_service_follows_bind():
    assert recall_tools.bound_service() is None

    service = FakeService()
    recall_tools.bind(service=service)
    assert recall_tools.bound_service() is service

    recall_tools.bind(service=None)
    assert recall_tools.bound_service() is None


# ============================================================ 工具层：假服务


class FakeService:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple] = []
        self.threads: list[int] = []
        self.extra: list[dict] = []  # search 收到的其余关键字参数（如 exclude_event_ids）

    def search(self, query, k=5, *, since=None, until=None, role=None, **extra):
        self.threads.append(threading.get_ident())
        self.calls.append(("search", query, k, since, until, role))
        self.extra.append(extra)
        if self.error is not None:
            raise self.error
        return "SEARCH-RESULT"

    def read(self, event_id, direction="around", count=6, part=0):
        self.threads.append(threading.get_ident())
        self.calls.append(("read", event_id, direction, count, part))
        if self.error is not None:
            raise self.error
        return "READ-RESULT"


def test_tools_return_the_degrade_text_when_the_service_is_not_bound(logged_warnings):
    outputs = [
        asyncio.run(recall_tools.conversation_search(query="海边")),
        asyncio.run(recall_tools.conversation_read(event_id="evt_1")),
    ]

    for text in outputs:
        assert text.startswith("（对话原文检索未接入：") and text.endswith("不要编造。）")
        assert "请基于当前对话回答" in text
    assert sum("服务缺席" in message for message in logged_warnings) == 2


def test_tools_delegate_to_the_service_off_the_event_loop_thread():
    service = FakeService()
    recall_tools.bind(service=service)
    loop_thread = threading.get_ident()

    found = asyncio.run(recall_tools.conversation_search(
        query="海边", k=3, since="2026-12-01", until="2026-12-02", role="user"))
    read = asyncio.run(recall_tools.conversation_read(
        event_id="evt_9", direction="after", count=4, part=2))

    assert found == "SEARCH-RESULT" and read == "READ-RESULT"
    assert service.calls == [
        ("search", "海边", 3, "2026-12-01", "2026-12-02", "user"),
        ("read", "evt_9", "after", 4, 2),
    ]
    assert all(thread != loop_thread for thread in service.threads)


def test_service_errors_degrade_to_a_failure_text_without_leaking_details(logged_warnings):
    recall_tools.bind(service=FakeService(error=RuntimeError("连接 10.0.0.8 超时")))

    outputs = [
        asyncio.run(recall_tools.conversation_search(query="海边")),
        asyncio.run(recall_tools.conversation_read(event_id="evt_1")),
    ]

    for text in outputs:
        assert text == "（对话原文检索失败：RuntimeError；请勿编造检索结果。）"
    assert any("10.0.0.8" in message for message in logged_warnings)  # 细节只进日志


def test_executor_runs_the_tools_and_pairs_the_result_event(tmp_path):
    service = FakeService()
    recall_tools.bind(service=service)
    appended = []

    async def append(event):
        appended.append(event)

    executor = ToolExecutor(SimpleNamespace(root=tmp_path / "data", append=append))

    found = asyncio.run(executor.execute("call_1", "conversation_search", {"query": "海边", "k": 2}, None))
    recall_tools.bind(service=None)
    unbound_case = asyncio.run(executor.execute("call_2", "conversation_read", {"event_id": "evt_1"}, None))

    assert found.payload["ok"] is True and found.payload["result"] == "SEARCH-RESULT"
    assert service.calls == [("search", "海边", 2, None, None, None)]
    assert unbound_case.payload["ok"] is True and "未接入" in unbound_case.payload["result"]
    assert [event.payload["call_id"] for event in appended] == ["call_1", "call_2"]


def test_search_tool_excludes_the_message_that_triggered_the_current_turn(tmp_path):
    service = FakeService()
    recall_tools.bind(service=service)
    appended = []

    async def append(event):
        appended.append(event)

    executor = ToolExecutor(SimpleNamespace(root=tmp_path / "data", append=append))

    found = asyncio.run(executor.execute(
        "call_1", "conversation_search", {"query": "海边"}, "ses_a", turn_ref="evt_question"))
    read = asyncio.run(executor.execute(
        "call_2", "conversation_read", {"event_id": "evt_1"}, "ses_a", turn_ref="evt_question"))

    assert found.payload["result"] == "SEARCH-RESULT" and read.payload["result"] == "READ-RESULT"
    assert service.extra == [{"exclude_event_ids": ("evt_question",)}]  # 续读不排除任何消息
    asyncio.run(recall_tools.conversation_search(query="山里"))  # 执行边界之外：不带排除
    assert service.extra[-1] == {}


# ============================================================ 服务层


class FakeIndexer:
    def __init__(self, calls: list, error: Exception | None = None) -> None:
        self.calls = calls
        self.error = error

    def sync(self, *, embed=True, blocking=True):
        self.calls.append(("sync", embed, blocking))
        if self.error is not None:
            raise self.error
        return {"cursor": 1}

    def status(self):
        return {"messages": 3, "chunks": 4}


class FakeRetriever:
    def __init__(self, calls: list, hits=None) -> None:
        self.calls = calls
        self.hits = hits if hits is not None else [("evt_1", 0, 0.5)]
        self.excludes: list = []  # 每次 search 收到的 exclude

    def search(self, query, k, *, since=None, until=None, role=None, exclude=None):
        self.calls.append(("search", query, k, since, until, role))
        self.excludes.append(exclude)
        return list(self.hits)


@pytest.fixture
def wired(monkeypatch):
    """服务 + 假 indexer/retriever；reader 的组装函数换成记录器，隔离出服务层自己的行为。"""
    calls: list = []
    store = object()
    monkeypatch.setattr(reader_module, "assemble",
                        lambda s, hits, k: calls.append(("assemble", s, hits, k)) or "ASSEMBLED")
    monkeypatch.setattr(reader_module, "read",
                        lambda s, event_id, direction, count, part:
                        calls.append(("read", s, event_id, direction, count, part)) or "READ")
    retriever = FakeRetriever(calls)
    service = RecallService(store, FakeIndexer(calls), retriever)
    return SimpleNamespace(service=service, calls=calls, store=store, retriever=retriever)


def test_search_still_runs_when_the_light_sync_fails(wired, logged_warnings):
    wired.service._indexer.error = RuntimeError("库暂时不可用")

    out = wired.service.search("海边")

    assert out == "ASSEMBLED"
    assert [c[0] for c in wired.calls] == ["sync", "search", "assemble"]
    assert any("轻量同步失败" in message for message in logged_warnings)


@pytest.mark.parametrize("raw, expected", [
    (0, 1), (-4, 1), (1, 1), (7, 7), (SEARCH_MAX_K, SEARCH_MAX_K), (99, SEARCH_MAX_K),
    ("7", 7), (3.9, 3), ("abc", SEARCH_DEFAULT_K), (None, SEARCH_DEFAULT_K),
])
def test_search_clamps_k_into_range(wired, raw, expected):
    wired.service.search("海边", raw)

    search_call = next(c for c in wired.calls if c[0] == "search")
    assemble_call = next(c for c in wired.calls if c[0] == "assemble")
    assert search_call[2] == expected and assemble_call[3] == expected


def test_search_passes_parsed_bounds_and_normalised_role(wired):
    wired.service.search("海边", 5, since="2026-12-01", until="2026-12-01", role=" User ")

    _, query, k, since, until, role = next(c for c in wired.calls if c[0] == "search")
    assert since == datetime(2026, 12, 1, 0, 0, tzinfo=CST)
    assert until == datetime(2026, 12, 2, 0, 0, tzinfo=CST)  # 纯日期的 until 取次日 00:00
    assert role == "user"


def test_search_passes_normalised_exclusions_to_the_retriever(wired):
    wired.service.search("海边", 5, exclude_event_ids=[" evt_q ", "evt_q", "", None, "evt_r"])
    wired.service.search("海边", 5, exclude_event_ids="evt_s")
    wired.service.search("海边", 5)

    assert wired.retriever.excludes == [("evt_q", "evt_r"), ("evt_s",), ()]


def test_blank_role_and_blank_bounds_mean_no_filter(wired):
    wired.service.search("海边", 5, since="  ", until="", role="")

    assert next(c for c in wired.calls if c[0] == "search")[3:] == (None, None, None)


@pytest.mark.parametrize("kwargs, fragment", [
    ({"query": "   "}, "query 不能为空"),
    ({"query": None}, "query 不能为空"),
    ({"query": "海边", "since": "昨天"}, "since 无法解析"),
    ({"query": "海边", "until": "2026-13-45"}, "until 无法解析"),
    ({"query": "海边", "role": "admin"}, "role 只能是 user 或 assistant"),
    ({"query": "海边", "since": "2026-12-02", "until": "2026-12-01"}, "since 必须早于 until"),
    ({"query": "海边", "since": "2026-12-01T10:00:00", "until": "2026-12-01T10:00:00"}, "since 必须早于 until"),
])
def test_search_parameter_errors_are_returned_not_raised_and_do_no_work(wired, kwargs, fragment):
    out = wired.service.search(**kwargs)

    assert out.startswith("参数错误：") and fragment in out
    assert wired.calls == []  # 没有同步、检索或组装


def test_read_syncs_lightly_validates_direction_and_delegates(wired):
    assert wired.service.read("evt_1", "after", 7, 2) == "READ"
    assert wired.calls == [("sync", False, False), ("read", wired.store, "evt_1", "after", 7, 2)]

    wired.calls.clear()
    wired.service.read("evt_1")  # 缺省：around、6、0
    assert wired.calls[1][2:] == ("evt_1", "around", 6, 0)

    wired.calls.clear()
    wired.service.read(" evt_2 ", " AFTER ")
    assert wired.calls[1][2:4] == ("evt_2", "after")
    wired.service.read("evt_3", None)
    assert wired.calls[-1][3] == "around"


@pytest.mark.parametrize("kwargs, fragment", [
    ({"event_id": "evt_1", "direction": "sideways"}, "direction 必须是 before / after / around / message"),
    ({"event_id": "  "}, "event_id 不能为空"),
    ({"event_id": None}, "event_id 不能为空"),
])
def test_read_parameter_errors_are_returned_not_raised_and_do_no_work(wired, kwargs, fragment):
    out = wired.service.read(**kwargs)

    assert out.startswith("参数错误：") and fragment in out
    assert wired.calls == []


def test_status_is_the_indexer_status(wired):
    assert wired.service.status() == {"messages": 3, "chunks": 4}


class FakeStoreWithRoles:
    def __init__(self, roles: dict[str, str]) -> None:
        self.roles = roles
        self.calls: list[list[str]] = []

    def message_roles(self, event_ids):
        self.calls.append(list(event_ids))
        return {eid: role for eid, role in self.roles.items() if eid in event_ids}


def test_service_message_roles_delegates_to_the_store_without_a_sync():
    store = FakeStoreWithRoles({"evt_1": "user", "evt_2": "assistant"})
    calls: list = []
    service = RecallService(store, FakeIndexer(calls), FakeRetriever(calls))

    roles = service.message_roles(["evt_1", "evt_2", "evt_missing"])

    assert roles == {"evt_1": "user", "evt_2": "assistant"}
    assert calls == []  # 不触发轻量同步（纯校验读）
    assert store.calls == [["evt_1", "evt_2", "evt_missing"]]


# ------------------------------------------------------------ 与真实 reader 联调（极小时间线）


class MiniTimeline:
    """m1..mN 交替的用户/AI 消息；只实现 reader 用到的时间线面。"""

    def __init__(self, count: int) -> None:
        self.entries = [
            TimelineEntry(f"m{n}", n * 10, "user" if n % 2 else "assistant",
                          f"2026-12-01T10:{n:02d}:00.000000+08:00", 1)
            for n in range(1, count + 1)
        ]

    def entry(self, event_id):
        return next((e for e in self.entries if e.event_id == event_id), None)

    def entries_before(self, seq, limit):
        return [e for e in self.entries if e.seq < seq][-limit:] if limit > 0 else []

    def entries_after(self, seq, limit):
        return [e for e in self.entries if e.seq > seq][:limit] if limit > 0 else []

    def count_between(self, low, high):
        return sum(1 for e in self.entries if low < e.seq < high)

    def message_texts(self, event_ids):
        return {i: f"正文 {i}" for i in event_ids}

    def message_chunks(self, event_id):
        return [f"正文 {event_id}"]


def test_service_clamps_read_count_through_the_real_reader():
    calls: list = []
    service = RecallService(MiniTimeline(40), FakeIndexer(calls), FakeRetriever(calls))

    big = service.read("m1", "after", 999)
    zero = service.read("m1", "after", 0)
    garbage = service.read("m1", "after", "abc")

    assert f"实际读取 {READ_MAX_COUNT} 条" in big
    assert "实际读取 1 条" in zero
    assert "实际读取 6 条" in garbage


def test_service_search_assembles_with_the_real_reader():
    calls: list = []
    retriever = FakeRetriever(calls, hits=[("m5", 0, 0.9), ("m5", 1, 0.4), ("m_gone", 0, 0.3)])
    service = RecallService(MiniTimeline(10), FakeIndexer(calls), retriever)

    out = service.search("海边", 5)

    lines = out.split("\n")
    assert INDEX_SEPARATOR in lines
    assert out.startswith("时间为北京时间")
    assert "[m5] 2026-12-01 10:05:00 用户（命中）" in out
    assert "[m4] 2026-12-01 10:04:00 AI" in out and "[m6] 2026-12-01 10:06:00 AI" in out
    assert "m_gone" not in out  # 已不在时间线上的命中被跳过


def test_service_search_reports_no_hit_when_the_retriever_returns_nothing():
    calls: list = []
    service = RecallService(MiniTimeline(3), FakeIndexer(calls), FakeRetriever(calls, hits=[]))

    out = service.search("海边")

    assert "没有找到" in out and INDEX_SEPARATOR not in out.split("\n")


# ------------------------------------------------------------ since/until 解析


@pytest.mark.parametrize("value, end, expected", [
    ("2026-12-01", False, datetime(2026, 12, 1, 0, 0, tzinfo=CST)),
    ("2026-12-01", True, datetime(2026, 12, 2, 0, 0, tzinfo=CST)),
    ("2026-12-31", True, datetime(2027, 1, 1, 0, 0, tzinfo=CST)),
    ("20261201", True, datetime(2026, 12, 2, 0, 0, tzinfo=CST)),
    ("2026-12-01T09:30:00", False, datetime(2026, 12, 1, 9, 30, tzinfo=CST)),
    ("2026-12-01T09:30:00", True, datetime(2026, 12, 1, 9, 30, tzinfo=CST)),  # 带时间的 until 原样
    ("2026-12-01 18:00", True, datetime(2026, 12, 1, 18, 0, tzinfo=CST)),
    ("2026-12-01T10:00:00+00:00", False, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)),
    ("2026-12-01T10:00:00Z", False, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)),
    ("  2026-12-01  ", False, datetime(2026, 12, 1, 0, 0, tzinfo=CST)),
])
def test_parse_time_uses_beijing_time_and_end_of_day_for_plain_until(value, end, expected):
    parsed = parse_time(value, name="x", end=end)

    assert parsed == expected
    assert parsed.utcoffset() == expected.utcoffset()


@pytest.mark.parametrize("value", ["昨天", "2026/12/01", "2026-13-01", "not a date", "12:30"])
def test_parse_time_rejects_unparseable_text_with_a_model_readable_message(value):
    with pytest.raises(ValueError) as caught:
        parse_time(value, name="since")

    assert "since 无法解析" in str(caught.value)
    assert "YYYY-MM-DD" in str(caught.value) and "北京时间" in str(caught.value)
