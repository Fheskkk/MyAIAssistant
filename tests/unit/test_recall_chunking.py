"""对话原文切块：各段拼接逐字等于原文，每段不超过上限，优先在自然边界断开。"""

from __future__ import annotations

import random

import pytest

from src.recall.chunking import effective_chunk_max_chars, split_message
from src.retrieval.config import embedding_input_char_budget


def _assert_invariants(text: str, parts: list[str], max_chars: int) -> None:
    assert "".join(parts) == text
    assert all(1 <= len(part) <= max_chars for part in parts)


def test_short_message_is_a_single_part():
    assert split_message("你好") == ["你好"]
    assert split_message("a") == ["a"]


def test_message_of_exactly_max_chars_is_a_single_part():
    text = "测" * 800
    assert split_message(text, max_chars=800) == [text]
    assert split_message("x" * 10, max_chars=10) == ["x" * 10]


def test_default_chunk_limit_respects_embedding_input_budget():
    """默认每段长度跟着 embedding 模型的输入上限留余量，而不是固定 800 字。"""
    limit = effective_chunk_max_chars()
    assert 1 <= limit <= embedding_input_char_budget() < 512
    assert limit <= 800
    text = "测" * (limit * 3 + 5)
    parts = split_message(text)
    assert "".join(parts) == text
    assert all(1 <= len(part) <= limit for part in parts)


def test_long_chinese_text_without_punctuation_is_hard_cut():
    text = "无标点的长句" * 400  # 2400 字
    parts = split_message(text, max_chars=800)
    _assert_invariants(text, parts, 800)
    assert [len(part) for part in parts] == [800, 800, 800]


def test_blank_line_is_preferred_over_later_newline_and_punctuation():
    text = "甲" * 450 + "\n\n" + "乙" * 100 + "\n" + "丙" * 100 + "。" + "丁" * 400
    parts = split_message(text, max_chars=800)
    assert parts[0] == "甲" * 450 + "\n\n"  # 在 \n\n 之后断开
    _assert_invariants(text, parts, 800)


def test_newline_is_preferred_over_later_sentence_end():
    text = "甲" * 450 + "\n" + "乙" * 100 + "。" + "丙" * 400
    parts = split_message(text, max_chars=800)
    assert parts[0] == "甲" * 450 + "\n"
    _assert_invariants(text, parts, 800)


def test_sentence_end_is_preferred_over_later_space():
    text = "甲" * 450 + "。" + "乙" * 100 + " " + "丙" * 400
    parts = split_message(text, max_chars=800)
    assert parts[0] == "甲" * 450 + "。"
    _assert_invariants(text, parts, 800)


def test_space_is_used_when_no_better_break_exists():
    text = "甲" * 450 + " " + "乙" * 500
    parts = split_message(text, max_chars=800)
    assert parts[0] == "甲" * 450 + " "
    _assert_invariants(text, parts, 800)


@pytest.mark.parametrize("mark", list("。！？!?；;…"))
def test_each_sentence_ending_mark_is_a_break_point(mark):
    text = "甲" * 500 + mark + "乙" * 500
    parts = split_message(text, max_chars=800)
    assert parts[0] == "甲" * 500 + mark
    _assert_invariants(text, parts, 800)


def test_ascii_period_is_not_a_break_point():
    # 小数点、缩写里的句点不是句末
    text = "3" * 500 + "." + "4" * 500
    parts = split_message(text, max_chars=800)
    assert [len(part) for part in parts] == [800, 201]


def test_break_before_window_start_is_ignored():
    # 第 100 位的空行落在 [400, 800] 窗口之外：不在那里断，宁可硬切
    text = "甲" * 100 + "\n\n" + "乙" * 1000
    parts = split_message(text, max_chars=800)
    assert [len(part) for part in parts] == [800, 302]


def test_blank_line_with_trailing_spaces_and_crlf_counts_as_blank_line():
    crlf = "甲" * 450 + "\r\n\r\n" + "乙" * 100 + "\n" + "丙" * 400
    assert split_message(crlf, max_chars=800)[0] == "甲" * 450 + "\r\n\r\n"
    spaced = "甲" * 450 + "\n  \t\n" + "乙" * 100 + "\n" + "丙" * 400
    assert split_message(spaced, max_chars=800)[0] == "甲" * 450 + "\n  \t\n"


def _synthetic_texts() -> list[str]:
    rng = random.Random(20261213)
    alphabet = ["甲", "乙", "丙", "。", "！", "\n", "\n\n", " ", "\t", "…", "a", "b", ".", "\r\n", "；"]
    texts = [
        "你好" * 3000,
        "第一段。\n\n第二段！\n第三段？" * 200,
        "line one\nline two with spaces and, commas; semicolons.\n\n" * 90,
        "emoji 😀😃😄 mixed 文本，含有标点。" * 150,
        " " * 5000,
        "\n" * 2500,
        "a" + " " * 2400 + "b",
        "。" * 1700,
    ]
    for size in (1, 2, 799, 800, 801, 1599, 1600, 1601, 4000):
        for _ in range(4):
            texts.append("".join(rng.choice(alphabet) for _ in range(size)))
    return texts


@pytest.mark.parametrize("max_chars", [800, 100, 7, 2])
def test_synthetic_texts_roundtrip_and_respect_limit(max_chars):
    for text in _synthetic_texts():
        parts = split_message(text, max_chars=max_chars)
        _assert_invariants(text, parts, max_chars)
        if len(text) <= max_chars:
            assert parts == [text]
        else:
            assert len(parts) >= 2
