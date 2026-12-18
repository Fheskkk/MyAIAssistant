CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS vector_spaces (
    space_id TEXT PRIMARY KEY,
    provider TEXT,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    metric TEXT NOT NULL DEFAULT 'cosine',
    normalization TEXT NOT NULL DEFAULT 'none',
    preprocess_version TEXT NOT NULL DEFAULT 'v1',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    archived_at TIMESTAMPTZ,
    domain TEXT NOT NULL DEFAULT 'knowledge'
);

CREATE INDEX IF NOT EXISTS vector_spaces_domain_status
    ON vector_spaces(domain, status, created_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_chunk_vectors (
    space_id TEXT NOT NULL REFERENCES vector_spaces(space_id),
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    chunk_key TEXT NOT NULL,
    text TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    embedding vector NOT NULL,
    PRIMARY KEY (space_id, chunk_key)
);

CREATE INDEX IF NOT EXISTS knowledge_chunk_vectors_doc
    ON knowledge_chunk_vectors(space_id, doc_id);
