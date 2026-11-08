"""Generate a strategic briefing via OpenRouter and deliver it to Telegram.

Run as `vizier brief` (or chained after `vizier sync` in the daily timer).
The briefing is built by an LLM against `strategy/objective.md`, the latest
deterministic digest, and recent dossier activity — same material the
in-session `/briefing` skill uses, but produced headless and pushed to your
phone. Also saved to `briefings/YYYY-MM-DD.brief.md` for the record.

Both the LLM call and Telegram use stdlib urllib — no new dependencies.
"""

import json
import os
import sqlite3
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import config, db, digest, entities, sheets

MODEL = "openai/gpt-4o-mini"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"

SYSTEM_PROMPT = """\
You are the Grand Vizier: an incisive advisor to Jen, CEO of Eigenform AI.
Your job is to produce a daily strategic briefing against the stated
objective. Be direct, opinionated, specific. Cite threads and dates when
you have them. No filler, no hedging, no corporate tone.

Push back when something contradicts the objective. Surface drift (relationships
going cold, open threads aging). Prioritize ruthlessly — the user is busy.

Format as Markdown, Telegram-friendly (no tables, keep sections short).
Length: 300–600 words. Structure:

## Briefing — {date}
### State of the board
One short paragraph: what's moving, what's stalled, what changed today.
### Needs attention now
Numbered list, most urgent first. Each item: the fact, the stakes vs. the
objective, the recommended move.
### Going cold
Entities the objective cares about with no recent touch — name them, suggest
a reason to reach out.
### Watch list
Things to monitor but not act on yet (one line each).

End with 1–2 questions where your information is weakest."""


def _load_env() -> None:
    """Pick up .env if it isn't already in the environment (systemd runs
    don't source it)."""
    env_path = config.ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def _recent_briefs(n: int = 3) -> str:
    """Last few briefs so we don't re-litigate settled calls."""
    out = []
    for p in sorted(config.BRIEFINGS_DIR.glob("*.brief.md"), reverse=True)[:n]:
        out.append(f"--- {p.name} ---\n{p.read_text()[:1500]}")
    return "\n\n".join(out) or "(none yet)"


def _dossier_snippets(conn: sqlite3.Connection, n: int = 8) -> str:
    """Top entities by recent traffic — their curated dossier background."""
    rows = conn.execute(
        """SELECT e.slug, e.name, e.tier, e.dossier_path,
                  COUNT(me.message_id) AS msgs,
                  MAX(m.ts) AS last_ts
           FROM entities e
           JOIN message_entities me ON me.entity_id = e.id
           JOIN messages m ON m.id = me.message_id
           WHERE m.ts > datetime('now', '-14 days')
           GROUP BY e.id ORDER BY msgs DESC LIMIT ?""",
        (n,),
    ).fetchall()
    out = []
    for r in rows:
        path = Path(r["dossier_path"])
        bg = ""
        if path.exists():
            text = path.read_text()
            # Take everything above the AUTO block — the curated part.
            if digest.AUTO_START in text:
                bg = text.split(digest.AUTO_START)[0]
            else:
                bg = text[:800]
        out.append(f"### {r['name']} (tier: {r['tier'] or '—'}, {r['msgs']} msgs, last {r['last_ts'][:10]})\n{bg.strip()[:600]}")
    return "\n\n".join(out) or "(no recent entity traffic)"


def build_prompt(conn: sqlite3.Connection, now: str) -> str:
    """Assemble the user message: objective + digest + dossiers + prior briefs."""
    objective = config.STRATEGY_PATH.read_text().strip() if config.STRATEGY_PATH.exists() \
        else "(objective.md is empty — advice without an objective is noise)"
    # Fresh digest text (in-memory, not written to disk here)
    digest_text = digest.build_digest(conn, config.load_config(), now)
    dossiers = _dossier_snippets(conn)
    prior = _recent_briefs()
    warm = sheets.warm_outreach_summary()
    return f"""\
# Strategic objective
{objective}

# Today's deterministic digest
{digest_text}

# Active entities (last 14 days, curated dossier background)
{dossiers}

# Warm outreach pipeline (from Google Sheets)
{warm}

# Recent briefings (for continuity — don't re-litigate settled calls)
{prior}

Produce today's briefing. Cross-reference the warm outreach sheet against
actual corpus traffic in both directions:
- Active contacts with no recent reply in the corpus → flag as needing a push.
- Paused/Dead contacts who HAVE sent recent messages → flag as "re-engage
  and update the sheet to Active" — don't ignore them just because the sheet
  says Paused or Dead.
- Contacts whose last sheet date is stale vs. their last corpus message."""


def _llm_brief(prompt: str, now: str) -> str:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY not set (check .env)")
    body = json.dumps({
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT.format(date=now[:10])},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.6,
        "max_tokens": 1200,
    }).encode()
    req = urllib.request.Request(
        OPENROUTER_URL, data=body,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read())
    return data["choices"][0]["message"]["content"].strip()


def _send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
    # Telegram caps messages at 4096 chars; split if needed.
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)]
    for chunk in chunks:
        body = json.dumps({"chat_id": chat, "text": chunk,
                           "parse_mode": "Markdown"}).encode()
        req = urllib.request.Request(
            TELEGRAM_URL.format(token=token), data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            json.loads(resp.read())  # raise on error


def run(conn: sqlite3.Connection) -> dict:
    """Generate a briefing, save it, push it to Telegram. Returns stats."""
    _load_env()
    now = datetime.now(timezone.utc).isoformat()
    stats = {"mode": "brief", "date": now[:10]}

    # Refresh the deterministic digest + dossier AUTO blocks first so the
    # LLM sees fresh data.
    digest.run(conn)

    prompt = build_prompt(conn, now)
    brief = _llm_brief(prompt, now)
    stats["words"] = len(brief.split())

    out_path = config.BRIEFINGS_DIR / f"{now[:10]}.brief.md"
    out_path.write_text(brief)
    stats["path"] = str(out_path)

    _send_telegram(brief)
    stats["sent"] = True
    return stats
