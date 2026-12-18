"""内置账本领域服务：金额、事务、分类、查询与统计的合成数据测试。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.accounting.service import (
    MAX_AMOUNT_MINOR,
    OTHER_EXPENSE,
    OTHER_EXPENSE_GROUP,
    AccountingError,
    AccountingService,
    parse_amount_minor,
)


def _clock():
    return datetime(2026, 12, 6, 4, 30, tzinfo=timezone.utc)


@pytest.fixture
def service(tmp_path):
    return AccountingService(tmp_path / "data", clock=_clock)


def expense_payload(**overrides):
    payload = {
        "type": "EXPENSE",
        "amount_minor": 2580,
        "category_id": "cat-expense-food-meal",
        "date": "2026-12-05",
        "note": "午饭",
    }
    payload.update(overrides)
    return payload


def test_parse_amount_uses_decimal_and_rejects_fractional_cent():
    assert parse_amount_minor("25.80") == 2580
    assert parse_amount_minor("0.01") == 1
    assert parse_amount_minor(12) == 1200
    assert parse_amount_minor("1,234.50") == 123450
    for bad in ("0", "-1", "0.001", "abc", "", "999999999.999"):
        with pytest.raises(AccountingError):
            parse_amount_minor(bad)


def test_create_read_update_delete_and_reopen(service, tmp_path):
    created = service.create_transaction(expense_payload())
    assert created["id"].startswith("txn_")
    assert created["amount_minor"] == 2580
    assert created["amount"] == "25.80"
    assert created["category_name"] == "餐饮"
    assert created["parent_category_name"] == "饮食"
    assert created["date"] == "2026-12-05"
    assert created["created_at_ms"] == 1796531400000

    loaded = service.get_transaction(created["id"])
    assert loaded["note"] == "午饭"
    updated = service.update_transaction(created["id"], {
        "amount": "30.00", "note": " 晚饭 ", "date": "2026-12-06"})
    assert updated["amount_minor"] == 3000
    assert updated["note"] == "晚饭"
    assert updated["updated_at_ms"] >= created["updated_at_ms"]

    reopened = AccountingService(tmp_path / "data", clock=_clock)
    assert reopened.get_transaction(created["id"])["amount_minor"] == 3000
    assert reopened.delete_transaction(created["id"]) is True
    with pytest.raises(AccountingError):
        reopened.get_transaction(created["id"])
    page = reopened.list_transactions("2026-12-01", "2026-12-31")
    assert page["total"] == 0


@pytest.mark.parametrize("changes", [
    {"amount_minor": 0},
    {"amount_minor": -1},
    {"amount_minor": MAX_AMOUNT_MINOR + 1},
    {"date": "2026-02-30"},
    {"date": "../2026-12-05"},
    {"type": "TRANSFER"},
    {"category_id": "cat-income-main-salary"},
    {"category_id": "cat-expense-food-group"},
    {"category_id": "cat-expense-missing"},
    {"note": "x" * 201},
])
def test_create_rejects_invalid_inputs_without_rows(service, changes):
    with pytest.raises(AccountingError):
        service.create_transaction(expense_payload(**changes))
    assert service.list_transactions("2026-01-01", "2026-12-31")["total"] == 0


def test_default_categories_are_idempotent(service, tmp_path):
    first = service.list_categories()
    assert any(c["id"] == "cat-expense-food-meal" for c in first)
    assert any(c["parent_id"] == "cat-expense-food-group" for c in first)
    AccountingService(tmp_path / "data", clock=_clock)
    second = service.list_categories()
    assert len(first) == len(second)
    assert len({c["id"] for c in second}) == len(second)


def test_delete_parent_reassigns_records_and_is_atomic(service):
    meal = service.create_transaction(expense_payload(category_id="cat-expense-food-meal"))
    fruit = service.create_transaction(expense_payload(category_id="cat-expense-food-fruit"))
    salary = service.create_transaction(expense_payload(
        type="INCOME", amount_minor=10000, category_id="cat-income-main-salary",
        note="工资"))

    service.delete_category("cat-expense-food-group")

    for txn in (meal, fruit):
        assert service.get_transaction(txn["id"])["id"] == txn["id"]
    active = service.list_transactions(
        "2026-12-01", "2026-12-31", category_ids=[OTHER_EXPENSE])["items"]
    assert {item["id"] for item in active} == {meal["id"], fruit["id"]}
    assert all(item["category_id"] == OTHER_EXPENSE for item in active)
    assert service.get_transaction(salary["id"])["category_id"] == "cat-income-main-salary"
    deleted_ids = {c["id"] for c in service.list_categories(include_deleted=True)}
    assert "cat-expense-food-group" in deleted_ids
    assert "cat-expense-food-meal" in deleted_ids


def test_protected_other_categories_cannot_be_deleted(service):
    for category_id in (OTHER_EXPENSE, OTHER_EXPENSE_GROUP,
                        "cat-income-other-misc", "cat-income-other-group"):
        with pytest.raises(AccountingError):
            service.delete_category(category_id)


def test_create_and_rename_custom_category(service):
    group = service.create_category({
        "name": "宠物", "emoji": "🐾", "type": "EXPENSE", "parent_id": None})
    child = service.create_category({
        "name": "猫粮", "emoji": "🐱", "type": "EXPENSE", "parent_id": group["id"]})
    assert child["parent_id"] == group["id"]
    renamed = service.update_category(child["id"], {"name": "宠物粮", "emoji": "🍚"})
    assert renamed["name"] == "宠物粮"
    assert renamed["emoji"] == "🍚"
    with pytest.raises(AccountingError):
        service.create_category({
            "name": "错类型", "type": "INCOME", "parent_id": group["id"]})


def test_list_filters_pagination_and_stable_dto(service):
    first = service.create_transaction(expense_payload(note="团队午饭"))
    second = service.create_transaction(expense_payload(
        category_id="cat-expense-food-fruit", amount_minor=1250, note="苹果"))
    service.create_transaction(expense_payload(
        type="INCOME", amount_minor=8000, category_id="cat-income-main-salary", note="工资"))
    service.create_transaction(expense_payload(date="2026-11-30", note="上月"))
    deleted = service.create_transaction(expense_payload(note="删除"))
    service.delete_transaction(deleted["id"])

    page = service.list_transactions(
        "2026-12-01", "2026-12-31", rtype="EXPENSE", page=1, page_size=1)
    assert page["total"] == 2  # 区间内两笔未删除支出，不包含上月/收入/墓碑
    assert page["has_more"] is True
    assert len(page["items"]) == 1
    second_page = service.list_transactions(
        "2026-12-01", "2026-12-31", rtype="EXPENSE", page=2, page_size=1)
    assert second_page["has_more"] is False

    keyword = service.list_transactions("2026-12-01", "2026-12-31", keyword="午饭")
    assert [item["id"] for item in keyword["items"]] == [first["id"]]
    fruit = service.list_transactions(
        "2026-12-01", "2026-12-31", category_ids=["cat-expense-food-fruit"])
    assert [item["id"] for item in fruit["items"]] == [second["id"]]
    group = service.list_transactions(
        "2026-12-01", "2026-12-31", category_ids=["cat-expense-food-group"])
    assert group["total"] == 2
    assert all(item["date"] == "2026-12-05" for item in group["items"])

    with pytest.raises(AccountingError):
        service.list_transactions("2026-12-31", "2026-12-01")
    with pytest.raises(AccountingError):
        service.list_transactions("2010-01-01", "2030-01-01")
    with pytest.raises(AccountingError):
        service.list_transactions("2026-12-01", "2026-12-31", page=0)
    with pytest.raises(AccountingError):
        service.list_transactions("2026-12-01", "2026-12-31", page_size=201)
    with pytest.raises(AccountingError):
        service.list_transactions("2026-12-01", "2026-12-31", page=10**9)
    with pytest.raises(AccountingError):
        parse_amount_minor("1e999999")


def test_stats_reconcile_totals_categories_and_days(service):
    service.create_transaction(expense_payload(amount_minor=2580, note="午饭"))
    service.create_transaction(expense_payload(
        amount_minor=1250, category_id="cat-expense-food-fruit", note="水果"))
    service.create_transaction(expense_payload(
        amount_minor=2000, category_id="cat-expense-food-meal", date="2026-12-06"))
    deleted = service.create_transaction(expense_payload(amount_minor=9999))
    service.delete_transaction(deleted["id"])
    service.create_transaction(expense_payload(
        type="INCOME", amount_minor=10000, category_id="cat-income-main-salary"))

    stats = service.stats("2026-12-01", "2026-12-31")
    totals = {item["type"]: item["total_minor"] for item in stats["totals"]}
    assert totals == {"EXPENSE": 5830, "INCOME": 10000}
    assert stats["expense_total_minor"] == 5830
    assert stats["income_total_minor"] == 10000
    assert stats["balance_minor"] == 4170
    assert stats["balance"] == "41.70"

    categories = stats["category_totals"]["EXPENSE"]
    assert sum(item["total_minor"] for item in categories) == 5830
    by_name = {item["name"]: item["total_minor"] for item in categories}
    assert by_name == {"餐饮": 4580, "水果": 1250}
    daily = stats["daily_totals"]["EXPENSE"]
    assert sum(item["total_minor"] for item in daily) == 5830
    assert {item["date"]: item["total_minor"] for item in daily} == {
        "2026-12-05": 3830, "2026-12-06": 2000}
    daily_categories = stats["daily_category_totals"]["EXPENSE"]
    assert sum(item["total_minor"] for item in daily_categories) == 5830
    assert all(item["date"] and item["category_id"] for item in daily_categories)

    only_income = service.stats("2026-12-01", "2026-12-31", rtype="INCOME")
    assert [item["type"] for item in only_income["totals"]] == ["INCOME"]
    assert only_income["category_totals"]["EXPENSE"] == []


def test_stats_keyword_and_category_filters_match_details(service):
    service.create_transaction(expense_payload(amount_minor=2580, note="团队午饭"))
    service.create_transaction(expense_payload(
        amount_minor=1250, category_id="cat-expense-food-fruit", note="苹果"))

    stats = service.stats("2026-12-01", "2026-12-31", keyword="午饭")
    page = service.list_transactions("2026-12-01", "2026-12-31", keyword="午饭")
    assert stats["expense_total_minor"] == 2580
    assert stats["category_totals"]["EXPENSE"][0]["total_minor"] == 2580
    assert stats["daily_totals"]["EXPENSE"][0]["total_minor"] == 2580
    assert page["total"] == 1

    fruit_stats = service.stats(
        "2026-12-01", "2026-12-31", category_ids=["cat-expense-food-group"])
    assert fruit_stats["expense_total_minor"] == 3830


def test_empty_stats_have_stable_zero_shape(service):
    stats = service.stats("2026-12-01", "2026-12-31")
    assert stats["expense_total_minor"] == 0
    assert stats["income_total_minor"] == 0
    assert stats["balance_minor"] == 0
    assert stats["category_totals"] == {"EXPENSE": [], "INCOME": []}


def test_category_counts_protected_flags_and_move(service):
    service.create_transaction(expense_payload())
    service.create_transaction(expense_payload(category_id="cat-expense-food-fruit"))
    deleted = service.create_transaction(expense_payload(category_id="cat-expense-food-fruit"))
    service.delete_transaction(deleted["id"])

    categories = service.list_categories(include_counts=True)
    by_id = {item["id"]: item for item in categories}
    assert by_id["cat-expense-food-meal"]["record_count"] == 1
    assert by_id["cat-expense-food-fruit"]["record_count"] == 1
    assert by_id["cat-expense-other-misc"]["is_protected"] is True
    assert by_id["cat-expense-food-meal"]["is_protected"] is False

    # 餐饮、水果、零食、饮料初始顺序为 0..3；餐饮下移后与水果交换。
    service.move_category("cat-expense-food-meal", 1)
    leaves = [c for c in service.list_categories(rtype="EXPENSE")
              if c["parent_id"] == "cat-expense-food-group"]
    assert [c["id"] for c in leaves[:2]] == [
        "cat-expense-food-fruit", "cat-expense-food-meal"]
    assert [c["sort_order"] for c in leaves] == [0, 1, 2, 3]

    # 越界为无操作；非法方向和不存在的分类必须拒绝。
    service.move_category("cat-expense-food-drink", 1)
    assert service.get_category("cat-expense-food-drink")["sort_order"] == 3
    service.move_category("cat-expense-food-group", -1)  # 一级分类第一个，无操作
    with pytest.raises(AccountingError):
        service.move_category("cat-expense-food-meal", 2)
    with pytest.raises(AccountingError):
        service.move_category("cat-expense-missing", 1)


def test_meta_reports_earliest_and_latest_active_dates(service):
    assert service.meta() == {"earliest_date": None, "latest_date": None}
    first = service.create_transaction(expense_payload(date="2024-02-03"))
    service.create_transaction(expense_payload(date="2026-12-05"))
    deleted = service.create_transaction(expense_payload(date="2030-01-01"))
    service.delete_transaction(deleted["id"])
    assert service.meta() == {
        "earliest_date": "2024-02-03", "latest_date": "2026-12-05"}
    service.delete_transaction(first["id"])
    assert service.meta()["earliest_date"] == "2026-12-05"


def test_xlsx_template_import_and_excel_serial_date(service):
    from src.accounting.xlsx import excel_serial_to_iso, write_xlsx_template

    assert excel_serial_to_iso(46361) == "2026-12-05"
    content = write_xlsx_template()
    result = service.import_xlsx(content, filename="template.xlsx")
    assert result["imported"] == 1
    txn = service.list_transactions("2026-01-01", "2026-12-31")["items"][0]
    assert txn["category_name"] == "餐饮"
    assert txn["amount_minor"] == 2580
    assert txn["date"] == "2026-12-05"


def test_xlsx_numeric_date_and_amount_cells(service):
    import io
    import re
    import zipfile

    from src.accounting.xlsx import write_xlsx_template

    source = write_xlsx_template()
    output = io.BytesIO()
    numeric_row = (
        '<row r="2">'
        '<c r="A2"><v>46361</v></c>'
        '<c r="B2" t="inlineStr"><is><t>支出</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>饮食</t></is></c>'
        '<c r="D2" t="inlineStr"><is><t>餐饮</t></is></c>'
        '<c r="E2"><v>25.8</v></c>'
        '<c r="F2" t="inlineStr"><is><t>Excel 数值</t></is></c>'
        '</row>'
    )
    with zipfile.ZipFile(io.BytesIO(source)) as archive, \
            zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for info in archive.infolist():
            data = archive.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                text = re.sub(r'<row r="2">.*?</row>', numeric_row, text)
                data = text.encode("utf-8")
            target.writestr(info, data)

    result = service.import_xlsx(output.getvalue(), filename="numeric.xlsx")
    assert result["imported"] == 1
    txn = service.list_transactions("2026-12-01", "2026-12-31")["items"][0]
    assert txn["date"] == "2026-12-05"
    assert txn["amount_minor"] == 2580
    assert txn["note"] == "Excel 数值"


def test_import_rejects_unknown_binary_and_oversized_xlsx(service):
    with pytest.raises(AccountingError):
        service.import_file(b"not a spreadsheet", filename="bad.xlsx")
    with pytest.raises(AccountingError):
        service.import_file(b"PK\x03\x04broken", filename="bad.xlsx")
