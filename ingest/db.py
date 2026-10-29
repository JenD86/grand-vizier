"""SQLite corpus store. Raw normalized records live here; dossiers in
relationships/ are the curated layer on top."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id          INTEGER PRIMARY KEY,
    slug        TEXT UNIQUE NOT NULL,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'person',
    org_slug    TEXT,
    tier        TEXT,
    dossier_path TEXT
);

CREATE TABLE IF NOT EXISTS entity_identifiers (
    id        INTEGER PRIMARY KEY,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    kind      TEXT NOT NULL,          -- email | phone | wa_name
    value     TEXT NOT NULL,
    UNIQUE(kind, value)
);

CREATE TABLE IF NOT EXISTS threads (
    id              TEXT PRIMARY KEY,   -- '<source>:<external id or chat name>'
    source          TEXT NOT NULL,      -- gmail | whatsapp
    subject         TEXT,
    started_at      TEXT,
    last_message_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id               TEXT PRIMARY KEY,  -- '<source>:<stable unique key>'
    thread_id        TEXT REFERENCES threads(id),
    source           TEXT NOT NULL,
    ts               TEXT NOT NULL,     -- ISO 8601 UTC
    sender           TEXT,              -- raw sender string (NULL = system msg)
    sender_entity_id INTEGER REFERENCES entities(id),
    is_user          INTEGER NOT NULL DEFAULT 0,
    is_system        INTEGER NOT NULL DEFAULT 0,
    recipients       TEXT,              -- JSON list of raw recipient strings
    subject          TEXT,
    body             TEXT,
    chat_name        TEXT,              -- whatsapp chat this export came from
    labels           TEXT               -- JSON list (gmail labelIds); NULL on whatsapp
);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts);
CREATE INDEX IF NOT EXISTS idx_messages_sender_entity ON messages(sender_entity_id);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED, subject, sender, body
);

-- Prose documents (repo markdown: articles, READMEs, docs) — same corpus,
-- indexed for unified search alongside messages.
CREATE TABLE IF NOT EXISTS documents (
    id          TEXT PRIMARY KEY,   -- 'repo:<name>:<relpath>'
    source      TEXT NOT NULL,      -- 'repo'
    repo        TEXT,
    path        TEXT,
    title       TEXT,
    sha         TEXT,               -- content hash: skip unchanged files
    modified_ts TEXT,
    body        TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    document_id UNINDEXED, title, body
);

CREATE TABLE IF NOT EXISTS message_entities (
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    entity_id  INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,           -- sender | recipient | participant
    PRIMARY KEY (message_id, entity_id, role)
);

CREATE TABLE IF NOT EXISTS events (
    id          TEXT PRIMARY KEY,       -- gcal event id
    ts_start    TEXT,
    ts_end      TEXT,
    title       TEXT,
    location    TEXT,
    description TEXT,
    attendees   TEXT                    -- JSON [{email, name, entity_id, response}]
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(ts_start);

CREATE TABLE IF NOT EXISTS event_entities (
    event_id  TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    PRIMARY KEY (event_id, entity_id)
);

CREATE TABLE IF NOT EXISTS sync_state (
    source   TEXT PRIMARY KEY,
    cursor   TEXT,
    last_run TEXT
);

CREATE TABLE IF NOT EXISTS unmatched_senders (
    id         INTEGER PRIMARY KEY,
    source     TEXT NOT NULL,
    sender     TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    count      INTEGER NOT NULL DEFAULT 1,
    UNIQUE(source, sender)
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(path: Path | None = None) -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(path or config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    # Column migrations for databases created before a column existed.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    if "labels" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN labels TEXT")
        conn.commit()
    return conn


def get_cursor(conn: sqlite3.Connection, source: str) -> str | None:
    row = conn.execute(
        "SELECT cursor FROM sync_state WHERE source = ?", (source,)
    ).fetchone()
    return row["cursor"] if row else None


def set_cursor(conn: sqlite3.Connection, source: str, cursor: str | None) -> None:
    conn.execute(
        """INSERT INTO sync_state (source, cursor, last_run) VALUES (?, ?, ?)
           ON CONFLICT(source) DO UPDATE SET cursor = excluded.cursor,
                                           last_run = excluded.last_run""",
        (source, cursor, utcnow()),
    )
    conn.commit()


def upsert_thread(
    conn: sqlite3.Connection,
    thread_id: str,
    source: str,
    subject: str | None,
    started_at: str | None,
    last_message_at: str | None,
) -> None:
    conn.execute(
        """INSERT INTO threads (id, source, subject, started_at, last_message_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               last_message_at = MAX(COALESCE(threads.last_message_at, ''),
                                     COALESCE(excluded.last_message_at, '')),
               started_at = MIN(COALESCE(threads.started_at, excluded.started_at),
                                COALESCE(excluded.started_at, threads.started_at)),
               subject = COALESCE(threads.subject, excluded.subject)""",
        (thread_id, source, subject, started_at, last_message_at),
    )


def upsert_message(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    thread_id: str | None,
    source: str,
    ts: str,
    sender: str | None,
    sender_entity_id: int | None,
    is_user: bool,
    is_system: bool,
    recipients: list[str] | None,
    subject: str | None,
    body: str | None,
    chat_name: str | None = None,
    labels: list[str] | None = None,
) -> bool:
    """Insert a normalized message. Returns True if it was new.

    On conflict, refreshes sender_entity_id only — an existing message keeps
    its stored body/timestamps, but picks up an entity link once the registry
    learns who the sender is."""
    existed = conn.execute(
        "SELECT 1 FROM messages WHERE id = ?", (message_id,)
    ).fetchone() is not None
    conn.execute(
        """INSERT INTO messages
           (id, thread_id, source, ts, sender, sender_entity_id, is_user,
            is_system, recipients, subject, body, chat_name, labels)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               sender_entity_id = COALESCE(excluded.sender_entity_id,
                                           messages.sender_entity_id),
               is_user = excluded.is_user,
               labels = COALESCE(excluded.labels, messages.labels)""",
        (
            message_id,
            thread_id,
            source,
            ts,
            sender,
            sender_entity_id,
            int(is_user),
            int(is_system),
            json.dumps(recipients or []),
            subject,
            body,
            chat_name,
            json.dumps(labels) if labels is not None else None,
        ),
    )
    if existed:
        return False
    conn.execute(
        "INSERT INTO messages_fts (message_id, subject, sender, body) VALUES (?, ?, ?, ?)",
        (message_id, subject, sender, body),
    )
    return True


def link_message_entity(
    conn: sqlite3.Connection, message_id: str, entity_id: int, role: str
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO message_entities (message_id, entity_id, role) VALUES (?, ?, ?)",
        (message_id, entity_id, role),
    )


def record_unmatched(conn: sqlite3.Connection, source: str, sender: str) -> None:
    now = utcnow()
    conn.execute(
        """INSERT INTO unmatched_senders (source, sender, first_seen, last_seen, count)
           VALUES (?, ?, ?, ?, 1)
           ON CONFLICT(source, sender) DO UPDATE SET
               last_seen = excluded.last_seen, count = count + 1""",
        (source, sender, now, now),
    )


def upsert_document(
    conn: sqlite3.Connection,
    *,
    document_id: str,
    source: str = "repo",
    repo: str | None = None,
    path: str,
    title: str | None,
    sha: str,
    modified_ts: str,
    body: str,
) -> bool:
    """Insert/reindex a prose document. Returns True if it was new or changed.
    Skips unchanged files (same sha) without touching the FTS index."""
    row = conn.execute(
        "SELECT sha FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    if row and row["sha"] == sha:
        return False
    conn.execute(
        """INSERT INTO documents (id, source, repo, path, title, sha,
                                  modified_ts, body)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               title = excluded.title, sha = excluded.sha,
               modified_ts = excluded.modified_ts, body = excluded.body""",
        (document_id, source, repo, path, title, sha, modified_ts, body),
    )
    conn.execute("DELETE FROM documents_fts WHERE document_id = ?", (document_id,))
    conn.execute(
        "INSERT INTO documents_fts (document_id, title, body) VALUES (?, ?, ?)",
        (document_id, title, body),
    )
    return True


def prune_documents(conn: sqlite3.Connection, keep_ids: set[str], **scope) -> int:
    """Delete indexed documents matching <scope> (e.g. source='repo',
    repo=name) that are no longer present."""
    where = " AND ".join(f"{k} = ?" for k in scope)
    rows = conn.execute(
        f"SELECT id FROM documents WHERE {where}", tuple(scope.values())
    ).fetchall()
    stale = [r["id"] for r in rows if r["id"] not in keep_ids]
    for did in stale:
        conn.execute("DELETE FROM documents WHERE id = ?", (did,))
        conn.execute("DELETE FROM documents_fts WHERE document_id = ?", (did,))
    return len(stale)


def search(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[sqlite3.Row]:
    """Full-text search over message bodies/subjects and indexed documents."""
    return conn.execute(
        """SELECT * FROM (
             SELECT m.id, m.ts, m.source, m.sender, m.subject, m.thread_id,
                    snippet(messages_fts, 3, '>>>', '<<<', '…', 40) AS snippet
             FROM messages_fts f
             JOIN messages m ON m.id = f.message_id
             WHERE messages_fts MATCH :q
             UNION ALL
             SELECT d.id, d.modified_ts,
                    d.source || CASE WHEN d.repo IS NOT NULL
                                     THEN ':' || d.repo ELSE '' END,
                    d.path, d.title, d.path,
                    snippet(documents_fts, 2, '>>>', '<<<', '…', 40)
             FROM documents_fts f
             JOIN documents d ON d.id = f.document_id
             WHERE documents_fts MATCH :q
           )
           ORDER BY ts DESC LIMIT :limit""",
        {"q": query, "limit": limit},
    ).fetchall()
