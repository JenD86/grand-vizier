"""Grand Vizier CLI.

    vizier sync [--full] [--source gmail|calendar]   pull new mail + events
    vizier import-wa <file> [--chat NAME]            import a WhatsApp export
    vizier digest                                    write today's digest + refresh dossiers
    vizier search <query>                            full-text search the corpus
    vizier entities                                  list registry entities + traffic counts
    vizier unmatched                                 senders awaiting registry mapping
    vizier doctor                                    check credentials, db, registry health
"""

import argparse
import sys
from pathlib import Path

from . import config, db, digest, entities


def _conn():
    config.ensure_dirs()
    return db.connect()


def cmd_sync(args) -> int:
    conn = _conn()
    entities.sync_registry(conn)
    purged = entities.purge_ignored(conn) + entities.purge_user_senders(conn)
    marked = entities.mark_user_messages(conn)
    relinked = entities.reattribute_messages(conn)
    if purged:
        print(f"purged {purged} ignored/self senders from the unmatched queue")
    if marked:
        print(f"marked {marked} existing messages as yours")
    if relinked["senders"]:
        print(f"re-attributed {relinked['senders']} senders / "
              f"{relinked['recipients']} recipients to registry entities")
    sources = ([args.source] if args.source
               else ["gmail", "calendar", "whatsapp", "repos", "drive"])
    for source in sources:
        if source == "gmail":
            from . import gmail_sync
            stats = gmail_sync.sync(conn, full=args.full)
        elif source == "calendar":
            from . import calendar_sync
            stats = calendar_sync.sync(conn, full=args.full)
        elif source == "whatsapp":
            from . import whatsapp_live
            stats = whatsapp_live.ingest(conn)
        elif source == "repos":
            from . import repos
            stats = repos.sync(conn)
        elif source == "drive":
            from . import drive_sync
            stats = drive_sync.sync(conn)
        else:
            print(f"unknown source: {source}", file=sys.stderr)
            return 2
        print(f"{source}: {stats['mode']} — {stats}")
    print("\nRun `vizier digest` to see what needs attention.")
    return 0


def cmd_import_wa(args) -> int:
    from . import whatsapp
    conn = _conn()
    entities.sync_registry(conn)
    entities.purge_ignored(conn)
    entities.purge_user_senders(conn)
    path = Path(args.file)
    if not path.exists():
        print(f"not found: {path}", file=sys.stderr)
        return 2
    stats = whatsapp.import_export(conn, path, chat_name=args.chat)
    print(f"chat: {stats['chat']}")
    print(f"parsed {stats['parsed']} messages — {stats['inserted']} new, "
          f"{stats['skipped_duplicates']} duplicates, "
          f"{stats['unmatched_senders']} unmatched senders")
    if stats["span"][0]:
        print(f"span: {stats['span'][0][:10]} → {stats['span'][1][:10]}")
    return 0


def cmd_digest(args) -> int:
    conn = _conn()
    out = digest.run(conn)
    print(f"wrote {out}")
    print()
    print(out.read_text())
    return 0


def cmd_brief(args) -> int:
    from . import brief
    conn = _conn()
    entities.sync_registry(conn)
    stats = brief.run(conn)
    print(f"brief: {stats['words']} words → {stats['path']}")
    if stats.get("sent"):
        print("sent to Telegram.")
    return 0


def cmd_search(args) -> int:
    conn = _conn()
    for r in db.search(conn, args.query, limit=args.limit):
        print(f"[{r['source']}] {r['ts'][:16]} {r['sender'] or ''}")
        print(f"    {r['snippet']}")
    return 0


def cmd_entities(args) -> int:
    conn = _conn()
    entities.sync_registry(conn)
    for e in entities.all_entities(conn):
        n = conn.execute(
            "SELECT COUNT(*) c FROM message_entities WHERE entity_id = ?", (e["id"],)
        ).fetchone()["c"]
        last = conn.execute(
            """SELECT MAX(m.ts) t FROM message_entities me
               JOIN messages m ON m.id = me.message_id WHERE me.entity_id = ?""",
            (e["id"],),
        ).fetchone()["t"]
        print(f"{e['slug']:24} {e['name']:24} {e['tier'] or '—':12} "
              f"{n:5} msgs   last: {(last or 'never')[:10]}")
    return 0


