CREATE TABLE IF NOT EXISTS vector_space_jobs (
    job_id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL REFERENCES vector_spaces(space_id),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'ready', 'failed')),
    processed INTEGER NOT NULL DEFAULT 0 CHECK (processed >= 0),
    total INTEGER NOT NULL DEFAULT 0 CHECK (total >= 0),
    batch_size INTEGER NOT NULL DEFAULT 64 CHECK (batch_size > 0),
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS vector_space_jobs_space_status
    ON vector_space_jobs(space_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS retrieval_settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
