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


def cmd_unmatched(args) -> int:
    conn = _conn()
    rows = entities.unresolved_senders(conn)
    if not rows:
        print("All senders resolved.")
        return 0
    for r in rows:
        print(f"[{r['source']:8}] {r['sender']:40} {r['count']:4}×  last {r['last_seen'][:10]}")
    print("\nAdd these to relationships/_registry.yaml, then re-run `vizier sync`.")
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

    s = sub.add_parser("search", help="full-text search the corpus")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("entities", help="list entities and traffic counts")
    s.set_defaults(fn=cmd_entities)

    s = sub.add_parser("unmatched", help="senders awaiting registry mapping")
    s.set_defaults(fn=cmd_unmatched)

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
