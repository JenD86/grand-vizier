"""Google OAuth for read-only Gmail + Calendar access.

Requires data/credentials.json — a "Desktop app" OAuth client downloaded from
Google Cloud Console (see README). First run opens a browser consent flow and
caches the token at data/token.json. Scopes are read-only by design: this
system can never send, delete, or modify anything in your accounts.
"""

import json

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from . import config


def get_credentials() -> Credentials:
    creds = None
    if config.TOKEN_PATH.exists():
        # A token granted before SCOPES grew (e.g. drive.readonly added later)
        # stays "valid" but will 403 — force re-consent when scopes are missing.
        granted = set(json.loads(config.TOKEN_PATH.read_text()).get("scopes") or [])
        if set(config.SCOPES) <= granted:
            creds = Credentials.from_authorized_user_file(
                str(config.TOKEN_PATH), config.SCOPES
            )
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        if not config.CREDENTIALS_PATH.exists():
            raise FileNotFoundError(
                f"Missing {config.CREDENTIALS_PATH} — download a Desktop-app "
                "OAuth client from Google Cloud Console (see README)."
            )
        flow = InstalledAppFlow.from_client_secrets_file(
            str(config.CREDENTIALS_PATH), config.SCOPES
        )
        creds = flow.run_local_server(port=0)
    config.ensure_dirs()
    config.TOKEN_PATH.write_text(creds.to_json())
    return creds
