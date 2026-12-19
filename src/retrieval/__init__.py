"""retrieval/ ——知识与对话原文共用的检索内核（BM25 关键词、召回、RRF、重排、观测）。

领域入口（PgKnowledgeRetriever 与 recall/ 的对话原文检索）各自负责表选择与领域
过滤；本包只提供与领域无关的候选契约、融合、重排门与管线执行，以及重排器
（rerank：标准 Rerank 协议）和共享检索配置（config）。
"""

from src.retrieval.bm25 import DEFAULT_B, DEFAULT_K1, BM25Index, tokenize
from src.retrieval.config import RetrievalConfig, load_retrieval_config
from src.retrieval.core import (
    DEFAULT_RRF_K,
    LEG_BM25,
    LEG_VECTOR,
    SOURCE_FUSED,
    Candidate,
    RetrievalPipeline,
    RetrievalResult,
    RerankGate,
    rrf_fuse,
)
from src.retrieval.rerank import Reranker

__all__ = [
    "DEFAULT_B",
    "DEFAULT_K1",
    "DEFAULT_RRF_K",
    "LEG_BM25",
    "LEG_VECTOR",
    "SOURCE_FUSED",
    "BM25Index",
    "Candidate",
    "Reranker",
    "RetrievalConfig",
    "RetrievalPipeline",
    "RetrievalResult",
    "RerankGate",
    "load_retrieval_config",
    "rrf_fuse",
    "tokenize",
]
