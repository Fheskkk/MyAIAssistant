"""CJK BM25 + RRF 检索基线（纯逻辑，零外部服务）。

冻结的行为：
- 中文按字符二元组切词、ASCII 整词小写；
- BM25 对中文命中排序稳定，短文档在同等词频下优先；
- RRF 融合分数与同分确定性顺序；
- 检索管线原样透传命中的 metadata，不替命中补记忆键。
"""

from __future__ import annotations

import pytest

from src.retrieval import DEFAULT_RRF_K, BM25Index, RetrievalPipeline, rrf_fuse, tokenize


def test_tokenize_cjk_bigrams_and_ascii_lowercase():
    assert tokenize("示例城") == ["示例", "例城"]
    assert tokenize("FastAPI 示例") == ["fastapi", "示例"]
    assert tokenize("猫") == ["猫"]
    assert tokenize("") == []
    assert tokenize("，。！") == []


def test_bm25_ranks_cjk_documents_deterministically():
    index = BM25Index(
        [
            ("mem_1", "示例城今天下雨"),
            ("mem_2", "完全无关的内容"),
            ("mem_3", "示例城"),
        ]
    )

    first = index.search("示例城", 3)
    second = index.search("示例城", 3)

    assert [doc_id for doc_id, _score in first] == ["mem_3", "mem_1"]
    assert first == second
    assert all(score > 0 for _doc_id, score in first)
    assert "mem_2" not in [doc_id for doc_id, _score in first]


def test_rrf_fuse_scores_and_tie_order():
    fused = rrf_fuse([["a", "b"], ["b", "c"]])

    assert [key for key, _score in fused] == ["b", "a", "c"]
    assert fused[0][1] == pytest.approx(1 / (DEFAULT_RRF_K + 2) + 1 / (DEFAULT_RRF_K + 1))
    assert fused[1][1] == pytest.approx(1 / (DEFAULT_RRF_K + 1))
    assert fused[2][1] == pytest.approx(1 / (DEFAULT_RRF_K + 2))
    assert rrf_fuse([["a", "b"]]) == [
        ("a", pytest.approx(1 / (DEFAULT_RRF_K + 1))),
        ("b", pytest.approx(1 / (DEFAULT_RRF_K + 2))),
    ]


def test_rrf_fuse_dedupes_keys_within_one_list_and_rejects_bad_k():
    assert [key for key, _score in rrf_fuse([["a", "a", "b"]])] == ["a", "b"]

    with pytest.raises(ValueError):
        rrf_fuse([["a"]], k=0)
    with pytest.raises(ValueError):
        rrf_fuse([["a"]], k=True)


def test_pipeline_passes_hit_metadata_through_without_inventing_memory_keys():
    class _Recaller:
        name = "bm25"

        def recall(self, query, k):
            return [
                {"id": "chunk_1", "document": "示例城今天下雨", "score": 2.0,
                 "metadata": {"library_id": "lib_a"}},
                {"id": "chunk_2", "document": "示例城", "score": 1.0, "metadata": {}},
            ]

    result = RetrievalPipeline([_Recaller()]).retrieve("示例城", k=5)

    assert [chunk.metadata for chunk in result] == [{"library_id": "lib_a"}, {}]
