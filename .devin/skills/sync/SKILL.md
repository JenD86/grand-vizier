---
name: sync
description: Pull new Gmail/Calendar data and summarize what changed
allowed-tools:
  - exec
  - read
  - grep
---

Run a data sync and report what changed.

1. Run `.venv/bin/vizier sync`. If credentials are missing or the token is
   invalid, stop and tell the user — auth issues are theirs to fix.
2. Run `.venv/bin/vizier digest` — it writes `briefings/YYYY-MM-DD.digest.md`
   and refreshes the AUTO blocks in dossiers.
3. Run `.venv/bin/vizier unmatched`. If new senders appeared, list them and
   ask the user who they are, then offer to add them to
   `relationships/_registry.yaml` via the `/relationship` flow.
4. Summarize in plain language: who's active, what's awaiting reply, what's
   coming up. Flag anything that touches `strategy/objective.md` priorities.
   This is a report, not a briefing — don't make recommendations unless
   something is urgent.
