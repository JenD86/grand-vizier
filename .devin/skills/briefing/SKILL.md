---
name: briefing
description: Strategic briefing — state of the board and recommended moves
allowed-tools:
  - exec
  - read
  - grep
  - write
---

Produce a strategic briefing and save it to `briefings/YYYY-MM-DD.md`.

Steps:

1. Run `.venv/bin/vizier digest` first so the digest + dossier AUTO blocks
   are fresh.
2. Read `strategy/objective.md`, the latest digest, and recent briefs in
   `briefings/` for continuity (don't re-litigate settled calls).
3. Identify the entities that matter right now: anyone in "awaiting reply",
   upcoming meetings, recently active threads touching objective priorities.
   Read their dossiers; query `data/store.sqlite` for more context where the
   dossier is thin.
4. Write the briefing:

   ## Briefing — YYYY-MM-DD
   ### State of the board
   One short paragraph per arena (sales / fundraising / brand / other):
   what's moving, what's stalled, what changed since last brief.
   ### Needs attention now
   Numbered list, most urgent first. Each item: the fact, the stakes vs.
   the objective, the recommended move.
   ### Relationships going cold
   Entities the objective cares about with no recent touch — name them,
   suggest a reason to reach out.
   ### Watch list
   Things to monitor but not act on yet.

5. End with 2–3 questions for the user where your information is weakest.
   The brief is only as good as what the dossiers know — say what you don't.

Tone: direct, opinionated, specific. Cite threads and dates. No filler.
