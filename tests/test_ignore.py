import pytest
import yaml

from ingest import db, entities


@pytest.fixture()
def ignored_file(tmp_path):
    path = tmp_path / "_ignored.yaml"
    path.write_text(yaml.safe_dump({
        "ignored": {
            "emails": ["newsletter@spamcorp.com"],
            "domains": ["mail.anthropic.com", "gov.sg"],
            "wa_names": ["Spammy Broadcast"],
            "phones": ["+44 7700 000111"],
        }
    }))
    return path


def test_exact_email(ignored_file):
    ig = entities.load_ignored(ignored_file)
    assert entities.is_ignored(None, "gmail", "News <newsletter@spamcorp.com>", ig)
    assert not entities.is_ignored(None, "gmail", "jane@acme.com", ig)


def test_domain_suffix_matching(ignored_file):
    ig = entities.load_ignored(ignored_file)
    assert entities.is_ignored(None, "gmail", "no-reply-x@mail.anthropic.com", ig)
    assert entities.is_ignored(None, "gmail", "x@deep.mail.anthropic.com", ig)
    assert entities.is_ignored(None, "gmail", "a@iras.gov.sg", ig)
    # partial suffix without boundary must NOT match
    assert not entities.is_ignored(None, "gmail", "a@notgov.sg", ig)
    assert not entities.is_ignored(None, "gmail", "a@anthropic.com.evil.com", ig)


def test_whatsapp_name_and_phone(ignored_file):
    ig = entities.load_ignored(ignored_file)
    assert entities.is_ignored(None, "whatsapp", "Spammy Broadcast", ig)
    assert entities.is_ignored(None, "whatsapp", "+44 7700 000111", ig)
    assert not entities.is_ignored(None, "whatsapp", "Jane D", ig)


def test_purge_removes_matching_rows(tmp_path, ignored_file, monkeypatch):
    monkeypatch.setattr(entities, "IGNORED_PATH", ignored_file)
    conn = db.connect(tmp_path / "t.sqlite")
    db.record_unmatched(conn, "gmail", "a@iras.gov.sg")
    db.record_unmatched(conn, "gmail", "jane@acme.com")
    db.record_unmatched(conn, "whatsapp", "Spammy Broadcast")
    assert entities.purge_ignored(conn) == 2
    remaining = [r["sender"] for r in entities.unresolved_senders(conn)]
    assert remaining == ["jane@acme.com"]


def test_add_ignored_classifies(tmp_path):
    path = tmp_path / "_ignored.yaml"
    added, rejected = entities.add_ignored(
        ["jane@acme.com", "substack.com", "+44 7700 900123", "Some Name",
         "gmail.com"], path
    )
    assert rejected == ["gmail.com"]  # freemail domains refused
    data = yaml.safe_load(path.read_text())["ignored"]
    assert "jane@acme.com" in data["emails"]
    assert "substack.com" in data["domains"]
    assert "+44 7700 900123" in data["phones"]
    assert "Some Name" in data["wa_names"]
    # no duplicates on re-add
    entities.add_ignored(["jane@acme.com"], path)
    data = yaml.safe_load(path.read_text())["ignored"]
    assert data["emails"].count("jane@acme.com") == 1
