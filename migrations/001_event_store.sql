CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id TEXT UNIQUE NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    ts_text TEXT NOT NULL,
    day DATE NOT NULL,
    version INTEGER NOT NULL,
    type TEXT NOT NULL,
    session_id TEXT,
    payload JSONB NOT NULL,
    content_hash TEXT UNIQUE NOT NULL,
    prev_hash TEXT REFERENCES events(content_hash)
);

CREATE TABLE IF NOT EXISTS event_outbox (
    event_id TEXT PRIMARY KEY REFERENCES events(event_id),
    seq BIGINT UNIQUE NOT NULL REFERENCES events(seq),
    delivered_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS projection_offsets (
    name TEXT PRIMARY KEY,
    seq BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    session_id TEXT PRIMARY KEY,
    last_ts TEXT NOT NULL,
    last_seq BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_messages (
    seq BIGINT PRIMARY KEY REFERENCES events(seq),
    event_id TEXT UNIQUE NOT NULL REFERENCES events(event_id),
    session_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    message JSONB NOT NULL
);

CREATE INDEX IF NOT EXISTS conversation_messages_session_seq
    ON conversation_messages(session_id, seq);

CREATE OR REPLACE FUNCTION reject_events_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'events_append_only';
END;
$$;

DROP TRIGGER IF EXISTS events_append_only ON events;
CREATE TRIGGER events_append_only
BEFORE UPDATE OR DELETE ON events
FOR EACH ROW EXECUTE FUNCTION reject_events_mutation();
