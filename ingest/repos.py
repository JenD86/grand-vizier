"""Local mirrors of org GitHub repos, for advisor read/search access.

`data/github_repos.txt` is the manifest — one URL per line, blank lines and
`#` or trailing "(deprecated)" annotations allowed. `vizier repos` clones
anything missing into `data/repos/<name>` and fast-forward fetches what
exists. Everything runs over the user's SSH keys; failures are reported,
never fatal.

Clones live under gitignored `data/` — same private-corpus treatment as the
mail corpus.
"""

import re
import sqlite3
import subprocess
from pathlib import Path

from . import config, documents

# Matches the org/name inside a URL even with trailing " (deprecated)" etc.
_URL_RE = re.compile(
    r"github\.com[:/](?P<full>[\w.-]+/[\w.-]+?)(?:\.git)?(?=\s|$|/)")


def manifest(path: Path | None = None) -> list[str]:
    """Repo full-names (org/name) parsed from github_repos.txt.
    Missing manifest = no repos configured — not an error."""
    path = path or config.DATA_DIR / "github_repos.txt"
    if not path.exists():
        return []
    repos = []
    for line in path.read_text().splitlines():
        m = _URL_RE.search(line.strip())
        if m:
            repos.append(m.group("full"))
    return repos


def _git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = {**__import__("os").environ,
           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=15"}
    return subprocess.run(["git", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=300)


def sync(conn: sqlite3.Connection | None = None) -> dict:
    """Clone missing repos, fetch+ff existing ones, then reindex prose docs
    (markdown) into the corpus FTS so `vizier search` covers them."""
    repos_dir = config.DATA_DIR / "repos"
    repos_dir.mkdir(parents=True, exist_ok=True)
    stats = {"mode": "repos", "cloned": 0, "updated": 0, "docs_indexed": 0,
             "docs_pruned": 0, "failed": []}
    for full in manifest():
        name = full.split("/")[-1]
        dest = repos_dir / name
        if not (dest / ".git").exists():
            r = _git(["clone", "--quiet", f"git@github.com:{full}.git", str(dest)])
            if r.returncode == 0:
                stats["cloned"] += 1
            else:
                stats["failed"].append(f"{name}: {r.stderr.strip()[:120]}")
                continue
        else:
            # pull --ff-only: fetch advances refs but the working tree is
            # what the indexer reads — must fast-forward it. Safe here
            # because mirrors are never committed into locally.
            r = _git(["pull", "--ff-only", "--quiet", "--prune"], cwd=dest)
            if r.returncode == 0:
                stats["updated"] += 1
            else:
                stats["failed"].append(f"{name}: {r.stderr.strip()[:120]}")
                continue
        if conn is not None:
            d = documents.index_repo(conn, dest, name)
            stats["docs_indexed"] += d["indexed"]
            stats["docs_pruned"] += d["pruned"]
    return stats
