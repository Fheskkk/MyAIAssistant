"""日记切片规则单元测试（纯规则，零网络/零数据库）。"""

from __future__ import annotations

from src.diary.chunking import (
    DIARY_CHUNK_OVERLAP_TOKENS,
    DIARY_CHUNK_TARGET_TOKENS,
    chunk_diary,
)
from src.storage import file_parser


def _doc(markdown: str) -> file_parser.ParsedDoc:
    return file_parser.parse(markdown.encode("utf-8"), "2026-12-05.md")


def test_short_diary_is_a_single_chunk():
    text = "# 标题\n\n## 第一节\n短内容。\n\n## 第二节\n另一段。"
    chunks = chunk_diary(_doc(text))
    assert chunks == [text.strip()]


def test_long_diary_is_split_by_sections():
    body1 = "第一节内容。" * 80
    body2 = "第二节内容。" * 80
    text = f"# 标题\n\n## 第一节\n{body1}\n\n## 第二节\n{body2}"
    chunks = chunk_diary(_doc(text))
    assert any(chunk.startswith("[第一节] ") for chunk in chunks)
    assert any(chunk.startswith("[第二节] ") for chunk in chunks)
    assert len([c for c in chunks if c.startswith("[第一节] ")]) > 1
    assert len([c for c in chunks if c.startswith("[第二节] ")]) > 1


def test_long_section_uses_sentence_aligned_overlap():
    body = "".join(f"这是第{i}句日记内容。" for i in range(1, 61))
    chunks = chunk_diary(_doc(f"## 工作\n{body}"))
    assert len(chunks) >= 2
    bodies = [chunk.removeprefix("[工作] ") for chunk in chunks]
    for piece in bodies:
        assert len(piece) <= DIARY_CHUNK_TARGET_TOKENS
        assert piece.endswith("。")
    for previous, following in zip(bodies, bodies[1:]):
        overlap = 0
        for size in range(min(len(previous), DIARY_CHUNK_OVERLAP_TOKENS), 0, -1):
            if following.startswith(previous[-size:]):
                overlap = size
                break
        assert overlap > 0
        assert following[:overlap].endswith("。")


def test_paragraphs_that_fit_are_not_split():
    para1 = "甲" * 150 + "。"
    para2 = "乙" * 150 + "。"
    chunks = chunk_diary(_doc(f"## 章节\n{para1}\n\n{para2}"))
    assert chunks == [f"[章节] {para1}", f"[章节] {para2}"]


def test_single_sentence_over_target_is_hard_split_only_as_fallback():
    sentence = "没有句读的超长内容" * 60
    chunks = chunk_diary(_doc(f"## 章节\n{sentence}"))
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk.removeprefix("[章节] ")) <= DIARY_CHUNK_TARGET_TOKENS
