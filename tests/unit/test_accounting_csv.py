"""简记 CSV 模板：编码、分类匹配、错误行、公式防护与导出回读。"""

from __future__ import annotations

from datetime import datetime, timezone

from src.accounting.service import AccountingService, OTHER_EXPENSE


def _service(tmp_path):
    return AccountingService(
        tmp_path / "data", clock=lambda: datetime(2026, 12, 6, tzinfo=timezone.utc))


def _csv(text: str) -> bytes:
    return ("\ufeff" + text).encode("utf-8")


STANDARD = """日期,类型,一级分类,二级分类,金额(元),备注
2026-12-05,支出,饮食,餐饮,25.80,"午饭, 和朋友"
2026/12/06,收入,收入,工资收入,"10,000.00",工资
2026-12-07,支出,饮食,不存在,12.30,分类缺失归其它
2026-13-01,支出,饮食,餐饮,9.90,日期无效
2026-12-08,支出,饮食,餐饮,0,金额无效
"""


def test_import_jianji_csv_reports_skipped_rows_and_fallback(tmp_path):
    svc = _service(tmp_path)
    result = svc.import_csv(_csv(STANDARD), filename="jianji.csv")
    assert result["imported"] == 3
    assert result["skipped"] == 2
    assert "第 5 行" in result["first_error"]  # 表头+3条有效记录后是第5个物理行
    assert len(result["errors"]) == 2

    page = svc.list_transactions("2026-12-01", "2026-12-31", page_size=100)
    by_note = {item["note"]: item for item in page["items"]}
    assert by_note["午饭, 和朋友"]["amount_minor"] == 2580
    assert by_note["午饭, 和朋友"]["category_name"] == "餐饮"
    assert by_note["工资"]["type"] == "INCOME"
    assert by_note["工资"]["amount_minor"] == 1_000_000
    assert by_note["分类缺失归其它"]["category_id"] == OTHER_EXPENSE


def test_import_gbk_csv(tmp_path):
    svc = _service(tmp_path)
    raw = "日期,类型,一级分类,二级分类,金额(元),备注\n2026-12-05,支出,饮食,餐饮,12.50,午饭".encode("gb18030")
    result = svc.import_csv(raw)
    assert result["imported"] == 1
    item = svc.list_transactions("2026-12-05", "2026-12-05")["items"][0]
    assert item["note"] == "午饭"


def test_ambiguous_leaf_name_without_parent_falls_back(tmp_path):
    svc = _service(tmp_path)
    other_group = svc.create_category({
        "name": "另一组", "emoji": "📁", "type": "EXPENSE", "parent_id": None})
    svc.create_category({
        "name": "餐饮", "emoji": "🍽️", "type": "EXPENSE", "parent_id": other_group["id"]})
    raw = _csv(
        "日期,类型,一级分类,二级分类,金额(元),备注\n"
        "2026-12-05,支出,,餐饮,8.00,同名歧义\n")
    result = svc.import_csv(raw)
    assert result["imported"] == 1
    item = svc.list_transactions("2026-12-05", "2026-12-05")["items"][0]
    assert item["category_id"] == OTHER_EXPENSE


def test_export_six_columns_formula_guard_and_reimport(tmp_path):
    source = _service(tmp_path / "source")
    source.create_transaction({
        "type": "EXPENSE", "amount_minor": 2580,
        "category_id": "cat-expense-food-meal", "date": "2026-12-05",
        "note": "=1+1",
    })
    exported = source.export_csv("2026-12-01", "2026-12-31")
    assert exported.startswith("\ufeff日期,类型,一级分类,二级分类,金额(元),备注")
    assert "2026-12-05,支出,饮食,餐饮,25.80," in exported
    assert "'=1+1" in exported

    target = _service(tmp_path / "target")
    result = target.import_csv(exported.encode("utf-8"))
    assert result["imported"] == 1
    item = target.list_transactions("2026-12-05", "2026-12-05")["items"][0]
    assert item["amount_minor"] == 2580
    assert item["category_name"] == "餐饮"


def test_negative_amount_and_physical_line_numbers(tmp_path):
    svc = _service(tmp_path)
    raw = (
        "日期,类型,一级分类,二级分类,金额(元),备注\n"
        "2026-12-05,支出,饮食,餐饮,-25.80,\"第一行\n第二行\"\n"
        "\n"
        "2026-13-01,支出,饮食,餐饮,9.90,坏日期\n"
    )
    result = svc.import_csv(_csv(raw))
    assert result["imported"] == 1
    assert result["errors"][0]["row"] == 5
    item = svc.list_transactions("2026-12-05", "2026-12-05")["items"][0]
    assert item["amount_minor"] == 2580


def test_note_cell_is_optional_but_template_header_is_required(tmp_path):
    svc = _service(tmp_path)
    result = svc.import_csv(_csv(
        "日期,类型,一级分类,二级分类,金额(元),备注\n"
        "2026-12-05,支出,饮食,餐饮,25.80\n"))
    assert result["imported"] == 1
    item = svc.list_transactions("2026-12-05", "2026-12-05")["items"][0]
    assert item["note"] == ""

    try:
        svc.import_csv(_csv(
            "日期,类型,一级分类,二级分类,金额(元)\n"
            "2026-12-06,支出,饮食,餐饮,12.50\n"))
    except Exception as exc:
        assert "表头必须使用模板" in str(exc)
    else:
        raise AssertionError("非当前六列模板应拒绝")


def test_empty_or_header_only_csv_is_rejected(tmp_path):
    svc = _service(tmp_path)
    for raw in (b"", _csv("日期,类型,一级分类,二级分类,金额(元),备注\n")):
        try:
            svc.import_csv(raw)
        except Exception as exc:
            assert "没有可导入" in str(exc)
        else:
            raise AssertionError("空 CSV 应拒绝")
