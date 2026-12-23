-- Tabel riwayat percakapan persisten per session_id
CREATE TABLE IF NOT EXISTS chat_messages (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('human', 'ai')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Composite index agar pengambilan riwayat per session_id tetap cepat dan terurut
CREATE INDEX IF NOT EXISTS ix_chat_messages_session_id
    ON chat_messages (session_id, id);
