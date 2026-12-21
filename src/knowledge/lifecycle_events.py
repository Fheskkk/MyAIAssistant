"""knowledge/lifecycle_events.py ——知识库/图库生命周期事件的唯一发射面。

我是：把「已经提交成功的知识库/图库/资料操作」同步落账为 T0 事件（六类：
``knowledge_library_created`` / ``_updated`` / ``_deleted`` /
``knowledge_document_added`` / ``_removed`` / ``knowledge_index_rebuilt``）。
我不是：业务判决——服务工作在提交成功之后才调用本模块；事件写失败只记日志并
返回 False，**绝不反转已提交的业务操作，也不伪装成功**（审计失败可观测，服务
返回值仍以业务事实为准）。

注入方式（与 knowledge.ingest / LibraryReconciler 同一口径）：
- 装配根传 ``writer``（``PgEventStore`` 异步 ``append(event)`` / ``append_many``）；
- 测试传 ``sink``（同步记录回调，拿到构造好的 :class:`src.events.Event`）。

写入在辅助线程里执行并等待（无论调用线程是否已有事件循环）：两条路径共用同一个
超时上限（``_WRITE_TIMEOUT_S``），事件表被锁/数据库卡住时超时返回 False 只记日志，
不会把业务请求无限挂住。批量操作（删库文档、清空最近删除等）用 ``emit_batch``
一次交给 writer 的 ``append_many``（单事务、单次表锁），避免 N 次独立事务锁表。
payload 写前先过 ``validate_payload``（不符合事件注册表的事件不会落库）。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterable

from loguru import logger

from src.events import Event, new_event, validate_payload

EVENT_LIBRARY_CREATED = "knowledge_library_created"
EVENT_LIBRARY_UPDATED = "knowledge_library_updated"
EVENT_LIBRARY_DELETED = "knowledge_library_deleted"
EVENT_DOCUMENT_ADDED = "knowledge_document_added"
EVENT_DOCUMENT_REMOVED = "knowledge_document_removed"
EVENT_INDEX_REBUILT = "knowledge_index_rebuilt"

KNOWLEDGE_LIFECYCLE_EVENT_TYPES = (
    EVENT_LIBRARY_CREATED,
    EVENT_LIBRARY_UPDATED,
    EVENT_LIBRARY_DELETED,
    EVENT_DOCUMENT_ADDED,
    EVENT_DOCUMENT_REMOVED,
    EVENT_INDEX_REBUILT,
)

# 单次事件写入等待上限（秒）：写入卡死也不把业务请求无限挂住（超时只记日志）。
_WRITE_TIMEOUT_S = 10.0
# 辅助线程兜底等待相对协程超时的缓冲：writer 同步阻塞（如 psycopg 卡住）时
# asyncio.wait_for 无法立刻生效，由主线程的 done.wait 超时兜底。
_HARD_WAIT_SLACK_S = 0.5


class LifecycleEvents:
    """同步事件发射器（鸭子面：``emit`` / ``emit_batch`` 返回布尔）。"""

    def __init__(self, *, writer=None, sink=None) -> None:
        self._writer = writer
        self._sink = sink if callable(sink) else None

    def _build(self, event_type: str, payload: dict) -> Event | None:
        try:
            event = new_event(event_type, None, **payload)
            validate_payload(event.type, dict(event.payload))
            return event
        except Exception as exc:  # noqa: BLE001 — 事件绝不拖垮业务操作
            logger.warning(
                "知识库生命周期事件构造/校验失败（{}，已跳过）：{!r}",
                event_type, exc.__class__.__name__,
            )
            return None

    def emit(self, event_type: str, **payload) -> bool:
        """构造、校验并写入一条生命周期事件；失败只告警并返回 False，不抛出。"""
        event = self._build(event_type, payload)
        if event is None:
            return False
        return self._deliver([event])

    def emit_batch(self, items: Iterable[tuple[str, dict]]) -> bool:
        """批量写入多条事件（单事务/单次锁表；校验失败的单条跳过，其余照常）。

        ``items`` = (event_type, payload_dict) 序列；顺序即事件落账顺序。
        """
        events: list[Event] = []
        for event_type, payload in items or ():
            event = self._build(event_type, dict(payload or {}))
            if event is not None:
                events.append(event)
        if not events:
            return False
        return self._deliver(events)

    def _deliver(self, events: list[Event]) -> bool:
        label = events[0].type if len(events) == 1 else f"{events[0].type}×{len(events)}"
        if self._sink is not None:
            target = "sink"
            try:
                for event in events:
                    self._sink(event)
                return True
            except Exception as exc:  # noqa: BLE001 — 写入失败只留日志，不反转业务
                logger.warning(
                    "知识库生命周期事件写入失败（{}，{}）：{!r}",
                    label, target, exc.__class__.__name__,
                )
                return False
        if self._writer is None:
            logger.debug("知识库生命周期事件未注入 writer（{}），跳过写入", label)
            return False
        try:
            self._append_sync(self._writer, events)
            return True
        except Exception as exc:  # noqa: BLE001 — 写入失败只留日志，不反转业务
            logger.warning(
                "知识库生命周期事件写入失败（{}，writer）：{!r}",
                label, exc.__class__.__name__,
            )
            return False

    @staticmethod
    def _append_sync(writer, events: list[Event]) -> None:
        """把异步 writer 写入放到辅助线程执行并等待（统一超时，不嵌套事件循环）。"""
        outcome: dict = {}
        done = threading.Event()

        def _run() -> None:
            try:
                asyncio.run(_append_events_async(writer, events))
            except BaseException as exc:  # noqa: BLE001 — 原样交给调用线程
                outcome["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(
            target=_run, name="knowledge-lifecycle-event", daemon=True)
        thread.start()
        if not done.wait(_WRITE_TIMEOUT_S + _HARD_WAIT_SLACK_S):
            raise TimeoutError(f"事件写入超时（>{_WRITE_TIMEOUT_S:.1f}s）")
        if "error" in outcome:
            raise outcome["error"]


async def _append_events_async(writer, events: list[Event]) -> None:
    batch = getattr(writer, "append_many", None)
    timeout = _WRITE_TIMEOUT_S
    if len(events) > 1 and callable(batch):
        await asyncio.wait_for(batch(events), timeout=timeout)
        return
    for event in events:
        await asyncio.wait_for(writer.append(event), timeout=timeout)


class EventSink:
    """记录型事件 sink（测试/本地演练用）：收集 Event 对象供断言。"""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def __call__(self, event: Event) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[Event]:
        return [event for event in self.events if event.type == event_type]

    def types(self) -> list[str]:
        return [event.type for event in self.events]


__all__ = [
    "EVENT_DOCUMENT_ADDED",
    "EVENT_DOCUMENT_REMOVED",
    "EVENT_INDEX_REBUILT",
    "EVENT_LIBRARY_CREATED",
    "EVENT_LIBRARY_DELETED",
    "EVENT_LIBRARY_UPDATED",
    "EventSink",
    "KNOWLEDGE_LIFECYCLE_EVENT_TYPES",
    "LifecycleEvents",
]
