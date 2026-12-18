"""recall/service.py ——对话原文工具的服务层：参数校验、轻量同步、检索/续读、状态。

我是：`conversation_search` / `conversation_read` 工具的后端。把工具参数夹取、校验成
合法输入，调用前先让索引追平最新消息，再交 ConversationRetriever 检索、交 reader 组装
成文本。我不是：存储或检索实现（归 store/search），也不是工具适配层（降级文案归
tools/recall_tools）。

参数不合法（空查询、无法解析的时间、未知 role/direction）一律返回“参数错误”说明文本，
不抛异常，让模型能据此改参数重试；存储层的异常照常上抛，由工具层转成降级文案。

since/until 接受 ISO 日期或时间，无时区按北京时间：纯日期的 since 取当天 00:00，纯日期的
until 取次日 00:00（表示到该日结束）；带时间的 until 原样使用（不含该时刻）。

search 可带 exclude_event_ids：这些消息不进命中、不占 k 名额（工具层传入触发本轮的用户提问，
它在检索前已落账）；它们仍可用 read 续读，也可能作为命中消息的相邻消息出现。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from loguru import logger

from src.common.timeutil import as_aware
from src.recall import reader
from src.recall.reader import clamp_int
from src.recall.types import (
    READ_DEFAULT_COUNT,
    READ_DIRECTIONS,
    ROLES,
    SEARCH_DEFAULT_K,
    SEARCH_MAX_K,
)


def _param_error(message: str) -> str:
    return f"参数错误：{message}"


def _day_bound(day: date, end: bool) -> datetime:
    """纯日期 → 当天 00:00（北京时间）；end=True 取次日 00:00，表示到该日结束。"""
    moment = as_aware(datetime(day.year, day.month, day.day))
    return moment + timedelta(days=1) if end else moment


def parse_time(value, *, name: str, end: bool = False) -> datetime | None:
    """时间参数 → aware datetime；空值为 None，无法解析抛 ValueError（说明可直接回给模型）。

    纯日期按北京时间取当天 00:00；end=True（until）时取次日 00:00，表示到该日结束。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return as_aware(value)
    if isinstance(value, date):
        return _day_bound(value, end)
    text = str(value).strip()
    if not text:
        return None
    try:
        return _day_bound(date.fromisoformat(text), end)
    except ValueError:
        pass  # 不是纯日期，按日期时间解析
    try:
        return as_aware(datetime.fromisoformat(text))
    except ValueError:
        raise ValueError(
            f"{name} 无法解析：{text!r}（请用 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM:SS，北京时间）"
        ) from None


def _parse_role(role) -> str | None:
    text = str(role or "").strip().lower()
    if not text:
        return None
    if text not in ROLES:
        raise ValueError(f"role 只能是 {' 或 '.join(ROLES)}（不传表示不限），收到 {role!r}")
    return text


def _event_ids(value) -> tuple[str, ...]:
    """event_id 列表参数 → 去重、去空白的元组（None 或空 = 空元组，单个字符串按一个 id 处理）。"""
    if not value:
        return ()
    items = (value,) if isinstance(value, str) else value
    return tuple(dict.fromkeys(text for text in (str(item).strip() for item in items if item) if text))


class RecallService:
    """对话原文检索与续读服务（同步接口；工具层经 asyncio.to_thread 调用）。"""

    def __init__(self, store, indexer, retriever) -> None:
        self._store = store
        self._indexer = indexer
        self._retriever = retriever

    def search(self, query, k=SEARCH_DEFAULT_K, *, since=None, until=None, role=None,
               exclude_event_ids=None) -> str:
        """检索对话原文并组装成文本；参数不合法时返回参数错误说明。

        exclude_event_ids：不作为命中返回的 event_id（可给单个字符串；空白项忽略）。
        """
        text = str(query or "").strip()
        if not text:
            return _param_error("query 不能为空，请提供检索词或自然语言问题。")
        try:
            role_value = _parse_role(role)
            since_value = parse_time(since, name="since")
            until_value = parse_time(until, name="until", end=True)
        except ValueError as exc:
            return _param_error(f"{exc}。")
        if since_value is not None and until_value is not None and since_value >= until_value:
            return _param_error("since 必须早于 until。")
        limit = clamp_int(k, SEARCH_DEFAULT_K, 1, SEARCH_MAX_K)
        self._sync_lightly()
        hits = self._retriever.search(
            text, limit, since=since_value, until=until_value, role=role_value,
            exclude=_event_ids(exclude_event_ids))
        return reader.assemble(self._store, hits, limit)

    def read(self, event_id, direction="around", count=READ_DEFAULT_COUNT, part=0) -> str:
        """以 event_id 为锚点续读；参数不合法时返回参数错误说明。"""
        anchor = str(event_id or "").strip()
        if not anchor:
            return _param_error("event_id 不能为空，请使用检索或续读结果里的 event_id。")
        mode = str(direction or "around").strip().lower()
        if mode not in READ_DIRECTIONS:
            return _param_error(
                f"direction 必须是 {' / '.join(READ_DIRECTIONS)} 之一，收到 {direction!r}。")
        self._sync_lightly()
        return reader.read(self._store, anchor, mode, count, part)

    def status(self) -> dict:
        """索引状态（即 indexer.status()）。"""
        return self._indexer.status()

    def message_roles(self, event_ids) -> dict[str, str]:
        """已入索引的可见消息的真实角色（event_id → 'user'|'assistant'）；不触发同步。

        供灵魂回看验证工具结果里解析出的 event_id：只有这里确认角色为 'user' 的 id
        才能作为用户事实的引用来源。不在返回值里的 id 视为未验证（不存在、未入索引，
        或已被摄取范围排除），调用方不得把它当作已验证的用户消息。
        """
        ids = _event_ids(event_ids)
        if not ids:
            return {}
        return self._store.message_roles(list(ids))

    def _sync_lightly(self) -> None:
        """只切块、不 embed、不等锁：保证最新消息已在时间线上；失败只记 warning。"""
        try:
            self._indexer.sync(embed=False, blocking=False)
        except Exception as exc:  # noqa: BLE001 — 同步失败只影响“最新消息是否可见”，不挡检索
            logger.warning("对话原文轻量同步失败（沿用现有索引）：{!r}", exc)
