"""Index prose documents (markdown) from repo mirrors into the corpus FTS.

Makes `vizier search` cover org prose — articles, READMEs, design docs —
alongside mail and WhatsApp. Indexing is content-hash incremental: files are
re-read each sync but unchanged bodies skip the FTS write.
"""

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config, db

# Directory parts that never carry prose we care about.
_SKIP_DIRS = {".git", "node_modules", "vendor", "dist", "build", "public",
              "themes", ".venv", "__pycache__"}

_EXT = {".md", ".markdown", ".mdx", ".txt"}

_FM_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_TITLE_RE = re.compile(r"^title\s*:\s*[\"']?(.+?)[\"']?\s*$", re.MULTILINE)
_H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)


def _title(text: str, fallback: str) -> str:
    """Frontmatter title, else first H1, else filename."""
    m = _FM_RE.match(text)
    if m:
        t = _TITLE_RE.search(m.group(1))
        if t:
            return t.group(1).strip()
    h = _H1_RE.search(text)
    return h.group(1).strip() if h else fallback


def _walk(repo_dir: Path):
    for path in sorted(repo_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in _EXT:
            continue
        rel = path.relative_to(repo_dir)
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel.parts):
            continue
        yield rel, path


def index_repo(conn: sqlite3.Connection, repo_dir: Path, repo: str) -> dict:
    """(Re)index one repo's prose docs. Returns {indexed, pruned}."""
    keep: set[str] = set()
    indexed = 0
    for rel, path in _walk(repo_dir):
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        doc_id = f"repo:{repo}:{rel}"
        keep.add(doc_id)
        if db.upsert_document(
            conn,
            document_id=doc_id,
            repo=repo,
            path=str(rel),
            title=_title(body, path.stem),
            sha=hashlib.sha1(body.encode()).hexdigest(),
            modified_ts=datetime.fromtimestamp(
                path.stat().st_mtime, tz=timezone.utc
            ).isoformat(),
            body=body,
        ):
            indexed += 1
    pruned = db.prune_documents(conn, keep, source="repo", repo=repo)
    conn.commit()
    return {"indexed": indexed, "pruned": pruned}
