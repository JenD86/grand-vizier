---
name: whatsapp-import
description: Import a WhatsApp chat export from data/raw/whatsapp/
argument-hint: "[filename]"
allowed-tools:
  - exec
  - read
---

Import a WhatsApp "Export chat" file into the corpus.

1. List `data/raw/whatsapp/` — if multiple files and no argument, show them
   and ask which to import.
2. Run `.venv/bin/vizier import-wa "data/raw/whatsapp/<file>"`.
   Filename convention "WhatsApp Chat with <Name>.txt" sets the chat name;
   use `--chat` to override.
3. Report stats: messages parsed, new vs. duplicate, span.
4. Check `.venv/bin/vizier unmatched` — new senders in this chat need
   registry entries. Ask the user to identify them (offer `/relationship`).
5. If dates look wrong (imported messages landing in impossible order), the
   day-first setting may be flipped — check `whatsapp_day_first` in
   `config.yaml` and tell the user.
6. Offer to run `.venv/bin/vizier digest` to refresh the activity view.
