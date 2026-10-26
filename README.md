# Grand Vizier

A local-first advisor for external relations. It ingests Gmail, Google
Calendar, and WhatsApp (via a live whatsmeow bridge, or manual chat exports)
into a local corpus, maintains dossiers on every person and organization you
deal with, and gives an AI advisor (Devin, running in this repo) the material
to advise you against your stated strategic objective.

It is the brain, not the hands: **all Google access is read-only** and the
system has no ability to send anything, ever. You send the mail; it does the
thinking.

## Layout

| Path | What |
|---|---|
| `ingest/` | Python package: sync, parsers, digest, CLI |
| `bridge/` | Go whatsmeow daemon → JSONL at `data/raw/whatsapp-live/` |
| `relationships/_registry.yaml` | Canonical entity registry (emails, phones, WA names) |
| `relationships/<slug>.md` | One dossier per entity — you write the top, sync regenerates the bottom |
| `strategy/objective.md` | Your grand strategic objective — fill this in first |
| `data/` | **Private, gitignored**: SQLite corpus, raw exports, OAuth token, repo mirrors |
| `data/repos/` | Local mirrors of org GitHub repos (manifest: `data/github_repos.txt`) |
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

### 4. WhatsApp bridge (live sync, optional but recommended)

`bridge/gv-whatsapp-bridge` is a small whatsmeow client that pairs as a
linked device and appends every message — live and history-sync — as JSONL
to `data/raw/whatsapp-live/`. `vizier sync` then folds them into the corpus.
Note: this uses the unofficial multi-device protocol (WhatsApp ToS risk —
small but real; it is read-only by construction since we never call send).

```bash
# build (needs Go >= 1.23; toolchain lives in ~/.local/toolchains)
cd bridge && ~/.local/toolchains/go1.26/bin/go build -o gv-whatsapp-bridge .

# first run: pair the device — QR PNG opens on your desktop, or use
#   --pair-phone 15551234567  to get an 8-char code instead
./gv-whatsapp-bridge --root "$(dirname "$PWD")"

# run always-on as a systemd user service
cp bridge/gv-whatsapp-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now gv-whatsapp-bridge
# survives logout too: sudo loginctl enable-linger $USER
```

Re-pair after a logout by deleting `data/wa-session/` and re-running.
Manual exports still work as a fallback (below).

## Daily use

```bash
.venv/bin/vizier sync        # pull new mail + events + WhatsApp live records
.venv/bin/vizier sync --source repos   # refresh data/repos/ mirrors (SSH keys)
.venv/bin/vizier digest      # what changed, what needs attention, refresh dossiers
.venv/bin/vizier unmatched   # senders awaiting registry mapping
.venv/bin/vizier entities    # registry + traffic counts
.venv/bin/vizier search "…"  # full-text search: mail + WhatsApp + repo docs
.venv/bin/vizier doctor      # auth/db/registry health check
```

WhatsApp: in the app → chat → ⋮ → More → Export chat → Without media. Drop
the `.txt`/`.zip` into `data/raw/whatsapp/`, then:

```bash
.venv/bin/vizier import-wa "data/raw/whatsapp/WhatsApp Chat with Jane.txt"
```

### Scheduled sync (systemd timer)

`vizier sync` (all sources) runs daily at 07:30 via systemd user timer:

```bash
cp ingest/grand-vizier-sync.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now grand-vizier-sync.timer
systemctl --user list-timers grand-vizier-sync   # next run
tail ~/.local/state/grand-vizier-sync.log         # logs
```

This covers repo freshness: `--source repos` `git pull --ff-only`s every
mirror and reindexes changed markdown into the search corpus, so updates
land within a day. For more frequent refreshes, add more `OnCalendar` lines
to the timer.

Then just ask questions in a Devin session: "how do I handle Jane?", "prep me
for tomorrow's meeting", "/briefing".

## Two-machine setup (collector + reader)

Designate one machine — the one that's on most — as the **collector**:
it runs the WhatsApp bridge, the gmail/calendar/drive syncs, and is the
single writer to `data/store.sqlite`. Other machines are **readers**:
they run Devin sessions against a pulled copy of the corpus.

On the reader machine, set `collector.host` / `collector.repo` in
`config.yaml`, then:

```bash
.venv/bin/vizier pull-corpus           # ssh snapshot + merge into local store
.venv/bin/vizier digest                # see what the fresh corpus says
```

The pull is a **merge**, not a replace — entities remap by slug across
machines, messages dedupe by content id, and local-only records (e.g. a
manual WhatsApp import done here) survive. It is idempotent; run it as
often as you like. Git carries the curated layer (registry, dossiers,
skills) — keep pulling/pushing the repo as usual.

Rules of the road:

- One writer per corpus. Run ingestion (bridge, `vizier sync`) on the
  collector; readers should pull, not sync — two machines hitting Gmail
  independently just burns quota and forks the corpus.
- `pull-corpus` is symmetric — run it on the collector pointing back at
  the laptop if you ever ingest something local that the collector lacks.
- Never copy `data/wa-session/` between machines: one WhatsApp pairing,
  one running instance.

## Notes & limits

- **WhatsApp timestamps**: live-bridge messages carry real UTC. Manual
  exports carry no timezone and are stored as the exporting phone's local
  time — intra-chat ordering exact, cross-source ordering may be off by an
  offset.
- **Gmail first run** only crawls the past year's *engaged* threads — threads
  containing a message you read or sent (`newer_than:1y {is:read in:sent}`).
  Unread piles and spam never enter the corpus.
- **Repo docs are searchable**: `vizier sync --source repos` indexes every
  `*.md`/`.txt` in the mirrors into the same FTS corpus as mail — articles,
  READMEs, and research write-ups included. Media is skipped (it's what makes
  `eigenform-articles` 260MB on disk; the text is ~85 small files).
- **Re-attribution**: messages already imported keep their original entity
  link. After adding identifiers to the registry, `vizier sync --full`
  re-resolves during re-crawl (WhatsApp re-imports are idempotent by
  content-hash).
- **Privacy**: everything lives on this machine. `data/` and credentials are
  gitignored. If you ever push this repo to a remote, verify `.gitignore`
  held.
