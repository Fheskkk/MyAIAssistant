"""对话原文命中组装与续读（recall/reader）：内存替身 store，纯逻辑，不碰数据库。

时间线上相邻消息之间故意留 seq 空隙（模拟中间夹着工具调用等非消息事件）：
“相邻”按可见消息的先后判定，不看 seq 是否连续。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from src.recall import reader
from src.recall.types import (
    INDEX_SEPARATOR,
    MESSAGE_DISPLAY_CHARS,
    OUTPUT_MAX_CHARS,
    READ_DEFAULT_COUNT,
    READ_MAX_COUNT,
    TimelineEntry,
)

_BASE = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone(timedelta(hours=8)))
_HEADER_RE = re.compile(
    r"^\[(?P<id>[^\]]+)\] (?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (?P<role>用户|AI)(?P<hit>（命中）)?$"
)


class FakeStore:
    """只实现 reader 用到的时间线面：按 seq 升序的可见消息、权威正文与 chunk 文本。"""

    def __init__(self) -> None:
        self._entries: list[TimelineEntry] = []
        self._texts: dict[str, str] = {}
        self._chunks: dict[str, list[str]] = {}
        self._next_seq = 10

    def add(self, event_id: str, role: str, text: str, *, chunk_size: int = 800,
            incomplete: bool = False) -> TimelineEntry:
        chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)] or [""]
        ts = (_BASE + timedelta(seconds=30 * len(self._entries))).isoformat(timespec="microseconds")
        entry = TimelineEntry(event_id, self._next_seq, role, ts, len(chunks), incomplete)
        self._next_seq += 3  # seq 有空隙：中间夹着不可见的事件
        self._entries.append(entry)
        self._texts[event_id] = text
        self._chunks[event_id] = chunks
        return entry

    def hide(self, event_id: str) -> None:
        """模拟重建后该消息不再在可见时间线上。"""
        self._entries = [e for e in self._entries if e.event_id != event_id]

    # ------------------------------------------------------------ ConversationStore 时间线面

    def entry(self, event_id):
        return next((e for e in self._entries if e.event_id == event_id), None)

    def entries_before(self, seq, limit):
        found = [e for e in self._entries if e.seq < seq]
        return found[-limit:] if limit > 0 else []

    def entries_after(self, seq, limit):
        return [e for e in self._entries if e.seq > seq][:limit] if limit > 0 else []

    def count_between(self, seq_low, seq_high):
        return sum(1 for e in self._entries if seq_low < e.seq < seq_high)

    def message_texts(self, event_ids):
        return {i: self._texts[i] for i in event_ids if i in self._texts}

    def message_chunks(self, event_id):
        return list(self._chunks.get(event_id, []))


def conversation(count: int, text_of=None, id_of=None) -> FakeStore:
    """m1..m{count}：奇数条是用户消息，偶数条是 AI 回复。"""
    store = FakeStore()
    for n in range(1, count + 1):
        role = "user" if n % 2 else "assistant"
        text = text_of(n) if text_of else f"第{n}条消息"
        store.add(id_of(n) if id_of else f"m{n}", role, text)
    return store


def real_id(n: int) -> str:
    """与 events.new_event_id 同长的 event_id（evt_ + 36 位 UUID 形态）：索引摘要里的 id 不能再算短。"""
    return f"evt_{n:08x}-0000-7000-8000-{n:012x}"


def marked_text(parts: int, size: int = 800) -> str:
    """parts 段、每段恰好 size 字且以 `<i>` 开头：按 size 切块后能从标记看出显示了哪些段。"""
    return "".join(f"<{i}>" + "字" * (size - len(f"<{i}>")) for i in range(parts))


def split_output(text: str) -> tuple[str, str]:
    """按单独成行的分隔符拆成（索引摘要，正文）。"""
    lines = text.split("\n")
    assert lines.count(INDEX_SEPARATOR) == 1, "索引摘要与正文之间必须恰有一行分隔符"
    cut = lines.index(INDEX_SEPARATOR)
    return "\n".join(lines[:cut]), "\n".join(lines[cut + 1:])


def headers(body: str) -> list[tuple[str, bool]]:
    """正文里所有消息头行：[(event_id, 是否命中)]，同时校验头行格式。"""
    found = []
    for line in body.split("\n"):
        match = _HEADER_RE.match(line)
        if match:
            found.append((match["id"], bool(match["hit"])))
    return found


def hit(event_id: str, chunk: int = 0, score: float = 1.0):
    return (event_id, chunk, score)


# ============================================================ 命中组装


def test_summary_comes_first_with_beijing_time_note_and_separator_line():
    store = conversation(6)

    out = reader.assemble(store, [hit("m3")], 5)

    summary, body = split_output(out)
    assert summary.startswith("时间为北京时间")
    assert "[m2]" in summary and "[m3]" in summary and "[m4]" in summary
    assert body.startswith("【第 1 段】")


def test_message_header_format_uses_first_19_chars_of_ts_text_and_marks_hits():
    store = conversation(4)

    _summary, body = split_output(reader.assemble(store, [hit("m2")], 5))

    assert "[m2] 2026-12-01 10:00:30 AI（命中）" in body
    assert "[m1] 2026-12-01 10:00:00 用户\n" in body  # T 换成空格，微秒与时区后缀不显示
    assert "123456" not in body and "+08:00" not in body
    assert headers(body) == [("m1", False), ("m2", True), ("m3", False)]


def test_consecutive_user_messages_are_not_merged_or_paired():
    store = FakeStore()
    store.add("u1", "user", "我在想周末的安排")
    store.add("u2", "user", "还是去海边吧")
    store.add("u3", "user", "对了带上相机")
    store.add("a1", "assistant", "好的")

    _s, body = split_output(reader.assemble(store, [hit("u2")], 5))

    assert headers(body) == [("u1", False), ("u2", True), ("u3", False)]  # 不拉 AI 回复来配对
    assert "好的" not in body


def test_proactive_ai_message_without_preceding_question_is_not_given_one():
    store = FakeStore()
    store.add("a0", "assistant", "早上好，今天有雨")
    store.add("u1", "user", "收到")

    summary, body = split_output(reader.assemble(store, [hit("a0")], 5))

    assert headers(body) == [("a0", True), ("u1", False)]
    assert "更早没有消息了" in summary
    assert "更早没有消息了" in body.split("\n")[0]  # 段头也写明


def test_timeline_edges_report_no_earlier_or_later_messages():
    store = conversation(5)

    first_summary, first_body = split_output(reader.assemble(store, [hit("m1")], 5))
    last_summary, last_body = split_output(reader.assemble(store, [hit("m5")], 5))

    assert [i for i, _ in headers(first_body)] == ["m1", "m2"]
    assert "更早没有消息了" in first_summary and "更晚还有消息" in first_summary
    assert [i for i, _ in headers(last_body)] == ["m4", "m5"]
    assert "更早还有消息" in last_summary and "更晚没有消息了" in last_summary


def test_segment_header_states_time_range_count_and_more_messages_flags():
    store = conversation(8)

    _s, body = split_output(reader.assemble(store, [hit("m4")], 5))

    first_line = body.split("\n")[0]
    assert first_line == ("【第 1 段】2026-12-01 10:01:00 ~ 2026-12-01 10:02:00，共 3 条；"
                          "更早还有消息；更晚还有消息")


def test_adjacent_hits_merge_without_duplicate_messages():
    store = conversation(8)

    summary, body = split_output(reader.assemble(store, [hit("m4"), hit("m5")], 5))

    assert headers(body) == [("m3", False), ("m4", True), ("m5", True), ("m6", False)]
    assert body.count("【第") == 1
    assert "共 4 条" in summary and "命中 [m4]、[m5]" in summary


@pytest.mark.parametrize("hit_ids, expected", [
    (["m2", "m4"], ["m1", "m2", "m3", "m4", "m5"]),  # 窗口共有 m3：重叠合并
    (["m2", "m5"], ["m1", "m2", "m3", "m4", "m5", "m6"]),  # 窗口首尾相接、中间没有别的消息：相邻合并
])
def test_overlapping_or_touching_windows_merge_into_one_segment(hit_ids, expected):
    store = conversation(8)

    _s, body = split_output(reader.assemble(store, [hit(i) for i in hit_ids], 5))

    assert [i for i, _ in headers(body)] == expected
    assert body.count("【第") == 1


def test_non_adjacent_hits_stay_separate_and_are_ordered_by_relevance():
    store = conversation(12)

    summary, body = split_output(reader.assemble(store, [hit("m9"), hit("m2")], 5))

    segments = body.split("【第 ")[1:]
    assert len(segments) == 2
    first_ids = [i for i, _ in headers(segments[0])]
    second_ids = [i for i, _ in headers(segments[1])]
    assert first_ids == ["m8", "m9", "m10"]  # 最相关的命中所在段排在前，尽管它在时间上更晚
    assert second_ids == ["m1", "m2", "m3"]
    assert "第 1 段" in summary and "第 2 段" in summary
    assert summary.index("[m8]") < summary.index("[m1]")


def test_segment_is_ranked_by_its_best_hit_not_by_its_first_message_in_time():
    store = conversation(12)

    # m5 与 m6 合并成一段：段内时间上最先的是 m5（名次 2），但最佳命中是 m6（名次 0）
    _s, body = split_output(reader.assemble(
        store, [hit("m6"), hit("m11"), hit("m5")], 5))

    segments = body.split("【第 ")[1:]
    assert [i for i, _ in headers(segments[0])] == ["m4", "m5", "m6", "m7"]
    assert [i for i, _ in headers(segments[1])] == ["m10", "m11", "m12"]


def test_hits_dedupe_by_message_keep_first_seen_order_and_cap_at_k():
    store = conversation(14)
    hits = [hit("m3", 0), hit("m3", 1), hit("m8"), hit("m12")]

    summary, body = split_output(reader.assemble(store, hits, 2))

    assert "命中 2 条消息" in summary
    assert {i for i, flagged in headers(body) if flagged} == {"m3", "m8"}
    assert "[m12]" not in summary and "[m12]" not in body  # 超出 k 的不是命中，也不算“未展示”
    assert "未展示" not in summary


def test_message_missing_from_timeline_is_skipped_without_using_up_k():
    store = conversation(8)
    store.hide("m3")

    summary, body = split_output(reader.assemble(store, [hit("m3"), hit("m7")], 1))

    assert [i for i, flagged in headers(body) if flagged] == ["m7"]
    assert "[m3]" not in body


def test_all_hits_gone_from_timeline_reads_as_no_hit():
    store = conversation(4)
    store.hide("m2")

    out = reader.assemble(store, [hit("m2")], 5)

    assert out == reader.NO_HIT_TEXT


def test_no_hit_text_suggests_other_keywords_or_time_range_and_has_no_separator():
    out = reader.assemble(conversation(3), [], 5)

    assert "没有找到" in out
    assert "检索词" in out and "时间范围" in out
    assert INDEX_SEPARATOR not in out.split("\n")


def test_hit_text_comes_from_authoritative_event_not_chunk_text():
    store = conversation(4)
    store._chunks["m2"] = ["过期的 chunk 文本"]

    _s, body = split_output(reader.assemble(store, [hit("m2")], 5))

    assert "第2条消息" in body
    assert "过期的" not in body


def test_long_hit_message_shows_hit_chunk_and_neighbours_with_segment_note():
    store = FakeStore()
    store.add("u1", "user", "上周那份计划再说一遍")
    store.add("a1", "assistant", marked_text(12, 500), chunk_size=500)  # 6000 字、12 段
    store.add("u2", "user", "好的")

    _s, body = split_output(reader.assemble(store, [hit("a1", 5)], 5))

    block = body.split("[a1]")[1].split("[u2]")[0]
    shown = [int(n) for n in re.findall(r"<(\d+)>", block)]
    assert shown == [3, 4, 5, 6]  # 命中段 5 及前后各扩，直到 2000 字
    assert "共 12 段，显示第 3–6 段（从 0 起）" in block
    assert "direction=message" in block
    assert "[a1] 2026-12-01 10:00:30 AI（命中）" in body


def test_long_hit_message_with_800_char_chunks_shows_hit_chunk_plus_one_neighbour():
    store = FakeStore()
    store.add("a1", "assistant", marked_text(6, 800))

    _s, body = split_output(reader.assemble(store, [hit("a1", 3)], 5))

    assert [int(n) for n in re.findall(r"<(\d+)>", body)] == [2, 3]  # 800 + 800 + 800 超过 2000
    assert "共 6 段，显示第 2–3 段（从 0 起）" in body

    _s, body = split_output(reader.assemble(store, [hit("a1", 0)], 5))

    assert [int(n) for n in re.findall(r"<(\d+)>", body)] == [0, 1]
    assert "共 6 段，显示第 0–1 段（从 0 起）" in body


def test_long_hit_uses_the_most_relevant_chunk_when_several_chunks_hit():
    store = FakeStore()
    store.add("a1", "assistant", marked_text(10, 800))

    _s, body = split_output(reader.assemble(store, [hit("a1", 7), hit("a1", 1)], 5))

    assert [int(n) for n in re.findall(r"<(\d+)>", body)] == [6, 7]  # 以名次靠前的第 7 段为中心


def test_long_context_message_shows_only_the_head_with_truncation_note():
    store = FakeStore()
    store.add("u1", "user", "给我几个方案")
    store.add("a1", "assistant", "A" * 500 + "B" * 2500)  # 3000 字，作上下文
    store.add("u2", "user", "那就按第二种")

    _s, body = split_output(reader.assemble(store, [hit("u2")], 5))

    block = body.split("[a1]")[1].split("[u2]")[0]
    assert "A" * 500 in block and "B" not in block  # 只显示开头 MESSAGE_DISPLAY_CHARS // 4 字
    assert "已截取开头，可用 conversation_read 续读" in block
    assert "本条共 3000 字" in block


def test_context_message_within_the_display_limit_is_shown_in_full():
    store = FakeStore()
    store.add("a1", "assistant", "C" * MESSAGE_DISPLAY_CHARS)
    store.add("u2", "user", "那就按第二种")

    _s, body = split_output(reader.assemble(store, [hit("u2")], 5))

    assert "C" * MESSAGE_DISPLAY_CHARS in body
    assert "已截取" not in body


def test_total_cap_stops_appending_segments_and_reports_unshown_hits_in_summary():
    store = conversation(40, lambda n: f"{n}:" + "话" * 1500)
    hits = [hit("m3"), hit("m10"), hit("m17"), hit("m24")]  # 四个互不相邻的命中，每段约 4500 字

    out = reader.assemble(store, hits, 5)

    summary, body = split_output(out)
    assert len(out) <= OUTPUT_MAX_CHARS
    assert body.count("【第") == 1
    assert [i for i, flagged in headers(body) if flagged] == ["m3"]  # 先展示最相关的
    assert "另有 3 条命中未展示（已达单次上限）" in summary
    assert all(f"[{i}]" in summary.split("另有")[1] for i in ("m10", "m17", "m24"))


def test_several_segments_are_kept_while_they_fit_and_the_count_of_unshown_is_exact():
    store = conversation(60, lambda n: f"{n}:" + "话" * 400)
    hit_ids = [f"m{n}" for n in (3, 10, 17, 24, 31, 38, 45)]  # 互不相邻

    out = reader.assemble(store, [hit(i) for i in hit_ids], 7)

    summary, body = split_output(out)
    shown = body.count("【第")
    assert 1 < shown < 7
    assert len(out) <= OUTPUT_MAX_CHARS
    assert f"另有 {7 - shown} 条命中未展示（已达单次上限）" in summary
    assert [i for i, flagged in headers(body) if flagged] == hit_ids[:shown]


def test_first_segment_larger_than_the_cap_is_trimmed_at_a_message_boundary():
    store = conversation(14, lambda n: f"{n}:" + "字" * 1800)
    hits = [hit(f"m{n}") for n in range(4, 11)]  # 七条相邻命中合并成一个超大段

    out = reader.assemble(store, hits, 7)

    summary, body = split_output(out)
    shown = headers(body)
    assert len(out) <= OUTPUT_MAX_CHARS
    assert [i for i, _ in shown] == [f"m{n}" for n in range(3, 3 + len(shown))]  # 段首起的整条消息
    assert len(shown) < 9
    for event_id, _ in shown:  # 停在消息边界：每条显示的都是完整正文
        assert f"{event_id[1:]}:" + "字" * 1800 in body
    last = shown[-1][0]
    assert "本段后续消息因达到单次上限未展示" in summary
    assert f'conversation_read(event_id="{last}", direction="after")' in summary
    unshown = sum(1 for n in range(4, 11) if f"m{n}" not in {i for i, _ in shown})
    assert f"另有 {unshown} 条命中未展示（已达单次上限）" in summary


# ============================================================ 续读


def test_read_after_returns_following_messages_in_real_order_excluding_anchor():
    store = conversation(10)

    summary, body = split_output(reader.read(store, "m3", "after", 3))

    assert [i for i, _ in headers(body)] == ["m4", "m5", "m6"]
    assert "[m4] 2026-12-01 10:01:30 ~ [m6] 2026-12-01 10:02:30" in summary
    assert "实际读取 3 条" in summary
    assert "锚点 [m3]" in summary
    assert "更早还有消息" in summary and "更晚还有消息" in summary
    assert all(not flagged for _, flagged in headers(body))


def test_read_before_returns_preceding_messages_in_chronological_order():
    store = conversation(10)

    summary, body = split_output(reader.read(store, "m6", "before", 3))

    assert [i for i, _ in headers(body)] == ["m3", "m4", "m5"]
    assert "实际读取 3 条" in summary


@pytest.mark.parametrize("count, expected", [
    (1, ["m6"]),
    (2, ["m5", "m6"]),
    (3, ["m5", "m6", "m7"]),
    (6, ["m3", "m4", "m5", "m6", "m7", "m8"]),  # 前 count // 2 条，其余在后，含锚点不超过 count
    (7, ["m3", "m4", "m5", "m6", "m7", "m8", "m9"]),
])
def test_read_around_centres_on_anchor_and_never_exceeds_count(count, expected):
    store = conversation(14)

    summary, body = split_output(reader.read(store, "m6", "around", count))

    assert [i for i, _ in headers(body)] == expected
    assert len(expected) <= count
    assert f"实际读取 {len(expected)} 条" in summary


def test_read_around_near_a_timeline_end_gives_the_unused_slots_to_the_other_side():
    store = conversation(10)

    summary, body = split_output(reader.read(store, "m2", "around", 6))
    assert [i for i, _ in headers(body)] == ["m1", "m2", "m3", "m4", "m5", "m6"]
    assert "更早没有消息了" in summary and "更晚还有消息" in summary

    summary, body = split_output(reader.read(store, "m9", "around", 6))
    assert [i for i, _ in headers(body)] == ["m5", "m6", "m7", "m8", "m9", "m10"]
    assert "更晚没有消息了" in summary and "更早还有消息" in summary

    _s, body = split_output(reader.read(store, "m1", "around", 2))
    assert [i for i, _ in headers(body)] == ["m1", "m2"]


def test_read_reports_range_ends_with_event_ids_and_times():
    store = conversation(10)

    summary, _body = split_output(reader.read(store, "m5", "around", 3))

    assert summary.startswith("时间为北京时间")
    assert "[m4] 2026-12-01 10:01:30 ~ [m6] 2026-12-01 10:02:30" in summary


def test_read_count_is_clamped_to_one_through_read_max_count():
    store = conversation(60)

    _s, body = split_output(reader.read(store, "m1", "after", 0))
    assert len(headers(body)) == 1

    _s, body = split_output(reader.read(store, "m1", "after", -5))
    assert len(headers(body)) == 1

    summary, body = split_output(reader.read(store, "m1", "after", 999))
    assert len(headers(body)) == READ_MAX_COUNT
    assert f"实际读取 {READ_MAX_COUNT} 条" in summary

    _s, body = split_output(reader.read(store, "m1", "after", "abc"))
    assert len(headers(body)) == READ_DEFAULT_COUNT


def test_read_after_last_message_and_before_first_message_say_nothing_more_exists():
    store = conversation(5)

    after_last = reader.read(store, "m5", "after", 3)
    before_first = reader.read(store, "m1", "before", 3)

    assert "没有更晚的消息" in after_last and INDEX_SEPARATOR not in after_last.split("\n")
    assert "没有更早的消息" in before_first and INDEX_SEPARATOR not in before_first.split("\n")


def test_read_outputs_stay_within_the_cap_with_real_length_event_ids():
    store = conversation(40, lambda n: "字" * 1950, id_of=real_id)
    store.add(real_id(99), "assistant", marked_text(12, 800))  # 末尾追加一条 12 段的长消息

    for direction in ("before", "after", "around"):
        out = reader.read(store, real_id(20), direction, READ_MAX_COUNT)
        assert len(out) <= OUTPUT_MAX_CHARS, direction
        assert split_output(out)[1].count("字" * 1950) >= 1
    assert len(reader.read(store, real_id(99), "message", 6, 0)) <= OUTPUT_MAX_CHARS
    assert len(reader.read(store, real_id(99), "message", 6, 6)) <= OUTPUT_MAX_CHARS


def test_assemble_stays_within_the_cap_with_real_length_event_ids_and_many_hits():
    store = conversation(90, lambda n: "话" * 700, id_of=real_id)
    hit_numbers = [3, 10, 17, 24, 31, 38, 45, 52, 59, 66]  # 互不相邻

    out = reader.assemble(store, [hit(real_id(n)) for n in hit_numbers], 10)

    summary, body = split_output(out)
    shown_hits = [i for i, flagged in headers(body) if flagged]
    assert len(out) <= OUTPUT_MAX_CHARS
    assert shown_hits == [real_id(n) for n in hit_numbers[:len(shown_hits)]]
    unshown = len(hit_numbers) - len(shown_hits)
    assert unshown > 0 and f"另有 {unshown} 条命中未展示（已达单次上限）" in summary
    assert all(f"[{real_id(n)}]" in summary for n in hit_numbers[len(shown_hits):])  # 未展示的 id 都列出，可直接续读


def test_read_unknown_or_invisible_anchor_says_so_without_guessing():
    store = conversation(5)
    store.hide("m3")

    for missing in ("evt_nope", "m3"):
        out = reader.read(store, missing, "around", 6)
        assert f"没有找到 event_id={missing}" in out
        assert "conversation_search" in out
        assert INDEX_SEPARATOR not in out.split("\n")


def test_read_rejects_unknown_direction_and_blank_event_id_with_explanations():
    store = conversation(5)

    assert "direction 必须是" in reader.read(store, "m1", "sideways", 3)
    assert "event_id 不能为空" in reader.read(store, "  ", "around", 3)


def test_read_stops_at_a_message_boundary_when_output_cap_is_reached_after_direction():
    store = conversation(12, lambda n: f"{n}:" + "字" * 1900)

    out = reader.read(store, "m1", "after", 10)

    summary, body = split_output(out)
    shown = [i for i, _ in headers(body)]
    assert len(out) <= OUTPUT_MAX_CHARS
    assert 1 <= len(shown) < 10
    assert shown == [f"m{n}" for n in range(2, 2 + len(shown))]  # 从最靠近锚点的开始连续取
    for event_id in shown:
        assert f"{event_id[1:]}:" + "字" * 1900 in body  # 每条都完整
    last = shown[-1]
    assert f"读到 [{last}] 为止，可从它继续" in summary
    assert f'conversation_read(event_id="{last}", direction="after")' in summary
    assert "更晚还有消息" in summary


def test_read_before_keeps_the_messages_nearest_the_anchor_when_capped():
    store = conversation(12, lambda n: f"{n}:" + "字" * 1900)

    out = reader.read(store, "m12", "before", 10)

    summary, body = split_output(out)
    shown = [i for i, _ in headers(body)]
    assert len(out) <= OUTPUT_MAX_CHARS
    assert shown[-1] == "m11"  # 紧邻锚点的一条一定在
    assert shown == [f"m{n}" for n in range(12 - len(shown), 12)]
    first = shown[0]
    assert f"向前读到 [{first}] 为止，可从它继续向前" in summary
    assert f'conversation_read(event_id="{first}", direction="before")' in summary


def test_read_around_always_includes_anchor_when_capped_and_notes_both_ends():
    store = conversation(15, lambda n: f"{n}:" + "字" * 1900)

    out = reader.read(store, "m8", "around", 15)

    summary, body = split_output(out)
    shown = [i for i, _ in headers(body)]
    assert len(out) <= OUTPUT_MAX_CHARS
    assert "m8" in shown
    assert shown == [f"m{n}" for n in range(int(shown[0][1:]), int(shown[-1][1:]) + 1)]
    assert "可从它继续" in summary


def test_read_clips_a_single_overlong_message_and_points_to_direction_message():
    store = FakeStore()
    store.add("u1", "user", "先发一篇长文")
    store.add("a1", "assistant", "尾" * 3000)

    summary, body = split_output(reader.read(store, "u1", "after", 1))

    assert "尾" * MESSAGE_DISPLAY_CHARS in body
    assert "尾" * (MESSAGE_DISPLAY_CHARS + 1) not in body
    assert "本条共 3000 字" in body
    assert 'conversation_read(event_id="a1", direction="message")' in body


def test_read_message_walks_through_chunks_from_part_and_states_the_remainder():
    store = FakeStore()
    store.add("u1", "user", "前情")
    store.add("a1", "assistant", marked_text(12, 800))  # 12 段，单次放不下
    store.add("u2", "user", "后续")

    summary, body = split_output(reader.read(store, "a1", "message", 6, 0))

    parts = [int(n) for n in re.findall(r"<(\d+)>", body)]
    assert parts == list(range(len(parts))) and 1 < len(parts) < 12
    end = parts[-1]
    assert f"共 12 段，显示第 0–{end} 段（从 0 起）" in summary
    assert f"剩余 {11 - end} 段" in summary
    assert f'conversation_read(event_id="a1", direction="message", part={end + 1})' in summary
    assert body.split("\n")[0] == "[a1] 2026-12-01 10:00:30 AI"
    assert "更早还有消息" in summary and "更晚还有消息" in summary
    assert len(reader.read(store, "a1", "message", 6, 0)) <= OUTPUT_MAX_CHARS

    summary2, body2 = split_output(reader.read(store, "a1", "message", 6, end + 1))
    parts2 = [int(n) for n in re.findall(r"<(\d+)>", body2)]
    assert parts2[0] == end + 1 and parts2[-1] == 11
    assert "已读到该消息末尾" in summary2
    # 头行之后就是正文：两次读取逐字拼回原文
    assert body.split("\n", 1)[1] + body2.split("\n", 1)[1] == marked_text(12, 800)


def test_read_message_on_short_message_and_part_out_of_range():
    store = conversation(4)

    summary, body = split_output(reader.read(store, "m2", "message", 6, 0))
    assert "共 1 段，显示第 0–0 段（从 0 起）" in summary
    assert "已读到该消息末尾" in summary
    assert body.endswith("第2条消息")

    out = reader.read(store, "m2", "message", 6, 5)
    assert "共 1 段" in out and "part=5 超出范围" in out
    assert INDEX_SEPARATOR not in out.split("\n")

    summary, _b = split_output(reader.read(store, "m2", "message", 6, -3))  # 负数夹到 0
    assert "显示第 0–0 段" in summary


def test_read_message_falls_back_to_authoritative_text_when_chunks_are_unavailable():
    store = conversation(3)
    store._chunks["m2"] = []

    summary, body = split_output(reader.read(store, "m2", "message", 6, 0))

    assert "共 1 段" in summary
    assert body.endswith("第2条消息")


# ================================================================ 头行解析（灵魂回看用）


def test_parse_header_round_trips_the_formatter_for_user_and_assistant():
    store = conversation(2, id_of=real_id)
    user_entry, assistant_entry = store.entry(real_id(1)), store.entry(real_id(2))

    user_header = reader._header(user_entry)
    assistant_header = reader._header(assistant_entry, hit=True)

    assert reader.parse_header(user_header) == (real_id(1), "user")
    assert reader.parse_header(assistant_header) == (real_id(2), "assistant")


def test_parse_header_rejects_lines_that_are_not_an_exact_header():
    assert reader.parse_header("") is None
    assert reader.parse_header("随便一句话") is None
    # 缺角色、多余前后缀、非法日期格式都不算
    assert reader.parse_header("[evt_1] 2026-12-01 10:00:00") is None
    assert reader.parse_header("前缀 [evt_1] 2026-12-01 10:00:00 用户") is None
    assert reader.parse_header("[evt_1] 2026-12-01 10:00:00 用户 后缀") is None
    assert reader.parse_header("[evt_1] 2026/12/01 10:00:00 用户") is None
    assert reader.parse_header("[evt_1] 2026-12-01 10:00:00 路人") is None


def test_parse_header_event_ids_ignores_forged_headers_inside_a_message_body():
    real = "[evt_real] 2026-12-01 10:00:00 用户"
    forged_inline = "消息正文里写着 [evt_fake] 2026-12-01 10:00:00 用户 这种话，不是真头行"
    text = f"{real}\n正文第一行\n{forged_inline}\n[evt_real2] 2026-12-01 10:01:00 AI（命中）\n"

    found = reader.parse_header_event_ids(text)

    assert found == ("evt_real", "evt_real2")  # 保持首次出现顺序，forged_inline 那一整行不计入


def test_parse_header_event_ids_on_empty_or_header_free_text():
    assert reader.parse_header_event_ids("") == ()
    assert reader.parse_header_event_ids("没有任何头行的说明文字。") == ()


# ================================================================ 未完成回复标记


def test_header_renders_incomplete_marker_before_hit_marker():
    store = conversation(2, id_of=real_id)
    entry = store.entry(real_id(2))
    incomplete_entry = TimelineEntry(
        entry.event_id, entry.seq, entry.role, entry.ts_text,
        entry.chunk_count, incomplete=True,
    )

    header = reader._header(incomplete_entry, hit=True)

    assert header.endswith("AI（未完成）（命中）")
    assert reader.parse_header(header) == (real_id(2), "assistant")


def test_assemble_and_read_show_incomplete_marker_for_partial_reply_entries():
    store = conversation(3, id_of=real_id)
    # m2（assistant）标记为未完成回复
    entries = store._entries
    for index, entry in enumerate(entries):
        if entry.event_id == real_id(2):
            entries[index] = TimelineEntry(
                entry.event_id, entry.seq, entry.role, entry.ts_text,
                entry.chunk_count, incomplete=True,
            )

    hits = [(real_id(2), 0, 0.9)]
    searched = reader.assemble(store, hits, k=5)
    assert "（未完成）" in searched

    read_text = reader.read(store, real_id(2), direction="around", count=3)
    assert "（未完成）" in read_text
