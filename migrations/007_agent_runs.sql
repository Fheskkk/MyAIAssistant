CREATE TABLE IF NOT EXISTS agent_runs (
    execution_ref TEXT PRIMARY KEY,
    turn_ref TEXT UNIQUE NOT NULL,
    session_id TEXT,
    idempotency_key TEXT UNIQUE NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS agent_runs_state_idx ON agent_runs(state);
CREATE INDEX IF NOT EXISTS agent_runs_session_idx ON agent_runs(session_id, updated_at);
