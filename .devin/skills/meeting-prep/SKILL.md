---
name: meeting-prep
description: Prep for an upcoming meeting — dossiers, recent traffic, suggested posture
argument-hint: "[event or person name]"
allowed-tools:
  - exec
  - read
  - grep
---

Assemble a prep doc for the named meeting or, if no argument, the next
calendar event with external attendees.

1. Find the event: query `data/store.sqlite` —
   `SELECT * FROM events WHERE ts_start >= datetime('now') ORDER BY ts_start`
   — or search for the named person/entity.
2. For each external attendee with an entity, read their dossier
   (`relationships/<slug>.md`) and pull recent threads:
   `.venv/bin/vizier search "<name or topic>"` plus sqlite queries on
   `message_entities`/`messages` for the last month.
3. Read `strategy/objective.md` — prep is framed by what this meeting is for
   in the grand scheme.
4. Produce:

   ## Prep — <meeting title>, <datetime>
   ### Who's in the room
   One block per person: who they are, tier, relationship state, last
   meaningful exchange (date + what was said), their org's posture.
   ### What they want / what we want
   Best read on both sides' objectives for this meeting.
   ### Open loops
   Unanswered threads, promised follow-ups, anything you owe them or they
   owe you.
   ### Suggested posture
   Recommended stance, talking points, landmines to avoid, and the one
   outcome that makes this meeting a win.

If the person has no dossier or thin data, say so explicitly and ask the
user for background before the meeting — better flagged than bluffed.
