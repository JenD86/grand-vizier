from datetime import datetime, timezone

import pytest

from ingest import db, triage

NOW = datetime(2026, 10, 29, tzinfo=timezone.utc)


def _msg(conn, mid, tid, sender, is_user=False, ts="2026-10-01T00:00:00+00:00",
         recipients=None):
    db.upsert_message(
        conn, message_id=mid, thread_id=tid, source="gmail", ts=ts,
        sender=sender, sender_entity_id=None, is_user=is_user, is_system=False,
        recipients=recipients, subject=None, body="x",
    )


@pytest.fixture()
def conn(tmp_path):
    conn = db.connect(tmp_path / "t.sqlite")
    for tid in ("t1", "t2", "t3", "t4", "t5"):
        db.upsert_thread(conn, f"gmail:{tid}", "gmail", tid, "2026-10-01", "2026-10-01")

    # stale noise: old mail, never replied → ignore
    _msg(conn, "m1", "gmail:t1", "News <news@spamcorp.com>")
    # fresh unreplied: wrote yesterday, could still be answered → keep
    _msg(conn, "m2", "gmail:t2", "Jane <jane@acme.com>",
         ts="2026-10-28T00:00:00+00:00")
    # stale BUT user replied in the thread → keep
    _msg(conn, "m3", "gmail:t3", "Bob <bob@corp.io>")
    _msg(conn, "m4", "gmail:t3", "me@me.com", is_user=True)
    # penpal: user emailed them directly → keep even though stale
    _msg(conn, "m5", "gmail:t4", "me@me.com", is_user=True,
         recipients=["pen@pal.org"])
    # stale, never replied, read-status irrelevant → ignore
    _msg(conn, "m6", "gmail:t5", "Old <old@corp.com>")

    for s in ("news@spamcorp.com", "jane@acme.com", "bob@corp.io",
              "pen@pal.org", "old@corp.com"):
        db.record_unmatched(conn, "gmail", s)
    db.record_unmatched(conn, "calendar", "met@someone.com")
    conn.commit()
    return conn


def test_classification(conn):
    c = triage.classify_unmatched(conn, now=NOW)
    ignored = {r["sender"] for r in c["ignore"]}
    kept = {r["sender"] for r in c["keep"]}
    assert ignored == {"news@spamcorp.com", "old@corp.com"}
    assert kept == {"jane@acme.com", "bob@corp.io", "pen@pal.org",
                    "met@someone.com"}


def test_rollup_domains():
    # automated-prefix bulk domain collapses; freemail + mixed domains don't
    entries, suggestions = triage._rollup_domains(
        ["noreply@bulknews.com", "newsletter@bulknews.com", "updates@bulknews.com",
         "a@spamcorp.com", "b@spamcorp.com", "x@gmail.com",
         "noreply@nus.edu.sg", "prof@nus.edu.sg", "dean@nus.edu.sg"])
    assert "bulknews.com" in entries
    assert "a@spamcorp.com" in entries and "spamcorp.com" not in entries
    assert "x@gmail.com" in entries and "gmail.com" not in entries
    # mixed human+automated domain → per-sender + suggestion, never domain entry
    assert "nus.edu.sg" not in entries
    assert "noreply@nus.edu.sg" in entries
    assert "nus.edu.sg" in suggestions
