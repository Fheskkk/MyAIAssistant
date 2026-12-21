"""knowledge/lifecycle_events.py ——知识库/图库生命周期事件的唯一发射面。

我是：把「已经提交成功的知识库/图库/资料操作」同步落账为 T0 事件（六类：
``knowledge_library_created`` / ``_updated`` / ``_deleted`` /
``knowledge_document_added`` / ``_removed`` / ``knowledge_index_rebuilt``）。
我不是：业务判决——服务工作在提交成功之后才调用本模块；事件写失败只记日志并
返回 False，**绝不反转已提交的业务操作，也不伪装成功**（审计失败可观测，服务
返回值仍以业务事实为准）。

注入方式（与 knowledge.ingest / LibraryReconciler 同一口径）：
- 装配根传 ``writer``（``PgEventStore`` 异步 ``append(event)``）；
- 测试传 ``sink``（同步记录回调，拿到构造好的 :class:`src.events.Event`）。

同步服务运行在线程池线程里（无运行中事件循环）时直接 ``asyncio.run``；若当前
线程已在一个事件循环中（异步路由/测试直接调用同步服务），交给一次性辅助线程
用独立循环执行并等待，避免在协程里嵌套 ``asyncio.run`` 或破坏当前事件循环。
逐次同步等待保证同一操作的业务事实与事件顺序一致；payload 写前先过
``validate_payload``（不符合事件注册表的事件不会落库）。
"""

from __future__ import annotations

import asyncio
import threading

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


class LifecycleEvents:
    """同步事件发射器（鸭子面：``emit(event_type, **payload) -> bool``）。"""

    def __init__(self, *, writer=None, sink=None) -> None:
        self._writer = writer
        self._sink = sink if callable(sink) else None

    def emit(self, event_type: str, **payload) -> bool:
        """构造、校验并写入一条生命周期事件；失败只告警并返回 False，不抛出。"""
        try:
            event = new_event(event_type, None, **payload)
            validate_payload(event.type, dict(event.payload))
        except Exception as exc:  # noqa: BLE001 — 事件绝不拖垮业务操作
            logger.warning(
                "知识库生命周期事件构造/校验失败（{}，已跳过）：{!r}",
                event_type, exc.__class__.__name__,
            )
            return False
        if self._sink is not None:
            return self._deliver("sink", event)
        if self._writer is None:
            logger.debug("知识库生命周期事件未注入 writer（{}），跳过写入", event_type)
            return False
        return self._deliver("writer", event)

    def _deliver(self, target: str, event: Event) -> bool:
        try:
            if target == "sink":
                self._sink(event)
            else:
                self._append_sync(self._writer, event)
            return True
        except Exception as exc:  # noqa: BLE001 — 写入失败只留日志，不反转业务
            logger.warning(
                "知识库生命周期事件写入失败（{}，{}）：{!r}",
                event.type, target, exc.__class__.__name__,
            )
            return False

    @staticmethod
    def _append_sync(writer, event: Event) -> None:
        """把异步 writer.append(event) 在同步调用方里执行完（保持顺序）。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(writer.append(event))
            return
        # 当前线程已有运行中的事件循环：不在协程里嵌套 asyncio.run，
        # 换辅助线程用独立循环执行并等待结果。
        outcome: dict = {}
        done = threading.Event()

        def _run() -> None:
            try:
                asyncio.run(writer.append(event))
            except BaseException as exc:  # noqa: BLE001 — 原样交给调用线程
                outcome["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(
            target=_run, name="knowledge-lifecycle-event", daemon=True)
        thread.start()
        if not done.wait(_WRITE_TIMEOUT_S):
            raise TimeoutError(f"事件写入超时（>{_WRITE_TIMEOUT_S:.0f}s）")
        if "error" in outcome:
            raise outcome["error"]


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