def _domain_of(sender: str) -> str:
    return sender.rsplit("@", 1)[1].lower() if "@" in sender else sender


def cmd_unmatched(args) -> int:
    conn = _conn()
    rows = entities.unresolved_senders(conn)
    if not rows:
        print("All senders resolved.")
        return 0
    # Group by domain — the interesting question is usually "which sites are
    # mailing me", and whole domains triage in one line.
    by_domain: dict[str, list] = {}
    for r in rows:
        by_domain.setdefault(_domain_of(r["sender"]), []).append(r)
    for domain in sorted(by_domain, key=lambda d: -sum(r["count"] for r in by_domain[d])):
        group = by_domain[domain]
        total = sum(r["count"] for r in group)
        print(f"\n{domain}  ({len(group)} senders, {total}×)")
        for r in group:
            print(f"  [{r['source']:8}] {r['sender']:44} {r['count']:3}×  last {r['last_seen'][:10]}")
    print("\n`vizier ignore <sender-or-domain>` to silence, or add real contacts")
    print("to relationships/_registry.yaml, then re-run `vizier sync`.")
    return 0


def cmd_ignore(args) -> int:
    added, rejected = entities.add_ignored(args.senders)
    for kind, vals in added.items():
        for v in vals:
            print(f"ignored ({kind}): {v}")
    for v in rejected:
        print(f"refused: {v} is a freemail domain — ignore individual senders instead")
    conn = _conn()
    purged = entities.purge_ignored(conn) + entities.purge_user_senders(conn)
    if purged:
        print(f"purged {purged} matching rows from the unmatched queue")
    return 0


