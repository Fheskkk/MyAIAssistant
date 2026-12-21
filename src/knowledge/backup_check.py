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
    tombstones = store.tombstone_stats()
    residue_fn = getattr(store, "legacy_scope_residue", None)
    residue = residue_fn() if callable(residue_fn) else {
        "documents": 0, "chunks": 0, "vectors": 0,
    }
    expected_tombstones = baseline.get("tombstones") or {}
    result = {
        "status": "ok",
        "documents": len(documents),
        "chunks": len(store.iter_chunks()),
        "golden_query": golden,
        "tombstones": tombstones,
        "legacy_scope_residue": residue,
        "hits": [],
    }
    # 删除墓碑属于恢复必须保留的事实：数量漂移或出现“墓碑 + ready 文档”的复活
    # 迹象都判失败，避免备份恢复后重建索引把已删内容带回来。
    if expected_tombstones:
        if int(expected_tombstones.get("documents") or 0) != tombstones["documents"]:
            result["status"] = "failed"
        if int(expected_tombstones.get("libraries") or 0) != tombstones["libraries"]:
            result["status"] = "failed"
    if tombstones["resurrected"]:
        result["status"] = "failed"
    if any(int(value or 0) > 0 for value in residue.values()):
        result["status"] = "failed"
    if golden:
        hits = PgBM25Recaller(store).recall(str(golden.get("query") or ""), 5)
        doc_ids = [str((hit.get("metadata") or {}).get("doc_id") or "") for hit in hits]
        result["hits"] = doc_ids
        if str(golden.get("expected_doc_id") or "") not in doc_ids:
            result["status"] = "failed"
    return result


__all__ = ["verify_knowledge"]
