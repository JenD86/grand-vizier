"""Engagement-based auto-classification of unmatched senders.

The rule (user's): IGNORE a sender iff you never replied to them AND
their last message is older than STALE_DAYS. Read-status doesn't rescue
a stale thread — if it mattered, it got answered. Fresh unreplied mail
is kept: still answerable.

Signals from the corpus:
- replied:  the sender appears in a thread containing an is_user message,
            or is a recipient of any is_user message.
- last_ts:  timestamp of their most recent message.
- calendar and whatsapp senders are always kept: an invite or a chat is
            already engagement.
"""

import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import config, entities

STALE_DAYS = 14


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

    row = conn.execute(
        "SELECT MAX(ts) last_ts FROM messages WHERE sender LIKE ?",
        (_sender_like(email),),
    ).fetchone()
    return {"replied": replied, "last_ts": row["last_ts"]}


def classify_unmatched(conn: sqlite3.Connection,
                       stale_days: int = STALE_DAYS,
                       now: datetime | None = None) -> dict:
    """Returns {'ignore': [...], 'keep': [...], 'unknown': [...]}.
    'unknown' is retained for callers that care; under the staleness rule
    it's always empty."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=stale_days)).isoformat()
    user_emails = config.user_identifiers()["emails"]
    result: dict[str, list] = {"ignore": [], "keep": [], "unknown": []}
    for r in entities.unresolved_senders(conn):
        if entities.normalize_email(r["sender"]) in user_emails:
            continue  # user's own address — never ignored, never classified
        if r["source"] != "gmail":
            # calendar invite or whatsapp chat = engagement already
            result["keep"].append(r)
            continue
        e = _engagement(conn, r["sender"])
        if e["replied"] or (e["last_ts"] or "") >= cutoff:
            result["keep"].append(r)
        else:
            result["ignore"].append(r)
    return result


# Localparts that mark an address as automated/bulk rather than a person.
_AUTOMATED_PREFIXES = (
    "noreply", "no-reply", "no_reply", "donotreply", "do_not_reply",
    "newsletter", "news", "notifications", "notification", "notify",
    "marketing", "updates", "billing", "support", "account", "accounts",
    "hello", "info", "mail", "events", "auth", "jobs", "team", "admin",
    "contact", "service", "order", "sales", "welcome", "digest", "help",
)


def _is_automated(sender: str) -> bool:
    local = sender.rsplit("@", 1)[0].lower() if "@" in sender else ""
    return any(local.startswith(p) for p in _AUTOMATED_PREFIXES)


def _rollup_domains(senders: list[str]) -> tuple[list[str], list[str]]:
    """Split ignorable senders into ignore-entries and domain suggestions.

    Per-sender is the default — a domain entry is a standing rule that would
    also silence FUTURE senders from that domain. We only collapse to a
    domain when it demonstrably sends nothing but automated mail (≥3
    senders, all automated localparts). Other domains with ≥3 ignorable
    senders are returned as suggestions for the user to decide."""
    by_domain: dict[str, list[str]] = defaultdict(list)
    for s in senders:
        by_domain[s.rsplit("@", 1)[1] if "@" in s else s].append(s)
    entries, suggestions = [], []
    for domain, group in by_domain.items():
        if entities.is_freemail_domain(domain):
            entries.extend(group)  # gmail.com etc: per-address only
        elif len(group) >= 3 and all(_is_automated(s) for s in group):
            entries.append(domain)
        else:
            entries.extend(group)
            if len(group) >= 3:
                suggestions.append(domain)
    return entries, suggestions


def auto_triage(conn: sqlite3.Connection, apply: bool = True) -> dict:
    """Apply the rule. Returns the classification plus what was written."""
    classified = classify_unmatched(conn)
    ignore_senders = [r["sender"] for r in classified["ignore"]]
    entries, domain_suggestions = _rollup_domains(ignore_senders)
    written = {"added": {}, "rejected": [], "purged": 0}
    if apply and entries:
        added, rejected = entities.add_ignored(entries)
        purged = entities.purge_ignored(conn)
        written = {"added": added, "rejected": rejected, "purged": purged}
    return {"classified": classified, "ignore_entries": entries,
            "domain_suggestions": domain_suggestions, **written}
