"""Entity registry: load relationships/_registry.yaml into SQLite and resolve
senders/recipients across channels to canonical entities.

Resolution is deterministic only — exact identifier match (emails and WhatsApp
names case-insensitively, phones on digit-suffix). Anything unresolved gets
logged to unmatched_senders for the user to map; we never guess.
"""

import json
import re
import sqlite3
from email.utils import parseaddr
from pathlib import Path

import yaml

from . import config, db

IGNORED_PATH = config.RELATIONSHIPS_DIR / "_ignored.yaml"


def normalize_email(raw: str) -> str:
    """Extract and normalize the address part of 'Name <a@b.c>' or 'a@b.c'."""
    return parseaddr(raw)[1].strip().lower()


def normalize_phone(raw: str) -> str:
    """Digits only — '+1 (555) 123-4567' -> '15551234567'."""
    return re.sub(r"\D", "", raw)


def load_registry(path: Path | None = None) -> list[dict]:
    path = path or config.REGISTRY_PATH
    if not path.exists():
        return []
    with open(path) as f:
        return (yaml.safe_load(f) or {}).get("entities") or []


def sync_registry(conn: sqlite3.Connection, path: Path | None = None) -> int:
    """Upsert registry entries into entities + entity_identifiers."""
    n = 0
    for e in load_registry(path):
        slug = e["slug"]
        dossier = config.RELATIONSHIPS_DIR / f"{slug}.md"
        conn.execute(
            """INSERT INTO entities (slug, name, kind, org_slug, tier, dossier_path)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(slug) DO UPDATE SET
                   name = excluded.name, kind = excluded.kind,
                   org_slug = excluded.org_slug, tier = excluded.tier,
                   dossier_path = excluded.dossier_path""",
            (slug, e["name"], e.get("kind", "person"),
             e.get("org"), e.get("tier"), str(dossier)),
        )
        entity_id = conn.execute(
            "SELECT id FROM entities WHERE slug = ?", (slug,)
        ).fetchone()["id"]
        for kind, values in (
            ("email", e.get("emails") or []),
            ("phone", [normalize_phone(p) for p in e.get("phones") or []]),
            ("wa_name", e.get("wa_names") or []),
        ):
            for v in values:
                v = v.strip().lower() if kind == "email" else str(v).strip()
                if not v:
                    continue
                conn.execute(
                    """INSERT INTO entity_identifiers (entity_id, kind, value)
                       VALUES (?, ?, ?)
                       ON CONFLICT(kind, value) DO UPDATE SET
                           entity_id = excluded.entity_id""",
                    (entity_id, kind, v),
                )
        n += 1
    conn.commit()
    return n


def resolve(conn: sqlite3.Connection, kind: str, raw: str) -> int | None:
    """Resolve a raw identifier to an entity id, or None if unknown.

    kind: 'email' | 'phone' | 'wa_name'
    """
    if kind == "email":
        value = normalize_email(raw)
    elif kind == "phone":
        digits = normalize_phone(raw)
        if not digits:
            return None
        # Match on the last 10 digits to be forgiving about country-code format.
        suffix = digits[-10:]
        row = conn.execute(
            """SELECT entity_id FROM entity_identifiers
               WHERE kind = 'phone' AND (value = ? OR substr(value, -10) = ?)""",
            (digits, suffix),
        ).fetchone()
        return row["entity_id"] if row else None
    else:  # wa_name — exact match on display name (case-insensitive)
        value = raw.strip()
        row = conn.execute(
            "SELECT entity_id FROM entity_identifiers WHERE kind = 'wa_name' AND value = ? COLLATE NOCASE",
            (value,),
        ).fetchone()
        return row["entity_id"] if row else None
    if not value:
        return None
    row = conn.execute(
        "SELECT entity_id FROM entity_identifiers WHERE kind = ? AND value = ?",
        (kind, value),
    ).fetchone()
    return row["entity_id"] if row else None


def resolve_email_or_phone(conn: sqlite3.Connection, raw: str) -> int | None:
    """WhatsApp group exports sometimes use raw phone numbers as sender names."""
    if re.search(r"\d{7,}", normalize_phone(raw)):
        hit = resolve(conn, "phone", raw)
        if hit is not None:
            return hit
    return resolve(conn, "wa_name", raw)


