"""run_dispatcher.py ——对话接力结果的沉默计时与唯一超时交付入口。

执行体只写任务事实。终态先保持待交付：用户新消息由 Kernel 直接搭车；
沉默到期后本模块领取任务并触发一次主对话交付轮。呈现/丢弃决策与话术均归
主模型，本模块不写用户可见文本。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from src.kernel.background_tasks import BackgroundTaskService


class TaskResultDispatcher:
    def __init__(self, service: BackgroundTaskService, kernel, *, delay: float = 10.0) -> None:
        self._service = service
        self._kernel = kernel
        self._delay = max(0.0, float(delay))
        self._locks: dict[str, asyncio.Lock] = {}
        self._timers: dict[str, asyncio.Task] = {}

    async def schedule(self, task_id: str) -> bool:
        """登记沉默计时；同任务重复登记幂等，不立即生成交付。"""
        record = self._service.get(task_id)
        if record is None or not record.terminal or record.delivery_state != "pending":
            return False
        existing = self._timers.get(task_id)
        if existing is not None and not existing.done():
            return True
        timer = asyncio.create_task(
            self._deliver_after_delay(task_id), name=f"relay-delivery-{task_id}"
        )
        self._timers[task_id] = timer
        timer.add_done_callback(lambda _done, key=task_id: self._timers.pop(key, None))
        return True

    async def _deliver_after_delay(self, task_id: str) -> None:
        try:
            await asyncio.sleep(self._delay)
            await self.deliver_now(task_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 单任务交付失败不连坐调度器
            logger.bind(task_id=task_id).warning("接力结果沉默交付失败：{!r}", exc)

    async def deliver_now(self, task_id: str) -> bool:
        """沉默到期后的领取点；若用户轮已先领取则直接退出。"""
        record = self._service.get(task_id)
        if record is None or not record.terminal:
            return False
        if self._kernel is None or record.delivery_state in {"delivered", "suppressed"}:
            return False
        lock = self._locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            delivered = getattr(self._kernel, "background_task_delivered", None)
            if callable(delivered) and delivered(task_id):
                self._service.mark_delivered(task_id)
                return False
            if not self._service.claim_delivery(task_id):
                return False
            try:
                reply = await self._kernel.deliver_background_task(record)
            except Exception:
                self._service.reset_delivery(task_id)
                raise
            logger.bind(task_id=task_id, session_id=record.session_id).info(
                "接力结果已经过主对话交付轮（visible={}）", reply is not None,
            )
            return reply is not None

    async def wait_all(self) -> None:
        """测试与停机收尾用：等待当前已登记的沉默计时结束。"""
        timers = list(self._timers.values())
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
