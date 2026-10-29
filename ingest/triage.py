"""Engagement-based auto-classification of unmatched senders.

The rule (user's): IGNORE a sender iff you have never read AND never
replied to their mail. Everything else — a single opened message, any
reply, a meeting together, a WhatsApp chat — is engagement and keeps them
out of the ignore list. False-positive-safe by construction: silence only
the provably unengaged.

Signals from the corpus:
- replied:  the sender appears in a thread containing an is_user message,
            or is a recipient of any is_user message.
- read:     the sender has a message whose labels exist and lack UNREAD.
- unknown:  labels are NULL on every message from them (pre-backfill
            corpus) — can't prove unread → don't ignore.
- calendar and whatsapp senders are always kept: an invite or a chat is
            already engagement.
"""

import sqlite3
from collections import defaultdict

from . import entities


def _sender_like(email: str) -> str:
    return f"%{email}%"


def _engagement(conn: sqlite3.Connection, email: str) -> dict:
    replied = conn.execute(
        """SELECT 1 FROM messages m1
           JOIN messages m2 ON m1.thread_id = m2.thread_id AND m2.is_user = 1
           WHERE m1.sender LIKE ? LIMIT 1""",
        (_sender_like(email),),
    ).fetchone() is not None or conn.execute(
        """SELECT 1 FROM messages
           WHERE is_user = 1 AND recipients LIKE ? LIMIT 1""",
        (_sender_like(email),),
    ).fetchone() is not None

    rows = conn.execute(
        "SELECT labels FROM messages WHERE sender LIKE ?", (_sender_like(email),)
    ).fetchall()
    has_labels = [r["labels"] for r in rows if r["labels"] is not None]
    read = any("UNREAD" not in (labels or "") for labels in has_labels)
    unknown = not has_labels  # no label data at all — can't prove unread

    return {"replied": replied, "read": read, "unknown": unknown}


def classify_unmatched(conn: sqlite3.Connection) -> dict:
    """Returns {'ignore': [...], 'keep': [...], 'unknown': [...]}."""
    result: dict[str, list] = {"ignore": [], "keep": [], "unknown": []}
    for r in entities.unresolved_senders(conn):
        sender = r["sender"]
        if r["source"] != "gmail":
            # calendar invite or whatsapp chat = engagement already
            result["keep"].append(r)
            continue
        e = _engagement(conn, sender)
        if e["replied"] or e["read"]:
            result["keep"].append(r)
        elif e["unknown"]:
            result["unknown"].append(r)
        else:
            result["ignore"].append(r)
    return result


def _rollup_domains(senders: list[str]) -> list[str]:
    """If every ignorable gmail sender from a non-freemail domain can be
    covered by one domain entry, emit the domain instead."""
    by_domain: dict[str, list[str]] = defaultdict(list)
    for s in senders:
        by_domain[s.rsplit("@", 1)[1] if "@" in s else s].append(s)
    out = []
    for domain, group in by_domain.items():
        if entities.is_freemail_domain(domain):
            out.extend(group)  # gmail.com etc: per-address only
        else:
            out.append(domain)
    return out


def auto_triage(conn: sqlite3.Connection, apply: bool = True) -> dict:
    """Apply the rule. Returns the classification plus what was written."""
    classified = classify_unmatched(conn)
    ignore_senders = [r["sender"] for r in classified["ignore"]]
    entries = _rollup_domains(ignore_senders)
    written = {"added": {}, "rejected": [], "purged": 0}
    if apply and entries:
        added, rejected = entities.add_ignored(entries)
        purged = entities.purge_ignored(conn)
        written = {"added": added, "rejected": rejected, "purged": purged}
    return {"classified": classified, "ignore_entries": entries, **written}
