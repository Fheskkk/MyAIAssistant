"""分类删除与新账创建并发时，不允许有效记录留在已删除分类。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from src.accounting.service import AccountingService


def test_concurrent_delete_and_create_never_orphans_active_record(tmp_path):
    data_root = tmp_path / "data"
    service = AccountingService(data_root)
    payload = {
        "type": "EXPENSE", "amount_minor": 100,
        "category_id": "cat-expense-food-meal", "date": "2026-12-05", "note": "并发",
    }

    def create():
        try:
            return service.create_transaction(payload)["id"]
        except Exception:
            return None

    def delete():
        service.delete_category("cat-expense-food-group")

    with ThreadPoolExecutor(max_workers=2) as pool:
        deletion = pool.submit(delete)
        creations = [pool.submit(create) for _ in range(8)]
        deletion.result()
        ids = [future.result() for future in creations]

    with service._session() as conn:
        rows = conn.execute(
            """SELECT t.id, c.is_deleted, t.category_id
               FROM transactions t LEFT JOIN categories c ON c.id = t.category_id
               WHERE t.is_deleted = 0"""
        ).fetchall()
    assert all(row["is_deleted"] == 0 for row in rows)
    assert all(row["category_id"] == "cat-expense-other-misc" for row in rows)
    assert sum(1 for txn_id in ids if txn_id) == len(rows)
