-- The store of version 1.1.0, as it made it.
CREATE TABLE messages (
        gmail_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, rfc_id TEXT NOT NULL DEFAULT '',
        sender TEXT NOT NULL DEFAULT '', state TEXT NOT NULL CHECK (state IN ('new', 'running', 'ready', 'sending', 'ignored', 'stale', 'sent', 'mismatch', 'uncertain')),
        reason TEXT NOT NULL DEFAULT '', runs INTEGER NOT NULL DEFAULT 0, sends INTEGER NOT NULL DEFAULT 0,
        reply_id TEXT NOT NULL DEFAULT '', raw BLOB, sent_id TEXT NOT NULL DEFAULT '',
        received_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, sent_at INTEGER);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE private (conversation TEXT PRIMARY KEY);
PRAGMA user_version = 1;
PRAGMA journal_mode = WAL;
