"""The sign-ins Hermes keeps, for tests: Hermes's own code, or something that behaves like it where Hermes is missing.

Both take ``sign_in(client, refresh_token)`` for what ``hermes auth add`` leaves behind, and have ``services`` with the
parts of ``hermes_sdk.Services`` that the plugin asks for a sign-in.
"""

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT
from fake_gmail import CLIENT, certificates
from harness import needs_hermes


def store_grant(plugin: Path, home: Path, client: str = "gmail", refresh_token: str = "refresh-1",
                access_token: str = "old-access", seconds: float = -3600) -> None:
    """Put a grant where Hermes keeps them, with an access token that runs out in ``seconds``."""
    from hermes_cli import plugin_oauth
    from hermes_cli.plugins_loader import _plugin_home_scope
    with _plugin_home_scope(home):
        [entry] = [one for one in plugin_oauth._declared_clients(plugin) if one.id == client]
        plugin_oauth._save(plugin_oauth._slot_for(plugin, entry), {
            "access_token": access_token, "refresh_token": refresh_token,
            "expires_at_ms": int((time.time() + seconds) * 1000), "granted_scopes": list(entry.scopes)}, replace=True)


class RealHermes:
    """``ctx.oauth`` of Hermes, led to the fake Google by nothing but a proxy and its CA."""

    def __init__(self, google, home: Path, monkeypatch):
        import certifi
        from hermes_cli.plugin_oauth import PluginOAuth
        self.home, self.plugin = home, ROOT / "gmail"
        for name, value in (google.proxy_env() | CLIENT).items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(certifi, "where", lambda: str(certificates() / "ca.pem"))
        self.oauth = PluginOAuth(self.plugin, lambda: home)
        self.services = SimpleNamespace(oauth=self.oauth, cli_prefix="hermes")

    def sign_in(self, client="gmail", refresh_token="refresh-1", **grant) -> None:
        store_grant(self.plugin, self.home, client, refresh_token, **grant)

    def sign_out(self, client="gmail") -> None:
        self.oauth.sign_out(client)


class Failed(RuntimeError):
    """``hermes_sdk.OAuthError`` for a Python without Hermes."""

    def __init__(self, message, reason="failed"):
        super().__init__(message)
        self.reason = reason


class StandIn:
    """Keeps what hermes_sdk says about ``OAuthService``: a 401 refreshes the token and sends once more."""

    def __init__(self, google):
        self._google, self._grants, self._lock = google, {}, threading.Lock()
        self.oauth = self
        self.services = SimpleNamespace(oauth=self, cli_prefix="hermes")

    def sign_in(self, client="gmail", refresh_token="refresh-1", access_token="old-access", seconds=-3600):
        self._grants[client] = {"refresh": refresh_token, "access": access_token, "end": time.time() + seconds}

    def sign_out(self, client="gmail"):
        self._grants.pop(client, None)

    def status(self, client):
        grant = self._grants.get(client)
        state = "signed_out" if grant is None else "signed_in" if grant["refresh"] else "revoked"
        return SimpleNamespace(state=state, expires_at=grant and grant["end"], refreshable=state == "signed_in")

    def _token(self, client, rejected=""):
        with self._lock:
            grant = self._grants.get(client)
            if not grant or not grant["refresh"]:
                raise Failed("Not signed in", "sign_in_required")
            if grant["end"] < time.time() + 120 or grant["access"] == rejected:
                form = {"grant_type": "refresh_token", "refresh_token": grant["refresh"], "client_id":
                        CLIENT["GMAIL_OAUTH_CLIENT_ID"], "client_secret": CLIENT["GMAIL_OAUTH_CLIENT_SECRET"]}
                status, _, body = self._http("POST", "/token", form, {}, 10)
                answer = json.loads(body)
                if status != 200 and answer.get("error") == "invalid_grant":
                    grant["refresh"] = ""
                    raise Failed("The sign-in was revoked", "sign_in_required")
                if status != 200:
                    raise Failed(f"the token endpoint failed with HTTP {status}.")
                grant |= {"access": answer["access_token"], "end": time.time() + answer["expires_in"]}
            return grant["access"]

    def request(self, client, method, url, *, json=None, content=None, headers=None, timeout=30.0):
        own = {"gmail": "https://gmail.googleapis.com", "pubsub": "https://pubsub.googleapis.com"}[client]
        assert url.startswith(own + "/")
        rejected = ""
        while True:
            token = self._token(client, rejected)
            status, answered, body = self._http(
                method, url.removeprefix(own), json, {**(headers or {}), "Authorization": f"Bearer {token}"}, timeout)
            if status != 401 or rejected:
                return SimpleNamespace(status=status, headers=answered, body=body)
            rejected = token

    def _http(self, method, path, body, headers, timeout):
        data = None if body is None else json.dumps(body).encode()
        headers = headers | ({} if data is None else {"Content-Type": "application/json"})
        request = urllib.request.Request(self._google.root + path, data, headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as answer:
                return answer.status, {key.lower(): value for key, value in answer.headers.items()}, answer.read()
        except urllib.error.HTTPError as exc:
            return exc.code, {key.lower(): value for key, value in exc.headers.items()}, exc.read()
        except Exception as exc:
            raise Failed(type(exc).__name__) from None


BOTH = [pytest.param("stand-in"), pytest.param("hermes", marks=needs_hermes)]


def make(kind, google, home, monkeypatch):
    """``kind`` from ``BOTH``. Signed in to the mailbox, with an access token that has run out."""
    hermes = StandIn(google) if kind == "stand-in" else RealHermes(google, home, monkeypatch)
    hermes.sign_in()
    return hermes
