# Grand Vizier

A local-first advisor for external relations. It ingests Gmail, Google
Calendar, and WhatsApp chat exports into a local corpus, maintains dossiers on
every person and organization you deal with, and gives an AI advisor (Devin,
running in this repo) the material to advise you against your stated strategic
objective.

It is the brain, not the hands: **all Google access is read-only** and the
system has no ability to send anything, ever. You send the mail; it does the
thinking.

## Layout

| Path | What |
|---|---|
| `ingest/` | Python package: sync, parsers, digest, CLI |
| `relationships/_registry.yaml` | Canonical entity registry (emails, phones, WA names) |
| `relationships/<slug>.md` | One dossier per entity — you write the top, sync regenerates the bottom |
| `strategy/objective.md` | Your grand strategic objective — fill this in first |
| `data/` | **Private, gitignored**: SQLite corpus, raw exports, OAuth token |
| `briefings/` | Digests and generated briefs |
| `.devin/skills/` | Advisor workflows (`/sync`, `/briefing`, `/meeting-prep`, …) |

## Setup

### 1. Python environment

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

### 2. Google Cloud OAuth (one-time, ~5 min)

1. Go to [Google Cloud Console](https://console.cloud.google.com) → create a
   project (e.g. `grand-vizier`).
2. Enable **Gmail API** and **Google Calendar API** (APIs & Services → Library).
3. APIs & Services → OAuth consent screen → External → fill in name/email.
   Add scopes: `gmail.readonly`, `calendar.readonly`. Add yourself as a test
   user.
4. APIs & Services → Credentials → Create Credentials → OAuth client ID →
   **Desktop app** → download the JSON.
5. Save it as `data/credentials.json`.

First `vizier sync` opens a browser consent flow and caches
`data/token.json`. Both files are gitignored and stay local.

### 3. Configure yourself

Edit `config.yaml` — your own email addresses and WhatsApp display name, so
the system knows which messages are outbound. Set `whatsapp_day_first` for
your locale (`true` = DD/MM, `false` = MM/DD).

Edit `relationships/_registry.yaml` — add the people and orgs you deal with.
Unknown senders get logged to `vizier unmatched`; the registry is how the
corpus learns who's who. Resolution is deterministic — it never guesses.

Edit `strategy/objective.md` — this is the document every piece of advice is
weighed against. Without it, the advisor has no compass.

## Daily use

```bash
.venv/bin/vizier sync        # pull new mail + calendar events (incremental)
.venv/bin/vizier digest      # what changed, what needs attention, refresh dossiers
.venv/bin/vizier unmatched   # senders awaiting registry mapping
.venv/bin/vizier entities    # registry + traffic counts
.venv/bin/vizier search "…"  # full-text search the corpus
.venv/bin/vizier doctor      # auth/db/registry health check
```

WhatsApp: in the app → chat → ⋮ → More → Export chat → Without media. Drop
the `.txt`/`.zip` into `data/raw/whatsapp/`, then:

```bash
.venv/bin/vizier import-wa "data/raw/whatsapp/WhatsApp Chat with Jane.txt"
```

### Scheduled digest (cron)

```cron
# every morning at 07:30 — refresh corpus + digest + dossier activity blocks
30 7 * * * cd /home/jen/Desktop/Grand_Vizier && .venv/bin/vizier sync && .venv/bin/vizier digest
```

Then just ask questions in a Devin session: "how do I handle Jane?", "prep me
for tomorrow's meeting", "/briefing".

## Notes & limits

- **WhatsApp timestamps** carry no timezone — they're stored as the exporting
  phone's local time. Ordering within a chat is exact; cross-source ordering
  vs. Gmail may differ by a timezone offset.
- **Re-attribution**: messages already imported keep their original entity
  link. After adding identifiers to the registry, `vizier sync --full`
  re-resolves during re-crawl (WhatsApp re-imports are idempotent by
  content-hash).
- **Privacy**: everything lives on this machine. `data/` and credentials are
  gitignored. If you ever push this repo to a remote, verify `.gitignore`
  held.
