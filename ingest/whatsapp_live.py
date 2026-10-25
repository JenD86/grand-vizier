"""Import whatsmeow-bridge JSONL events into the corpus.

The Go bridge (bridge/gv-whatsapp-bridge) pairs once as a linked device and
appends one JSON record per message to data/raw/whatsapp-live/<date>.jsonl.
This module normalizes those records through the same upsert path as manual
chat exports — message ids carry the WhatsApp stanza id, so repeated ingests
are cheap and idempotent. Unlike manual exports, timestamps are real UTC.

Records: {"kind":"message", "id", "chat_jid", "chat_name", "group",
          "sender_jid", "sender_name", "ts", "from_me", "system",
          "media", "body"}
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config, db, entities


def _lid_map() -> dict[str, str]:
    """lid user-part -> phone digits, from the bridge's session store.

    Privacy-masked contacts address each other via @lid jids; whatsmeow keeps
    the lid→pn mapping in data/wa-session/store.db."""
    db_path = config.DATA_DIR / "wa-session" / "store.db"
    if not db_path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute("SELECT lid, pn FROM whatsmeow_lid_map").fetchall()
        conn.close()
        return {lid: pn for lid, pn in rows}
    except sqlite3.Error:
        return {}


def _chat_key(rec: dict, names: dict[str, str], lids: dict[str, str]) -> str:
    """Human-readable thread key: best known name, else phone digits, else jid."""
    jid = rec.get("chat_jid", "")
    name = rec.get("chat_name") or names.get(jid)
    if name:
        return name
    user = jid.split("@")[0]
    if jid.endswith("@s.whatsapp.net") and user.isdigit():
        return f"+{user}"
    if jid.endswith("@lid") and user in lids:
        return f"+{lids[user]}"
    return jid or "unknown"


def _sender_jid_user(rec: dict, lids: dict[str, str]) -> str:
    """Phone digits for the sender, resolving @lid jids via the lid map."""
    jid = rec.get("sender_jid") or ""
    user = jid.split("@")[0]
    if jid.endswith("@lid"):
        return lids.get(user, user)
    return user


def ingest(conn: sqlite3.Connection, live_dir: Path | None = None) -> dict:
    live_dir = live_dir or config.WA_LIVE_DIR
    stats = {"mode": "live", "files": 0, "seen": 0, "inserted": 0,
             "unmatched": 0, "skipped": 0}
    if not live_dir.exists():
        return stats
    files = sorted(live_dir.glob("*.jsonl"))
    lids = _lid_map()

    # Pass 1: best known display name per jid — contact records from the
    # bridge, plus inline chat/sender names — keeps thread keys stable even
    # when early records for a DM lack a name.
    names: dict[str, str] = {}
    for path in files:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("kind") == "contact":
                    if rec.get("jid") and rec.get("name"):
                        names.setdefault(rec["jid"], rec["name"])
                    continue
                jid = rec.get("chat_jid")
                if not jid:
                    continue
                name = rec.get("chat_name") or rec.get("sender_name")
                if name and name != "me":
                    names.setdefault(jid, name)

    for path in files:
        stats["files"] += 1
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    stats["skipped"] += 1
                    continue
                stats["seen"] += 1
                if rec.get("kind") != "message" or not rec.get("id"):
                    stats["skipped"] += 1
                    continue
                chat = _chat_key(rec, names, lids)
                thread_id = f"whatsapp:{chat}"
                ts = datetime.fromtimestamp(
                    int(rec["ts"]), tz=timezone.utc
                ).isoformat()
                db.upsert_thread(conn, thread_id, "whatsapp", chat, ts, ts)

                is_user = bool(rec.get("from_me"))
                is_system = bool(rec.get("system"))
                sender_name = (rec.get("sender_name") or "").strip() or \
                    names.get(rec.get("sender_jid") or "", "")
                phone_user = _sender_jid_user(rec, lids)
                if is_user:
                    sender = sender_name or "me"
                else:
                    sender = sender_name or (f"+{phone_user}" if phone_user else None)

                entity_id = None
                if sender and not is_user:
                    if phone_user.isdigit():
                        entity_id = entities.resolve(conn, "phone", phone_user)
                    if entity_id is None and sender_name:
                        entity_id = entities.resolve(conn, "wa_name", sender_name)
                    if entity_id is None:
                        db.record_unmatched(conn, "whatsapp", sender)
                        stats["unmatched"] += 1

                body = rec.get("body") or ("<Media omitted>" if rec.get("media") else "")
                mid = f"wa:live:{rec['chat_jid']}:{rec['id']}"
                new = db.upsert_message(
                    conn,
                    message_id=mid,
                    thread_id=thread_id,
                    source="whatsapp",
                    ts=ts,
                    sender=sender,
                    sender_entity_id=entity_id,
                    is_user=is_user,
                    is_system=is_system,
                    recipients=None,
                    subject=None,
                    body=body,
                    chat_name=chat,
                )
                if entity_id is not None:
                    db.link_message_entity(conn, mid, entity_id, "sender")
                if new:
                    stats["inserted"] += 1
        conn.commit()
    return stats
