"""向量空间构建：批大小出厂默认、失败分类与暂停闸的纯函数面（无 PG）。

端到端（落库暂停、重启不丢、批大小变更后续建、并发点击）在
``tests/integration/test_embedding_spaces.py``（需要 Docker + PG）。
本文件只覆盖不需要数据库、也绝不能联网的部分。
"""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import httpx

from src.llm import health as health_unit
from src.retrieval.config import RetrievalConfig, load_retrieval_config
from src.storage import pg_embedding_spaces as spaces_unit

REPO_ROOT = Path(__file__).resolve().parents[2]


def _transport_error(code: str = "upstream_timeout", *, pause: bool = True,
                     http_status: int | None = None):
    return health_unit.LLMTransportError(
        "boom", provider="fake", model="fake-embed",
        info=health_unit.FailureInfo(
            error_code=code, error_source="network", retryable=True, pause=pause,
            http_status=http_status, message="connect timeout",
        ),
    )


# ------------------------------------------------------------------ 默认批大小


def test_batch_size_default_is_one_everywhere():
    assert RetrievalConfig().embedding_batch_size == 1
    assert inspect.signature(
        spaces_unit.EmbeddingSpaceService).parameters["batch_size"].default == 1
    from src.recall.indexer import DEFAULT_EMBED_BATCH
    from src.llm.embedding import EMBEDDING_BATCH_SIZE

    assert DEFAULT_EMBED_BATCH == 1
    assert EMBEDDING_BATCH_SIZE == 1


def test_tracked_memory_yaml_ships_batch_size_one():
    """tracked 默认文件与代码默认同值：升级后不要求用户改本机配置。"""
    config = load_retrieval_config(
        tracked_path=REPO_ROOT / "configs" / "memory.yaml",
        local_path=REPO_ROOT / "configs" / "memory.local.yaml",
    )
    assert config.embedding_batch_size == 1


# ------------------------------------------------------------------ 失败分类


def test_channel_failure_carries_a_classified_reason_and_pause_flag():
    detail = spaces_unit._failure_detail(_transport_error("upstream_timeout"))

    assert detail["code"] == "upstream_timeout"
    assert detail["label"] == "上游超时"
    assert detail["pause"] is True
    assert detail["http_status"] is None
    assert spaces_unit._error_text(detail) == "upstream_timeout（上游超时）"


def test_rate_limit_and_auth_are_classified_too():
    limit = spaces_unit._failure_detail(_transport_error("rate_limited"))
    auth = spaces_unit._failure_detail(_transport_error("authentication_failed"))

    assert (limit["code"], limit["label"]) == ("rate_limited", "触发上游限流")
    assert (auth["code"], auth["label"]) == ("authentication_failed", "API Key 无效或未授权")


def test_response_validation_failure_pauses_nothing():
    exc = spaces_unit._failure_detail(
        SimpleNamespace(code="embedding_count_mismatch"))
    # 没有 pause 属性（确定性坏结果）：不暂停，只把原因写进作业
    assert exc["pause"] is False
    assert exc["code"] == "embedding_count_mismatch"


def test_unknown_error_falls_back_to_the_exception_class_name():
    detail = spaces_unit._failure_detail(RuntimeError("validation_failed"))
    assert detail["code"] == "RuntimeError"
    assert detail["classified"] is False  # 不把类名当错误码写进 error_code
    assert detail["pause"] is False


def test_job_view_exposes_the_error_code_column():
    row = ("vsj_1", "vsp_1", "failed", 1, 3, 1, "upstream_timeout（上游超时）",
           "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", "upstream_timeout")
    item = spaces_unit._job_dict(row)
    assert item["error_code"] == "upstream_timeout"
    assert item["batch_size"] == 1


# ------------------------------------------------------------------ 暂停闸


def test_retriever_skips_embedding_while_paused_and_never_calls_upstream():
    """启动补嵌 / 上传钩子 / 逐库重建共用的 reindex：暂停时零请求、零删除。"""
    from src.knowledge.retrieve_pg import PgKnowledgeRetriever

    calls = {"embed": 0}

    class _Store:
        def iter_chunks(self):
            calls["embed"] += 100  # 被调用就说明没拦住（不该发生）
            return []

    class _Embedder:
        def embed(self, texts):
            calls["embed"] += 1
            return [[0.0]]

    pause = {"code": "upstream_timeout", "label": "上游超时", "space_id": "vsp_1"}
    retriever = PgKnowledgeRetriever(
        _Store(), None, _Embedder(), embedding_pause_gate=lambda: dict(pause))
    report = retriever.reindex()

    assert report["paused"] is True
    assert report["pause"] == pause
    assert report["embedded"] == 0
    assert calls["embed"] == 0


def test_retriever_keeps_working_when_the_pause_gate_itself_fails():
    """闸读失败不能被当成「已暂停」：否则一次 PG 抖动会静默停掉所有补嵌。"""
    from src.knowledge.retrieve_pg import PgKnowledgeRetriever

    def broken():
        raise RuntimeError("pg down")

    retriever = PgKnowledgeRetriever(
        SimpleNamespace(iter_chunks=lambda: []), None, None,
        embedding_pause_gate=broken)
    report = retriever.reindex()
    assert "paused" not in report