def cmd_triage(args) -> int:
    """Interactive walk of the unmatched queue, grouped by domain.
    --auto applies the staleness rule: ignore senders never replied to whose
    last message is older than STALE_DAYS. --dry-run classifies without
    writing."""
    if args.auto or args.dry_run:
        from . import triage as triage_mod
        conn = _conn()
        result = triage_mod.auto_triage(conn, apply=args.auto)
        c = result["classified"]
        print(f"keep: {len(c['keep'])} senders (replied, fresh, calendar, or whatsapp)")
        print(f"ignore candidates: {len(c['ignore'])} senders "
              f"→ {len(result['ignore_entries'])} ignore entries")
        if args.dry_run:
            for e in result["ignore_entries"][:40]:
                print(f"  would ignore: {e}")
            if len(result["ignore_entries"]) > 40:
                print(f"  … and {len(result['ignore_entries']) - 40} more")
        else:
            purged = result["purged"]
            print(f"wrote ignores, purged {purged} rows from the unmatched queue")
        if result["domain_suggestions"]:
            print("\ndomains with ≥3 ignorable senders — review before "
                  "upgrading to domain-level ignores:")
            for d in result["domain_suggestions"][:20]:
                print(f"  vizier ignore {d}")
        return 0
    conn = _conn()
    rows = entities.unresolved_senders(conn)
    if not rows:
        print("Nothing to triage — all senders resolved.")
        return 0
    by_domain: dict[str, list] = {}
    for r in rows:
        by_domain.setdefault(_domain_of(r["sender"]), []).append(r)
    domains = sorted(by_domain, key=lambda d: -sum(r["count"] for r in by_domain[d]))
    print(f"{len(rows)} unmatched senders across {len(domains)} domains.\n"
          "[d] ignore domain · [i] ignore all senders listed · [s]kip · [q]uit\n")
    ignored: list[str] = []
    for domain in domains:
        group = by_domain[domain]
        total = sum(r["count"] for r in group)
        print(f"{domain}  ({len(group)} senders, {total}×)")
        for r in group[:8]:
            print(f"   {r['sender']:50} {r['count']:3}×")
        if len(group) > 8:
            print(f"   … and {len(group) - 8} more")
        try:
            choice = input("? ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            break
        if choice == "q":
            break
        if (choice == "d" and all("@" in r["sender"] for r in group)
                and not entities.is_freemail_domain(domain)):
            ignored.append(domain)
        elif choice == "i":
            ignored.extend(r["sender"] for r in group)
        # 's' or anything else: skip
    if ignored:
        entities.add_ignored(ignored)
        purged = entities.purge_ignored(conn) + entities.purge_user_senders(conn)
        print(f"\nignored {len(ignored)} entries, purged {purged} rows.")
    else:
        print("\nnothing ignored.")
    return 0


def cmd_pull_corpus(args) -> int:
    from . import corpus_sync
    stats = corpus_sync.pull(host=args.host, repo=args.repo)
    for k, v in stats.items():
        print(f"{k:22} {v}")
    print("\nRun `vizier digest` to see what the fresh corpus says.")
    return 0


def cmd_doctor(args) -> int:
    ok = True
    print(f"repo:            {config.ROOT}")
    print(f"db:              {config.DB_PATH} "
          f"({'exists' if config.DB_PATH.exists() else 'will be created on first sync'})")
    conn = _conn()
    counts = {t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
              for t in ("entities", "messages", "threads", "events", "unmatched_senders")}
    print(f"corpus:          {counts}")
    n = entities.sync_registry(conn)
    print(f"registry:        {n} entities from {config.REGISTRY_PATH}")
    creds = config.CREDENTIALS_PATH
    print(f"credentials.json: {'found' if creds.exists() else 'MISSING — see README'}")
    if not creds.exists():
        ok = False
    if config.TOKEN_PATH.exists():
        try:
            from .google_auth import get_credentials
            c = get_credentials()
            print(f"token.json:       valid (scopes: {','.join(s.rsplit('/', 1)[-1] for s in c.scopes or [])})")
        except Exception as e:
            print(f"token.json:       INVALID — {e}")
            ok = False
    else:
        print("token.json:       not yet (created on first sync — browser consent)")
    user = config.user_identifiers()
    if not user["emails"] and not user["wa_names"]:
        print("config.yaml:      WARNING — no user identifiers set; "
              "inbound/outbound classification won't work")
        ok = False
    else:
        print(f"config.yaml:      {len(user['emails'])} user emails, {len(user['wa_names'])} WA names")
    cfg = config.load_config()
    if not cfg.get("user"):
        ok = False
    return 0 if ok else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="vizier", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sync", help="pull new mail + calendar events")
    s.add_argument("--full", action="store_true", help="ignore cursors, re-crawl")
    s.add_argument("--source",
                   choices=["gmail", "calendar", "whatsapp", "repos", "drive"])
    s.set_defaults(fn=cmd_sync)

    s = sub.add_parser("import-wa", help="import a WhatsApp chat export (.txt/.zip)")
    s.add_argument("file")
    s.add_argument("--chat", help="override chat name (default: from filename)")
    s.set_defaults(fn=cmd_import_wa)

    s = sub.add_parser("digest", help="write today's digest + refresh dossier activity")
    s.set_defaults(fn=cmd_digest)

    s = sub.add_parser("brief",
                       help="generate LLM strategic briefing and send to Telegram")
    s.set_defaults(fn=cmd_brief)

    s = sub.add_parser("search", help="full-text search the corpus")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("entities", help="list entities and traffic counts")
    s.set_defaults(fn=cmd_entities)

    s = sub.add_parser("unmatched", help="senders awaiting registry mapping")
    s.set_defaults(fn=cmd_unmatched)

    s = sub.add_parser("ignore", help="add senders/domains to the ignore list")
    s.add_argument("senders", nargs="+",
                   help="emails, domains, phone numbers, or WhatsApp names")
    s.set_defaults(fn=cmd_ignore)

    s = sub.add_parser("triage", help="interactively ignore noise senders")
    s.add_argument("--auto", action="store_true",
                   help="auto-ignore senders never read AND never replied to")
    s.add_argument("--dry-run", action="store_true",
                   help="show what --auto would ignore without writing")
    s.set_defaults(fn=cmd_triage)

    s = sub.add_parser("pull-corpus",
                       help="merge a remote machine's corpus into this one via SSH")
    s.add_argument("host", nargs="?", help="ssh target (default: collector.host)")
    s.add_argument("--repo", help="repo path on remote (default: collector.repo)")
    s.set_defaults(fn=cmd_pull_corpus)

    s = sub.add_parser("doctor", help="check auth, db, and registry health")
    s.set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
