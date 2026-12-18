"""diary/service.py ——日记原文读写、日历、导入与阅读状态派生。

原文唯一落点 = data/diary/YYYY-MM-DD.md（governance 原子写：临时文件 + fsync + rename）。
日期从文件名取（稳定元信息，不靠模型猜）；版本 = 正文 sha256。阅读状态从 diary_versions
账本的 soul 消费者派生（committed_source_version vs 当前版本）：含义是灵魂演化是否已读过
当前这一版，与灵魂演化共用同一本账。

保存只写原文并登记后台索引；灵魂演化不在保存时发生（由时钟每小时按账本消费）。
索引钩子缺席/失败不阻断保存：后台退避重试，启动扫描与夜间对账补偿，原文始终先落盘。
"""

from __future__ import annotations

import os
import re
import stat
from datetime import date as _date
from pathlib import Path

from loguru import logger

from src.common.library import DIARY_LIBRARY_ID  # 内置库标识单一来源
from src.storage import governance as durable

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DAILY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_IMPORT_FILENAME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\.(?:md|markdown|txt)$", re.IGNORECASE)
IMPORT_FILENAME_RULE = (
    "导入文件名必须是有效日期的 YYYY-MM-DD.md（也支持 .markdown/.txt），"
    "例如 2025-01-28.md；不支持月度合订、其他名称或路径"
)


class DiaryError(ValueError):
    """入参非法（日期/正文形态）；路由层映射 4xx。"""


def valid_date(value) -> str:
    text = str(value or "").strip()
    if not _DATE_RE.fullmatch(text):
        raise DiaryError(f"非法日期（需 YYYY-MM-DD）：{value!r}")
    try:
        _date.fromisoformat(text)
    except ValueError as exc:
        raise DiaryError(f"非法日期：{value!r}") from exc
    return text


def _filename(day: str) -> str:
    return f"{day}.md"


def date_from_filename(filename: str) -> str | None:
    stem = Path(str(filename or "")).stem
    if _DATE_RE.fullmatch(stem):
        try:
            _date.fromisoformat(stem)
            return stem
        except ValueError:
            return None
    return None