def entity_name(conn: sqlite3.Connection, entity_id: int | None) -> str | None:
    if entity_id is None:
        return None
    row = conn.execute("SELECT name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    return row["name"] if row else None


def all_entities(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM entities ORDER BY name"
    ).fetchall()


def unresolved_senders(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT source, sender, count, last_seen FROM unmatched_senders
           ORDER BY count DESC, last_seen DESC"""
    ).fetchall()


# ------------------------------------------------------------------- ignore

def load_ignored(path: Path | None = None) -> dict:
    """Load the ignore list: senders that are known noise — newsletters,
    notifications, receipts — that should never reach the unmatched queue.

        ignored:
          emails:   [no-reply@glueup.com]
          domains:  [mail.anthropic.com]   # matches *@domain and *@*.domain
          wa_names: [Some Broadcast]
          phones:   ["+15550001111"]
    """
    path = path or IGNORED_PATH
    if not path.exists():
        return {"emails": set(), "domains": set(), "wa_names": set(), "phones": set()}
    data = (yaml.safe_load(path.read_text()) or {}).get("ignored") or {}
    return {
        "emails": {normalize_email(e) for e in data.get("emails") or []},
        "domains": {str(d).strip().lower() for d in data.get("domains") or []},
        "wa_names": {str(n).strip() for n in data.get("wa_names") or []},
        "phones": {normalize_phone(p) for p in data.get("phones") or []},
    }


def _domain_matches(email: str, domains: set) -> bool:
    if "@" not in email:
        return False
    host = email.rsplit("@", 1)[1]
    return any(host == d or host.endswith("." + d) for d in domains)


def is_ignored(conn: sqlite3.Connection | None, source: str, raw: str,
               ignored: dict | None = None) -> bool:
    """True if this sender is on the ignore list for its channel."""
    ignored = ignored or load_ignored()
    if not raw:
        return False
    if source in ("gmail", "calendar"):
        email = normalize_email(raw)
        return email in ignored["emails"] or _domain_matches(email, ignored["domains"])
    if source == "whatsapp":
        digits = normalize_phone(raw)
        if digits and digits in ignored["phones"]:
            return True
        return raw.strip() in ignored["wa_names"]
    return False


def purge_ignored(conn: sqlite3.Connection) -> int:
    """Delete unmatched_senders rows now covered by the ignore list."""
    ignored = load_ignored()
    removed = 0
    for r in conn.execute("SELECT id, source, sender FROM unmatched_senders").fetchall():
        if is_ignored(conn, r["source"], r["sender"], ignored):
            conn.execute("DELETE FROM unmatched_senders WHERE id = ?", (r["id"],))
            removed += 1
    conn.commit()
    return removed


def purge_user_senders(conn: sqlite3.Connection) -> int:
    """Drop unmatched rows that are actually the user — stale entries recorded
    before config.yaml listed their addresses."""
    user = config.user_identifiers()
    removed = 0
    for r in conn.execute("SELECT id, source, sender FROM unmatched_senders").fetchall():
        sender = r["sender"]
        if (normalize_email(sender) in user["emails"]
                or sender.strip() in user["wa_names"]):
            conn.execute("DELETE FROM unmatched_senders WHERE id = ?", (r["id"],))
            removed += 1
    conn.commit()
    return removed


def reattribute_messages(conn: sqlite3.Connection) -> dict:
    """Re-resolve senders + recipients on stored messages — repairs rows
    ingested before their entities existed in the registry."""
    stats = {"senders": 0, "recipients": 0}
    for m in conn.execute(
        "SELECT id, source, sender, recipients FROM messages WHERE sender IS NOT NULL"
    ).fetchall():
        if m["source"] == "gmail":
            eid = resolve(conn, "email", m["sender"])
            if eid is not None:
                conn.execute(
                    "UPDATE messages SET sender_entity_id = ? WHERE id = ?",
                    (eid, m["id"]),
                )
                db.link_message_entity(conn, m["id"], eid, "sender")
                stats["senders"] += 1
            for recip in json.loads(m["recipients"] or "[]"):
                rid = resolve(conn, "email", recip)
                if rid is not None:
                    db.link_message_entity(conn, m["id"], rid, "recipient")
                    stats["recipients"] += 1
        elif m["source"] == "whatsapp":
            eid = resolve_email_or_phone(conn, m["sender"])
            if eid is not None:
                conn.execute(
                    "UPDATE messages SET sender_entity_id = ? WHERE id = ?",
                    (eid, m["id"]),
                )
                db.link_message_entity(conn, m["id"], eid, "sender")
                stats["senders"] += 1
    conn.commit()
    return stats


def mark_user_messages(conn: sqlite3.Connection) -> int:
    """Set is_user=1 on stored messages sent from the user's identifiers —
    repairs rows ingested before config.yaml listed all their addresses."""
    user = config.user_identifiers()
    marked = 0
    for email in user["emails"]:
        cur = conn.execute(
            "UPDATE messages SET is_user = 1 WHERE is_user = 0 AND sender LIKE ?",
            (f"%{email}%",),
        )
        marked += cur.rowcount
    for name in user["wa_names"]:
        cur = conn.execute(
            "UPDATE messages SET is_user = 1 WHERE is_user = 0 AND source = 'whatsapp' AND sender = ?",
            (name,),
        )
        marked += cur.rowcount
    conn.commit()
    return marked


# Freemail providers where domain-level ignores would silence real people.
FREEMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com",
    "yahoo.com.sg", "aol.com", "icloud.com", "me.com", "proton.me",
    "protonmail.com", "mail.com", "live.com", "msn.com", "zoho.com",
}


def is_freemail_domain(domain: str) -> bool:
    return domain.strip().lower() in FREEMAIL_DOMAINS


def _classify_identifier(value: str) -> str:
    """'a@b.c' -> email; 'sub.corp.com' -> domain; digits -> phone; else wa_name."""
    value = value.strip()
    if "@" in value:
        return "email"
    if re.fullmatch(r"[\d\s()+.-]{7,}", value):
        return "phone"
    if "." in value and " " not in value:
        return "domain"
    return "wa_name"


def add_ignored(values: list[str], path: Path | None = None) -> tuple[dict, list[str]]:
    """Append senders to the ignore file, auto-classifying each.
    Returns ({kind: [values added]}, [rejected values]).
    Freemail domains are rejected — ignoring gmail.com would silence humans."""
    rejected = [v for v in values
                if _classify_identifier(v) == "domain" and is_freemail_domain(v)]
    values = [v for v in values if v not in rejected]
    path = path or IGNORED_PATH
    data = {"ignored": {"emails": [], "domains": [], "wa_names": [], "phones": []}}
    if path.exists():
        existing = yaml.safe_load(path.read_text()) or {}
        for k, v in (existing.get("ignored") or {}).items():
            data["ignored"].setdefault(k, []).extend(v or [])
    key = {"email": "emails", "domain": "domains",
           "wa_name": "wa_names", "phone": "phones"}
    added: dict[str, list[str]] = {}
    for v in values:
        kind = _classify_identifier(v)
        lst = data["ignored"].setdefault(key[kind], [])
        if v not in lst:
            lst.append(v)
            added.setdefault(key[kind], []).append(v)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return added, rejected
