"""Deterministic digest: what changed since the last run, which threads are
awaiting your reply, what's on the calendar, and which senders are still
unresolved. No LLM involved — the strategic synthesis happens in-session.

Also regenerates the AUTO-ACTIVITY block at the bottom of each entity's
dossier so a dossier read gives curated background + fresh traffic at once.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, db, entities

AUTO_START = "<!-- GV:AUTO:START -->"
AUTO_END = "<!-- GV:AUTO:END -->"

_DOSSIER_SKELETON = """\
# {name}

> Kind: {kind} | Tier: {tier}

## Background


## Relationship notes


## Open items


{auto_start}
{auto_body}
{auto_end}
"""


def _since_watermark(conn: sqlite3.Connection) -> str:
    cursor = db.get_cursor(conn, "digest")
    return cursor or "1970-01-01T00:00:00"


def new_activity(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT m.id, m.source, m.ts, m.sender, m.is_user, m.thread_id,
                  m.subject, m.chat_name,
                  substr(COALESCE(m.body, ''), 1, 200) AS preview
           FROM messages m
           WHERE m.ts > ? AND m.is_system = 0
           ORDER BY m.ts""",
        (since,),
    ).fetchall()


def awaiting_reply(conn: sqlite3.Connection, older_than_days: int, now: str,
                   stale_days: int = 14) -> tuple[list[sqlite3.Row], int]:
    """Threads whose latest message came from someone else, silent for
    [older_than_days, stale_days]. Older unreplied threads are dead by the
    staleness rule — counted, not listed. Returns (rows, n_stale)."""
    then = datetime.fromisoformat(now.replace("Z", "+00:00"))
    rows = conn.execute(
        """SELECT t.id, t.source, t.subject, t.last_message_at,
                  m.sender, e.name AS entity_name
           FROM threads t
           JOIN messages m ON m.thread_id = t.id AND m.ts = t.last_message_at
           LEFT JOIN entities e ON e.id = m.sender_entity_id
           WHERE m.is_user = 0 AND m.is_system = 0
             AND t.last_message_at < ?
           ORDER BY t.last_message_at DESC""",
        ((then - timedelta(days=older_than_days)).isoformat(),),
    ).fetchall()
    stale_cutoff = (then - timedelta(days=stale_days)).isoformat()
    live = [r for r in rows if r["last_message_at"] >= stale_cutoff]
    return live, len(rows) - len(live)


def upcoming_events(conn: sqlite3.Connection, days: int, now: str) -> list[sqlite3.Row]:
    horizon = (datetime.fromisoformat(now.replace("Z", "+00:00"))
               + timedelta(days=days)).isoformat()
    return conn.execute(
        """SELECT id, ts_start, ts_end, title, location, attendees
           FROM events
           WHERE ts_start >= ? AND ts_start <= ?
           ORDER BY ts_start""",
        (now, horizon),
    ).fetchall()


def _attendee_names(raw: str | None, conn: sqlite3.Connection) -> str:
    out = []
    for a in json.loads(raw or "[]"):
        if a.get("self"):
            continue
        name = entities.entity_name(conn, a.get("entity_id")) or a.get("name") or a.get("email")
        out.append(f"{name} ({a.get('response') or '?'})")
    return ", ".join(out)


