import json

import pytest

from ingest import db, triage


def _msg(conn, mid, tid, sender, is_user=False, labels=None, recipients=None):
    db.upsert_message(
        conn, message_id=mid, thread_id=tid, source="gmail", ts="2026-10-01T00:00",
        sender=sender, sender_entity_id=None, is_user=is_user, is_system=False,
        recipients=recipients, subject=None, body="x", labels=labels,
    )


@pytest.fixture()
def conn(tmp_path):
    conn = db.connect(tmp_path / "t.sqlite")
    for tid in ("t1", "t2", "t3", "t4"):
        db.upsert_thread(conn, f"gmail:{tid}", "gmail", tid, "2026-10-01", "2026-10-01")

    # noise-bot: sent mail, all unread, no reply → ignore
    _msg(conn, "m1", "gmail:t1", "News <news@spamcorp.com>", labels=["UNREAD"])
    # friend: sent mail, user read it → keep
    _msg(conn, "m2", "gmail:t2", "Jane <jane@acme.com>", labels=["INBOX"])
    # colleague: sent mail unread BUT user replied in the thread → keep
    _msg(conn, "m3", "gmail:t3", "Bob <bob@corp.io>", labels=["UNREAD"])
    _msg(conn, "m4", "gmail:t3", "me@me.com", is_user=True, labels=["SENT"])
    # penpal: user emailed them directly (never posted themselves) → keep
    _msg(conn, "m5", "gmail:t4", "me@me.com", is_user=True, labels=["SENT"],
         recipients=["pen@pal.org"])
    # mystery: labels never stored → unknown, not ignored
    _msg(conn, "m6", "gmail:t1", "Old <old@corp.com>", labels=None)

    for s in ("news@spamcorp.com", "jane@acme.com", "bob@corp.io",
              "pen@pal.org", "old@corp.com"):
        db.record_unmatched(conn, "gmail", s)
    db.record_unmatched(conn, "calendar", "met@someone.com")
    conn.commit()
    return conn


def test_classification(conn):
    c = triage.classify_unmatched(conn)
    ignored = {r["sender"] for r in c["ignore"]}
    kept = {r["sender"] for r in c["keep"]}
    unknown = {r["sender"] for r in c["unknown"]}
    assert ignored == {"news@spamcorp.com"}
    assert kept == {"jane@acme.com", "bob@corp.io", "pen@pal.org", "met@someone.com"}
    assert unknown == {"old@corp.com"}


def test_rollup_domains():
    out = triage._rollup_domains(["a@spamcorp.com", "b@spamcorp.com", "x@gmail.com"])
    assert "spamcorp.com" in out
    assert "x@gmail.com" in out and "gmail.com" not in out
