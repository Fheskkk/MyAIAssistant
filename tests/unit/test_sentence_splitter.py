"""句级 TTS 切句器的边界用例（数字/英文/引号/括号）。"""

from __future__ import annotations

from src.speech.sentence import flush_remainder, split_sentences


def _sentences(text: str, cursor: int = 0, **kwargs) -> tuple[str, ...]:
    return split_sentences(text, cursor, **kwargs).sentences


def test_decimal_numbers_are_not_split():
    assert _sentences("圆周率是 3.14，约为 3.1416。下一句。") == (
        "圆周率是 3.14，约为 3.1416。",
        "下一句。",
    )
    # 句末小数后的点仍可收句（数字本身不被截断）
    assert _sentences("The value is 3.14. Next one.") == (
        "The value is 3.14.",
        "Next one.",
    )


def test_english_abbreviations_and_initials_are_not_split():
    assert _sentences("Use e.g. this and i.e. that. Then stop.") == (
        "Use e.g. this and i.e. that.",
        "Then stop.",
    )
    assert _sentences("Dr. Smith lives in the U.S. and works here. Today he left.") == (
        "Dr. Smith lives in the U.S. and works here.",
        "Today he left.",
    )


def test_url_dots_do_not_split():
    assert _sentences("访问 https://example.com/a.b?x=1.2 后再说。下一句。") == (
        "访问 https://example.com/a.b?x=1.2 后再说。",
        "下一句。",
    )


def test_quoted_sentence_keeps_closing_quote_with_previous_sentence():
    assert _sentences("他说：“你好。”然后走了。") == (
        "他说：“你好。”",
        "然后走了。",
    )
    assert _sentences('He said "Hello." Then left.') == (
        'He said "Hello."',
        "Then left.",
    )


def test_parenthesized_punctuation_is_not_a_split_point():
    assert _sentences("这是说明（包含句子。仍在括号内）的结果。结束。") == (
        "这是说明（包含句子。仍在括号内）的结果。",
        "结束。",
    )
    # 句末标点后紧跟右括号：括号收在上一句里
    assert _sentences("（第一句。）第二句。") == (
        "（第一句。）",
        "第二句。",
    )
    assert _sentences("结论（参见图 2）成立。下一句。") == (
        "结论（参见图 2）成立。",
        "下一句。",
    )


def test_streaming_partial_quote_waits_for_closing_mark():
    text = "他说：“你好。"
    split = split_sentences(text)
    assert split.sentences == ()
    assert split.cursor == 0  # 未闭合引号：不提前切，游标不前进

    text += "”然后"
    split = split_sentences(text, split.cursor)
    assert split.sentences == ("他说：“你好。”",)


def test_cjk_terminator_before_english_still_splits():
    assert _sentences("你好。Hello there.") == ("你好。", "Hello there.")


def test_cursor_never_resplits_previous_text():
    first = split_sentences("第一句。第二")
    assert first.sentences == ("第一句。",)
    second = split_sentences("第一句。第二句。", first.cursor)
    assert second.sentences == ("第二句。",)
    assert flush_remainder("第一句。第二句。尾", second.cursor) == "尾"
