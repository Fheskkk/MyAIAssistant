-- 后台任务读模型（事件 background_task 仍为权威事实）。
-- delivery_state 独立于任务状态：pending → delivering → delivered/suppressed，
-- 主对话层据此保证结果/失败/取消只交付一次（Kernel 另以 message.task_ref 去重）。

CREATE TABLE IF NOT EXISTS background_tasks (
    task_id TEXT PRIMARY KEY,
    session_id TEXT,
    title TEXT NOT NULL,
    instruction TEXT NOT NULL,
    state TEXT NOT NULL,
    progress TEXT NOT NULL DEFAULT '',
    result_ref TEXT,
    result TEXT,
    delivery_state TEXT NOT NULL DEFAULT 'pending',
    idempotency_key TEXT UNIQUE,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    task_card JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS background_tasks_state_idx ON background_tasks(state);
CREATE INDEX IF NOT EXISTS background_tasks_session_idx
    ON background_tasks(session_id, created_at);
-- 交付幂等唯一键：同一任务最多一条 delivered 事实。
CREATE UNIQUE INDEX IF NOT EXISTS background_tasks_delivery_once_idx
    ON background_tasks(task_id) WHERE delivery_state = 'delivered';
