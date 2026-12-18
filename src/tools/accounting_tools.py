"""AI 账本工具适配层：只做参数/结果转换，业务规则归 AccountingService。

主对话可查询和按用户明确指令新增；修改、删除、分类管理与 CSV 不向模型开放。
服务由装配根注入；缺席时返回明确降级说明，绝不 fallback 到另一个数据文件。
"""

from __future__ import annotations

from src.tools.registry import tool

_RUNTIME: dict = {}

ACCOUNTING_TOOL_NAMES = frozenset({
    "accounting_list_categories",
    "accounting_list_transactions",
    "accounting_get_stats",
    "accounting_add_transaction",
})


def bind(*, service=None) -> None:
    if service is None:
        _RUNTIME.pop("service", None)
    else:
        _RUNTIME["service"] = service


def _service():
    service = _RUNTIME.get("service")
    if service is None:
        raise ValueError("账本服务尚未接入")
    return service


@tool(
    "accounting_list_categories",
    "列出账本分类。新增账本记录前先调用本工具获取有效的 category_id；"
    "记录必须使用 parent_id 非空的二级分类。可按 EXPENSE（支出）或 INCOME（收入）过滤。",
    {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["EXPENSE", "INCOME"]},
        },
    },
)
def accounting_list_categories(type: str | None = None) -> dict:
    items = _service().list_categories(rtype=type)
    return {"items": items, "count": len(items)}


@tool(
    "accounting_list_transactions",
    "按业务日期闭区间查询账目明细。日期格式 YYYY-MM-DD；区间最多 3700 天。"
    "type 可选 EXPENSE/INCOME；keyword 匹配备注；category_ids 可传一级或二级分类 ID，"
    "传一级分类会包含其全部子分类。page 从 1 开始，page_size 1～200。"
    "返回 total/hasMore/items；金额同时有 amount_minor（分）和 amount（元）。",
    {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "起始日期（含），如 2026-12-01"},
            "end": {"type": "string", "description": "结束日期（含），如 2026-12-31"},
            "type": {"type": "string", "enum": ["EXPENSE", "INCOME"]},
            "keyword": {"type": "string"},
            "category_ids": {"type": "array", "items": {"type": "string"}},
            "page": {"type": "integer", "minimum": 1},
            "page_size": {"type": "integer", "minimum": 1, "maximum": 200},
        },
        "required": ["start", "end"],
    },
)
def accounting_list_transactions(start: str, end: str, type: str | None = None,
                                 keyword: str | None = None,
                                 category_ids: list[str] | None = None,
                                 page: int = 1, page_size: int = 50) -> dict:
    return _service().list_transactions(
        start, end, rtype=type, keyword=keyword, category_ids=category_ids,
        page=page, page_size=page_size)


@tool(
    "accounting_get_stats",
    "查询区间收支统计，口径与账本统计页一致：排除已删除记录，业务日期闭区间。"
    "返回支出/收入/结余、分类合计、每日合计和每日分类合计。"
    "未指定 type 时 totals 含支出和收入，category_totals/daily_totals 也各有两块；"
    "金额以整数分和元字符串同时给出。回答统计问题时必须以工具返回为准，不要心算或臆造。",
    {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "起始日期（含），如 2026-12-01"},
            "end": {"type": "string", "description": "结束日期（含），如 2026-12-31"},
            "type": {"type": "string", "enum": ["EXPENSE", "INCOME"]},
            "keyword": {"type": "string"},
            "category_ids": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["start", "end"],
    },
)
def accounting_get_stats(start: str, end: str, type: str | None = None,
                         keyword: str | None = None,
                         category_ids: list[str] | None = None) -> dict:
    return _service().stats(start, end, rtype=type, keyword=keyword,
                            category_ids=category_ids)


@tool(
    "accounting_add_transaction",
    "仅在用户明确要求记一笔账时新增支出或收入，不得根据闲聊擅自写入账本。"
    "参数：type=EXPENSE（支出）或 INCOME（收入）；amount 为元金额字符串，如 25.80，"
    "最多两位小数且必须大于 0；category_id 必须先用 accounting_list_categories 确认，"
    "且与 type 一致、为二级分类；date 为业务日期 YYYY-MM-DD（今天应从系统日期上下文确认）；"
    "note 为可选备注，最长 200 字。成功返回已保存账目后，才能告诉用户已记下；"
    "失败时转述原因并补全参数，不要声称已经保存。",
    {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["EXPENSE", "INCOME"]},
            "amount": {"type": "string", "description": "元金额，如 25.80；不是分"},
            "category_id": {"type": "string"},
            "date": {"type": "string", "description": "业务日期 YYYY-MM-DD"},
            "note": {"type": "string"},
        },
        "required": ["type", "amount", "category_id", "date"],
    },
)
def accounting_add_transaction(type: str, amount: str, category_id: str, date: str,
                               note: str = "") -> dict:
    return _service().create_transaction({
        "type": type,
        "amount": amount,
        "category_id": category_id,
        "date": date,
        "note": note,
    })
