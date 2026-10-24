import pytest

from ingest import db, entities

REGISTRY = [
    {
        "slug": "jane-doe",
        "name": "Jane Doe",
        "kind": "person",
        "emails": ["jane@acme.com", "Jane.Doe@gmail.com"],
        "phones": ["+44 7700 900123"],
        "wa_names": ["Jane D"],
    },
    {"slug": "acme-corp", "name": "Acme Corp", "kind": "org", "tier": "investor"},
]


@pytest.fixture()
def conn(tmp_path):
    conn = db.connect(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO entities (slug, name, kind, tier) VALUES ('jane-doe', 'Jane Doe', 'person', NULL)"
    )
    eid = conn.execute("SELECT id FROM entities WHERE slug='jane-doe'").fetchone()["id"]
    for kind, value in [
        ("email", "jane@acme.com"),
        ("email", "jane.doe@gmail.com"),
        ("phone", "447700900123"),
        ("wa_name", "Jane D"),
    ]:
        conn.execute(
            "INSERT INTO entity_identifiers (entity_id, kind, value) VALUES (?, ?, ?)",
            (eid, kind, value),
        )
    conn.commit()
    return conn


def test_resolve_email_from_display_format(conn):
    assert entities.resolve(conn, "email", "Jane Doe <jane@acme.com>") is not None


def test_resolve_email_case_insensitive(conn):
    assert entities.resolve(conn, "email", "JANE@ACME.COM") is not None


def test_resolve_phone_suffix_match(conn):
    # registry holds digits '447700900123'; local format '07700 900123' matches
    # on the last-10-digit suffix.
    assert entities.resolve(conn, "phone", "07700 900123") is not None
    assert entities.resolve(conn, "phone", "+44 7700 900123") is not None


def test_resolve_wa_name_case_insensitive(conn):
    assert entities.resolve(conn, "wa_name", "jane d") is not None


def test_resolve_unknown_returns_none(conn):
    assert entities.resolve(conn, "email", "nobody@example.com") is None
    assert entities.resolve(conn, "wa_name", "Unknown Person") is None
    assert entities.resolve(conn, "phone", "+1 555 000 0000") is None


def test_resolve_email_or_phone_prefers_phone(conn):
    assert entities.resolve_email_or_phone(conn, "+44 7700 900123") is not None
    assert entities.resolve_email_or_phone(conn, "Jane D") is not None
    assert entities.resolve_email_or_phone(conn, "Stranger") is None


def test_message_roundtrip_and_search(conn):
    db.upsert_thread(conn, "whatsapp:c", "whatsapp", "c",
                     "2024-10-05T14:32:00", "2024-10-05T14:32:00")
    assert db.upsert_message(
        conn,
        message_id="wa:1",
        thread_id="whatsapp:c",
        source="whatsapp",
        ts="2024-10-05T14:32:00",
        sender="Jane D",
        sender_entity_id=None,
        is_user=False,
        is_system=False,
        recipients=None,
        subject=None,
        body="the term sheet looks good",
        chat_name="c",
    )
    # duplicate is ignored
    assert not db.upsert_message(
        conn,
        message_id="wa:1",
        thread_id="whatsapp:c",
        source="whatsapp",
        ts="2024-10-05T14:32:00",
        sender="Jane D",
        sender_entity_id=None,
        is_user=False,
        is_system=False,
        recipients=None,
        subject=None,
        body="the term sheet looks good",
        chat_name="c",
    )
    hits = db.search(conn, '"term sheet"')
    assert len(hits) == 1 and hits[0]["id"] == "wa:1"
