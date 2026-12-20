"""账本 HTTP 面：真实 WebAdapter + SQLite 临时账本，不连 PostgreSQL。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.accounting.service import AccountingService


@pytest.fixture
def service(tmp_path):
    return AccountingService(tmp_path / "data")


@pytest.fixture
def client(tmp_path, service):
    adapter = WebAdapter(SimpleNamespace(root=tmp_path / "data"), asyncio.Queue(),
                         accounting_service=service)
    return TestClient(adapter.app)


def payload(**changes):
    body = {
        "type": "EXPENSE",
        "amount": "25.80",
        "category_id": "cat-expense-food-meal",
        "date": "2026-12-05",
        "note": "午饭",
    }
    body.update(changes)
    return body


def test_transaction_category_stats_roundtrip(client):
    categories = client.get("/accounting/categories")
    assert categories.status_code == 200
    assert any(item["id"] == "cat-expense-food-meal" for item in categories.json()["items"])

    created = client.post("/accounting/transactions", json=payload())
    assert created.status_code == 201, created.text
    txn = created.json()
    assert txn["amount_minor"] == 2580
    assert txn["category_name"] == "餐饮"

    loaded = client.get(f"/accounting/transactions/{txn['id']}")
    assert loaded.status_code == 200
    updated = client.put(f"/accounting/transactions/{txn['id']}", json=payload(note="晚饭"))
    assert updated.status_code == 200
    assert updated.json()["note"] == "晚饭"

    listing = client.get("/accounting/transactions?start=2026-12-01&end=2026-12-31")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1

    stats = client.get("/accounting/stats?start=2026-12-01&end=2026-12-31")
    assert stats.status_code == 200
    assert stats.json()["expense_total_minor"] == 2580

    deleted = client.delete(f"/accounting/transactions/{txn['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.get(f"/accounting/transactions/{txn['id']}").status_code == 404


def test_category_crud_and_delete_fallback(client):
    group = client.post("/accounting/categories", json={
        "name": "宠物", "emoji": "🐾", "type": "EXPENSE"})
    assert group.status_code == 201
    group_id = group.json()["id"]
    child = client.post("/accounting/categories", json={
        "name": "猫粮", "emoji": "🐱", "type": "EXPENSE", "parent_id": group_id})
    assert child.status_code == 201
    child_id = child.json()["id"]

    renamed = client.put(f"/accounting/categories/{child_id}", json={"name": "粮食"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "粮食"
    assert client.delete(f"/accounting/categories/{group_id}").status_code == 200
    assert client.delete("/accounting/categories/cat-expense-other-misc").status_code == 400


def test_invalid_inputs_and_missing_resources_are_4xx(client):
    bad = client.post("/accounting/transactions", json=payload(amount="0"))
    assert bad.status_code == 400
    assert "金额" in bad.json()["detail"]
    wrong_type = client.post("/accounting/transactions", json=payload(
        category_id="cat-income-main-salary"))
    assert wrong_type.status_code == 400
    missing = client.put("/accounting/transactions/txn_missing", json=payload())
    assert missing.status_code == 404
    assert client.delete("/accounting/transactions/txn_missing").status_code == 404
    invalid_range = client.get("/accounting/stats?start=2026-12-31&end=2026-12-01")
    assert invalid_range.status_code == 400


def test_csv_import_and_export(client):
    content = (
        "日期,类型,一级分类,二级分类,金额(元),备注\n"
        "2026-12-05,支出,饮食,餐饮,25.80,午饭\n"
    ).encode("utf-8")
    imported = client.post(
        "/accounting/import",
        files={"file": ("jianji.csv", content, "text/csv")},
    )
    assert imported.status_code == 201, imported.text
    assert imported.json()["imported"] == 1

    exported = client.get("/accounting/export?start=2026-12-01&end=2026-12-31")
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("text/csv")
    assert "attachment" in exported.headers["content-disposition"]
    assert "25.80" in exported.text


def test_category_counts_move_meta_and_templates(client):
    client.post("/accounting/transactions", json=payload())
    categories = client.get("/accounting/categories?include_counts=true")
    assert categories.status_code == 200
    meal = next(item for item in categories.json()["items"]
                if item["id"] == "cat-expense-food-meal")
    assert meal["record_count"] == 1
    assert meal["is_protected"] is False

    moved = client.post("/accounting/categories/cat-expense-food-meal/move",
                        json={"direction": 1})
    assert moved.status_code == 200, moved.text
    assert moved.json()["sort_order"] == 1
    assert client.post("/accounting/categories/cat-expense-food-meal/move",
                       json={"direction": 9}).status_code == 400
    assert client.post("/accounting/categories/cat-missing/move",
                       json={"direction": 1}).status_code == 404

    meta = client.get("/accounting/meta")
    assert meta.status_code == 200
    assert meta.json() == {"earliest_date": "2026-12-05",
                           "latest_date": "2026-12-05"}

    csv_template = client.get("/accounting/template?format=csv")
    assert csv_template.status_code == 200
    assert "日期" in csv_template.text
    xlsx_template = client.get("/accounting/template?format=xlsx")
    assert xlsx_template.status_code == 200
    assert xlsx_template.content.startswith(b"PK")
    imported = client.post(
        "/accounting/import",
        files={"file": ("template.xlsx", xlsx_template.content,
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet")},
    )
    assert imported.status_code == 201, imported.text
    assert imported.json()["imported"] == 1
    assert client.get("/accounting/template?format=pdf").status_code == 400


def test_accounting_write_requires_bearer_token(tmp_path, service):
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    adapter = WebAdapter(SimpleNamespace(root=tmp_path / "data"), asyncio.Queue(),
                         accounting_service=service)
    adapter.static_dir = str(static_dir)
    adapter.api_token = "secret-token"
    protected = TestClient(adapter.app)
    for method in ("get", "post"):
        response = getattr(protected, method)(
            "/accounting/categories" if method == "get" else "/accounting/transactions",
            **({"json": payload()} if method == "post" else {}))
        assert response.status_code == 401
    authorized = protected.post(
        "/accounting/transactions", json=payload(),
        headers={"Authorization": "Bearer secret-token"})
    assert authorized.status_code == 201
    assert protected.get(
        "/accounting/categories",
        headers={"Authorization": "Bearer secret-token"}).status_code == 200
