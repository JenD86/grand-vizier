"""Incremental Google Calendar → SQLite sync using syncToken.

First run pulls a window (past year → +180 days). Later runs use the syncToken;
if Google invalidates it (410), we re-crawl the window. Attendees are resolved
to entities by email.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from . import config, db, entities
from .google_auth import get_credentials

FIRST_RUN_BACK_DAYS = 365
FIRST_RUN_FORWARD_DAYS = 180


def _service():
    return build("calendar", "v3", credentials=get_credentials(), cache_discovery=False)


def _store_event(conn: sqlite3.Connection, ev: dict, user_emails: set) -> None:
    start = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")
    end = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date")
    attendees = []
    for a in ev.get("attendees") or []:
        email = (a.get("email") or "").lower()
        is_self = a.get("self") or email in user_emails
        entity_id = None if is_self else entities.resolve(conn, "email", email)
        if (email and entity_id is None and not is_self
                and not entities.is_ignored(conn, "calendar", email)):
            db.record_unmatched(conn, "calendar", email)
        attendees.append({
            "email": email,
            "name": a.get("displayName"),
            "response": a.get("responseStatus"),
            "entity_id": entity_id,
            "self": is_self,
        })
    conn.execute(
        """INSERT INTO events (id, ts_start, ts_end, title, location, description, attendees)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               ts_start = excluded.ts_start, ts_end = excluded.ts_end,
               title = excluded.title, location = excluded.location,
               description = excluded.description, attendees = excluded.attendees""",
        (ev["id"], start, end, ev.get("summary"),
         ev.get("location"), ev.get("description"), json.dumps(attendees)),
    )
    conn.execute("DELETE FROM event_entities WHERE event_id = ?", (ev["id"],))
    for a in attendees:
        if a["entity_id"] is not None:
            conn.execute(
                "INSERT OR IGNORE INTO event_entities (event_id, entity_id) VALUES (?, ?)",
                (ev["id"], a["entity_id"]),
            )


def _crawl(svc, conn: sqlite3.Connection, params: dict) -> dict:
    stats = {"events": 0, "cancelled": 0}
    page = None
    while True:
        resp = svc.events().list(
            calendarId="primary", pageToken=page, singleEvents=True,
            maxResults=250, **params,
        ).execute()
        for ev in resp.get("items", []):
            if ev.get("status") == "cancelled":
                conn.execute("DELETE FROM events WHERE id = ?", (ev["id"],))
                stats["cancelled"] += 1
                continue
            _store_event(conn, ev, config.user_identifiers()["emails"])
            stats["events"] += 1
        page = resp.get("nextPageToken")
        if not page:
            conn.commit()
            db.set_cursor(conn, "calendar", resp.get("nextSyncToken"))
            return stats


def sync(conn: sqlite3.Connection, full: bool = False) -> dict:
    svc = _service()
    cursor = None if full else db.get_cursor(conn, "calendar")
    if cursor:
        try:
            return {"mode": "incremental", **_crawl(svc, conn, {"syncToken": cursor})}
        except HttpError as e:
            if e.resp.status != 410:  # syncToken expired — re-crawl
                raise
    now = datetime.now(timezone.utc)
    window = {
        "timeMin": (now - timedelta(days=FIRST_RUN_BACK_DAYS)).isoformat(),
        "timeMax": (now + timedelta(days=FIRST_RUN_FORWARD_DAYS)).isoformat(),
    }
    return {"mode": "full", **_crawl(svc, conn, window)}
