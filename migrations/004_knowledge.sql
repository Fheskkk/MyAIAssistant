CREATE TABLE IF NOT EXISTS knowledge_documents (
    doc_id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    content_type TEXT,
    ext TEXT NOT NULL,
    size BIGINT NOT NULL,
    sha256 TEXT NOT NULL,
    asset_id TEXT,
    status TEXT NOT NULL,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    library_id TEXT NOT NULL DEFAULT 'default',
    scope TEXT NOT NULL DEFAULT 'permanent',
    session_id TEXT,
    mode TEXT NOT NULL DEFAULT 'document'
);

CREATE INDEX IF NOT EXISTS knowledge_documents_created_at
    ON knowledge_documents(created_at DESC);
CREATE INDEX IF NOT EXISTS knowledge_documents_library
    ON knowledge_documents(library_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_documents_library_sha
    ON knowledge_documents(library_id, sha256)
    WHERE library_id <> 'diary';
CREATE INDEX IF NOT EXISTS knowledge_documents_scope
    ON knowledge_documents(scope, session_id);
CREATE INDEX IF NOT EXISTS knowledge_documents_mode
    ON knowledge_documents(mode);

CREATE TABLE IF NOT EXISTS knowledge_document_versions (
    doc_id TEXT NOT NULL REFERENCES knowledge_documents(doc_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    text TEXT NOT NULL,
    chunk_count INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (doc_id, version)
);

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    text TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    chunk_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (doc_id, version, seq),
    FOREIGN KEY (doc_id, version)
        REFERENCES knowledge_document_versions(doc_id, version) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS knowledge_chunks_doc_version
    ON knowledge_chunks(doc_id, version, seq);
CREATE INDEX IF NOT EXISTS knowledge_chunks_chunk_id
    ON knowledge_chunks(chunk_id)
    WHERE chunk_id <> '';
