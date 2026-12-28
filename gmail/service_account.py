"""Pub/Sub only. Sign locally for one audience (https://google.aip.dev/auth/4111), without a token exchange."""

import hashlib
import json
import ssl
import time
from collections.abc import Callable, Mapping
from contextvars import copy_context
from dataclasses import dataclass
from http.client import HTTPSConnection
from typing import TYPE_CHECKING, Any

from .errors import Ambiguous, AuthFailed

if TYPE_CHECKING:
    from hermes_sdk import Services

KEY = "GMAIL_PUBSUB_SERVICE_ACCOUNT_JSON"
HOST = "pubsub.googleapis.com"
AUDIENCE = f"https://{HOST}/"


class KeyProblem(AuthFailed):
    """Only a fixed reason leaves this module. A library exception may contain the key."""


@dataclass
class _Answer:
    status: int
    headers: Mapping[str, str]
    body: bytes


class ServiceAccount:
    """One per subscriber thread or check. Capture the mailbox context before starting the thread."""

    def __init__(self, services: "Callable[[], Services]", fingerprint: str):
        self._services, self._context = services, copy_context()
        self._fingerprint = fingerprint
        self._issued, self._token = 0, ""

    def _profile_key(self) -> str:
        # The SDK checks requires_env and calls get_secret. Single-profile Hermes can also supply a
        # process value, so only the exact JSON authorized by the mailbox profile may ever be used.
        if not self._fingerprint:
            raise KeyProblem(0, "missing_pin")
        value = self._services().secrets.get(KEY)
        if not value or not value.strip():
            raise KeyProblem(0, "missing_key")
        if hashlib.sha256(value.strip().encode()).hexdigest() != self._fingerprint:
            raise KeyProblem(0, "wrong_key")
        return value

    def _bearer(self) -> str:
        now = int(time.time())
        if self._token and self._issued <= now < self._issued + 55 * 60:
            return self._token
        try:
            import jwt

            key = json.loads(self._context.copy().run(self._profile_key))
            if (not isinstance(key, dict) or key.get("type") != "service_account"
                    or key.get("universe_domain", "googleapis.com") != "googleapis.com"
                    or not all(isinstance(key.get(k), str) and key[k].strip()
                               for k in ("client_email", "private_key_id", "private_key"))):
                raise KeyProblem(0, "invalid_key")
            email = key["client_email"]
            token = jwt.encode({"iss": email, "sub": email, "aud": AUDIENCE, "iat": now, "exp": now + 3600},
                               key["private_key"], algorithm="RS256", headers={"kid": key["private_key_id"]})
        except KeyProblem:
            raise
        except Exception:
            raise KeyProblem(0, "invalid_key") from None
        self._issued, self._token = now, "Bearer " + token
        return self._token

    def request(self, method: str, url: str, body: Mapping[str, Any] | None = None, *, timeout: float) -> _Answer:
        if not url.startswith(AUDIENCE + "v1/projects/"):
            raise ValueError("Expected a Pub/Sub request")
        bearer = self._bearer()
        try:
            # Use Hermes's platform trust store. Construct the context directly so SSLKEYLOGFILE stays off.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            connection = HTTPSConnection(HOST, timeout=timeout, context=context)
            try:
                connection.request(method, "/" + url.removeprefix(AUDIENCE),
                                   json.dumps(body).encode() if body is not None else None,
                                   {"Authorization": bearer, "Content-Type": "application/json"})
                response = connection.getresponse()
                answer = _Answer(response.status, dict(response.getheaders()), response.read())
            finally:
                connection.close()
        except Exception:
            raise Ambiguous(0, "pubsub_request_failed") from None
        if answer.status == 401:
            self._token = ""
            raise KeyProblem(401, "key_rejected")
        return answer
