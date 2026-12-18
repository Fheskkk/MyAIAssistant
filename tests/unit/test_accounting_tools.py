"""AI 账本工具：注册表、金额/日期契约和服务注入。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from src.accounting.service import AccountingService
from src.tools import accounting_tools
from src.tools.registry import REGISTRY, ToolExecutor


def test_accounting_tools_registered_and_described():
    for name in (
        "accounting_list_categories",
        "accounting_list_transactions",
        "accounting_get_stats",
        "accounting_add_transaction",
    ):
        assert name in REGISTRY
        assert REGISTRY[name].schema.description
    schema = REGISTRY["accounting_add_transaction"].schema.parameters
    assert set(schema["required"]) == {"type", "amount", "category_id", "date"}
    assert "元" in schema["properties"]["amount"]["description"]


def test_tool_functions_use_injected_service(tmp_path):
    svc = AccountingService(tmp_path / "data",
                           clock=lambda: datetime(2026, 12, 6, tzinfo=timezone.utc))
    accounting_tools.bind(service=svc)
    try:
        categories = accounting_tools.accounting_list_categories()
        assert categories["count"] > 0
        created = accounting_tools.accounting_add_transaction(
            type="EXPENSE", amount="25.80", category_id="cat-expense-food-meal",
            date="2026-12-05", note="午饭")
        assert created["amount_minor"] == 2580
        listing = accounting_tools.accounting_list_transactions(
            start="2026-12-01", end="2026-12-31")
        assert listing["total"] == 1
        stats = accounting_tools.accounting_get_stats(
            start="2026-12-01", end="2026-12-31", type="EXPENSE")
        assert stats["expense_total_minor"] == 2580
    finally:
        accounting_tools.bind(service=None)


def test_executor_pairs_tool_result_and_rejects_bad_input(tmp_path):
    svc = AccountingService(tmp_path / "data")
    storage = SimpleNamespace(root=tmp_path / "data", append=None)

    async def append(_event):
        return None

    storage.append = append
    executor = ToolExecutor(storage)
    accounting_tools.bind(service=svc)
    try:
        result = asyncio.run(executor.execute(
            "call_1", "accounting_add_transaction",
            {"type": "EXPENSE", "amount": "0", "category_id": "cat-expense-food-meal",
             "date": "2026-12-05"}, None))
        assert result.payload["ok"] is False
        assert "金额" in result.payload["result"]
        assert svc.list_transactions("2026-12-01", "2026-12-31")["total"] == 0
    finally:
        accounting_tools.bind(service=None)