class DiaryService:
    """日记原文层服务（鸭子注入 indexer：callable(day, text, version) -> dict）。"""

    def __init__(self, root, *, indexer=None, index_queue=None) -> None:
        self._root = Path(root)
        self._dir = self._root / "diary"
        self._indexer = indexer
        self._index_queue = index_queue

    @property
    def directory(self) -> Path:
        return self._dir

    def set_indexer(self, indexer) -> None:
        self._indexer = indexer

    def set_index_queue(self, index_queue) -> None:
        self._index_queue = index_queue

    # ------------------------------------------------------------------ 读面

    def _read_raw(self, day: str) -> bytes | None:
        try:
            return durable.read_bytes(self._dir, _filename(day))
        except FileNotFoundError:
            return None

    def _mtime(self, day: str) -> str | None:
        try:
            with durable.directory(self._dir) as parent:
                info = os.stat(_filename(day), dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return None
            from datetime import datetime, timezone
            return datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).isoformat()
        except (OSError, ValueError):
            return None

    def _reading_ledger(self) -> dict:
        """列表/日历一次读取账本；损坏时按全部未读降级，与单篇口径一致。"""
        try:
            return durable.read_state(self._root, "diary_versions")
        except durable.StateUnreadable:
            return {"sources": {}}

    def ai_status(self, day: str, version: str | None, *, ledger: dict | None = None) -> str:
        """从账本的 soul 消费者派生阅读状态（灵魂演化是否已读过当前版本）：
        absent/unread/read/pending_reread/failed。

        单元连续失败达到上限后的「搁置」（parked_source_version 等于当前版本）对外
        展示为 failed——用户看到的是「需要关注」，不需要区分内部是否已放弃重试。"""
        if version is None:
            return "absent"
        if ledger is None:
            ledger = self._reading_ledger()
        consumer = (ledger.get("sources", {}).get(_filename(day), {}) or {}).get("soul", {}) or {}
        if consumer.get("parked_source_version") == version:
            return "failed"
        committed = consumer.get("committed_source_version")
        if not committed:
            return "unread"
        return "read" if committed == version else "pending_reread"

    def read(self, day: str) -> dict:
        day = valid_date(day)
        raw = self._read_raw(day)
        if raw is None:
            return {"date": day, "exists": False, "markdown": "", "version": None,
                    "updated_at": None, "ai_status": "absent"}
        version = durable.digest(raw)
        return {
            "date": day,
            "exists": True,
            "markdown": raw.decode("utf-8", "surrogateescape"),
            "version": version,
            "updated_at": self._mtime(day),
            "ai_status": self.ai_status(day, version),
        }

    def calendar(self, start: str, end: str) -> dict:
        start, end = valid_date(start), valid_date(end)
        if start > end:
            raise DiaryError("起始日期不得晚于结束日期")
        entries = []
        ledger = self._reading_ledger()
        if self._dir.is_dir():
            for name in sorted(os.listdir(self._dir)):
                match = _DAILY_FILE_RE.fullmatch(name)
                if match is None:
                    continue
                day = match.group(1)
                if not (start <= day <= end):
                    continue
                raw = self._read_raw(day)
                if raw is None:
                    continue
                version = durable.digest(raw)
                entries.append({"date": day, "version": version,
                                "ai_status": self.ai_status(day, version, ledger=ledger),
                                "chars": len(raw.decode("utf-8", "surrogateescape"))})
        return {"start": start, "end": end, "entries": entries, "count": len(entries)}

    def list_all(self) -> list[dict]:
        """全部按日日记（日期升序）——首次通读调度与状态投影的读面。"""
        items = []
        ledger = self._reading_ledger()
        if self._dir.is_dir():
            for name in sorted(os.listdir(self._dir)):
                match = _DAILY_FILE_RE.fullmatch(name)
                if match is None:
                    continue
                day = match.group(1)
                raw = self._read_raw(day)
                if raw is None:
                    continue
                version = durable.digest(raw)
                items.append({"date": day, "source_path": _filename(day), "version": version,
                              "ai_status": self.ai_status(day, version, ledger=ledger)})
        items.sort(key=lambda item: item["date"])
        return items

    # ------------------------------------------------------------------ 写面

    def save(self, day: str, markdown: str) -> dict:
        day = valid_date(day)
        if not isinstance(markdown, str):
            raise DiaryError("日记正文必须是字符串（Markdown 原文）")
        body = markdown.encode("utf-8")
        version = durable.digest(body)
        try:
            existing = self._read_raw(day)
        except OSError:
            existing = None
        # 同日期同正文 = 重复导入：不重写原文（mtime 不变），也不触发索引登记。
        changed = existing is None or durable.digest(existing) != version
        if changed:
            durable.write_bytes(self._dir, _filename(day), body)
            if self._index_queue is not None:
                try:
                    self._index_queue(day, version)
                    index = {"status": "queued", "error": None}
                except Exception as exc:  # noqa: BLE001 — 入队失败不影响原文成功
                    logger.warning("日记索引入队失败（{}，待对账补偿）：{}", day, exc.__class__.__name__)
                    index = {"status": "pending", "error": None}
            else:
                index = {"status": "pending", "error": None}
        else:
            # 原文与版本均未变化：不重写、不入队；缺失索引由启动/夜间对账修复。
            index = {"status": "unchanged", "error": None}
        return {"date": day, "exists": True, "version": version,
                "updated_at": self._mtime(day), "ai_status": self.ai_status(day, version),
                "changed": changed, "index": index}

    def import_entry(self, filename: str, content: str, *, day: str | None = None) -> dict:
        """导入单篇日记：日期只取自规范文件名；显式 date 若存在必须一致。"""
        if not isinstance(content, str):
            raise DiaryError("导入内容必须是字符串（Markdown 原文）")
        match = _IMPORT_FILENAME_RE.fullmatch(str(filename or ""))
        if match is None:
            raise DiaryError(IMPORT_FILENAME_RULE)
        try:
            file_day = valid_date(match.group(1))
        except DiaryError as exc:
            raise DiaryError(f"{IMPORT_FILENAME_RULE}；文件名中的日期无效") from exc
        if day:
            explicit_day = valid_date(day)
            if explicit_day != file_day:
                raise DiaryError(
                    f"导入文件名日期 {file_day} 与 date 参数 {explicit_day} 不一致")
        result = self.save(file_day, content)
        result["imported_from"] = str(filename or "")
        return result

    def index_now(self, day: str, *, expected_version: str | None = None) -> dict:
        """后台 worker 调用：只索引指定版本；版本已被新保存替换则返回 stale。"""
        day = valid_date(day)
        raw = self._read_raw(day)
        if raw is None:
            return {"status": "missing", "error": None}
        version = durable.digest(raw)
        if expected_version is not None and version != expected_version:
            return {"status": "stale", "error": None}
        text = raw.decode("utf-8", "surrogateescape")
        return self._run_index(day, text, version)

    def _run_index(self, day: str, text: str, version: str) -> dict:
        if self._indexer is None:
            return {"status": "pending", "error": None}
        try:
            result = self._indexer(day, text, version)
            return result if isinstance(result, dict) else {"status": "ready", "error": None}
        except Exception as exc:  # noqa: BLE001 — 索引失败不阻断原文保存
            logger.warning("日记索引同步失败（{}，待重试）：{}", day, exc.__class__.__name__)
            return {"status": "failed", "error": exc.__class__.__name__}