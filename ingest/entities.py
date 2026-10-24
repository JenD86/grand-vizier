"""Entity registry: load relationships/_registry.yaml into SQLite and resolve
senders/recipients across channels to canonical entities.

Resolution is deterministic only — exact identifier match (emails and WhatsApp
names case-insensitively, phones on digit-suffix). Anything unresolved gets
logged to unmatched_senders for the user to map; we never guess.
"""

import re
import sqlite3
from email.utils import parseaddr
from pathlib import Path

import yaml

from . import config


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
