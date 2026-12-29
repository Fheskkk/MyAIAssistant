"""知识切片与 embedding 模型输入预算：切出的每片都不超过模型单条输入上限留余量后的字符上界。"""

from __future__ import annotations

from src.knowledge.chunking import (
    chunk_section,
    effective_chunk_limits,
    split_long,
)
from src.retrieval.config import embedding_input_char_budget


def test_effective_limits_clamp_target_and_hard_max_to_embedding_budget():
    budget = embedding_input_char_budget()
    assert effective_chunk_limits(800, 1200, max_chars=budget) == (budget, budget)
    assert effective_chunk_limits(100, 1200, max_chars=budget) == (100, budget)


def test_long_paragraph_and_heading_prefix_stay_inside_embedding_budget():
    budget = embedding_input_char_budget()
    body = "没有句读的超长正文" * 200  # 2000 字，无标点只能硬切
    chunks = chunk_section("一个足够长的章节标题", body, 800, 1200, max_chars=budget)
    assert len(chunks) > 1
    assert all(len(chunk) <= budget for chunk in chunks)
    assert all(chunk.startswith("[一个足够长的章节标题] ") for chunk in chunks)
    assert "正文" in "".join(chunks)


def test_split_long_respects_embedding_budget_even_when_config_is_larger():
    budget = embedding_input_char_budget()
    pieces = split_long("甲" * 2000, 1200, max_chars=budget)
    assert all(len(piece) <= budget for piece in pieces)
    assert "".join(pieces) == "甲" * 2000


def test_overlong_heading_is_truncated_so_chunk_still_fits_budget():
    budget = embedding_input_char_budget()
    chunks = chunk_section("题" * 1000, "正文一句话。", 800, 1200, max_chars=budget)
    assert chunks and all(len(chunk) <= budget for chunk in chunks)
