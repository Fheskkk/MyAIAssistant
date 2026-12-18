"""runs.py ——持久化运行读模型（状态 / 幂等键 / 会话归属）。

T0 的 `turn_execution` 仍是权威事实；本模块只提供运行视图：
- 事件派生：derive_run_views / analyze_runs 在启动期一次扫描事件，得到运行视图
  与恢复决策；
- PostgreSQL：`agent_runs` 投影表（migrations/007_agent_runs.sql），
  与 turn_execution 同步更新，供运行期幂等与重启对账使用；
- InMemoryRunStore：进程内实现，供测试和未配置 PostgreSQL 的库级使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from src.events import Event

RUN_STATES = ("running", "completed", "cancelled", "failed")
_TERMINAL_STATES = ("completed", "cancelled", "failed")
_EVENT_STATE_MAP = {
    "started": "running",
    "completed": "completed",
    "cancelled": "cancelled",
    "failed": "failed",
    "abandoned": "failed",
}


@dataclass
class RunRecord:
    execution_ref: str
    turn_ref: str
    session_id: str | None
    idempotency_key: str
    state: str
    reason: str | None = None
    updated_ts: str | None = None

    @property
    def terminal(self) -> bool:
        return self.state in _TERMINAL_STATES


@dataclass
class RunAnalysis:
    """启动期事件派生结果（Kernel 恢复用）。"""

    views: dict[str, RunRecord] = field(default_factory=dict)
    terminal_turns: set[str] = field(default_factory=set)
    resume_events: dict[str, list[Event]] = field(default_factory=dict)
    stale: list[RunRecord] = field(default_factory=list)
    replies: dict[str, Event] = field(default_factory=dict)


def _tool_pairs(events: list[Event], turn_ref: str) -> list[Event]:
    """该轮完整的 tool_call/tool_result 对（悬空 call 不续跑，交常规恢复）。"""
    calls: dict[str, Event] = {}
    paired: list[Event] = []
    for event in events:
        if event.type not in ("tool_call", "tool_result"):
            continue
        if str(event.payload.get("turn_ref") or "") != turn_ref:
            continue
        call_id = str(event.payload.get("call_id") or "")
        if not call_id:
            continue
        if event.type == "tool_call":
            calls[call_id] = event
        else:
            call_event = calls.pop(call_id, None)
            if call_event is not None:
                paired.extend((call_event, event))
    return paired


def analyze_runs(events: list[Event]) -> RunAnalysis:
    """从 T0 事件派生运行视图 + 恢复决策。

    - 有 assistant 回复（同 turn_ref/execution_ref）或 completed/cancelled →
      终态（幂等，不重放）；终态事件还停在 started（崩溃窗口）时视图按该轮最后一条回复
      记：execution_failed 错误提示 → failed/provider_failed，未完成回复（incomplete）→
      failed/stream_interrupted，其余 → completed（与 executions.finish 补写的终态一致）；
    - started 且有完整工具观察 → 可续跑（不再执行工具）；
    - started 且无工具结果 → stale（机械标记 failed，不重复未确认副作用）。
    """
    latest: dict[str, Event] = {}
    replies: dict[str, Event] = {}
    for event in events:
        if event.type == "turn_execution":
            turn_ref = str(event.payload.get("turn_ref") or "")
            if turn_ref:
                latest[turn_ref] = event
        elif event.type == "message" and event.payload.get("role") == "assistant":
            turn_ref = str(event.payload.get("turn_ref") or "")
            if turn_ref:
                replies[turn_ref] = event

    analysis = RunAnalysis()
    for turn_ref, execution in latest.items():
        payload = execution.payload
        state = _EVENT_STATE_MAP.get(str(payload.get("state")), "failed")
        execution_ref = str(payload.get("execution_ref") or "")
        view = RunRecord(
            execution_ref=execution_ref,
            turn_ref=turn_ref,
            session_id=execution.session_id,
            idempotency_key=turn_ref,
            state=state,
            reason=payload.get("reason"),
            updated_ts=execution.ts,
        )
        analysis.views[turn_ref] = view
        reply = replies.get(turn_ref)
        if reply is not None and (
            str(reply.payload.get("execution_ref") or "") == execution_ref or not execution_ref
        ):
            analysis.replies[turn_ref] = reply
            analysis.terminal_turns.add(turn_ref)
            if view.state == "running":
                # 崩溃停在 started、回复已落账：视图与 executions.finish 补写的终态同口径
                # （同一优先级：错误提示先于未完成回复）。仍是终态轮、不重放；读模型对账
                # （kernel._reconcile_run_store）把有回复的轮写成非 failed，不会让它变成可重试。
                if reply.payload.get("execution_failed"):
                    # 最后一条回复是错误提示（含后一轮失败时落在未完成回复之后的那条）
                    view.state = "failed"
                    view.reason = "provider_failed"
                elif reply.payload.get("incomplete"):
                    view.state = "failed"
                    view.reason = "stream_interrupted"
                else:
                    view.state = "completed"
            continue
        if state in ("completed", "cancelled"):
            analysis.terminal_turns.add(turn_ref)
            continue
        if state == "running":
            pairs = _tool_pairs(events, turn_ref)
            if pairs:
                analysis.resume_events[turn_ref] = pairs
            else:
                analysis.stale.append(view)
    return analysis


def derive_run_views(events: list[Event]) -> dict[str, RunRecord]:
    """纯派生（无恢复决策）：turn_ref → 最新运行视图。"""
    return analyze_runs(events).views


class InMemoryRunStore:
    """进程内运行读模型（测试/无 PG 的轻量实现；事件仍是权威事实）。"""

    def __init__(self) -> None:
        self._by_turn: dict[str, RunRecord] = {}
        self._by_key: dict[str, RunRecord] = {}

    def start(self, *, execution_ref: str, turn_ref: str, session_id: str | None,
              idempotency_key: str) -> RunRecord:
        existing = self._by_key.get(idempotency_key)
        if existing is not None and existing.state != "failed":
            return existing
        record = RunRecord(
            execution_ref=execution_ref, turn_ref=turn_ref,
            session_id=session_id, idempotency_key=idempotency_key,
            state="running",
        )
        self._by_turn[turn_ref] = record
        self._by_key[idempotency_key] = record
        return record

    def update(self, execution_ref: str, state: str, reason: str | None = None) -> None:
        for record in list(self._by_turn.values()):
            if record.execution_ref == execution_ref:
                record.state = state
                record.reason = reason

    def get_by_turn(self, turn_ref: str) -> RunRecord | None:
        return self._by_turn.get(turn_ref)

    def recover_stale(self, *, reason: str = "stale_started") -> list[RunRecord]:
        stale = [record for record in self._by_turn.values() if record.state == "running"]
        for record in stale:
            record.state = "failed"
            record.reason = reason
        return stale


class PgRunStore:
    """PostgreSQL agent_runs 投影（同步 psycopg，写作路径串行、无长事务）。"""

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
    def _record(row) -> RunRecord:
        return RunRecord(
            execution_ref=row[0], turn_ref=row[1], session_id=row[2],
            idempotency_key=row[3], state=row[4], reason=row[5],
            updated_ts=row[6].isoformat() if row[6] is not None else None,
        )

    def start(self, *, execution_ref: str, turn_ref: str, session_id: str | None,
              idempotency_key: str) -> RunRecord:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT execution_ref, turn_ref, session_id, idempotency_key,
                       state, reason, updated_at
                FROM agent_runs WHERE idempotency_key = %s
                """,
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                record = self._record(row)
                if record.state != "failed":
                    return record
                row = conn.execute(
                    """
                    UPDATE agent_runs
                    SET execution_ref = %s, session_id = %s, state = 'running',
                        reason = NULL, updated_at = now()
                    WHERE idempotency_key = %s
                    RETURNING execution_ref, turn_ref, session_id, idempotency_key,
                              state, reason, updated_at
                    """,
                    (execution_ref, session_id, idempotency_key),
                ).fetchone()
                return self._record(row)
            row = conn.execute(
                """
                INSERT INTO agent_runs(
                    execution_ref, turn_ref, session_id, idempotency_key, state
                ) VALUES (%s, %s, %s, %s, 'running')
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING execution_ref, turn_ref, session_id, idempotency_key,
                          state, reason, updated_at
                """,
                (execution_ref, turn_ref, session_id, idempotency_key),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    """
                    SELECT execution_ref, turn_ref, session_id, idempotency_key,
                           state, reason, updated_at
                    FROM agent_runs WHERE idempotency_key = %s
                    """,
                    (idempotency_key,),
                ).fetchone()
            return self._record(row)

    def update(self, execution_ref: str, state: str, reason: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE agent_runs SET state = %s, reason = %s, updated_at = now()
                WHERE execution_ref = %s
                """,
                (state, reason, execution_ref),
            )

    def get_by_turn(self, turn_ref: str) -> RunRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT execution_ref, turn_ref, session_id, idempotency_key,
                       state, reason, updated_at
                FROM agent_runs WHERE turn_ref = %s
                """,
                (turn_ref,),
            ).fetchone()
        return self._record(row) if row is not None else None

    def recover_stale(self, *, reason: str = "stale_started") -> list[RunRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                UPDATE agent_runs SET state = 'failed', reason = %s, updated_at = now()
                WHERE state = 'running'
                RETURNING execution_ref, turn_ref, session_id, idempotency_key,
                          state, reason, updated_at
                """,
                (reason,),
            ).fetchall()
        return [self._record(row) for row in rows]


def run_store_from_env():
    """装配缝：配置了 PostgreSQL 事件存储时返回 PgRunStore，否则 None（只用事件派生视图）。"""
    from src.storage.pg_event_store import postgres_config

    config = postgres_config()
    if config is None:
        return None
    dsn, schema = config
    return PgRunStore(dsn, schema=schema)
