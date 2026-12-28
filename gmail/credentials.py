"""Google credentials. Every file here belongs to somebody else too and is only ever read.

Other programs refresh the token file and rewrite it. A refreshed access token therefore stays in memory, and the file
is read again when it changed.
"""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from .gmail_api import Ambiguous, AuthFailed, Unreachable, error_code, http_request

if TYPE_CHECKING:
    from .config import Settings

TOKEN_URI = "https://oauth2.googleapis.com/token"
PUBSUB_SCOPE = "https://www.googleapis.com/auth/pubsub"
EARLY_SECONDS = 120  # a token this close to its end is refreshed first


class TokenSource:
    """The access token of the mailbox. Safe from several threads: one refreshes, the others wait for it."""

    TIMEOUT = 20.0

    def __init__(self, token_file: Path, client_secret_file: Path):
        self._file, self._client_file = Path(token_file), Path(client_secret_file)
        self._lock = threading.Lock()
        self._seen: tuple[int, ...] | None = None  # what the file looked like when it was read
        self._grant: dict[str, str] = {}
        self._access, self._expiry = "", 0.0

    def get(self, refused: str = "") -> tuple[str, str]:
        """A usable access token, and what tells its sign-in from another one. Both are secrets. ``refused`` is a token
        that Gmail just answered with 401."""
        with self._lock:
            self._read(refused)
            if not self._usable(refused):
                grant = self._grant
                try:
                    self._refresh()
                except AuthFailed:
                    # Somebody may have signed in again, or got a new refresh token, since the file was read.
                    self._read(refused, again=True)
                    if self._grant == grant:
                        raise
                    if not self._usable(refused):
                        self._refresh()
            return self._access, self._grant["refresh_token"] or self._access

    def _usable(self, refused: str) -> bool:
        return self._access not in ("", refused) and time.time() < self._expiry - EARLY_SECONDS

    def _read(self, refused: str, *, again: bool = False) -> None:
        """Take over what is in the file, if it changed. Never opens it for writing."""
        try:
            stat = self._file.stat()
            seen = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            if seen == self._seen and not again:
                return
            data = json.loads(self._file.read_bytes())
            grant = {key: str(data.get(key) or "") for key in ("refresh_token", "client_id", "client_secret")}
            grant["token_uri"] = str(data.get("token_uri") or TOKEN_URI)
            if not (grant["client_id"] and grant["client_secret"]):
                client = json.loads(self._client_file.read_bytes())
                client = client.get("installed") or client["web"]
                grant |= {key: str(client[key]) for key in ("client_id", "client_secret")}
            access, expiry = str(data.get("token") or ""), _epoch(data.get("expiry"))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            if self._grant:  # it may be in the middle of being rewritten; what we have still works
                return
            raise AuthFailed(0, "token_file_unreadable") from None
        if grant != self._grant or not self._usable(refused):
            self._access, self._expiry = access, expiry
        self._seen, self._grant = seen, grant

    def _refresh(self) -> None:
        """Get a new access token. Unreachable for every passing trouble: whatever was wanted from Gmail was not
        asked for yet."""
        if not self._grant["refresh_token"]:
            raise AuthFailed(0, "no_refresh_token")
        form = {"grant_type": "refresh_token", **self._grant}
        asked = time.time()
        try:
            status, _, body = http_request(
                "POST", form.pop("token_uri"), {"Content-Type": "application/x-www-form-urlencoded"},
                urlencode(form).encode(), timeout=self.TIMEOUT)
            if status == 429 or status >= 500:
                raise Unreachable(status, "token_refresh")
            if status != 200:
                raise AuthFailed(status, error_code(body))
            answer = json.loads(body)
            self._access, self._expiry = str(answer["access_token"]), asked + float(answer.get("expires_in", 3600))
        except (Ambiguous, ValueError, KeyError, TypeError):
            raise Unreachable(0, "token_refresh") from None
        if answer.get("refresh_token"):
            self._grant = self._grant | {"refresh_token": str(answer["refresh_token"])}


def _epoch(expiry: Any) -> float:
    """google-auth writes UTC, with or without the Z. Without an expiry the token counts until Gmail refuses it."""
    if not expiry:
        return float("inf")
    moment = datetime.fromisoformat(str(expiry))
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def pubsub_credentials(settings: "Settings") -> Any:
    """Credentials for the subscription, or None: the application default credentials."""
    if settings.pubsub_mode == "adc":
        return None
    try:
        if settings.pubsub_mode == "service_account":
            from google.oauth2 import service_account
            return service_account.Credentials.from_service_account_file(
                str(settings.pubsub_file), scopes=[PUBSUB_SCOPE])
        # By name and not through google.auth.default(): that one needs a `type` field, which this file may lack.
        from google.oauth2.credentials import Credentials
        return Credentials.from_authorized_user_file(str(settings.pubsub_file), scopes=[PUBSUB_SCOPE])
    except (OSError, ValueError, AttributeError, TypeError):
        raise AuthFailed(0, "pubsub_credentials_unreadable") from None
