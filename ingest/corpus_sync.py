"""Corpus sync between machines.

Git carries the curated layer (registry, dossiers, skills); this carries the
SQLite corpus. Run on the *reader* machine against the *writer* machine:

    vizier pull-corpus desktop.local

The remote store is snapshotted via `sqlite3 .backup` (safe while the writer
is live), copied over SSH, then merged — not replaced — so local-only
records (e.g. manual WhatsApp imports done on this machine) survive.

Merge semantics:
- entities are remapped by slug: remote entity_id → local entity_id, since
  ids are machine-local autoincrements.
- messages/threads/events merge by their stable content ids — idempotent.
- unmatched_senders merges by (source, sender), keeping the max count.
- FTS is backfilled only for genuinely new messages.
- sync_state is NEVER merged — sync cursors are per-machine.

Config (config.yaml):

    collector:
      host: my-other-pc.local   # ssh target
      repo: ~/Grand_Vizier      # repo path on the remote machine
"""

import json
import shlex
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from . import config, db

_BACKUP_NAME = "gv-corpus-backup.sqlite"


def snapshot_remote(host: str, repo: str) -> Path:
    """Run .backup on the remote store and copy it locally. Returns local path."""
    remote_db = f"{repo}/data/store.sqlite"
    remote_backup = f"/tmp/{_BACKUP_NAME}"
    # Plain python3 — no venv needed; sqlite3 is stdlib.
    cmd = (
        "import sqlite3;"
        f"sqlite3.connect({remote_db!r}).backup("
        f"sqlite3.connect({remote_backup!r}))"
    )
    subprocess.run(
        ["ssh", host, "python3", "-c", cmd],
        check=True, capture_output=True, text=True,
    )
    local = Path(tempfile.mkstemp(prefix="gv-pull-", suffix=".sqlite")[1])
    subprocess.run(
        ["scp", "-q", f"{host}:{remote_backup}", str(local)],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(["ssh", host, "rm", "-f", remote_backup], check=False,
                   capture_output=True)
    return local


def _entity_map(
    src: sqlite3.Connection, conn: sqlite3.Connection
) -> tuple[dict[int, int], int]:
    """remote entity_id -> local entity_id, creating local rows by slug.
    Returns (map, count of newly-created local entities)."""
    emap: dict[int, int] = {}
    created = 0
    for r in src.execute(
        "SELECT id, slug, name, kind, org_slug, tier FROM entities"
    ):
        local = conn.execute(
            "SELECT id FROM entities WHERE slug = ?", (r["slug"],)
        ).fetchone()
        if local:
            emap[r["id"]] = local["id"]
            continue
        cur = conn.execute(
            """INSERT INTO entities (slug, name, kind, org_slug, tier, dossier_path)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (r["slug"], r["name"], r["kind"], r["org_slug"], r["tier"],
             str(config.RELATIONSHIPS_DIR / f"{r['slug']}.md")),
        )
        emap[r["id"]] = cur.lastrowid
        created += 1
    return emap, created


def merge(src_path: Path, conn: sqlite3.Connection) -> dict:
    """Merge a remote store snapshot into the local store. Returns counts."""
    src = sqlite3.connect(src_path)
    src.row_factory = sqlite3.Row
    stats: dict[str, int] = {}

    emap, stats["entities_new"] = _entity_map(src, conn)

    n = 0
    for r in src.execute("SELECT entity_id, kind, value FROM entity_identifiers"):
        cur = conn.execute(
            "INSERT OR IGNORE INTO entity_identifiers (entity_id, kind, value) VALUES (?, ?, ?)",
            (emap[r["entity_id"]], r["kind"], r["value"]),
        )
        n += cur.rowcount
    stats["identifiers_new"] = n

    n = 0
    for r in src.execute("SELECT * FROM threads"):
        before = conn.execute("SELECT 1 FROM threads WHERE id = ?", (r["id"],)).fetchone()
        db.upsert_thread(conn, r["id"], r["source"], r["subject"],
                         r["started_at"], r["last_message_at"])
        n += 0 if before else 1
    stats["threads_new"] = n

    n = 0
    for r in src.execute("SELECT * FROM messages"):
        new = db.upsert_message(
            conn,
            message_id=r["id"],
            thread_id=r["thread_id"],
            source=r["source"],
            ts=r["ts"],
            sender=r["sender"],
            sender_entity_id=emap.get(r["sender_entity_id"]),
            is_user=bool(r["is_user"]),
            is_system=bool(r["is_system"]),
            recipients=json.loads(r["recipients"] or "[]"),
            subject=r["subject"],
            body=r["body"],
            chat_name=r["chat_name"],
        )
        n += int(new)
    stats["messages_new"] = n

    n = 0
    for r in src.execute("SELECT * FROM message_entities"):
        eid = emap.get(r["entity_id"])
        if eid is None:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO message_entities (message_id, entity_id, role) VALUES (?, ?, ?)",
            (r["message_id"], eid, r["role"]),
        )
        n += cur.rowcount
    stats["message_links_new"] = n

    n = 0
    for r in src.execute("SELECT * FROM events"):
        cur = conn.execute(
            """INSERT INTO events (id, ts_start, ts_end, title, location, description, attendees)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   ts_start = excluded.ts_start, ts_end = excluded.ts_end,
                   title = excluded.title, location = excluded.location,
                   description = excluded.description, attendees = excluded.attendees""",
            (r["id"], r["ts_start"], r["ts_end"], r["title"],
             r["location"], r["description"], r["attendees"]),
        )
        n += cur.rowcount
        for er in src.execute(
            "SELECT entity_id FROM event_entities WHERE event_id = ?", (r["id"],)
        ):
            eid = emap.get(er["entity_id"])
            if eid is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO event_entities (event_id, entity_id) VALUES (?, ?)",
                    (r["id"], eid),
                )
    stats["events_upserted"] = n

    n = 0
    for r in src.execute("SELECT * FROM unmatched_senders"):
        cur = conn.execute(
            """INSERT INTO unmatched_senders (source, sender, first_seen, last_seen, count)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(source, sender) DO UPDATE SET
                   first_seen = MIN(unmatched_senders.first_seen, excluded.first_seen),
                   last_seen = MAX(unmatched_senders.last_seen, excluded.last_seen),
                   count = MAX(unmatched_senders.count, excluded.count)""",
            (r["source"], r["sender"], r["first_seen"], r["last_seen"], r["count"]),
        )
        n += cur.rowcount
    stats["unmatched_upserted"] = n

    conn.commit()
    src.close()
    return stats


def pull(host: str | None = None, repo: str | None = None) -> dict:
    cfg = config.load_config().get("collector") or {}
    host = host or cfg.get("host")
    repo = repo or cfg.get("repo") or "~/Grand_Vizier"
    if not host:
        raise ValueError("no collector host — pass --host or set collector.host in config.yaml")
    snapshot = snapshot_remote(host, repo)
    try:
        conn = db.connect()
        stats = merge(snapshot, conn)
        conn.close()
    finally:
        snapshot.unlink(missing_ok=True)
    return stats
