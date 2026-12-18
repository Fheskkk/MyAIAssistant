"""SQLite 账本领域服务：校验、事务、查询与统计的唯一口径。

日期使用 ISO ``YYYY-MM-DD`` 字符串（业务日期，固定北京时区默认值）；
金额在数据库中一律为正整数分，元只在 API/展示边界精确转换。
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import uuid
from datetime import date as Date
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Callable

from src.accounting.defaults import DEFAULT_CATEGORIES, PROTECTED_CATEGORY_IDS
from src.common.timeutil import SHANGHAI

VALID_TYPES = ("EXPENSE", "INCOME")
MAX_AMOUNT_MINOR = 99_999_999_999
RANGE_MAX_DAYS = 3700
PAGE_SIZE_DEFAULT = 50
PAGE_SIZE_MAX = 200
CATEGORY_FILTER_MAX = 100
NOTE_MAX_CHARS = 200
CATEGORY_NAME_MAX_CHARS = 32
EMOJI_MAX_CHARS = 16

OTHER_EXPENSE_GROUP = "cat-expense-other-group"
OTHER_EXPENSE = "cat-expense-other-misc"
OTHER_INCOME_GROUP = "cat-income-other-group"
OTHER_INCOME = "cat-income-other-misc"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    emoji TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('EXPENSE', 'INCOME')),
    parent_id TEXT REFERENCES categories(id),
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL,
    is_deleted INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_categories_type
    ON categories(type, is_deleted, parent_id, sort_order);

CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('EXPENSE', 'INCOME')),
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    category_id TEXT NOT NULL REFERENCES categories(id),
    date TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    is_deleted INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_transactions_date
    ON transactions(date, is_deleted, type);
CREATE INDEX IF NOT EXISTS idx_transactions_category
    ON transactions(category_id, is_deleted);
CREATE INDEX IF NOT EXISTS idx_transactions_created
    ON transactions(created_at_ms DESC, id DESC);
"""


class AccountingError(ValueError):
    """账本入参或状态非法；HTTP 层映射 400。"""


class AccountingNotFound(AccountingError):
    """记录或分类不存在/已删除；HTTP 层映射 404。"""


def valid_date(value: object) -> str:
    text = str(value or "").strip()
    if not _DATE_RE.fullmatch(text):
        raise AccountingError(f"日期必须是 YYYY-MM-DD：{value!r}")
    try:
        Date.fromisoformat(text)
    except ValueError as exc:
        raise AccountingError(f"非法日期：{value!r}") from exc
    return text


def date_range(start: object, end: object) -> tuple[str, str]:
    first, last = valid_date(start), valid_date(end)
    if first > last:
        raise AccountingError("起始日期不得晚于结束日期")
    span = (Date.fromisoformat(last) - Date.fromisoformat(first)).days
    if span < 0 or span > RANGE_MAX_DAYS:
        raise AccountingError(f"查询区间过大（上限 {RANGE_MAX_DAYS} 天）")
    return first, last


def normalize_type(value: object, *, required: bool = False) -> str | None:
    if value is None or str(value).strip() == "":
        if required:
            raise AccountingError("type 必填（EXPENSE 或 INCOME）")
        return None
    text = str(value).strip().upper()
    if text not in VALID_TYPES:
        raise AccountingError("type 必须是 EXPENSE 或 INCOME")
    return text


