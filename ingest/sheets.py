"""Fetch the warm-outreach pipeline sheet and feed it into briefings.

The sheet (data/sheets.yaml → spreadsheet_id) tracks Jen's most important
conversations with status, last-contact dates, and notes. `vizier brief`
includes it in the LLM prompt so the briefing can cross-reference sheet
status against actual corpus traffic — e.g. "marked Active but no reply
in 2 weeks."
"""

import json
import os
import urllib.request
from datetime import datetime, timezone

from . import config
from .google_auth import get_credentials
from googleapiclient.discovery import build

SHEET_ID = "1Rx_MGlzqr5EO96CIXBYsdAvvjwktgHlVakHDCm-USwc"
WARM_SHEET = "Warm outreach"


def fetch_warm_outreach() -> list[dict]:
    """Return warm-outreach rows as dicts. Empty list on any failure."""
    try:
        svc = build("sheets", "v4", credentials=get_credentials(),
                    cache_discovery=False)
        resp = svc.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"{WARM_SHEET}!A1:H200"
        ).execute()
        rows = resp.get("values", [])
        if len(rows) < 2:
            return []
        headers = rows[0]
        out = []
        for r in rows[1:]:
            row = dict(zip(headers, r + [""] * (len(headers) - len(r))))
            if not row.get("Contact") or not row.get("Contact").strip():
                continue
            out.append(row)
        return out
    except Exception:
        return []


def warm_outreach_summary() -> str:
    """Markdown summary of the warm-outreach sheet for the briefing prompt."""
    rows = fetch_warm_outreach()
    if not rows:
        return "(warm outreach sheet unavailable)"
    active = [r for r in rows if r.get("Status", "").strip() == "Active"]
    paused = [r for r in rows if r.get("Status", "").strip() == "Paused"]
    lines = [f"### Warm outreach pipeline ({len(active)} active, "
             f"{len(paused)} paused, {len(rows) - len(active) - len(paused)} dead)\n"]
    if active:
        lines.append("**Active contacts:**")
        for r in active:
            name = r.get("Contact", "?")
            company = r.get("Company", "")
            email = r.get("Contact", "")  # 3rd col is the email
            last = r.get("Last contact date", "?")
            notes = r.get("Notes", "").strip()[:120]
            lines.append(f"- {name} ({company}) — last: {last} — {notes}")
        lines.append("")
    if paused:
        lines.append(f"**Paused:** {len(paused)} contacts (not urgent, "
                     "listed for context)")
        for r in paused[:10]:
            name = r.get("Contact", "?")
            last = r.get("Last contact date", "?")
            lines.append(f"- {name} — last: {last}")
        if len(paused) > 10:
            lines.append(f"- … and {len(paused) - 10} more")
    return "\n".join(lines)
