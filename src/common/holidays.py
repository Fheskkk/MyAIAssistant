"""common/holidays.py ——holidays.yaml 日历表装载（接口契约）。

我是：法定假日（holidays）/ 调休补班（workdays）两表的只读装载面——workday
recur 规则的日历事实数据源（规格：日历事实数据优先，零成本零网络
确定，web_search 仅兜底）。我不是：重算算术（common/recurrence.py）、不是
提醒声明/消费（clock/kernel）。

装载优先级（照配置约定：显式 > 环境变量 > 本机覆盖层 > tracked 默认）：
1. 环境变量 ASSISTANT_HOLIDAYS_YAML（指向存在的文件才生效——测试播种缝与
   运维指定面）；
2. <数据根>/configs/holidays.local.yaml → <数据根>/configs/holidays.yaml →
   <数据根>/holidays.yaml（数据根覆盖层候选，调用方给 root 才参与）；
3. 包锚定 configs/holidays.local.yaml → configs/holidays.yaml
   （tracked 出厂默认 = 两表皆空，纯周末语义）。

降级口径（启动绿）：
- 文件全缺席 = 纯周末语义（两表皆空，不报错）；
- yaml 解析失败/文档非映射 = 警告 + 纯周末语义（不崩）；
- 单行非法日期（含 yaml 解析出的非标量/非法串）= 警告跳过该行，合法行照常
  生效（「非法日期行警告跳过不崩」）。
行形态容忍：date/datetime 标量（yaml 对 2026-10-01 裸形态的时间戳推断）与
ISO 字符串双通道。
"""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path

import yaml
from loguru import logger

from src.common import paths as _paths

# 环境变量（装载优先级「环境变量 > local > tracked」的当然测试缝）
_ENV_VAR = "ASSISTANT_HOLIDAYS_YAML"

# 包锚定 tracked 默认（configs；取自 common/paths 单点）
_PACKAGE_DIR = _paths.TRACKED_CONFIG_DIR


def _resolve_path(root: Path | None) -> Path | None:
    """装载路径解析（优先级见模块 docstring；全缺席 → None = 纯周末语义）。"""
    raw = os.environ.get(_ENV_VAR)
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            return candidate
    candidates: list[Path] = []
    if root is not None:
        base = Path(root)
        candidates.extend((
            base / "configs" / "holidays.local.yaml",
            base / "configs" / "holidays.yaml",
            base / "holidays.yaml",
        ))
    candidates.extend((
        # 覆盖层随 ASSISTANT_LOCAL_CONFIG_DIR（未设 = 包锚定）
        _paths.local_overlay_path("holidays.local.yaml", _PACKAGE_DIR),
        _PACKAGE_DIR / "holidays.yaml",
    ))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _parse_rows(rows: object, table: str) -> frozenset:
    """单表行解析：date/datetime 标量与 ISO 字符串双通道；非法行警告跳过。"""
    out: set[date] = set()
    if not isinstance(rows, (list, tuple)):
        if rows is not None:
            logger.warning("holidays.yaml {} 表形态非法（应为列表），按空表处理：{!r}",
                           table, rows)
        return frozenset()
    for row in rows:
        day: date | None = None
        if isinstance(row, datetime):
            day = row.date()
        elif isinstance(row, date):
            day = row
        elif isinstance(row, str):
            try:
                day = date.fromisoformat(row.strip())
            except ValueError:
                day = None
        if day is None:
            logger.warning("holidays.yaml {} 表非法日期行跳过（不崩，合法行照常生效）：{!r}",
                           table, row)
            continue
        out.add(day)
    return frozenset(out)


def load_holiday_tables(root: Path | str | None = None) -> tuple[frozenset, frozenset]:
    """装载 (holidays, workdays) 两表（frozenset[date]）。

    root = 数据根（kernel 侧传 storage.root；unit/探针可传 tmp_path 或 None）。
    全缺席/装载失败 = (空, 空) = 纯周末语义（启动绿）。
    """
    path = _resolve_path(Path(root) if root is not None else None)
    if path is None:
        return frozenset(), frozenset()
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 — 装载失败面不设限（降级纯周末语义）
        logger.warning("holidays.yaml 装载失败（按纯周末语义降级，启动绿）：{} {!r}",
                       path, exc)
        return frozenset(), frozenset()
    if doc is None:
        return frozenset(), frozenset()
    if not isinstance(doc, dict):
        logger.warning("holidays.yaml 文档形态非法（应为映射），按纯周末语义降级：{}",
                       path)
        return frozenset(), frozenset()
    return (
        _parse_rows(doc.get("holidays"), "holidays"),
        _parse_rows(doc.get("workdays"), "workdays"),
    )