def validate_amount_minor(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AccountingError("amount_minor 必须是整数分")
    if not 1 <= value <= MAX_AMOUNT_MINOR:
        raise AccountingError("金额必须大于 0 且不超过 999,999,999.99 元")
    return value


def parse_amount_minor(value: object) -> int:
    """把模型/CSV 的元金额精确转为分；不做浮点隐式四舍五入。"""
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        raise AccountingError("金额必须是数字或金额字符串")
    text = str(value).strip().replace(",", "").replace("，", "")
    text = text.removeprefix("¥").removeprefix("￥").removesuffix("元").strip()
    if not text:
        raise AccountingError("金额不能为空")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise AccountingError(f"金额无法识别：{value!r}") from exc
    if not amount.is_finite():
        raise AccountingError("金额必须是有限数字")
    try:
        rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise AccountingError(f"金额超出可处理范围：{value!r}") from exc
    if rounded != amount:
        raise AccountingError("金额最多保留两位小数")
    minor = int(rounded * 100)
    return validate_amount_minor(minor)


def yuan(minor: int) -> str:
    sign = "-" if minor < 0 else ""
    amount = abs(int(minor))
    return f"{sign}{amount // 100}.{amount % 100:02d}"


def _clean_text(value: object, field: str, max_chars: int, *, required: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise AccountingError(f"{field} 不能为空")
    if len(text) > max_chars:
        raise AccountingError(f"{field} 最长 {max_chars} 个字符")
    if "\x00" in text:
        raise AccountingError(f"{field} 含非法控制字符")
    return text


def _now_ms(clock: Callable[[], datetime] | None) -> int:
    current = clock() if clock is not None else datetime.now(SHANGHAI)
    if not isinstance(current, datetime):
        raise AccountingError("clock 必须返回 datetime")
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI)
    return int(current.timestamp() * 1000)


class AccountingService:
    """一个数据根一个账本；连接短生命周期，写事务由 SQLite 保证原子性。"""

    def __init__(self, data_root: str | Path, *, clock: Callable[[], datetime] | None = None,
                 path: str | Path | None = None) -> None:
        root = Path(data_root)
        root.mkdir(parents=True, exist_ok=True)
        self.path = Path(path) if path is not None else root / "accounting.db"
        self._clock = clock
        with self._session() as conn:
            conn.executescript(_SCHEMA)
        self._seed_defaults()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _session(self, *, immediate: bool = False):
        service = self

        class Session:
            def __enter__(self):
                self.conn = service._connect()
                if immediate:
                    # 延迟到首个语句的 BEGIN 会让“校验后写入”存在并发窗口；
                    # 写事务在读取分类前即持有 SQLite 写锁。
                    self.conn.execute("BEGIN IMMEDIATE")
                else:
                    self.conn.__enter__()
                return self.conn

            def __exit__(self, exc_type, exc, tb):
                try:
                    return self.conn.__exit__(exc_type, exc, tb)
                finally:
                    self.conn.close()

        return Session()

    def _seed_defaults(self) -> None:
        now = _now_ms(self._clock)
        ordered = sorted(DEFAULT_CATEGORIES, key=lambda item: item[5] is not None)
        with self._session() as conn:
            conn.executemany(
                """INSERT OR IGNORE INTO categories(
                    id, name, emoji, type, parent_id, sort_order, updated_at_ms, is_deleted
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)""",
                [(cid, name, emoji, rtype, parent, order, now)
                 for cid, name, emoji, rtype, order, parent in ordered],
            )

    # ------------------------------------------------------------- DTO 与分类

    @staticmethod
    def _category(row: sqlite3.Row) -> dict:
        item = {
            "id": row["id"],
            "name": row["name"],
            "emoji": row["emoji"],
            "type": row["type"],
            "parent_id": row["parent_id"],
            "sort_order": row["sort_order"],
            "updated_at_ms": row["updated_at_ms"],
            "is_deleted": bool(row["is_deleted"]),
            "is_protected": row["id"] in PROTECTED_CATEGORY_IDS,
        }
        if "record_count" in row.keys():
            item["record_count"] = int(row["record_count"] or 0)
        return item

    @staticmethod
    def _transaction(row: sqlite3.Row) -> dict:
        minor = int(row["amount_minor"])
        return {
            "id": row["id"],
            "type": row["type"],
            "amount_minor": minor,
            "amount": yuan(minor),
            "category_id": row["category_id"],
            "category_name": row["category_name"],
            "parent_category_name": row["parent_category_name"],
            "date": row["date"],
            "note": row["note"],
            "created_at_ms": row["created_at_ms"],
            "updated_at_ms": row["updated_at_ms"],
            "is_deleted": bool(row["is_deleted"]),
        }

    def list_categories(self, *, rtype: str | None = None,
                        include_deleted: bool = False,
                        include_counts: bool = False) -> list[dict]:
        rtype = normalize_type(rtype)
        clauses = ["(? = 1 OR c.is_deleted = 0)"]
        args: list[object] = [int(include_deleted)]
        if rtype is not None:
            clauses.append("c.type = ?")
            args.append(rtype)
        count_select = ""
        if include_counts:
            count_select = (
                ", (SELECT COUNT(*) FROM transactions t "
                "WHERE t.category_id = c.id AND t.is_deleted = 0) AS record_count")
        with self._session() as conn:
            rows = conn.execute(
                f"SELECT c.*{count_select} FROM categories c "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY c.type, c.sort_order, c.name, c.id", args,
            ).fetchall()
        return [self._category(row) for row in rows]

    def get_category(self, category_id: str, *, include_deleted: bool = False) -> dict:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM categories WHERE id = ? AND (? = 1 OR is_deleted = 0)",
                (str(category_id), int(include_deleted)),
            ).fetchone()
        if row is None:
            raise AccountingNotFound("分类不存在或已删除")
        return self._category(row)

    def _category_for_transaction(self, conn, category_id: object, rtype: str) -> sqlite3.Row:
        cid = _clean_text(category_id, "category_id", 100, required=True)
        row = conn.execute(
            "SELECT * FROM categories WHERE id = ? AND is_deleted = 0", (cid,)
        ).fetchone()
        if row is None:
            raise AccountingError("category_id 不存在或已删除")
        if row["type"] != rtype:
            raise AccountingError("分类与收支类型不匹配")
        if row["parent_id"] is None:
            raise AccountingError("请选择二级分类")
        return row

    def create_category(self, payload: dict) -> dict:
        data = payload if isinstance(payload, dict) else {}
        rtype = normalize_type(data.get("type"), required=True)
        name = _clean_text(data.get("name"), "分类名称", CATEGORY_NAME_MAX_CHARS, required=True)
        emoji = _clean_text(data.get("emoji") or "✨", "图标", EMOJI_MAX_CHARS)
        parent_id = data.get("parent_id") or None
        now = _now_ms(self._clock)
        cid = "cat_" + uuid.uuid4().hex
        with self._session(immediate=True) as conn:
            if parent_id is not None:
                parent = conn.execute(
                    "SELECT * FROM categories WHERE id = ? AND is_deleted = 0",
                    (str(parent_id),),
                ).fetchone()
                if parent is None or parent["parent_id"] is not None:
                    raise AccountingError("一级分类不存在或不是一级分类")
                if parent["type"] != rtype:
                    raise AccountingError("子分类与一级分类类型不一致")
                parent_id = parent["id"]
            order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM categories "
                "WHERE type = ? AND parent_id IS ?",
                (rtype, parent_id),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO categories(id, name, emoji, type, parent_id, sort_order, "
                "updated_at_ms, is_deleted) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (cid, name, emoji, rtype, parent_id, int(order), now),
            )
            row = conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
        return self._category(row)

    def update_category(self, category_id: str, payload: dict) -> dict:
        data = payload if isinstance(payload, dict) else {}
        now = _now_ms(self._clock)
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM categories WHERE id = ? AND is_deleted = 0",
                (str(category_id),),
            ).fetchone()
            if row is None:
                raise AccountingNotFound("分类不存在或已删除")
            name = (_clean_text(data["name"], "分类名称", CATEGORY_NAME_MAX_CHARS, required=True)
                    if "name" in data else row["name"])
            emoji = (_clean_text(data["emoji"], "图标", EMOJI_MAX_CHARS)
                     if "emoji" in data else row["emoji"])
            conn.execute(
                "UPDATE categories SET name = ?, emoji = ?, updated_at_ms = ? WHERE id = ?",
                (name, emoji, now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM categories WHERE id = ?", (row["id"],)).fetchone()
        return self._category(updated)

    def delete_category(self, category_id: str) -> None:
        cid = str(category_id or "")
        if cid in PROTECTED_CATEGORY_IDS:
            raise AccountingError("系统兜底分类不可删除")
        now = _now_ms(self._clock)
        with self._session(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM categories WHERE id = ? AND is_deleted = 0", (cid,)
            ).fetchone()
            if row is None:
                raise AccountingNotFound("分类不存在或已删除")
            rtype = row["type"]
            fallback = OTHER_EXPENSE if rtype == "EXPENSE" else OTHER_INCOME
            ids = [cid]
            if row["parent_id"] is None:
                ids += [item["id"] for item in conn.execute(
                    "SELECT id FROM categories WHERE parent_id = ? AND is_deleted = 0", (cid,)
                ).fetchall()]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE transactions SET category_id = ?, updated_at_ms = ? "
                f"WHERE is_deleted = 0 AND category_id IN ({placeholders})",
                [fallback, now, *ids],
            )
            conn.execute(
                f"UPDATE categories SET is_deleted = 1, updated_at_ms = ? "
                f"WHERE id IN ({placeholders})",
                [now, *ids],
            )

    def move_category(self, category_id: str, direction: int) -> dict:
        """在同类型、同父级的有效分类内上移/下移，并重排为连续序号。"""
        if isinstance(direction, bool) or not isinstance(direction, int) or direction not in (-1, 1):
            raise AccountingError("direction 必须是 -1 或 1")
        now = _now_ms(self._clock)
        with self._session(immediate=True) as conn:
            target = conn.execute(
                "SELECT * FROM categories WHERE id = ? AND is_deleted = 0",
                (str(category_id),),
            ).fetchone()
            if target is None:
                raise AccountingNotFound("分类不存在或已删除")
            siblings = conn.execute(
                "SELECT * FROM categories WHERE is_deleted = 0 AND type = ? "
                "AND parent_id IS ? ORDER BY sort_order, name, id",
                (target["type"], target["parent_id"]),
            ).fetchall()
            ids = [row["id"] for row in siblings]
            source = ids.index(target["id"])
            destination = source + direction
            if 0 <= destination < len(ids):
                ids.pop(source)
                ids.insert(destination, target["id"])
                for order, cid in enumerate(ids):
                    conn.execute(
                        "UPDATE categories SET sort_order = ?, updated_at_ms = ? "
                        "WHERE id = ?",
                        (order, now, cid),
                    )
            updated = conn.execute(
                "SELECT * FROM categories WHERE id = ?", (target["id"],)
            ).fetchone()
        return self._category(updated)

    def meta(self) -> dict:
        """有效账目的业务日期范围，供移动端判断历史加载终点。"""
        with self._session() as conn:
            row = conn.execute(
                "SELECT MIN(date) AS earliest, MAX(date) AS latest "
                "FROM transactions WHERE is_deleted = 0"
            ).fetchone()
        return {
            "earliest_date": row["earliest"] if row else None,
            "latest_date": row["latest"] if row else None,
        }

    # --------------------------------------------------------------- 记录写面

    def _validated_transaction_fields(self, conn, data: dict) -> tuple:
        rtype = normalize_type(data.get("type"), required=True)
        if "amount_minor" in data:
            minor = validate_amount_minor(data.get("amount_minor"))
        else:
            minor = parse_amount_minor(data.get("amount"))
        day = valid_date(data.get("date"))
        note = _clean_text(data.get("note"), "备注", NOTE_MAX_CHARS)
        category = self._category_for_transaction(conn, data.get("category_id"), rtype)
        return rtype, minor, category["id"], day, note

    def create_transaction(self, payload: dict) -> dict:
        data = payload if isinstance(payload, dict) else {}
        txn_id = "txn_" + uuid.uuid4().hex
        now = _now_ms(self._clock)
        with self._session(immediate=True) as conn:
            rtype, minor, cid, day, note = self._validated_transaction_fields(conn, data)
            conn.execute(
                "INSERT INTO transactions(id, type, amount_minor, category_id, date, note, "
                "created_at_ms, updated_at_ms, is_deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (txn_id, rtype, minor, cid, day, note, now, now),
            )
            row = self._transaction_row(conn, txn_id)
        return self._transaction(row)

    def update_transaction(self, txn_id: str, payload: dict) -> dict:
        data = payload if isinstance(payload, dict) else {}
        now = _now_ms(self._clock)
        with self._session(immediate=True) as conn:
            old = conn.execute(
                "SELECT * FROM transactions WHERE id = ? AND is_deleted = 0", (str(txn_id),)
            ).fetchone()
            if old is None:
                raise AccountingNotFound("账目不存在或已删除")
            merged = {
                "type": data.get("type", old["type"]),
                "category_id": data.get("category_id", old["category_id"]),
                "date": data.get("date", old["date"]),
                "note": data.get("note", old["note"]),
            }
            if "amount_minor" in data:
                merged["amount_minor"] = data["amount_minor"]
            elif "amount" in data:
                merged["amount"] = data["amount"]
            else:
                merged["amount_minor"] = old["amount_minor"]
            rtype, minor, cid, day, note = self._validated_transaction_fields(conn, merged)
            conn.execute(
                "UPDATE transactions SET type = ?, amount_minor = ?, category_id = ?, "
                "date = ?, note = ?, updated_at_ms = ? WHERE id = ?",
                (rtype, minor, cid, day, note, now, old["id"]),
            )
            row = self._transaction_row(conn, old["id"])
        return self._transaction(row)

    def delete_transaction(self, txn_id: str) -> bool:
        now = _now_ms(self._clock)
        with self._session() as conn:
            cursor = conn.execute(
                "UPDATE transactions SET is_deleted = 1, updated_at_ms = ? "
                "WHERE id = ? AND is_deleted = 0",
                (now, str(txn_id)),
            )
        return cursor.rowcount > 0

    def _transaction_row(self, conn, txn_id: str, *, include_deleted: bool = False):
        return conn.execute(
            """SELECT t.*, c.name AS category_name, p.name AS parent_category_name
               FROM transactions t
               LEFT JOIN categories c ON c.id = t.category_id
               LEFT JOIN categories p ON p.id = c.parent_id
               WHERE t.id = ? AND (? = 1 OR t.is_deleted = 0)""",
            (str(txn_id), int(include_deleted)),
        ).fetchone()

    def get_transaction(self, txn_id: str, *, include_deleted: bool = False) -> dict:
        with self._session() as conn:
            row = self._transaction_row(conn, txn_id, include_deleted=include_deleted)
        if row is None:
            raise AccountingNotFound("账目不存在或已删除")
        return self._transaction(row)

    # ----------------------------------------------------------------- 查询面

    @staticmethod
    def _pagination(page: object, page_size: object) -> tuple[int, int]:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise AccountingError("page 必须是大于等于 1 的整数")
        if (isinstance(page_size, bool) or not isinstance(page_size, int)
                or not 1 <= page_size <= PAGE_SIZE_MAX):
            raise AccountingError(f"page_size 必须在 1～{PAGE_SIZE_MAX} 之间")
        if page > 1_000_000:
            raise AccountingError("page 超出允许范围")
        return page, page_size

    def _category_filter(self, conn, category_ids) -> list[str] | None:
        if category_ids is None:
            return None
        if isinstance(category_ids, str):
            raw_ids = [part.strip() for part in category_ids.split(",")]
        else:
            raw_ids = [str(part).strip() for part in category_ids]
        if len(raw_ids) > CATEGORY_FILTER_MAX or any(not part for part in raw_ids):
            raise AccountingError(
                f"category_ids 不能为空且最多 {CATEGORY_FILTER_MAX} 个")
        if not raw_ids:
            return []
        expanded: set[str] = set()
        for cid in raw_ids:
            if len(cid) > 100:
                raise AccountingError("category_id 过长")
            expanded.add(cid)
            for row in conn.execute(
                "SELECT id FROM categories WHERE parent_id = ?", (cid,)
            ).fetchall():
                expanded.add(row["id"])
        return sorted(expanded)

    def _query_where(self, first: str, last: str, rtype: str | None,
                     keyword: object, category_ids: list[str] | None,
                     *, include_deleted: bool = False) -> tuple[str, list]:
        clauses = ["t.date BETWEEN ? AND ?"]
        args: list[object] = [first, last]
        if not include_deleted:
            clauses.append("t.is_deleted = 0")
        if rtype is not None:
            clauses.append("t.type = ?")
            args.append(rtype)
        text = _clean_text(keyword, "关键词", 100)
        if text:
            clauses.append("instr(lower(t.note), lower(?)) > 0")
            args.append(text)
        if category_ids is not None:
            if not category_ids:
                clauses.append("0")
            else:
                marks = ",".join("?" for _ in category_ids)
                clauses.append(f"t.category_id IN ({marks})")
                args.extend(category_ids)
        return " AND ".join(clauses), args

    def list_transactions(self, start: object, end: object, *, rtype: str | None = None,
                          keyword: object = None, category_ids=None,
                          page: int = 1, page_size: int = PAGE_SIZE_DEFAULT,
                          include_deleted: bool = False) -> dict:
        first, last = date_range(start, end)
        rtype = normalize_type(rtype)
        page, page_size = self._pagination(page, page_size)
        with self._session() as conn:
            selected_categories = self._category_filter(conn, category_ids)
            where, args = self._query_where(
                first, last, rtype, keyword, selected_categories,
                include_deleted=include_deleted)
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM transactions t WHERE {where}", args).fetchone()[0])
            rows = conn.execute(
                f"""SELECT t.*, c.name AS category_name, p.name AS parent_category_name
                    FROM transactions t
                    LEFT JOIN categories c ON c.id = t.category_id
                    LEFT JOIN categories p ON p.id = c.parent_id
                    WHERE {where}
                    ORDER BY t.date DESC, t.created_at_ms DESC, t.id DESC
                    LIMIT ? OFFSET ?""",
                [*args, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "start": first,
            "end": last,
            "page": page,
            "page_size": page_size,
            "total": total,
            "has_more": page * page_size < total,
            "items": [self._transaction(row) for row in rows],
        }

    def stats(self, start: object, end: object, *, rtype: str | None = None,
              keyword: object = None, category_ids=None) -> dict:
        """区间统计；筛选条件与明细完全一致，避免两个页面各算一套。"""
        first, last = date_range(start, end)
        selected_type = normalize_type(rtype)
        types = [selected_type] if selected_type else list(VALID_TYPES)
        with self._session() as conn:
            selected_categories = self._category_filter(conn, category_ids)
            where, args = self._query_where(
                first, last, selected_type, keyword, selected_categories)
            placeholders = ",".join("?" for _ in types)
            type_where = f" AND t.type IN ({placeholders})" if selected_type is None else ""
            summary_rows = conn.execute(
                f"""SELECT t.type, COALESCE(SUM(t.amount_minor), 0) AS total
                    FROM transactions t WHERE {where}
                    GROUP BY t.type""",
                args,
            ).fetchall()
            all_totals = {item: 0 for item in VALID_TYPES}
            all_totals.update({row["type"]: int(row["total"]) for row in summary_rows})

            category_rows = conn.execute(
                f"""SELECT t.type, t.category_id, c.name, c.emoji, p.name AS parent_name,
                           SUM(t.amount_minor) AS total
                    FROM transactions t
                    LEFT JOIN categories c ON c.id = t.category_id
                    LEFT JOIN categories p ON p.id = c.parent_id
                    WHERE {where}{type_where}
                    GROUP BY t.type, t.category_id, c.name, c.emoji, p.name
                    ORDER BY t.type, total DESC, t.category_id""",
                [*args, *(types if selected_type is None else [])],
            ).fetchall()
            daily_rows = conn.execute(
                f"""SELECT t.type, t.date, SUM(t.amount_minor) AS total
                    FROM transactions t
                    WHERE {where}{type_where}
                    GROUP BY t.type, t.date
                    ORDER BY t.type, t.date""",
                [*args, *(types if selected_type is None else [])],
            ).fetchall()
            daily_category_rows = conn.execute(
                f"""SELECT t.type, t.date, t.category_id, c.name,
                           SUM(t.amount_minor) AS total
                    FROM transactions t
                    LEFT JOIN categories c ON c.id = t.category_id
                    WHERE {where}{type_where}
                    GROUP BY t.type, t.date, t.category_id, c.name
                    ORDER BY t.type, t.date, t.category_id""",
                [*args, *(types if selected_type is None else [])],
            ).fetchall()

        category_totals = {item: [] for item in VALID_TYPES}
        for row in category_rows:
            minor = int(row["total"])
            category_totals[row["type"]].append({
                "type": row["type"],
                "category_id": row["category_id"],
                "name": row["name"] or "其它",
                "emoji": row["emoji"] or "✨",
                "parent_name": row["parent_name"],
                "total_minor": minor,
                "total": yuan(minor),
            })
        daily_totals = {item: [] for item in VALID_TYPES}
        for row in daily_rows:
            minor = int(row["total"])
            daily_totals[row["type"]].append({
                "type": row["type"], "date": row["date"],
                "total_minor": minor, "total": yuan(minor),
            })
        daily_category_totals = {item: [] for item in VALID_TYPES}
        for row in daily_category_rows:
            minor = int(row["total"])
            daily_category_totals[row["type"]].append({
                "type": row["type"], "date": row["date"],
                "category_id": row["category_id"], "name": row["name"] or "其它",
                "total_minor": minor, "total": yuan(minor),
            })

        expense = all_totals["EXPENSE"]
        income = all_totals["INCOME"]
        return {
            "start": first,
            "end": last,
            "totals": [
                {"type": item, "total_minor": all_totals[item],
                 "total": yuan(all_totals[item])}
                for item in types
            ],
            "expense_total_minor": expense,
            "expense_total": yuan(expense),
            "income_total_minor": income,
            "income_total": yuan(income),
            "balance_minor": income - expense,
            "balance": yuan(income - expense),
            "category_totals": category_totals,
            "daily_totals": daily_totals,
            "daily_category_totals": daily_category_totals,
        }

    # ----------------------------------------------------------------- CSV 面

    @staticmethod
    def _decode_csv(content: bytes) -> str:
        if not isinstance(content, (bytes, bytearray)):
            raise AccountingError("CSV 内容必须是字节")
        raw = bytes(content)
        if len(raw) > 20 * 1024 * 1024:
            raise AccountingError("CSV 超过 20MB 上限")
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise AccountingError("CSV 必须是 UTF-8 或 GBK/GB18030 编码")

    @staticmethod
    def _csv_date(text: str) -> str:
        value = text.strip()
        match = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", value)
        if match:
            value = "-".join(part.zfill(2) if index else part
                             for index, part in enumerate(match.groups()))
        return valid_date(value)

    def _category_matcher(self, conn):
        rows = conn.execute(
            "SELECT * FROM categories WHERE is_deleted = 0"
        ).fetchall()
        by_id = {row["id"]: row for row in rows}
        paths: dict[tuple[str, str, str], list[str]] = {}
        names: dict[tuple[str, str], list[str]] = {}
        for row in rows:
            if row["parent_id"] is None:
                continue
            parent = by_id.get(row["parent_id"])
            if parent is None or parent["type"] != row["type"]:
                continue
            paths.setdefault((row["type"], parent["name"], row["name"]), []).append(row["id"])
            names.setdefault((row["type"], row["name"]), []).append(row["id"])

        def resolve(rtype: str, parent_name: str, leaf_name: str) -> str:
            candidates: list[str] = []
            if parent_name:
                candidates = paths.get((rtype, parent_name, leaf_name), [])
            elif leaf_name:
                candidates = names.get((rtype, leaf_name), [])
            if len(candidates) == 1:
                return candidates[0]
            return OTHER_EXPENSE if rtype == "EXPENSE" else OTHER_INCOME

        return resolve

    def import_csv(self, content: bytes, *, filename: str = "") -> dict:
        text = self._decode_csv(content)
        # 逐行读取时保存 reader.line_num，保留引号内换行的真实物理行号。
        numbered_rows: list[tuple[int, list[str]]] = []
        reader = csv.reader(io.StringIO(text, newline=""))
        try:
            for cells in reader:
                if any(cell.strip() for cell in cells):
                    numbered_rows.append((reader.line_num, cells))
        except csv.Error as exc:
            raise AccountingError(f"CSV 格式损坏：{exc}") from exc
        return self._import_rows(numbered_rows, filename=filename)

    def import_file(self, content: bytes, *, filename: str = "") -> dict:
        """按 ZIP 魔数识别 XLSX，其余按 CSV 解码；旧 .xls 明确拒绝。"""
        if not isinstance(content, (bytes, bytearray)):
            raise AccountingError("导入内容必须是字节")
        raw = bytes(content)
        if raw.startswith(b"PK\x03\x04"):
            return self.import_xlsx(raw, filename=filename)
        if raw.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
            raise AccountingError("暂不支持 .xls，请另存为 .xlsx 或 CSV 后再导入")
        return self.import_csv(raw, filename=filename)

    def import_xlsx(self, content: bytes, *, filename: str = "") -> dict:
        from src.accounting.xlsx import read_first_sheet

        table = read_first_sheet(content)
        numbered_rows: list[tuple[int, list[str]]] = []
        numeric_cells: dict[int, set[int]] = {}
        for row_number, cells in table:
            if not any(cell.text.strip() for cell in cells):
                continue
            values: list[str] = []
            numeric_indexes: set[int] = set()
            for index, cell in enumerate(cells):
                values.append(cell.text)
                if cell.numeric:
                    numeric_indexes.add(index)
            numbered_rows.append((row_number, values))
            if numeric_indexes:
                numeric_cells[row_number] = numeric_indexes
        return self._import_rows(
            numbered_rows, filename=filename, xlsx_numeric=numeric_cells)

    def _import_rows(self, numbered_rows: list[tuple[int, list[str]]], *,
                     filename: str = "",
                     xlsx_numeric: dict[int, set[int]] | None = None) -> dict:
        if not numbered_rows:
            raise AccountingError("没有可导入的数据，请确认第一行是表头")
        first_cells = numbered_rows[0][1]
        header = [cell.strip().lstrip("\ufeff") for cell in first_cells]
        expected_header = ["日期", "类型", "一级分类", "二级分类", "金额(元)", "备注"]
        if header != expected_header:
            raise AccountingError(
                "表头必须使用模板：日期/类型/一级分类/二级分类/金额(元)/备注")
        body = numbered_rows[1:]
        idx_date, idx_type, idx_parent, idx_category, idx_amount, idx_note = range(6)
        # 备注单元格可选：六列表头保持不变，缺少备注单元格按空串处理。
        needed = idx_amount + 1
        if not body:
            raise AccountingError("没有可导入的记录")

        imported = 0
        skipped = 0
        errors: list[dict] = []
        created_ids: list[str] = []
        now = _now_ms(self._clock)
        with self._session(immediate=True) as conn:
            resolve_category = self._category_matcher(conn)
            for row_number, cells in body:
                if len(cells) < needed:
                    reason = "缺少列"
                    rtype = None
                else:
                    rtype = {"支出": "EXPENSE", "收入": "INCOME"}.get(
                        cells[idx_type].strip())
                    if rtype is None:
                        reason = "类型无法识别（应为支出或收入）"
                    else:
                        reason = ""
                if reason:
                    skipped += 1
                    errors.append({"row": row_number, "reason": reason})
                    continue
                try:
                    numeric_indexes = ((xlsx_numeric or {}).get(row_number) or set())
                    date_text = cells[idx_date]
                    if idx_date in numeric_indexes:
                        from src.accounting.xlsx import excel_serial_to_iso
                        day = excel_serial_to_iso(date_text)
                    else:
                        day = self._csv_date(date_text)
                    amount_text = cells[idx_amount].strip()
                    if amount_text.startswith(("-", "+")):
                        amount_text = amount_text[1:]
                    if idx_amount in numeric_indexes:
                        from src.accounting.xlsx import numeric_amount_text
                        amount_text = numeric_amount_text(amount_text)
                    minor = parse_amount_minor(amount_text)
                    note_text = cells[idx_note] if idx_note < len(cells) else ""
                    note = _clean_text(note_text, "备注", NOTE_MAX_CHARS)
                    parent_name = cells[idx_parent].strip()
                    leaf_name = cells[idx_category].strip()
                    cid = resolve_category(rtype, parent_name, leaf_name)
                except AccountingError as exc:
                    skipped += 1
                    errors.append({"row": row_number, "reason": str(exc)})
                    continue
                txn_id = "txn_" + uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO transactions(id, type, amount_minor, category_id, date, "
                    "note, created_at_ms, updated_at_ms, is_deleted) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (txn_id, rtype, minor, cid, day, note, now, now),
                )
                imported += 1
                created_ids.append(txn_id)
        if imported == 0:
            first = errors[0] if errors else {"row": 1, "reason": "没有有效记录"}
            raise AccountingError(
                f"没有可导入的记录；第 {first['row']} 行{first['reason']}")
        first_error = None
        if errors:
            first = errors[0]
            first_error = f"第 {first['row']} 行{first['reason']}"
        return {
            "imported": imported,
            "skipped": skipped,
            "first_error": first_error,
            "errors": errors[:20],
            "ids": created_ids,
            "filename": str(filename or ""),
        }

    @staticmethod
    def _csv_cell(value: object) -> str:
        text = "" if value is None else str(value)
        if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
            text = "'" + text
        return text

    def export_csv(self, start: object, end: object) -> str:
        first, last = date_range(start, end)
        output = io.StringIO(newline="")
        output.write("\ufeff")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["日期", "类型", "一级分类", "二级分类", "金额(元)", "备注"])
        page = 1
        while True:
            result = self.list_transactions(
                first, last, page=page, page_size=PAGE_SIZE_MAX)
            for item in result["items"]:
                writer.writerow([
                    item["date"],
                    "支出" if item["type"] == "EXPENSE" else "收入",
                    self._csv_cell(item["parent_category_name"] or ""),
                    self._csv_cell(item["category_name"] or ""),
                    item["amount"],
                    self._csv_cell(item["note"]),
                ])
            if not result["has_more"]:
                break
            page += 1
        return output.getvalue()
