"""Merge semantics: entities remap by slug across machines with divergent
autoincrement ids; messages dedupe by stable content ids; sync_state is
never touched."""

import pytest

from ingest import corpus_sync, db


def _populate(path, *, jane_id_hint):
    """Build a 'remote' store. jane's entity id will differ from local's."""
    conn = db.connect(path)
    if jane_id_hint != 1:
        conn.execute(
            "INSERT INTO entities (slug, name, kind) VALUES ('dummy', 'Dummy', 'person')"
        )
    conn.execute(
        "INSERT INTO entities (slug, name, kind) VALUES ('jane-doe', 'Jane Doe', 'person')"
    )
    jane = conn.execute(
        "SELECT id FROM entities WHERE slug='jane-doe'"
    ).fetchone()["id"]
    assert jane == jane_id_hint
    conn.execute(
        "INSERT INTO entity_identifiers (entity_id, kind, value) VALUES (?, 'wa_name', 'Jane D')",
        (jane,),
    )
    db.upsert_thread(conn, "whatsapp:J", "whatsapp", "J", "2026-10-20T09:00",
                     "2026-10-24T10:30")
    db.upsert_message(
        conn, message_id="wa:remote1", thread_id="whatsapp:J",
        source="whatsapp", ts="2026-10-24T10:30", sender="Jane D",
        sender_entity_id=jane, is_user=False, is_system=False,
        recipients=None, subject=None, body="remote says hi",
        chat_name="J",
    )
    db.link_message_entity(conn, "wa:remote1", jane, "sender")
    db.record_unmatched(conn, "whatsapp", "+44 7700 999999")
    conn.commit()
    return conn


def test_merge_remaps_entities_and_dedupes(tmp_path):
    remote = _populate(tmp_path / "remote.sqlite", jane_id_hint=2)
    remote.close()

    local = db.connect(tmp_path / "local.sqlite")
    conn = local
    conn.execute(
        "INSERT INTO entities (slug, name, kind) VALUES ('jane-doe', 'Jane Doe', 'person')"
    )
    local_jane = conn.execute(
        "SELECT id FROM entities WHERE slug='jane-doe'"
    ).fetchone()["id"]
    assert local_jane == 1  # remote has 2 — remap required
    # a local-only message that must survive the merge
    db.upsert_thread(conn, "whatsapp:L", "whatsapp", "L", "2026-10-01T00:00",
                     "2026-10-01T00:00")
    db.upsert_message(
        conn, message_id="wa:local1", thread_id="whatsapp:L",
        source="whatsapp", ts="2026-10-01T00:00", sender="Me",
        sender_entity_id=None, is_user=True, is_system=False,
        recipients=None, subject=None, body="local note",
        chat_name="L",
    )
    conn.commit()

    stats = corpus_sync.merge(tmp_path / "remote.sqlite", conn)

    assert stats["messages_new"] == 1  # remote msg merged; local untouched
    # 'dummy' is created locally (entities_new=1), but jane matched by slug —
    # no duplicate.
    assert stats["entities_new"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM entities WHERE slug='jane-doe'"
    ).fetchone()["c"] == 1

    # remote message re-pointed at the LOCAL jane id
    row = conn.execute(
        "SELECT sender_entity_id FROM messages WHERE id='wa:remote1'"
    ).fetchone()
    assert row["sender_entity_id"] == local_jane
    link = conn.execute(
        "SELECT entity_id FROM message_entities WHERE message_id='wa:remote1'"
    ).fetchone()
    assert link["entity_id"] == local_jane

    # local message intact
    assert conn.execute(
        "SELECT 1 FROM messages WHERE id='wa:local1'"
    ).fetchone()

    # identifier merged, pointing at local id
    ident = conn.execute(
        "SELECT entity_id FROM entity_identifiers WHERE kind='wa_name' AND value='Jane D'"
    ).fetchone()
    assert ident["entity_id"] == local_jane

    # unmatched carried over
    assert conn.execute(
        "SELECT 1 FROM unmatched_senders WHERE sender='+44 7700 999999'"
    ).fetchone()

    # sync_state not merged
    assert conn.execute("SELECT COUNT(*) c FROM sync_state").fetchone()["c"] == 0

    # FTS sees the merged message
    hits = db.search(conn, '"remote says hi"')
    assert len(hits) == 1


def test_merge_is_idempotent(tmp_path):
    remote = _populate(tmp_path / "remote.sqlite", jane_id_hint=2)
    remote.close()
    local = db.connect(tmp_path / "local.sqlite")
    corpus_sync.merge(tmp_path / "remote.sqlite", local)
    stats = corpus_sync.merge(tmp_path / "remote.sqlite", local)
    assert stats["messages_new"] == 0
    # and no duplicate FTS rows
    assert local.execute(
        "SELECT COUNT(*) c FROM messages_fts"
    ).fetchone()["c"] == 1
