"""Parser for WhatsApp "Export chat" files (.txt or .zip).

Handles both export formats:

    Android:  05/10/2024, 14:32 - Jane Doe: Hello
              10/5/24, 2:32 PM - Jane Doe: Hello
    iOS:      [05/10/2024, 14:32:15] Jane Doe: Hello
              [10/5/24, 2:32:15 PM] Jane Doe: Hello

plus multi-line message continuations, media-omitted markers, deleted
messages, phone-number senders in group exports, and system lines
("Messages and calls are end-to-end encrypted", "X added Y").

Timestamps are whatever the exporting phone's local time was — exports carry
no timezone — so they are stored as naive local ISO strings. This keeps
intra-chat ordering exact; cross-source ordering vs. Gmail may be off by a
timezone offset, which is acceptable.
"""

import hashlib
import re
import sqlite3
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dateutil import parser as dateparser

from . import config, db, entities

# WhatsApp inserts invisible formatting chars (LRM, NNBSP, etc.) before AM/PM
# and media markers.
_INVISIBLE = re.compile(r"[‎‏‪-‮  ​]")

_DATE = r"(\d{1,2}[./-]\d{1,2}[./-]\d{2,4})"
_TIME = r"(\d{1,2}:\d{2}(?::\d{2})?(?:\s?[APap][Mm])?)"
_ANDROID_RE = re.compile(rf"^{_DATE},\s+{_TIME}\s+-\s+(.*)$")
_IOS_RE = re.compile(rf"^\[{_DATE},\s+{_TIME}\]\s+(.*)$")

# A sender label longer than this is really a system line with a colon in it.
_MAX_SENDER_LEN = 60


@dataclass
class ParsedMessage:
    ts: str                     # naive local ISO
    sender: str | None          # None = system line
    body: str
    is_system: bool


def _clean(line: str) -> str:
    return _INVISIBLE.sub("", line).rstrip()


def _parse_ts(date_s: str, time_s: str, day_first: bool) -> str:
    dt = dateparser.parse(
        f"{date_s} {time_s}", dayfirst=day_first, yearfirst=False
    )
    if dt is None:
        raise ValueError(f"unparseable timestamp: {date_s} {time_s}")
    return dt.isoformat()


def _split_sender(rest: str) -> tuple[str | None, str, bool]:
    """Return (sender, body, is_system)."""
    sender, sep, body = rest.partition(": ")
    if not sep or len(sender) > _MAX_SENDER_LEN or not sender.strip():
        return None, rest.strip(), True
    return sender.strip(), body.strip(), False


def parse_lines(lines, day_first: bool) -> list[ParsedMessage]:
    messages: list[ParsedMessage] = []
    for raw in lines:
        line = _clean(raw)
        if not line:
            continue
        m = _ANDROID_RE.match(line) or _IOS_RE.match(line)
        if m:
            date_s, time_s, rest = m.groups()
            ts = _parse_ts(date_s, time_s, day_first)
            sender, body, is_system = _split_sender(rest)
            messages.append(ParsedMessage(ts, sender, body, is_system))
        elif messages:
            # Continuation of a multi-line message body.
            messages[-1].body += "\n" + line
        # else: junk line before the first message — drop it.
    return messages


def chat_name_from_path(path: Path) -> str:
    """'WhatsApp Chat with Jane Doe.txt' -> 'Jane Doe'."""
    name = path.stem
    for prefix in ("WhatsApp Chat with ", "WhatsApp Chat - "):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _read_export(path: Path) -> list[str]:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            txt = next(n for n in z.namelist() if n.endswith(".txt"))
            return z.read(txt).decode("utf-8").splitlines()
    return path.read_text(encoding="utf-8").splitlines()


def parse_export(
    path: Path, day_first: bool | None = None
) -> tuple[str, list[ParsedMessage]]:
    """Parse an export file. Returns (chat_name, messages)."""
    if day_first is None:
        day_first = bool(config.load_config().get("whatsapp_day_first", True))
    return chat_name_from_path(path), parse_lines(_read_export(path), day_first)


def _message_id(chat: str, msg: ParsedMessage, seq: int) -> str:
    key = f"{chat}|{msg.ts}|{msg.sender}|{seq}|{msg.body}"
    return "wa:" + hashlib.sha1(key.encode()).hexdigest()[:20]


def import_export(
    conn: sqlite3.Connection,
    path: Path,
    chat_name: str | None = None,
    day_first: bool | None = None,
) -> dict:
    """Parse + normalize + resolve + store. Returns import stats."""
    parsed_name, messages = parse_export(path, day_first)
    chat = chat_name or parsed_name
    user = config.user_identifiers()
    thread_id = f"whatsapp:{chat}"

    inserted = skipped = unmatched = 0
    first_ts = messages[0].ts if messages else None
    last_ts = messages[-1].ts if messages else None
    db.upsert_thread(conn, thread_id, "whatsapp", chat, first_ts, last_ts)

    for seq, msg in enumerate(messages):
        entity_id = None
        is_user = False
        if msg.sender:
            if msg.sender.strip() in user["wa_names"]:
                is_user = True
            else:
                entity_id = entities.resolve_email_or_phone(conn, msg.sender)
                if (entity_id is None
                        and not entities.is_ignored(conn, "whatsapp", msg.sender)):
                    db.record_unmatched(conn, "whatsapp", msg.sender)
                    unmatched += 1
        mid = _message_id(chat, msg, seq)
        new = db.upsert_message(
            conn,
            message_id=mid,
            thread_id=thread_id,
            source="whatsapp",
            ts=msg.ts,
            sender=msg.sender,
            sender_entity_id=entity_id,
            is_user=is_user,
            is_system=msg.is_system,
            recipients=None,
            subject=None,
            body=msg.body,
            chat_name=chat,
        )
        # Link entity even on re-import — the registry may have grown.
        if entity_id is not None:
            db.link_message_entity(conn, mid, entity_id, "sender")
        if new:
            inserted += 1
        else:
            skipped += 1
    conn.commit()
    return {
        "chat": chat,
        "parsed": len(messages),
        "inserted": inserted,
        "skipped_duplicates": skipped,
        "unmatched_senders": unmatched,
        "span": (first_ts, last_ts),
    }
