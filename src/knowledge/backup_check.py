"""knowledge/backup_check.py ——恢复后知识域对账（由恢复装配根注入 storage）。

storage 的联合备份/恢复不导入知识域（禁止反向依赖）：恢复流程通过
``verify_restored(..., knowledge_check=...)`` 端口调用本函数。

对账口径与 A1 前一致：文档/切片计数 + golden query 的 BM25 命中是否包含
期望 doc_id。只读，不写库。
"""

from __future__ import annotations

from src.knowledge.documents import PGKnowledgeStore
from src.knowledge.retrieve_pg import PgBM25Recaller


def verify_knowledge(dsn: str, schema: str, baseline: dict) -> dict:
    """恢复后知识域对账：计数 + golden query 命中（失败 = status=failed）。"""
    store = PGKnowledgeStore(dsn, schema=schema)
    # 计数口径与 A1 前一致：恢复对账含内置日记库（资料面列表默认不列日记）。
    documents = store.list_documents(include_diary=True)
    golden = baseline.get("golden_query")
    result = {
        "status": "ok",
        "documents": len(documents),
        "chunks": len(store.iter_chunks()),
        "golden_query": golden,
        "hits": [],
    }
    if golden:
        hits = PgBM25Recaller(store).recall(str(golden.get("query") or ""), 5)
        doc_ids = [str((hit.get("metadata") or {}).get("doc_id") or "") for hit in hits]
        result["hits"] = doc_ids
        if str(golden.get("expected_doc_id") or "") not in doc_ids:
            result["status"] = "failed"
    return result


__all__ = ["verify_knowledge"]
