"""Google Drive → documents FTS sync.

Reads folder ids/URLs from data/drive_folders.txt, walks them recursively
(read-only), exports Google Docs/Sheets/Slides to text, downloads plain-text
and PDF files (text extracted via pdftotext), and indexes everything into
the same `documents` corpus as repo prose — so `vizier search` covers Drive
content alongside mail, WhatsApp, and repos.

Change detection: Drive's md5Checksum for binary files, modifiedTime for
Google-native files (which have no checksum). Re-export only happens when a
file's key changes.
"""

import io
import re
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from . import config, db
from .google_auth import get_credentials

_FOLDER = "application/vnd.google-apps.folder"
_EXPORTS = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
    "application/vnd.google-apps.drawing": "text/plain",
}
_DOWNLOAD_TEXT = {"text/plain", "text/markdown", "text/csv",
                  "application/json", "text/html"}
_MAX_BYTES = 30 * 1024 * 1024  # skip huge binaries

_FOLDER_ID_RE = re.compile(r"(?:folders/)?([-\w]{20,})")

_FIELDS = ("nextPageToken, files(id,name,mimeType,modifiedTime,"
           "md5Checksum,size,parents)")


def _service():
    return build("drive", "v3", credentials=get_credentials(),
                 cache_discovery=False)


def manifest() -> list[str]:
    if not config.DRIVE_MANIFEST.exists():
        return []
    return [_FOLDER_ID_RE.search(l).group(1)
            for l in config.DRIVE_MANIFEST.read_text().splitlines()
            if _FOLDER_ID_RE.search(l)]


def _list_children(svc, folder_id: str):
    page = None
    while True:
        resp = svc.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields=_FIELDS, pageSize=1000, pageToken=page,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute()
        yield from resp.get("files", [])
        page = resp.get("nextPageToken")
        if not page:
            break


def _download(svc, file_id: str) -> bytes:
    buf = io.BytesIO()
    dl = MediaIoBaseDownload(buf, svc.files().get_media(fileId=file_id))
    done = False
    while not done:
        _, done = dl.next_chunk()
    return buf.getvalue()


def _pdf_text(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
        tmp.write(data)
        tmp.flush()
        r = subprocess.run(["pdftotext", "-layout", tmp.name, "-"],
                           capture_output=True, text=True, timeout=120)
    return r.stdout if r.returncode == 0 else ""


def _body_for(svc, f: dict) -> str | None:
    """File body for indexing, or None if we can't extract text."""
    mime, size = f["mimeType"], int(f.get("size") or 0)
    if size > _MAX_BYTES:
        return None
    if mime in _EXPORTS:
        resp = svc.files().export(fileId=f["id"],
                                  mimeType=_EXPORTS[mime]).execute()
        return resp if isinstance(resp, str) else resp.decode("utf-8", "replace")
    if mime == "application/pdf":
        return _pdf_text(_download(svc, f["id"]))
    if mime in _DOWNLOAD_TEXT or mime.startswith("text/"):
        return _download(svc, f["id"]).decode("utf-8", "replace")
    return None


def sync(conn: sqlite3.Connection) -> dict:
    svc = _service()
    stats = {"mode": "drive", "folders": 0, "files": 0, "indexed": 0,
             "skipped": 0, "pruned": 0, "failed": 0}
    keep: set[str] = set()
    for root in manifest():
        stats["folders"] += 1
        try:
            root_meta = svc.files().get(
                fileId=root, fields="name", supportsAllDrives=True).execute()
        except Exception as e:
            stats["failed"] += 1
            print(f"drive: cannot read folder {root}: {e}")
            continue
        queue = [(root, root_meta.get("name", root))]
        while queue:
            folder_id, prefix = queue.pop()
            try:
                children = list(_list_children(svc, folder_id))
            except Exception:
                stats["failed"] += 1
                continue
            for f in children:
                rel = f"{prefix}/{f['name']}"
                if f["mimeType"] == _FOLDER:
                    queue.append((f["id"], rel))
                    continue
                stats["files"] += 1
                doc_id = f"drive:{f['id']}"
                keep.add(doc_id)
                # Google-native files lack md5Checksum — fall back to mtime.
                key = f.get("md5Checksum") or f.get("modifiedTime", "")
                row = conn.execute(
                    "SELECT sha FROM documents WHERE id = ?", (doc_id,)
                ).fetchone()
                if row and row["sha"] == key:
                    continue
                try:
                    body = _body_for(svc, f)
                except Exception:
                    stats["failed"] += 1
                    continue
                if not body or not body.strip():
                    stats["skipped"] += 1
                    continue
                if db.upsert_document(
                    conn, document_id=doc_id, source="drive", path=rel,
                    title=f["name"], sha=key,
                    modified_ts=f.get("modifiedTime", ""), body=body,
                ):
                    stats["indexed"] += 1
        conn.commit()
    stats["pruned"] = db.prune_documents(conn, keep, source="drive")
    conn.commit()
    return stats
