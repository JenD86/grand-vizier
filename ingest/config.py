"""Paths, environment, and user preferences for Grand Vizier."""

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
WA_INBOX = RAW_DIR / "whatsapp"
WA_LIVE_DIR = RAW_DIR / "whatsapp-live"
DB_PATH = DATA_DIR / "store.sqlite"
RELATIONSHIPS_DIR = ROOT / "relationships"
REGISTRY_PATH = RELATIONSHIPS_DIR / "_registry.yaml"
BRIEFINGS_DIR = ROOT / "briefings"
STRATEGY_PATH = ROOT / "strategy" / "objective.md"
CONFIG_PATH = ROOT / "config.yaml"

TOKEN_PATH = DATA_DIR / "token.json"
CREDENTIALS_PATH = Path(os.environ.get("GV_CREDENTIALS", DATA_DIR / "credentials.json"))

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]

DRIVE_MANIFEST = DATA_DIR / "drive_folders.txt"


def ensure_dirs() -> None:
    for d in (DATA_DIR, RAW_DIR, WA_INBOX, WA_LIVE_DIR, BRIEFINGS_DIR,
              RELATIONSHIPS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            return yaml.safe_load(f) or {}
    return {}


def user_identifiers(cfg: dict | None = None) -> dict:
    """Return {'emails': set, 'wa_names': set} identifying the user themselves."""
    cfg = cfg or load_config()
    user = cfg.get("user") or {}
    return {
        "emails": {e.strip().lower() for e in user.get("emails") or []},
        "wa_names": {n.strip() for n in user.get("wa_names") or []},
    }