def build_digest(conn: sqlite3.Connection, cfg: dict | None = None,
                 now: str | None = None) -> str:
    cfg = cfg or config.load_config()
    now = now or datetime.now(timezone.utc).isoformat()
    since = _since_watermark(conn)
    dg = cfg.get("digest") or {}

    ignored = entities.load_ignored()

    lines = [f"# Digest — {now[:10]}", ""]
    lines.append(f"_Activity since {since[:16]}_")
    lines.append("")
    lines.append("## New messages")
    rows = new_activity(conn, since)
    n_ignored = 0
    shown = []
    for r in rows:
        if entities.is_ignored(conn, r["source"], r["sender"] or "", ignored):
            n_ignored += 1
        else:
            shown.append(r)
    if shown:
        for r in shown:
            who = "you" if r["is_user"] else (r["sender"] or "?")
            ctx = r["subject"] or r["chat_name"] or r["thread_id"]
            preview = (r["preview"] or "").splitlines()
            preview = preview[0][:120] if preview else ""
            lines.append(f"- `{r['ts'][:16]}` [{r['source']}] **{who}** in *{ctx}* — {preview}")
    else:
        lines.append("Nothing new.")
    if n_ignored:
        lines.append(f"- _…plus {n_ignored} from ignored senders_")
    lines.append("")

    lines.append(f"## Awaiting your reply (>{dg.get('awaiting_reply_days', 3)}d)")
    live, n_stale = awaiting_reply(conn, dg.get("awaiting_reply_days", 3), now)
    rows = [r for r in live
            if not entities.is_ignored(conn, r["source"], r["sender"] or "", ignored)]
    if rows:
        for r in rows:
            who = r["entity_name"] or r["sender"] or "?"
            ctx = r["subject"] or r["id"]
            lines.append(f"- [{r['source']}] *{ctx}* — last from **{who}** at `{r['last_message_at'][:16]}`")
    else:
        lines.append("Nothing outstanding.")
    if n_stale:
        lines.append(f"- _…{n_stale} stale threads (>14d, unreplied — written off "
                     f"by the staleness rule; senders are auto-triage candidates)_")
    lines.append("")

    lines.append(f"## Upcoming ({dg.get('upcoming_days', 7)}d)")
    rows = upcoming_events(conn, dg.get("upcoming_days", 7), now)
    if rows:
        for r in rows:
            who = _attendee_names(r["attendees"], conn)
            suffix = f" — with {who}" if who else ""
            lines.append(f"- `{r['ts_start'][:16]}` **{r['title'] or '(no title)'}**{suffix}")
    else:
        lines.append("Nothing scheduled.")
    lines.append("")

    lines.append("## Unmatched senders")
    rows = entities.unresolved_senders(conn)
    if rows:
        lines.append("Map real contacts in `relationships/_registry.yaml`;")
        lines.append("silence noise with `vizier ignore` or `vizier triage`:")
        by_domain: dict[str, list] = {}
        for r in rows:
            host = r["sender"].rsplit("@", 1)[1].lower() if "@" in r["sender"] else r["sender"]
            by_domain.setdefault(host, []).append(r)
        for domain in sorted(by_domain, key=lambda d: -sum(r["count"] for r in by_domain[d]))[:15]:
            group = by_domain[domain]
            total = sum(r["count"] for r in group)
            sample = group[0]["sender"]
            lines.append(f"- `{domain}` — {len(group)} senders, {total}× (e.g. `{sample}`)")
        if len(by_domain) > 15:
            lines.append(f"- … and {len(by_domain) - 15} more domains — run `vizier unmatched`")
    else:
        lines.append("All senders resolved.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- dossiers

def _auto_section(conn: sqlite3.Connection, entity: sqlite3.Row, now: str) -> str:
    eid = entity["id"]
    recent = conn.execute(
        """SELECT DISTINCT m.ts, m.source, m.sender, m.is_user, m.subject,
                  m.chat_name, substr(COALESCE(m.body, ''), 1, 160) AS preview
           FROM message_entities me
           JOIN messages m ON m.id = me.message_id
           WHERE me.entity_id = ?
           ORDER BY m.ts DESC LIMIT 10""",
        (eid,),
    ).fetchall()
    events = conn.execute(
        """SELECT e.ts_start, e.title, e.location
           FROM event_entities ee
           JOIN events e ON e.id = ee.event_id
           WHERE ee.entity_id = ? AND e.ts_start >= ?
           ORDER BY e.ts_start LIMIT 5""",
        (eid, now),
    ).fetchall()

    body = ["_Auto-generated by `vizier digest` — edits below this block are overwritten._", ""]
    last = recent[0]["ts"][:16] if recent else "never"
    body.append(f"**Last contact:** {last}")
    body.append("")
    if events:
        body.append("**Upcoming meetings:**")
        for e in events:
            loc = f" @ {e['location']}" if e["location"] else ""
            body.append(f"- `{e['ts_start'][:16]}` {e['title'] or '(no title)'}{loc}")
        body.append("")
    if recent:
        body.append("**Recent traffic:**")
        for m in recent:
            who = "you" if m["is_user"] else (m["sender"] or "?")
            ctx = m["subject"] or m["chat_name"] or ""
            preview = m["preview"].splitlines()
            preview = preview[0][:100] if preview else ""
            body.append(f"- `{m['ts'][:16]}` [{m['source']}] {who} — {ctx} — {preview}")
    else:
        body.append("No recorded traffic yet.")
    return "\n".join(body)


def regenerate_dossiers(conn: sqlite3.Connection, now: str | None = None) -> list[str]:
    """Rewrite AUTO blocks in every dossier; create skeletons if missing."""
    now = now or datetime.now(timezone.utc).isoformat()
    touched = []
    for entity in entities.all_entities(conn):
        path = Path(entity["dossier_path"])
        auto = _auto_section(conn, entity, now)
        if not path.exists():
            path.write_text(_DOSSIER_SKELETON.format(
                name=entity["name"], kind=entity["kind"],
                tier=entity["tier"] or "—",
                auto_start=AUTO_START, auto_body=auto, auto_end=AUTO_END,
            ))
            touched.append(entity["slug"])
            continue
        text = path.read_text()
        block = f"{AUTO_START}\n{auto}\n{AUTO_END}"
        if AUTO_START in text and AUTO_END in text:
            pre = text.split(AUTO_START)[0]
            post = text.split(AUTO_END)[1]
            new_text = pre + block + post
        else:
            new_text = text.rstrip() + "\n\n" + block + "\n"
        if new_text != text:
            path.write_text(new_text)
            touched.append(entity["slug"])
    return touched


def run(conn: sqlite3.Connection, out_path: Path | None = None) -> Path:
    cfg = config.load_config()
    now = datetime.now(timezone.utc).isoformat()
    text = build_digest(conn, cfg, now)
    out_path = out_path or config.BRIEFINGS_DIR / f"{now[:10]}.digest.md"
    out_path.write_text(text)
    regenerate_dossiers(conn, now)
    db.set_cursor(conn, "digest", now)
    return out_path
