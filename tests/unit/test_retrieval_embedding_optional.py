"""缺向量模型时检索照常可用（关键词腿）并显式标注向量不可用。

只用替身存储，不连 PostgreSQL、不调 embedding。
"""

from __future__ import annotations

from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan
from src.knowledge.retrieve_pg import PgKnowledgeRetriever
from src.recall.indexer import ConversationIndexer


class _RecallStore:
    def stats(self, space_id):
        assert space_id is None
        return {
            "messages": 3, "chunks": 3, "vectors": 0, "missing_vectors": 0,
            "rejected_vectors": 0, "cursor": 5, "latest_message_seq": 5,
        }


class _KnowledgeStore:
    def iter_chunks(self):
        return []


def _plan() -> LibraryPlan:
    # default 已退役：全局默认检索/生成方案经 global_plan_provider 提供。
    return LibraryPlan(
        library_id="", name="",
        retrieval=RetrievalPlan(), generation=GenerationPlan(),
    )


def test_recall_status_marks_vector_search_unavailable_without_embedder():
    indexer = ConversationIndexer(_RecallStore(), embedder=None)

    status = indexer.status()

    assert status["embedding_configured"] is False
    assert status["vector_search"] == "unavailable"
    assert "关键词" in status["embedding_reason"]
    # 关键词腿的数据统计照常返回
    assert status["chunks"] == 3


def test_knowledge_retrieval_status_degrades_to_keywords():
    retriever = PgKnowledgeRetriever(_KnowledgeStore(), vector_store=None, embedder=None,
                                     plans={}, global_plan_provider=_plan)

    status = retriever.retrieval_status()

    assert status["embedding_configured"] is False
    assert status["vector_search"] == "unavailable"
    assert "关键词" in status["embedding_reason"]
    # BM25 腿仍在检索链里（不是整条检索不可用）
    assert "bm25" in retriever.legs
