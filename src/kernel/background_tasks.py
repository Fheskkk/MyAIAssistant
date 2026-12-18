"""background_tasks.py ——持久后台任务读模型与接受/取消服务。

我是：后台任务的持久事实与读模型。任务创建（接受）事实先提交，Web 才能返回
202；状态机 queued/running/waiting_for_input/succeeded/failed/cancelled。
我不是：执行器（归 task_supervisor）、聊天交付（归 run_dispatcher + Kernel
统一出口）、信箱消费者——不读 queue、不渲染。

事件与读模型：
- 每次状态推进追加 `background_task` 事件（T0 权威事实）；读模型是
  `background_tasks` 投影表（PgTaskStore，migrations/008_background_tasks.sql），
  没有配置 PostgreSQL 时用进程内的 InMemoryTaskStore（测试与库级使用），启动
  恢复时由事件重建；
- 交付状态 pending → delivering → delivered/suppressed 独立于任务状态：领取
  （claim）原子化，崩溃后恢复为 pending 由主对话层重试；只有持久化 present
  决策才能把新回复对账为 delivered。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from loguru import logger

from src.events import Event, new_event, new_task_id

TASK_STATES: tuple[str, ...] = (
    "queued",
    "running",
    "waiting_for_input",
    "succeeded",
    "failed",
    "cancelled",
)
TERMINAL_TASK_STATES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled"}
)
_DELIVERY_STATES: frozenset[str] = frozenset(
    {"pending", "delivering", "delivered", "suppressed"}
)


def _now_iso() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()


@dataclass
class BackgroundTask:
    task_id: str
    session_id: str | None
    title: str
    instruction: str
    task_card: dict = field(default_factory=dict)
    state: str = "queued"
    progress: str = ""
    result_ref: str | None = None
    result: str | None = None
    delivery_state: str = "pending"
    idempotency_key: str | None = None
    error: str | None = None
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    started_at: str | None = None
    finished_at: str | None = None

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_TASK_STATES

    def to_public_dict(self) -> dict:
        """Web/前端可见字段（不暴露 instruction 与结果正文——结果走主对话）。"""
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "title": self.title,
            "state": self.state,
            "progress": self.progress,
            "result_ref": self.result_ref,
            "delivery_state": self.delivery_state,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


def _complete_task_card(
    instruction: str,
    *,
    scope: str | None = None,
    output_format: str | None = None,
    acceptance: list[str] | None = None,
    user_original: str | None = None,
) -> dict:
    """生成完整任务卡；调用方只给 instruction 时，其余字段取默认值。"""
    values = {
        "goal": instruction,
        "scope": scope if scope is not None else "仅完成用户原话要求的工作",
        "output_format": output_format if output_format is not None else "可交付的原始结果",
        "user_original": user_original if user_original is not None else instruction,
    }
    for key, value in values.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 必填")
        values[key] = value.strip()
    criteria = acceptance if acceptance is not None else ["结果满足用户原话"]
    if isinstance(criteria, str):
        criteria = [criteria]
    if not isinstance(criteria, (list, tuple)) or not criteria:
        raise ValueError("acceptance 必填")
    values["acceptance"] = [str(item).strip() for item in criteria]
    if any(not item for item in values["acceptance"]):
        raise ValueError("acceptance 必填")
    return values


def _delivered_message_ids(events: list[Event]) -> dict[str, str]:
    """仅用持久化 present 决策对账交付：带 task_ref 的助手消息且该任务有 present 决策。"""
    presented: set[str] = set()
    for event in events:
        if event.type != "tool_result" or not event.payload.get("ok"):
            continue
        try:
            decision = json.loads(event.payload.get("result") or "{}")
        except ValueError:
            continue
        if decision.get("decision") == "present" and decision.get("task_id"):
            presented.add(str(decision["task_id"]))
    delivered: dict[str, str] = {}
    for event in events:
        if event.type != "message" or event.payload.get("role") != "assistant":
            continue
        task_id = str(event.payload.get("task_ref") or "")
        if not task_id:
            continue
        if task_id in presented:
            delivered[task_id] = event.event_id
    return delivered


def _event_payload(record: BackgroundTask, **extra) -> dict:
    payload = {
        "task_id": record.task_id,
        "state": record.state,
        "title": record.title,
        "instruction": record.instruction,
        "task_card": record.task_card,
        "progress": record.progress,
        "delivery_state": record.delivery_state,
    }
    for key in ("result_ref", "result", "error", "idempotency_key"):
        value = getattr(record, key)
        if value is not None:
            payload[key] = value
    payload.update(extra)
    return payload


def _apply_transition(
    record: BackgroundTask,
    state: str,
    *,
    progress: str | None = None,
    result: str | None = None,
    error: str | None = None,
    result_ref: str | None = None,
    delivery_state: str | None = None,
) -> BackgroundTask | None:
    """纯状态迁移（terminal 只能幂等同态；终态不被后续成功覆盖）。"""
    if record.state in TERMINAL_TASK_STATES and state != record.state:
        return None
    if state not in TASK_STATES:
        return None
    now = _now_iso()
    updated = replace(
        record,
        state=state,
        progress=progress if progress is not None else record.progress,
        result=result if result is not None else record.result,
        error=error if error is not None else record.error,
        result_ref=result_ref if result_ref is not None else record.result_ref,
        delivery_state=(
            delivery_state if delivery_state is not None else record.delivery_state
        ),
        updated_at=now,
        started_at=(
            (record.started_at or now) if state == "running" else record.started_at
        ),
        finished_at=(
            (record.finished_at or now)
            if state in TERMINAL_TASK_STATES else record.finished_at
        ),
    )
    return updated


class InMemoryTaskStore:
    """进程内读模型（测试与未配置 PostgreSQL 时使用；事件仍是权威事实）。"""

    def __init__(self) -> None:
        self._tasks: dict[str, BackgroundTask] = {}

    def create(self, record: BackgroundTask) -> BackgroundTask:
        if record.idempotency_key:
            for existing in self._tasks.values():
                if existing.idempotency_key == record.idempotency_key:
                    return existing
        existing = self._tasks.get(record.task_id)
        if existing is not None:
            return existing
        self._tasks[record.task_id] = record
        return record

    def get(self, task_id: str) -> BackgroundTask | None:
        return self._tasks.get(task_id)

    def list(self, session_id: str | None = None) -> list[BackgroundTask]:
        records = list(self._tasks.values())
        if session_id is not None:
            records = [item for item in records if item.session_id == session_id]
        return sorted(records, key=lambda item: item.created_at)

    def transition(
        self,
        task_id: str,
        state: str,
        *,
        progress: str | None = None,
        result: str | None = None,
        error: str | None = None,
        result_ref: str | None = None,
        delivery_state: str | None = None,
    ) -> BackgroundTask | None:
        record = self._tasks.get(task_id)
        if record is None:
            return None
        updated = _apply_transition(
            record, state, progress=progress, result=result, error=error,
            result_ref=result_ref, delivery_state=delivery_state,
        )
        if updated is not None:
            self._tasks[task_id] = updated
        return updated

    def claim_delivery(self, task_id: str) -> bool:
        record = self._tasks.get(task_id)
        if (record is None or not record.terminal
                or record.delivery_state != "pending"):
            return False
        self._tasks[task_id] = replace(
            record, delivery_state="delivering", updated_at=_now_iso())
        return True

    def mark_delivered(self, task_id: str) -> None:
        record = self._tasks.get(task_id)
        if record is not None:
            self._tasks[task_id] = replace(
                record, delivery_state="delivered", updated_at=_now_iso())

    def reset_delivery(self, task_id: str) -> None:
        record = self._tasks.get(task_id)
        if record is not None and record.delivery_state == "delivering":
            self._tasks[task_id] = replace(
                record, delivery_state="pending", updated_at=_now_iso())

    def recover_stale(self, *, reason: str = "stale_after_restart") -> list[BackgroundTask]:
        stale: list[BackgroundTask] = []
        for task_id, record in list(self._tasks.items()):
            if record.state != "running":
                continue
            updated = _apply_transition(
                record, "failed", progress="失败", error=reason)
            if updated is not None:
                self._tasks[task_id] = updated
                stale.append(updated)
        return stale

    def replace_from_events(self, events: list[Event]) -> list[BackgroundTask]:
        """从 background_task 事件重建（启动恢复；交付事实取 task_ref）。"""
        records: dict[str, BackgroundTask] = {}
        delivered = _delivered_message_ids(events)
        for event in events:
            if event.type != "background_task":
                continue
            payload = event.payload
            task_id = str(payload.get("task_id") or "")
            state = str(payload.get("state") or "")
            if not task_id or state not in TASK_STATES:
                continue
            current = records.get(task_id)
            title = str(payload.get("title") or (current.title if current else ""))
            instruction = str(
                payload.get("instruction") or (current.instruction if current else ""))
            task_card = payload.get("task_card")
            if not isinstance(task_card, dict):
                task_card = {}
            record = BackgroundTask(
                task_id=task_id,
                session_id=event.session_id,
                title=title,
                instruction=instruction,
                task_card=task_card,
                state=state,
                progress=str(payload.get("progress") or ""),
                result_ref=payload.get("result_ref"),
                result=payload.get("result"),
                delivery_state=str(payload.get("delivery_state") or "pending"),
                idempotency_key=payload.get("idempotency_key"),
                error=payload.get("error"),
                created_at=current.created_at if current else event.ts,
                updated_at=event.ts,
                started_at=(
                    (current.started_at if current else None)
                    or (event.ts if state == "running" else None)
                ),
                finished_at=(
                    (current.finished_at if current else None)
                    or (event.ts if state in TERMINAL_TASK_STATES else None)
                ),
            )
            if record.delivery_state not in _DELIVERY_STATES:
                record.delivery_state = "pending"
            records[task_id] = record
        for task_id, message_id in delivered.items():
            record = records.get(task_id)
            if record is not None and record.delivery_state != "suppressed":
                record.delivery_state = "delivered"
                if record.result_ref is None:
                    record.result_ref = message_id
        self._tasks = records
        return self.list()


class PgTaskStore:
    """PostgreSQL background_tasks 投影（同步 psycopg，短事务）。"""

    _COLUMNS = (
        "task_id, session_id, title, instruction, task_card, state, progress, result_ref, "
        "result, delivery_state, idempotency_key, error, created_at, updated_at, "
        "started_at, finished_at"
    )

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        import re

        if not re.fullmatch(r"^[A-Za-z_][A-Za-z0-9_]*$", schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        from src.storage.pg_event_store import apply_migrations

        apply_migrations(dsn, schema)

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(f'SET search_path TO "{self.schema}"')
        return conn

    @staticmethod
    def _record(row) -> BackgroundTask:
        return BackgroundTask(
            task_id=row[0], session_id=row[1], title=row[2], instruction=row[3],
            task_card=row[4],
            state=row[5], progress=row[6] or "", result_ref=row[7], result=row[8],
            delivery_state=row[9], idempotency_key=row[10], error=row[11],
            created_at=row[12].isoformat() if row[12] is not None else "",
            updated_at=row[13].isoformat() if row[13] is not None else "",
            started_at=row[14].isoformat() if row[14] is not None else None,
            finished_at=row[15].isoformat() if row[15] is not None else None,
        )

    def create(self, record: BackgroundTask) -> BackgroundTask:
        with self._connect() as conn:
            if record.idempotency_key:
                row = conn.execute(
                    f"SELECT {self._COLUMNS} FROM background_tasks "
                    "WHERE idempotency_key = %s",
                    (record.idempotency_key,),
                ).fetchone()
                if row is not None:
                    return self._record(row)
            row = conn.execute(
                f"""
                INSERT INTO background_tasks(
                    task_id, session_id, title, instruction, task_card, state, progress,
                    result_ref, result, delivery_state, idempotency_key, error,
                    created_at, updated_at, started_at, finished_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING {self._COLUMNS}
                """,
                (
                    record.task_id, record.session_id, record.title,
                    record.instruction, json.dumps(record.task_card, ensure_ascii=False),
                    record.state, record.progress,
                    record.result_ref, record.result, record.delivery_state,
                    record.idempotency_key, record.error,
                    record.created_at, record.updated_at,
                    record.started_at, record.finished_at,
                ),
            ).fetchone()
            if row is None and record.idempotency_key:
                row = conn.execute(
                    f"SELECT {self._COLUMNS} FROM background_tasks "
                    "WHERE idempotency_key = %s",
                    (record.idempotency_key,),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    f"SELECT {self._COLUMNS} FROM background_tasks WHERE task_id = %s",
                    (record.task_id,),
                ).fetchone()
            return self._record(row)

    def get(self, task_id: str) -> BackgroundTask | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM background_tasks WHERE task_id = %s",
                (task_id,),
            ).fetchone()
        return self._record(row) if row is not None else None

    def list(self, session_id: str | None = None) -> list[BackgroundTask]:
        sql = f"SELECT {self._COLUMNS} FROM background_tasks"
        params: tuple = ()
        if session_id is not None:
            sql += " WHERE session_id = %s"
            params = (session_id,)
        sql += " ORDER BY created_at ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._record(row) for row in rows]

    def transition(
        self,
        task_id: str,
        state: str,
        *,
        progress: str | None = None,
        result: str | None = None,
        error: str | None = None,
        result_ref: str | None = None,
        delivery_state: str | None = None,
    ) -> BackgroundTask | None:
        if state not in TASK_STATES:
            return None
        terminal = tuple(sorted(TERMINAL_TASK_STATES))
        with self._connect() as conn:
            row = conn.execute(
                f"""
                UPDATE background_tasks SET
                    state = %s,
                    progress = COALESCE(%s, progress),
                    result = COALESCE(%s, result),
                    error = COALESCE(%s, error),
                    result_ref = COALESCE(%s, result_ref),
                    delivery_state = COALESCE(%s, delivery_state),
                    updated_at = now(),
                    started_at = CASE WHEN %s = 'running'
                        THEN COALESCE(started_at, now()) ELSE started_at END,
                    finished_at = CASE WHEN %s = ANY(%s)
                        THEN COALESCE(finished_at, now()) ELSE finished_at END
                WHERE task_id = %s
                  AND (state = %s OR state <> ALL(%s))
                RETURNING {self._COLUMNS}
                """,
                (
                    state, progress, result, error, result_ref, delivery_state,
                    state, state, list(terminal), task_id, state, list(terminal),
                ),
            ).fetchone()
        return self._record(row) if row is not None else None

    def claim_delivery(self, task_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                UPDATE background_tasks SET delivery_state = 'delivering',
                    updated_at = now()
                WHERE task_id = %s AND delivery_state = 'pending'
                  AND state = ANY(%s)
                RETURNING task_id
                """,
                (task_id, sorted(TERMINAL_TASK_STATES)),
            ).fetchone()
        return row is not None

    def mark_delivered(self, task_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE background_tasks SET delivery_state = 'delivered', "
                "updated_at = now() WHERE task_id = %s",
                (task_id,),
            )

    def reset_delivery(self, task_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE background_tasks SET delivery_state = 'pending', "
                "updated_at = now() WHERE task_id = %s AND delivery_state = 'delivering'",
                (task_id,),
            )

    def recover_stale(self, *, reason: str = "stale_after_restart") -> list[BackgroundTask]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                UPDATE background_tasks SET state = 'failed', progress = '失败',
                    error = %s, updated_at = now(),
                    finished_at = COALESCE(finished_at, now())
                WHERE state = 'running'
                RETURNING """
                + self._COLUMNS,
                (reason,),
            ).fetchall()
            conn.execute(
                "UPDATE background_tasks SET delivery_state = 'pending', "
                "updated_at = now() WHERE delivery_state = 'delivering'"
            )
        return [self._record(row) for row in rows]


class BackgroundTaskService:
    """任务接受 / 查询 / 取消 / 交付领取的单一服务面。"""

    def __init__(self, store=None, storage=None) -> None:
        self.store = store
        self.storage = storage
        self._create_lock = asyncio.Lock()

    # ------------------------------------------------------------- 接受/查询

    async def create(
        self,
        *,
        session_id: str | None,
        instruction: str,
        title: str | None = None,
        idempotency_key: str | None = None,
        scope: str | None = None,
        output_format: str | None = None,
        acceptance: list[str] | None = None,
        user_original: str | None = None,
    ) -> BackgroundTask:
        text = str(instruction or "").strip()
        if not text:
            raise ValueError("instruction 必填")
        task_card = _complete_task_card(
            text,
            scope=scope,
            output_format=output_format,
            acceptance=acceptance,
            user_original=user_original,
        )
        async with self._create_lock:
            if idempotency_key:
                existing = self._find_by_key(idempotency_key)
                if existing is not None:
                    return existing
            record = BackgroundTask(
                task_id=new_task_id(),
                session_id=session_id,
                title=str(title or text[:40]).strip() or "后台任务",
                instruction=text,
                task_card=task_card,
                idempotency_key=idempotency_key,
            )
            # 接受事实先于返回：事件提交成功后才创建读模型并允许 202。
            if self.storage is not None:
                await self.storage.append(
                    new_event(
                        "background_task", session_id,
                        task_id=record.task_id, state="queued",
                        title=record.title, instruction=record.instruction,
                        task_card=record.task_card,
                        progress="排队中", delivery_state="pending",
                        idempotency_key=idempotency_key,
                    )
                )
            return self.store.create(record)

    def _find_by_key(self, key: str) -> BackgroundTask | None:
        for record in self.store.list():
            if record.idempotency_key == key:
                return record
        return None

    def get(self, task_id: str) -> BackgroundTask | None:
        return self.store.get(task_id)

    def list(self, session_id: str | None = None) -> list[BackgroundTask]:
        return self.store.list(session_id)

    def list_session(self, session_id: str | None) -> list[BackgroundTask]:
        """精确会话过滤；None 只匹配系统级任务，不表示查询全部。"""
        return [
            record for record in self.store.list()
            if record.session_id == session_id
        ]

    # ------------------------------------------------------------- 状态推进

    async def transition(
        self,
        task_id: str,
        state: str,
        *,
        progress: str | None = None,
        result: str | None = None,
        error: str | None = None,
        result_ref: str | None = None,
        delivery_state: str | None = None,
    ) -> BackgroundTask | None:
        record = self.store.get(task_id)
        if record is None:
            return None
        updated = self.store.transition(
            task_id, state, progress=progress, result=result, error=error,
            result_ref=result_ref, delivery_state=delivery_state,
        )
        if updated is None:
            return None
        if self.storage is not None:
            await self.storage.append(
                new_event(
                    "background_task", updated.session_id,
                    **_event_payload(updated),
                )
            )
        return updated

    async def cancel(self, task_id: str) -> BackgroundTask | None:
        record = self.store.get(task_id)
        if record is None or record.terminal:
            return None
        return await self.transition(
            task_id, "cancelled", progress="已取消", error="已取消",
        )

    # ------------------------------------------------------------- 交付幂等

    def claim_delivery(self, task_id: str) -> bool:
        return bool(self.store.claim_delivery(task_id))

    def mark_delivered(self, task_id: str) -> None:
        self.store.mark_delivered(task_id)

    def reset_delivery(self, task_id: str) -> None:
        self.store.reset_delivery(task_id)

    # ------------------------------------------------------------- 启动恢复

    async def recover(self, events: list[Event] | None = None) -> list[BackgroundTask]:
        if events is not None and hasattr(self.store, "replace_from_events"):
            restored = self.store.replace_from_events(events)
        else:
            self.store.recover_stale(reason="stale_after_restart")
            restored = self.store.list()
        # 崩溃在 claim 与真正落消息之间：重置为 pending，由 Kernel 的 task_ref
        # 去重兜底重试（已交付则不会产生第二条消息）。
        for record in restored:
            if record.delivery_state == "delivering":
                self.store.reset_delivery(record.task_id)
        if events is not None:
            delivered = self.delivered_task_ids(events)
            for record in self.store.list():
                if (record.task_id in delivered
                        and record.delivery_state != "suppressed"):
                    self.store.mark_delivered(record.task_id)
        return self.store.list()

    @staticmethod
    def delivered_task_ids(events: list[Event]) -> set[str]:
        return set(_delivered_message_ids(events))


def task_store_from_env():
    """装配缝：配置了 PostgreSQL 事件存储时返回 PgTaskStore，否则 None。"""
    from src.storage.pg_event_store import postgres_config

    config = postgres_config()
    if config is None:
        return None
    dsn, schema = config
    return PgTaskStore(dsn, schema=schema)


def log_task_transition(task: BackgroundTask) -> None:
    logger.bind(task_id=task.task_id, session_id=task.session_id).info(
        "后台任务状态：{}（{}）", task.state, task.progress or "-")
