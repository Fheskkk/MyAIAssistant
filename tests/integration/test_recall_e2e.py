"""对话原文库端到端冒烟：真实 PostgreSQL + pgvector，从事件流到工具输出。

链路：PgEventStore 写入合成对话 → PgConversationStore → ConversationIndexer（确定性假
embedder）→ ConversationRetriever → RecallService 的 search / read，再经工具层与历史折叠。
各模块的细节由各自的单元与集成测试守护；这里只验证它们接起来之后的可观察结果。

运行：ASSISTANT_RUN_DOCKER_TESTS=1 python -m pytest tests/integration/test_recall_e2e.py -q
只使用临时 compose 项目、随机端口和随机 schema 与合成数据，不连接开发库。
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import socket
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from src.events import Event, new_event, new_event_id
from src.projections.conversations import message_view
from src.kernel.agent_runner import (
    ERROR_REPLY_TEXT,
    MAX_TOOL_CALLS_PER_TURN,
    TOOL_CAP_FALLBACK_NOTICE,
    tool_cap_fallback_text,
)
from src.projections.folded import FoldedSession
from src.recall.chunking import split_message
from src.recall.indexer import ConversationIndexer
from src.recall.search import POOL_MIN, ConversationRetriever
from src.recall.service import RecallService
from src.recall.store import PgConversationStore
from src.recall.types import INDEX_SEPARATOR, MESSAGE_DISPLAY_CHARS, OUTPUT_MAX_CHARS
from src.retrieval.bm25 import tokenize
from src.storage.pg_event_store import PgEventStore
from src.tools import builtin, recall_tools
from src.tools.registry import ToolExecutor

REPO_ROOT = Path(__file__).resolve().parents[2]
ALPHA, BETA = "ses_e2e_alpha", "ses_e2e_beta"  # 两个不同会话；主动消息没有会话
FOLD_NOTE = "（原文已折叠；需要时可用 event_id 再次阅读）"

SECRET = "TOOLRESULT-SECRET-7741"  # 只出现在工具结果里
ERROR_TEXT = ERROR_REPLY_TEXT  # 执行器落账的错误兜底回复（带 execution_failed）
CAP_TEXT = tool_cap_fallback_text(MAX_TOOL_CALLS_PER_TURN)  # 工具上限兜底（带 system_notice）
NOTICE_TEXT = "本轮回复由系统兜底生成。"  # 只靠 system_notice 标记识别（没有「【系统提示】」前缀）
FINAL_ERROR_TEXT = "抱歉，网络开小差了，请稍后再试。"
FORBIDDEN = (SECRET, "模型调用失败", "工具调用已达上限", "【系统提示】", "系统兜底生成", "网络开小差")

# 种子数据：(名字, 会话, 时间, 角色, 正文, 其他 payload 键)；名字只用于断言可读性。
# 查询用的词在语料里各自唯一（见各测试），这样不依赖向量腿的排序。
LONG_ITEMS = 160  # 约 6300 字、8 段：超过单条显示上限，且读全文需要分两次
LONG_HEAD = "好的，下面是团子接下来的照顾清单，请按顺序执行。"


def _long_plan() -> str:
    lines = [f"第{n}项：早晚各喂食一次，记录饮水量与精神状态，连续两次食欲不佳就联系兽医。"
             for n in range(1, LONG_ITEMS + 1)]
    return LONG_HEAD + "\n" + "\n".join(lines)


MESSAGES = [
    ("u1", ALPHA, "2026-12-10T09:00:00+08:00", "user", "我想给家里的橘猫团子换一种猫粮，你有什么建议吗？", {}),
    ("a1", ALPHA, "2026-12-10T09:00:40+08:00", "assistant", "可以先少量混入新猫粮，用七天时间逐步过渡；团子如果出现软便就放慢速度。", {}),
    ("u2", ALPHA, "2026-12-10T09:02:00+08:00", "user", "好的，那我先买一小袋试试，预算在两百元以内。", {}),
    ("u3", ALPHA, "2026-12-10T09:03:00+08:00", "user", "刚才好像出错了，请再说一遍预算内的选择。", {"channel": "terminal"}),
    ("a2", ALPHA, "2026-12-10T09:03:30+08:00", "assistant", "两百元以内可以选国产的鸡肉配方，成分表前三位最好是肉类。", {}),
    ("u4", ALPHA, "2026-12-10T09:10:00+08:00", "user", "团子最近不爱喝水，怎么办？", {}),
    ("a3", ALPHA, "2026-12-10T09:11:30+08:00", "assistant", "可以把水碗放在安静的地方，多放几个，也可以试试流动的饮水机。", {}),
    ("p1", None, "2026-12-11T08:00:00+08:00", "assistant", "早上好，今天降温了，记得给团子的小窝加条毯子。", {"proactive": True}),
    ("u5", BETA, "2026-12-12T20:00:00+08:00", "user", "上次你提醒我加毯子，团子现在每晚都睡在上面。", {}),
    ("a4", BETA, "2026-12-12T20:00:00+08:00", "assistant", "太好了，它喜欢那条毯子说明保暖起了作用。", {}),  # 与 u5 同一秒：顺序只看 seq
    ("u6", BETA, "2026-12-12T20:05:00+08:00", "user", "请把团子接下来一个月的照顾计划详细写出来。", {}),
    ("a5", BETA, "2026-12-12T20:06:10+08:00", "assistant", _long_plan(), {}),
    ("u7", BETA, "2026-12-12T20:30:00+08:00", "user", "谢谢你，今天先聊到这里，晚安。", {}),
]
VISIBLE = [row[0] for row in MESSAGES]
USERS = {row[0] for row in MESSAGES if row[3] == "user"}
ASSISTANTS = {row[0] for row in MESSAGES if row[3] == "assistant"}
ON_DEC_10 = {row[0] for row in MESSAGES if row[2].startswith("2026-12-10")}
ON_DEC_12 = {row[0] for row in MESSAGES if row[2].startswith("2026-12-12")}
TEXTS = {row[0]: row[4] for row in MESSAGES}


def _event(name: str, session, ts: str, type_: str, payload: dict) -> tuple[str, Event]:
    return name, Event(event_id=new_event_id(), ts=ts, version=1, type=type_,
                       session_id=session, payload=payload)


def _message(name, session, ts, role, content, extra) -> tuple[str, Event]:
    payload = {"role": role, "content": content, "channel": "web", **extra}
    if role == "assistant":
        payload.setdefault("model", "fake-chat")
    return _event(name, session, ts, "message", payload)


def _tool_round(tag: str, ts: str) -> list[tuple[str, Event]]:
    call_id = f"call_e2e_{tag}"
    return [
        _event(f"call_{tag}", ALPHA, ts, "tool_call",
               {"call_id": call_id, "tool_name": "web_search", "args": {"query": "猫"}}),
        _event(f"result_{tag}", ALPHA, ts, "tool_result",
               {"call_id": call_id, "ok": True, "result": f"{SECRET} 搜索结果摘要：循序渐进。"}),
    ]


def _stream() -> list[tuple[str, Event]]:
    """事件流（按 seq 序）：可见消息之间夹着工具往返、错误兜底和工具上限兜底。"""
    rows = {row[0]: _message(*row) for row in MESSAGES}
    return [
        rows["u1"], *_tool_round("1", "2026-12-10T09:00:20+08:00"), rows["a1"], rows["u2"],
        _message("err_mid", ALPHA, "2026-12-10T09:02:05+08:00", "assistant", ERROR_TEXT,
                 {"execution_failed": True}),  # 夹在 u2 与 u3 之间的错误兜底
        rows["u3"], rows["a2"], rows["u4"], *_tool_round("2", "2026-12-10T09:10:20+08:00"),
        _message("cap", ALPHA, "2026-12-10T09:10:50+08:00", "assistant", CAP_TEXT,
                 {"system_notice": TOOL_CAP_FALLBACK_NOTICE}),  # 夹在 u4 与 a3 之间的上限兜底
        rows["a3"],
        rows["p1"], rows["u5"], rows["a4"], rows["u6"],
        _message("notice", BETA, "2026-12-12T20:05:30+08:00", "assistant", NOTICE_TEXT,
                 {"system_notice": TOOL_CAP_FALLBACK_NOTICE}),  # 只靠标记识别的系统文案
        rows["a5"], rows["u7"],
        _message("err_last", BETA, "2026-12-12T20:30:05+08:00", "assistant", FINAL_ERROR_TEXT,
                 {"execution_failed": True}),  # 事件流的最后一条不是可见消息
    ]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def postgres_dsn():
    if os.environ.get("ASSISTANT_RUN_DOCKER_TESTS") != "1":
        pytest.skip("设置 ASSISTANT_RUN_DOCKER_TESTS=1 后运行真实 Docker 集成测试")

    port = _free_port()
    project = f"assistant-recall-e2e-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": project,
        "ASSISTANT_POSTGRES_PORT": str(port),
        # 显式覆盖仓库 .env，避免测试误用开发库凭据
        "POSTGRES_DB": "assistant",
        "POSTGRES_USER": "assistant",
        "POSTGRES_PASSWORD": "assistant",
    }
    dsn = f"postgresql://assistant:assistant@127.0.0.1:{port}/assistant"
    try:
        subprocess.run(["docker", "compose", "up", "-d", "postgres"], cwd=REPO_ROOT, env=env, check=True)
        for _attempt in range(60):
            try:
                with psycopg.connect(dsn, connect_timeout=1) as conn:
                    conn.execute("SELECT 1")
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise AssertionError("PostgreSQL 未就绪")
        yield dsn
    finally:
        subprocess.run(
            ["docker", "compose", "down", "-v", "--remove-orphans"],
            cwd=REPO_ROOT, env=env, check=False,
        )


class HashEmbedder:
    """确定性假 embedding：按字符码位落桶后归一化。同一组字符（含打乱顺序）得到同一向量。"""

    provider = "fake"

    def __init__(self, model: str = "fake-embed-e2e", dim: int = 64, batch_size: int = 64):
        self.model = model
        self.dim = dim
        self.batch_size = batch_size

    def embed(self, texts):
        out = []
        for text in texts:
            vector = [0.0] * self.dim
            for char in text:
                vector[ord(char) % self.dim] += 1.0
            norm = math.sqrt(sum(x * x for x in vector)) or 1.0
            out.append([x / norm for x in vector])
        return out


@dataclass
class World:
    dsn: str
    schema: str
    events: PgEventStore
    store: PgConversationStore
    indexer: ConversationIndexer
    service: RecallService  # 关键词腿 + 向量腿
    keyword_service: RecallService  # 同一个 store，没有 embedder：只有关键词腿
    ids: dict  # 名字 → event_id（含被排除的事件）
    names: dict  # event_id → 名字


def _build_world(dsn: str, root: Path) -> World:
    schema = f"recall_e2e_{uuid.uuid4().hex[:10]}"
    events = PgEventStore(dsn, root=root, schema=schema, message_view=message_view)
    stream = _stream()

    async def append_all():
        for _name, event in stream:
            await events.append(event)

    asyncio.run(append_all())
    store = PgConversationStore(dsn, schema=schema)
    indexer = ConversationIndexer(store, HashEmbedder())
    indexer.sync()
    status = indexer.status()
    assert status["missing_vectors"] == 0
    # 向量腿的候选池（至少 POOL_MIN 个 chunk）覆盖全部 chunk：查询词在语料里唯一的消息，
    # 融合排序恒在只靠向量命中的消息之前，断言才与假 embedder 的排序无关
    assert status["chunks"] <= POOL_MIN
    plain = ConversationIndexer(store)
    ids = {name: event.event_id for name, event in stream}
    return World(
        dsn=dsn, schema=schema, events=events, store=store, indexer=indexer,
        service=RecallService(store, indexer, ConversationRetriever(store, indexer)),
        keyword_service=RecallService(store, plain, ConversationRetriever(store, plain)),
        ids=ids, names={event_id: name for name, event_id in ids.items()},
    )


def _drop_schema(dsn: str, schema: str) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture(scope="module")
def world(postgres_dsn, tmp_path_factory):
    built = _build_world(postgres_dsn, tmp_path_factory.mktemp("recall_e2e"))
    yield built
    _drop_schema(postgres_dsn, built.schema)


@pytest.fixture
def fresh_world(postgres_dsn, tmp_path):
    """会被测试改动（追加消息）的独立副本，不影响模块级共享的 world。"""
    built = _build_world(postgres_dsn, tmp_path)
    yield built
    _drop_schema(postgres_dsn, built.schema)


_HEADER = re.compile(
    r"^\[(?P<id>evt_[0-9a-f-]+)\] (?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) "
    r"(?P<who>用户|AI)(?P<hit>（命中）)?$",
    re.MULTILINE,
)


def split_output(out: str) -> tuple[str, str]:
    """按单独成行的分隔符拆成（索引摘要，正文）；分隔行必须恰有一行。"""
    lines = out.split("\n")
    assert lines.count(INDEX_SEPARATOR) == 1, out
    cut = lines.index(INDEX_SEPARATOR)
    return "\n".join(lines[:cut]), "\n".join(lines[cut + 1:])


def shown(w: World, out: str) -> list[tuple[str, bool]]:
    """正文里按出现顺序的 [(消息名, 是否命中)]。"""
    _summary, body = split_output(out)
    return [(w.names[m["id"]], bool(m["hit"])) for m in _HEADER.finditer(body)]


def names_of(w: World, out: str) -> list[str]:
    return [name for name, _hit in shown(w, out)]


def hits_of(w: World, out: str) -> list[str]:
    return [name for name, hit in shown(w, out) if hit]


def segments_of(w: World, out: str) -> list[list[str]]:
    """按「【第 N 段】」标题切开的各段消息名。"""
    _summary, body = split_output(out)
    segments: list[list[str]] = []
    for line in body.split("\n"):
        if line.startswith("【第 "):
            segments.append([])
            continue
        match = _HEADER.match(line)
        if match:
            segments[-1].append(w.names[match["id"]])
    return segments


def assert_clean(out: str) -> None:
    """工具输出不含工具结果正文与兜底文案，且不超过单次输出上限。"""
    for needle in FORBIDDEN:
        assert needle not in out, needle
    assert len(out) <= OUTPUT_MAX_CHARS


def _query(w: World, sql: str, params=()):
    with w.store._connect() as conn:
        cursor = conn.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def _append_message(w: World, name: str, session, ts: str, role: str, content: str) -> Event:
    _name, event = _message(name, session, ts, role, content, {})
    asyncio.run(w.events.append(event))
    w.ids[name] = event.event_id
    w.names[event.event_id] = name
    return event


# ============================================================ 检索：命中、上下文与范围标记


def test_search_returns_the_full_hit_message_with_adjacent_context_across_an_excluded_message(world):
    w = world
    out = w.service.search("买一小袋", k=1)  # u2：前一条 a1，后一条 u3；u2 与 u3 之间夹着被排除的错误兜底

    summary, body = split_output(out)
    assert summary.startswith("时间为北京时间")
    assert shown(w, out) == [("a1", False), ("u2", True), ("u3", False)]
    for name in ("a1", "u2", "u3"):
        assert TEXTS[name] in body  # 命中消息与相邻消息都是完整原文
    assert f"[{w.ids['u2']}] 2026-12-10 09:02:00 用户（命中）\n{TEXTS['u2']}" in body
    assert f"[{w.ids['a1']}] 2026-12-10 09:00:40 AI\n{TEXTS['a1']}" in body
    assert f"共 3 条（[{w.ids['a1']}] ~ [{w.ids['u3']}]）" in summary
    assert f"命中 [{w.ids['u2']}]" in summary
    assert "更早还有消息" in summary and "更晚还有消息" in summary
    assert_clean(out)


def test_first_and_last_messages_report_the_timeline_edges(world):
    w = world
    first = w.service.search("换一种", k=1)
    summary, _body = split_output(first)
    assert shown(w, first) == [("u1", True), ("a1", False)]
    assert "共 2 条" in summary and "更早没有消息了" in summary and "更晚还有消息" in summary

    last = w.service.search("晚安", k=1)  # u7 之后只有被排除的错误兜底，没有更晚的可见消息
    summary, _body = split_output(last)
    assert shown(w, last) == [("a5", False), ("u7", True)]
    assert "更早还有消息" in summary and "更晚没有消息了" in summary

    assert "已到时间线起点" in w.service.read(w.ids["u1"], "before")
    assert "已到时间线末尾" in w.service.read(w.ids["u7"], "after")
    around = w.service.read(w.ids["u1"], "around", 6)  # 起点一侧用不满的名额让给后面
    assert names_of(w, around) == ["u1", "a1", "u2", "u3", "a2", "u4"]
    summary, _body = split_output(around)
    assert "更早没有消息了" in summary and "更晚还有消息" in summary


def test_adjacent_windows_merge_even_when_an_excluded_message_sits_between_them(world):
    w = world
    out = w.service.search("混入 鸡肉配方", k=2)  # a1 与 a2：[u1 a1 u2] 和 [u3 a2 u4] 之间只隔着被排除的错误兜底

    assert segments_of(w, out) == [["u1", "a1", "u2", "u3", "a2", "u4"]]
    assert sorted(hits_of(w, out)) == ["a1", "a2"]
    assert_clean(out)


def test_distant_windows_stay_separate_segments(world):
    w = world
    out = w.service.search("混入 降温", k=2)  # a1 与 p1：窗口之间还隔着可见消息，不能拼成连续对话

    segments = segments_of(w, out)
    assert sorted(map(tuple, segments)) == [("a3", "p1", "u5"), ("u1", "a1", "u2")]
    assert sorted(hits_of(w, out)) == ["a1", "p1"]
    summary, _body = split_output(out)
    assert "第 1 段：" in summary and "第 2 段：" in summary


# ============================================================ 检索与续读：跨会话按 seq 连续


def test_hit_on_the_proactive_message_continues_across_both_sessions_by_seq(world):
    w = world
    sessions = dict(_query(w, "SELECT event_id, session_id FROM events WHERE event_id = ANY(%s)",
                           ([w.ids[name] for name in ("a3", "p1", "u5")],)))
    assert [sessions[w.ids[name]] for name in ("a3", "p1", "u5")] == [ALPHA, None, BETA]

    out = w.service.search("降温", k=1)
    assert segments_of(w, out) == [["a3", "p1", "u5"]]  # 一段：前一条在第一个会话，后一条在第二个会话
    assert hits_of(w, out) == ["p1"]

    after = w.service.read(w.ids["a3"], "after", 3)
    assert names_of(w, after) == ["p1", "u5", "a4"]  # u5 与 a4 同一秒：顺序只看 seq
    before = w.service.read(w.ids["u5"], "before", 2)
    assert names_of(w, before) == ["a3", "p1"]


def test_two_hits_in_different_sessions_merge_into_one_segment_through_the_proactive_message(world):
    w = world
    out = w.service.search("水碗 每晚", k=2)  # a3（alpha）与 u5（beta）：窗口共用中间的主动消息

    assert segments_of(w, out) == [["u4", "a3", "p1", "u5", "a4"]]
    assert sorted(hits_of(w, out)) == ["a3", "u5"]
    assert_clean(out)


def test_reading_around_the_middle_covers_the_whole_visible_timeline_in_event_order(world):
    w = world
    out = w.service.read(w.ids["u4"], "around", 20)

    assert names_of(w, out) == VISIBLE  # 与事件流顺序一致，被排除的消息和工具往返都不在里面
    summary, body = split_output(out)
    assert "更早没有消息了" in summary and "更晚没有消息了" in summary
    for name in VISIBLE:
        assert TEXTS[name][:80] in body
    # 超长消息在续读里只显示开头，并提示按段读全文
    assert f"已截取前 {MESSAGE_DISPLAY_CHARS} 字，本条共 {len(TEXTS['a5'])} 字" in body
    assert f'conversation_read(event_id="{w.ids["a5"]}", direction="message")' in body
    assert_clean(out)


# ============================================================ 超长消息


def test_long_message_hit_shows_part_numbers_and_can_be_read_in_full_by_parts(world):
    w = world
    parts = split_message(TEXTS["a5"])
    target = next(index for index, part in enumerate(parts) if "第90项" in part)
    out = w.keyword_service.search("第90项", k=1)  # 只有关键词腿：命中段就是含「第90项」的那一段

    _summary, body = split_output(out)
    assert names_of(w, out) == ["u6", "a5", "u7"] and hits_of(w, out) == ["a5"]
    match = re.search(r"共 (\d+) 段，显示第 (\d+)–(\d+) 段（从 0 起）", body)
    assert match, body
    total, low, high = map(int, match.groups())
    assert total == len(parts) > 2 and low <= target <= high < total
    shown_text = "".join(parts[low:high + 1])
    assert shown_text in body and len(shown_text) <= MESSAGE_DISPLAY_CHARS
    assert all(part not in body for index, part in enumerate(parts) if not low <= index <= high)
    assert "direction=message" in body and "part" in body  # 提示怎样读其余段
    assert_clean(out)

    pages, part = [], 0
    for _ in range(10):
        page = w.service.read(w.ids["a5"], "message", part=part)
        page_summary, page_body = split_output(page)
        pages.append(page_body.split("\n", 1)[1])  # 去掉消息头行，剩下的是各段原文
        assert len(page) <= OUTPUT_MAX_CHARS
        if "已读到该消息末尾" in page_summary:
            break
        part = int(re.search(r"显示第 \d+–(\d+) 段", page_summary).group(1)) + 1
    else:
        pytest.fail("分段读取没有在预期次数内读到末尾")
    assert len(pages) >= 2  # 全文超过单次输出上限，必须续读
    assert "".join(pages) == TEXTS["a5"]  # 各段拼起来逐字等于权威原文


def test_long_message_as_context_is_clipped_to_its_beginning(world):
    w = world
    out = w.service.search("晚安", k=1)  # a5 只是 u7 的前一条：作上下文只显示开头

    _summary, body = split_output(out)
    assert LONG_HEAD in body and "第100项" not in body
    assert f"已截取开头，可用 conversation_read 续读：direction=message；本条共 {len(TEXTS['a5'])} 字" in body


# ============================================================ 向量腿与过滤


def test_vector_leg_finds_a_message_that_shares_no_keywords_with_the_query(world):
    w = world
    query = TEXTS["a4"][::-1]  # 同一组字符、顺序打乱：关键词（二元组）无一重合，向量完全相同
    corpus_tokens = {token for row in w.store.iter_corpus() for token in tokenize(row.text)}
    assert not set(tokenize(query)) & corpus_tokens
    assert "没有找到相关的对话原文" in w.keyword_service.search(query, k=1)

    out = w.service.search(query, k=1)
    assert hits_of(w, out) == ["a4"]
    assert names_of(w, out) == ["u5", "a4", "u6"]


def test_time_and_role_filters_apply_to_both_legs(world):
    w = world
    out = w.service.search("团子", k=10, since="2026-12-12")
    assert {"u5", "u6", "a5"} <= set(hits_of(w, out)) <= ON_DEC_12

    out = w.service.search("团子", k=10, until="2026-12-10")  # 纯日期的 until 含当天（消息都在 09 点）
    assert {"u1", "a1", "u4"} <= set(hits_of(w, out)) <= ON_DEC_10

    out = w.service.search("团子", k=10, since="2026-12-11", until="2026-12-11")
    assert hits_of(w, out) == ["p1"]

    out = w.service.search("团子", k=10, role="user")
    assert {"u1", "u4", "u5", "u6"} <= set(hits_of(w, out)) <= USERS
    out = w.service.search("团子", k=10, role="assistant")
    assert {"a1", "p1", "a5"} <= set(hits_of(w, out)) <= ASSISTANTS


# ============================================================ 被排除的内容

def test_excluded_content_is_never_returned_whatever_the_query(world):
    w = world
    queries = [SECRET, ERROR_TEXT, CAP_TEXT, NOTICE_TEXT, FINAL_ERROR_TEXT,
               "模型调用失败", "工具调用已达上限", "系统提示", "系统兜底", "搜索结果摘要"]
    for service in (w.service, w.keyword_service):
        for query in queries:
            assert_clean(service.search(query, k=10))
    for name in ("u2", "u4", "a3", "u7"):  # 紧挨着被排除消息的位置，从各个方向读
        for direction in ("before", "after", "around"):
            assert_clean(w.service.read(w.ids[name], direction, 20))


# ============================================================ 新消息、工具层与历史折叠


def test_new_message_is_found_through_the_light_sync_and_incremental_keyword_index(fresh_world, monkeypatch):
    w = fresh_world
    w.service.search("鸡肉配方", k=1)  # 预热：检索器的关键词语料已按当前库建好
    indexed_until = w.store.corpus_fingerprint()[1]
    calls = []
    original = w.store.iter_corpus

    def spy(after_seq=0):
        calls.append(after_seq)
        return original(after_seq)

    monkeypatch.setattr(w.store, "iter_corpus", spy)
    _append_message(w, "n1", BETA, "2026-12-13T09:00:00+08:00", "user",
                    "对了，我们把猫砂换成豆腐猫砂吧，味道小一点。")

    out = w.service.search("豆腐猫砂", k=1)  # 检索前的轻量同步先把新消息切块入库，再检索
    summary, _body = split_output(out)
    assert shown(w, out) == [("u7", False), ("n1", True)]  # 结尾的错误兜底被排除，前一条是 u7
    assert "更晚没有消息了" in summary
    assert calls == [indexed_until]  # 关键词语料只增量读取新增部分，没有整库重读

    status = w.service.status()
    assert status["messages"] == len(VISIBLE) + 1
    assert status["missing_vectors"] == 1  # 轻量同步只切块不 embed
    assert w.indexer.sync()["embedded"] == 1
    assert w.service.status()["missing_vectors"] == 0
    assert names_of(w, w.service.read(w.ids["u7"], "after", 5)) == ["n1"]  # 原来的末尾现在有「更晚」


def test_tools_bound_to_the_real_service_return_the_service_text(world, monkeypatch):
    monkeypatch.setitem(recall_tools._RUNTIME, "service", world.service)

    searched = asyncio.run(recall_tools.conversation_search(query="降温", k=1))
    read = asyncio.run(recall_tools.conversation_read(
        event_id=world.ids["a5"], direction="message", part=0))

    assert segments_of(world, searched) == [["a3", "p1", "u5"]] and hits_of(world, searched) == ["p1"]
    assert LONG_HEAD in read and "长消息分段读取" in read
    filtered = asyncio.run(recall_tools.conversation_search(query="团子", k=10, role="assistant"))
    assert set(hits_of(world, filtered)) <= ASSISTANTS


def test_search_tool_skips_the_question_that_triggered_the_turn_but_keeps_it_readable(
        fresh_world, monkeypatch, tmp_path):
    w = fresh_world
    # 触发本轮的用户提问在检索前已落账，又复述了要找的词：不排除就会占掉唯一的名额
    question = _append_message(w, "q1", BETA, "2026-12-13T09:00:00+08:00", "user",
                               "买一小袋买一小袋买一小袋，那袋猫粮我们当时怎么说的？")
    assert w.indexer.sync()["embedded"] == 1  # 提问的向量也就绪：关键词与向量两条腿都命中它
    assert hits_of(w, w.service.search("买一小袋", k=1)) == ["q1"]  # 不排除：提问自己排第一

    appended = []

    async def append(event):
        appended.append(event)

    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))  # ToolExecutor 构造会绑定全局槽位
    monkeypatch.setitem(recall_tools._RUNTIME, "service", w.service)
    executor = ToolExecutor(SimpleNamespace(root=tmp_path / "data", append=append))

    def search_in_turn(query: str) -> str:
        event = asyncio.run(executor.execute(
            "call_e2e_turn", "conversation_search", {"query": query, "k": 1}, BETA,
            turn_ref=question.event_id))
        assert event.payload["ok"] is True
        return event.payload["result"]

    found = search_in_turn("买一小袋")
    assert hits_of(w, found) == ["u2"] and "q1" not in names_of(w, found)  # 名额留给真正的旧对话

    # 提问仍是时间线上的一条消息：可以读，也可以作为命中消息的邻近消息出现
    assert "q1" in names_of(w, w.service.read(question.event_id, "around", 2))
    late = search_in_turn("晚安")
    assert hits_of(w, late) == ["u7"] and ("q1", False) in shown(w, late)


def test_a_long_pasted_question_cannot_starve_the_search_of_older_hits(fresh_world):
    w = fresh_world
    # 触发本轮的提问是一大段粘贴文本：chunk 比一条腿的召回池还多，且每段都最贴近检索词
    paste = "买一小袋" * 200 * (POOL_MIN + 10)  # 每 800 字硬切一段
    question = _append_message(w, "q2", BETA, "2026-12-13T09:00:00+08:00", "user", paste)
    parts = len(split_message(paste))
    assert parts > POOL_MIN
    assert w.indexer.sync()["embedded"] == parts
    assert hits_of(w, w.service.search("买一小袋", k=1)) == ["q2"]  # 不排除：两条腿的召回池都被它占满

    found = w.service.search("买一小袋", k=1, exclude_event_ids=[question.event_id])

    assert hits_of(w, found) == ["u2"]  # 排除在召回池形成之前：更早的真正相关消息仍能进入结果


def _folded_result(tool_name: str, output: str) -> str:
    """把工具输出放进一轮对话的折叠态（回复落账 = 轮边界），取折叠后的 tool_result 文本。"""
    sid = "ses_e2e_fold"
    asked = new_event("message", sid, role="user", content="回忆一下", channel="web")
    call = new_event("tool_call", sid, call_id="call_e2e_fold", tool_name=tool_name,
                     args={}, turn_ref=asked.event_id)
    result = new_event("tool_result", sid, call_id="call_e2e_fold", ok=True, result=output,
                       turn_ref=asked.event_id)
    answer = new_event("message", sid, role="assistant", content="好的", channel="web",
                       model="fake-chat", turn_ref=asked.event_id)
    session = FoldedSession(sid)
    for event in (asked, call, result, answer):
        session.apply(event)
    return next(m for m in session.messages if m.kind == "tool").tool_result["result"]


def test_real_outputs_fold_to_their_index_summary_in_history(world):
    w = world
    cases = [
        ("conversation_search", w.service.search("鸡肉配方", k=1), "a2"),
        ("conversation_read", w.service.read(w.ids["u4"], "around", 4), "u4"),
        ("conversation_read", w.service.read(w.ids["a5"], "message", part=0), "a5"),
    ]
    for tool_name, output, name in cases:
        summary, body = split_output(output)
        folded = _folded_result(tool_name, output)

        assert folded == f"{summary.rstrip()}\n{FOLD_NOTE}"  # 只剩分隔行之前的索引摘要
        assert w.ids[name] in folded  # 折叠后仍能凭 event_id 再读
        assert body.strip() and body not in folded
        assert TEXTS[name][:60] not in folded
