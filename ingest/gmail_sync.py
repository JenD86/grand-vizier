"""Incremental Gmail → SQLite sync using users.history (historyId cursor).

First run does a full thread crawl and records the mailbox historyId; later
runs fetch only threads touched since then. If the historyId has expired
(Gmail 404s the history request), we fall back to a full crawl — message ids
are stable so re-importing is cheap and idempotent.
"""

import base64
import html
import json
import re
import sqlite3
from datetime import datetime, timezone
from email.utils import parseaddr

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from . import config, db, entities
from .google_auth import get_credentials


def _service():
    return build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)


def _b64decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "===").decode("utf-8", "replace")


_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(raw: str) -> str:
    return html.unescape(_TAG_RE.sub(" ", raw))


def _extract_body(payload: dict) -> str | None:
    """Prefer text/plain anywhere in the MIME tree; fall back to stripped HTML."""
    plain, html_part = _walk_parts(payload)
    if plain:
        return plain.strip()
    if html_part:
        return _html_to_text(html_part).strip()
    return None


def _walk_parts(payload: dict) -> tuple[str | None, str | None]:
    plain = html_part = None
    stack = [payload]
    while stack and plain is None:
        part = stack.pop()
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain" and plain is None:
            plain = _b64decode(data)
        elif data and mime == "text/html" and html_part is None:
            html_part = _b64decode(data)
        stack.extend(part.get("parts") or [])
    return plain, html_part


def _header(msg: dict, name: str) -> str:
    for h in (msg.get("payload") or {}).get("headers") or []:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _addr_list(raw: str) -> list[str]:
    return [a.strip() for a in raw.split(",") if a.strip()]


def _store_thread(conn: sqlite3.Connection, thread: dict, user_emails: set) -> dict:
    msgs = thread.get("messages") or []
    thread_id = f"gmail:{thread['id']}"
    subject = _header(msgs[0], "Subject") if msgs else ""
    stats = {"inserted": 0, "unmatched": 0}
    if msgs:  # thread row must exist before messages FK-reference it
        db.upsert_thread(
            conn, thread_id, "gmail", subject,
            datetime.fromtimestamp(
                int(msgs[0]["internalDate"]) / 1000, tz=timezone.utc
            ).isoformat(),
            datetime.fromtimestamp(
                int(msgs[-1]["internalDate"]) / 1000, tz=timezone.utc
            ).isoformat(),
        )
    for msg in msgs:
        ts = datetime.fromtimestamp(
            int(msg["internalDate"]) / 1000, tz=timezone.utc
        ).isoformat()
        sender_raw = _header(msg, "From")
        sender_email = parseaddr(sender_raw)[1].strip().lower()
        recipients = _addr_list(_header(msg, "To")) + _addr_list(_header(msg, "Cc"))
        entity_id = entities.resolve(conn, "email", sender_raw) if sender_email else None
        if sender_email and entity_id is None and sender_email not in user_emails:
            db.record_unmatched(conn, "gmail", sender_email)
            stats["unmatched"] += 1
        mid = f"gmail:{msg['id']}"
        new = db.upsert_message(
            conn,
            message_id=mid,
            thread_id=thread_id,
            source="gmail",
            ts=ts,
            sender=sender_raw or None,
            sender_entity_id=entity_id,
            is_user=sender_email in user_emails,
            is_system=False,
            recipients=recipients,
            subject=_header(msg, "Subject") or subject,
            body=_extract_body(msg.get("payload") or {}),
        )
        # Link entities even on re-import — the registry may have grown.
        if entity_id is not None:
            db.link_message_entity(conn, mid, entity_id, "sender")
        for recip in recipients:
            rid = entities.resolve(conn, "email", recip)
            if rid is not None:
                db.link_message_entity(conn, mid, rid, "recipient")
        if not new:
            continue
        stats["inserted"] += 1
    return stats


def _full_sync(svc, conn: sqlite3.Connection, user_emails: set) -> dict:
    stats = {"threads": 0, "inserted": 0, "unmatched": 0, "failed": 0}
    page = None
    while True:
        resp = svc.users().threads().list(
            userId="me", pageToken=page, maxResults=100
        ).execute()
        for stub in resp.get("threads", []):
            try:
                thread = svc.users().threads().get(
                    userId="me", id=stub["id"], format="full"
                ).execute()
                s = _store_thread(conn, thread, user_emails)
            except Exception:
                conn.rollback()
                stats["failed"] += 1
                continue
            stats["threads"] += 1
            stats["inserted"] += s["inserted"]
            stats["unmatched"] += s["unmatched"]
            if stats["threads"] % 50 == 0:
                conn.commit()
        page = resp.get("nextPageToken")
        if not page:
            break
    conn.commit()
    profile = svc.users().getProfile(userId="me").execute()
    db.set_cursor(conn, "gmail", str(profile["historyId"]))
    return stats


def _incremental_sync(svc, conn: sqlite3.Connection, cursor: str, user_emails: set) -> dict:
    thread_ids: set[str] = set()
    page = None
    while True:
        resp = svc.users().history().list(
            userId="me",
            startHistoryId=cursor,
            historyTypes=["messageAdded", "labelAdded", "labelRemoved"],
            pageToken=page,
        ).execute()
        for record in resp.get("history", []):
            for added in record.get("messagesAdded", []):
                tid = added["message"].get("threadId")
                if tid:
                    thread_ids.add(tid)
        page = resp.get("nextPageToken")
        if not page:
            new_cursor = str(resp.get("historyId", cursor))
            break
    stats = {"threads": 0, "inserted": 0, "unmatched": 0, "failed": 0}
    for tid in thread_ids:
        try:
            thread = svc.users().threads().get(
                userId="me", id=tid, format="full"
            ).execute()
            s = _store_thread(conn, thread, user_emails)
        except Exception:
            conn.rollback()
            stats["failed"] += 1
            continue
        stats["threads"] += 1
        stats["inserted"] += s["inserted"]
        stats["unmatched"] += s["unmatched"]
    conn.commit()
    db.set_cursor(conn, "gmail", new_cursor)
    return stats


def sync(conn: sqlite3.Connection, full: bool = False) -> dict:
    svc = _service()
    user_emails = config.user_identifiers()["emails"]
    cursor = None if full else db.get_cursor(conn, "gmail")
    if cursor:
        try:
            return {"mode": "incremental", **_incremental_sync(svc, conn, cursor, user_emails)}
        except HttpError as e:
            if e.resp.status not in (400, 404):
                raise
            # historyId expired — fall through to a full crawl.
    return {"mode": "full", **_full_sync(svc, conn, user_emails)}
