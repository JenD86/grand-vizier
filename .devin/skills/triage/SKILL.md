---
name: triage
description: Classify unmatched senders — silence noise, surface real contacts
allowed-tools:
  - exec
  - read
  - edit
  - write
---

Triage the unmatched-senders queue. The user should not have to read 200
newsletter addresses to find the three humans that matter.

1. Run `.venv/bin/vizier unmatched` — the output is grouped by domain.
2. Classify each domain/sender:
   - **Noise** — newsletters, notifications, receipts, marketing, automated
     tooling, cold sales outreach. Add to `relationships/_ignored.yaml` via
     `.venv/bin/vizier ignore <domain>` (prefer domain-level entries — they
     catch the whole class: `substack.com`, `mail.anthropic.com`,
     `*.gov.sg` service addresses, etc.).
   - **Real people** — a human who might matter. Do NOT ignore them; list
     them for the user to identify, then offer `/relationship` to create
     dossiers + registry entries.
   - **Ambiguous** — a service address that might carry signal (e.g. a
     platform the company depends on). Ask the user rather than guessing;
     a wrong "ignore" silently drops future sightings.
3. Batch the ignores into as few `vizier ignore` calls as possible, then
   report: what you ignored (grouped), what needs identity (the real people),
   what was ambiguous.
4. Bias check before finalizing: when unsure whether a sender is a human,
   check the corpus — `vizier search "<domain>"` or query messages — before
   condemning them to the ignore list.
