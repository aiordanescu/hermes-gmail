"""The Gmail calls this plugin needs, over HTTP. No Google client library, and no call that changes or deletes mail.

What matters is what a failure means for a send. Until the connection stands, nothing was asked of Gmail (Unreachable).
After that Gmail may have acted on the request whatever we hear or don't hear back (Ambiguous), unless it refuses in a
clear answer. Errors carry a status and a short code of Google's, never an address, a token or text of a mail.
"""

import base64
import binascii
import http.client
import json
import random
import re
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import getproxies, proxy_bypass

BASE_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
REPLY_ID_HEADER = "X-Hermes-Reply-Id"
MAX_RETRY_AFTER = 300.0
MAX_ANSWER_BYTES = 80 * 1024 * 1024  # Gmail takes in mail of up to 50 MB, and base64 makes it a third larger
# Without the snippet, which is text of the mail.
_METADATA_FIELDS = "id,threadId,labelIds,internalDate,payload/headers"
_LIMIT_CODES = frozenset({"dailyLimitExceeded", "quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded",
                          "RESOURCE_EXHAUSTED"})


class ApiError(Exception):
    """Gmail refused the request, so it did nothing. ``status`` is 0 when there was no HTTP answer."""

    def __init__(self, status: int, reason: str = "", *, retry_after: float | None = None):
        super().__init__(f"{type(self).__name__} (HTTP {status or 'none'}{', ' if reason else ''}{reason})")
        self.status, self.reason, self.retry_after = status, reason, retry_after


class NotFound(ApiError):
    pass


class HistoryGone(ApiError):
    """The cursor is too old. The mail since then has to be listed."""


class AuthFailed(ApiError):
    """Somebody has to sign in again or repair a credentials file."""


class RateLimited(ApiError):
    """Refused for now. ``retry_after`` is what Gmail asked for, at most ``MAX_RETRY_AFTER`` seconds."""


class Ambiguous(ApiError):
    """The request may have been carried out."""


class Unreachable(ApiError):
    """The request certainly never left."""


class Tokens(Protocol):
    def get(self, refused: str = "") -> tuple[str, str]: ...


def http_request(method: str, url: str, headers: Mapping[str, str], body: bytes | None = None, *, timeout: float,
                 limit: int = MAX_ANSWER_BYTES, wanted: Callable[[], bool] = lambda: True,
                 ) -> tuple[int, Mapping[str, str], bytes]:
    """One attempt on a connection of its own, without redirects. ``timeout`` bounds the connect, and again the rest.
    ``wanted`` is asked last, when the connection stands and nothing has left yet."""
    parts = urlsplit(url)
    target = f"{parts.path}?{parts.query}" if parts.query else parts.path
    connection = None
    try:
        try:
            connection = _connection(parts.scheme, parts.hostname or "", parts.port, timeout)
            connection.connect()  # name lookup, TCP, proxy and TLS
        except (OSError, http.client.HTTPException) as exc:
            raise Unreachable(0, type(exc).__name__) from None
        if not wanted():
            raise Unreachable(0, "too_late")
        end = time.monotonic() + timeout
        try:
            connection.request(method, target, body, dict(headers))
            answer = connection.getresponse()
            chunks, size = [], 0
            while chunk := answer.read1(1 << 16):
                chunks.append(chunk)
                size += len(chunk)
                if size > limit:
                    raise ApiError(answer.status, "too_large")
                if time.monotonic() > end:
                    raise TimeoutError
        except (OSError, http.client.HTTPException) as exc:
            raise Ambiguous(0, type(exc).__name__) from None
        return answer.status, answer.headers, b"".join(chunks)
    finally:
        if connection is not None:
            connection.close()


def _connection(scheme: str, host: str, port: int | None, timeout: float) -> http.client.HTTPConnection:
    if scheme != "https":
        return http.client.HTTPConnection(host, port, timeout=timeout)
    context = ssl.create_default_context()
    proxy = "" if proxy_bypass(host) else getproxies().get("https", "")
    if not proxy:
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    via = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    connection = http.client.HTTPSConnection(via.hostname or "", via.port or 80, timeout=timeout, context=context)
    login = {}
    if via.username:
        pair = f"{unquote(via.username)}:{unquote(via.password or '')}".encode()
        login["Proxy-Authorization"] = f"Basic {base64.b64encode(pair).decode()}"
    connection.set_tunnel(host, port or 443, login)
    return connection


def error_code(body: bytes) -> str:
    """Google's short code for an error. Its message is left out: it can name addresses and projects."""
    try:
        code = json.loads(body)["error"]
        if not isinstance(code, str):  # the token endpoint has only the code
            code = code["errors"][0]["reason"] if code.get("errors") else code["status"]
    except (ValueError, LookupError, TypeError, AttributeError):
        return ""
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z_]{1,40}", code) else ""


def _error(status: int, headers: Mapping[str, str], body: bytes) -> ApiError:
    code = error_code(body)
    if status == 404:
        return NotFound(status, code)
    if status == 429 or (status == 403 and code in _LIMIT_CODES):
        wait = headers.get("Retry-After", "")
        return RateLimited(status, code, retry_after=min(float(wait), MAX_RETRY_AFTER) if wait.isdecimal() else None)
    if status in (401, 403) or code == "failedPrecondition":  # the sign-in, the API or the account, never one mail
        return AuthFailed(status, code)
    if status >= 500 or status == 408:
        return Ambiguous(status, code)
    return ApiError(status, code)


class GmailClient:
    """Synchronous and safe from several threads."""

    CALL_SECONDS = 30.0  # one HTTP attempt
    READ_SECONDS = 90.0  # one read with all its attempts
    BACKOFF_SECONDS = (0.5, 1.5, 4.0)
    SEND_BEGINS_SECONDS = 25.0  # the reply leaves by then or not at all; RESEND_SECONDS of the adapter builds on it

    def __init__(self, tokens: Tokens, base_url: str = BASE_URL):
        self._tokens, self._base = tokens, base_url.rstrip("/")
        self._closed = threading.Event()
        self._address, self._grant = "", ""

    def bind(self, address: str) -> None:
        """Work for this mailbox only. The token file belongs to others too, and somebody may put another sign-in into
        it, so every new one is checked before its first use."""
        self._address, self._grant = address, ""

    def close(self) -> None:
        """End every wait between two attempts, so a shutdown does not sit through it. No reply leaves after this."""
        self._closed.set()

    # -- Reading ------------------------------------------------------------

    def profile(self) -> dict[str, Any]:
        return self._read("/profile")

    def history(self, start: str) -> tuple[str, list[tuple[str, str]]]:
        """The next cursor and the ``(gmail_id, thread_id)`` of mail that came to the inbox since ``start``."""
        ids: dict[str, str] = {}
        query = {"startHistoryId": start, "historyTypes": "messageAdded", "labelId": "INBOX", "maxResults": "500"}
        cursor, page = "", ""
        while True:
            try:
                answer = self._read("/history", query | ({"pageToken": page} if page else {}))
            except NotFound as exc:
                raise HistoryGone(exc.status, exc.reason) from None
            for record in answer.get("history", []):
                for added in record.get("messagesAdded", []):
                    ids[added["message"]["id"]] = added["message"]["threadId"]
            # Of the first page: mail that arrives while we turn pages is newer than that, so it is seen next time.
            cursor = cursor or str(answer["historyId"])
            page = answer.get("nextPageToken", "")
            if not page:
                return cursor, list(ids.items())

    def recent(self, after_epoch: float) -> list[tuple[str, str]]:
        """Every ``(gmail_id, thread_id)`` in the inbox that arrived after that time, oldest first."""
        found: list[tuple[str, str]] = []
        query = {"labelIds": "INBOX", "q": f"after:{int(after_epoch)}", "maxResults": "500"}
        while True:
            answer = self._read("/messages", query)
            found += [(message["id"], message["threadId"]) for message in answer.get("messages", [])]
            if not (page := answer.get("nextPageToken")):
                return list(dict(reversed(found)).items())
            query["pageToken"] = page

    def metadata(self, gmail_id: str) -> dict[str, Any]:
        """Labels, date and all headers. Nothing of the text."""
        return self._read(f"/messages/{quote(gmail_id, safe='')}", {"format": "metadata", "fields": _METADATA_FIELDS})

    # The same view of our own reply, to check what Gmail made of it.
    sent_metadata = metadata

    def full(self, gmail_id: str) -> dict[str, Any]:
        return self._read(f"/messages/{quote(gmail_id, safe='')}", {"format": "full"})

    def attachment(self, gmail_id: str, attachment_id: str, limit: int) -> bytes:
        """The attachment, or ApiError ``too_large`` without downloading more than ``limit`` bytes of it."""
        path = f"/messages/{quote(gmail_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
        answer = self._read(path, {"fields": "data"}, limit=limit * 4 // 3 + 1024)
        try:
            data = base64.urlsafe_b64decode(answer.get("data", "") + "==")
        except binascii.Error:
            raise ApiError(200, "bad_attachment") from None
        if len(data) > limit:
            raise ApiError(200, "too_large")
        return data

    def find_reply(self, thread_id: str, reply_id: str, since: float) -> dict[str, Any] | None:
        """Our sent mail with this reply id. Looks through the whole thread, then through all mail sent since ``since``:
        Gmail begins a new thread when one is full or gone."""
        query = {"format": "metadata", "metadataHeaders": REPLY_ID_HEADER}
        try:
            thread = self._read(f"/threads/{quote(thread_id, safe='')}",
                                query | {"fields": f"messages({_METADATA_FIELDS})"})
        except NotFound:
            thread = {}
        for message in thread.get("messages", []):
            if _is_reply(message, reply_id):
                return message
        listing = {"labelIds": "SENT", "maxResults": "50"}
        while True:
            answer = self._read("/messages", listing)
            for sent in answer.get("messages", []):  # newest first
                if sent["threadId"] == thread_id:
                    continue
                try:
                    message = self._read(f"/messages/{quote(sent['id'], safe='')}",
                                         query | {"fields": _METADATA_FIELDS})
                except NotFound:  # deleted in between
                    continue
                if _is_reply(message, reply_id):
                    return message
                if int(message.get("internalDate") or 0) / 1000 < since:
                    return None
            if not (page := answer.get("nextPageToken")):
                return None
            listing["pageToken"] = page

    # -- Writing ------------------------------------------------------------

    def watch(self, topic: str) -> tuple[str, int]:
        """Ask for notifications, or renew them: ``(history_id, expiry in ms)``. Doing it twice is harmless.
        The history id is of now, not of the last mail we handled, so it must never become the cursor."""
        body = {"topicName": topic, "labelIds": ["INBOX"], "labelFilterBehavior": "INCLUDE"}
        answer = self._read("/watch", body=body)
        return str(answer["historyId"]), int(answer["expiration"])

    def send(self, raw: bytes, thread_id: str) -> dict[str, Any]:
        """Send once. Ambiguous: it may have been sent, look for it before trying again. Any other error: it was not."""
        body = {"raw": base64.urlsafe_b64encode(raw).decode(), "threadId": thread_id}
        latest = time.monotonic() + self.SEND_BEGINS_SECONDS
        return self._call("/messages/send", {}, body, self.CALL_SECONDS, MAX_ANSWER_BYTES,
                          wanted=lambda: not self._closed.is_set() and time.monotonic() < latest)

    # -- HTTP ---------------------------------------------------------------

    def _read(self, path: str, query: Mapping[str, str] = {}, *, body: Mapping[str, Any] | None = None,
              limit: int = MAX_ANSWER_BYTES) -> dict[str, Any]:
        """A call that may be repeated."""
        end = time.monotonic() + self.READ_SECONDS
        for pause in (*self.BACKOFF_SECONDS, None):
            try:
                return self._call(path, query, body, min(self.CALL_SECONDS, end - time.monotonic()), limit)
            except (Ambiguous, RateLimited, Unreachable) as exc:
                if pause is None:
                    raise
                wait = pause * random.uniform(0.75, 1.25) if exc.retry_after is None else exc.retry_after
                # A long Retry-After is for the caller, who has the time.
                if time.monotonic() + wait > end - 1 or self._closed.wait(wait):
                    raise
        raise AssertionError("unreachable")

    def _token(self, refused: str = "") -> str:
        token, grant = self._tokens.get(refused)
        if self._address and grant != self._grant:  # another sign-in, but of whom?
            try:
                status, headers, answer = http_request(
                    "GET", f"{self._base}/profile", {"Authorization": f"Bearer {token}"}, timeout=self.CALL_SECONDS)
                if status == 401 and not refused:
                    return self._token(refused=token)
                if status != 200:
                    raise _error(status, headers, answer)
                address = str(json.loads(answer).get("emailAddress", "")).lower()
            except (Ambiguous, ValueError):  # the call this token is for was not made yet
                raise Unreachable(0, "profile") from None
            if address != self._address:
                raise AuthFailed(0, "other_mailbox")
            self._grant = grant
        return token

    def _call(self, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None, timeout: float,
              limit: int, wanted: Callable[[], bool] = lambda: True) -> dict[str, Any]:
        """One HTTP attempt, and a second one only when Gmail refused the access token."""
        url = f"{self._base}{path}{'?' if query else ''}{urlencode(query)}"
        data = None if body is None else json.dumps(body).encode()
        headers = {"Accept": "application/json"} | ({"Content-Type": "application/json"} if data else {})
        token = self._token()
        for last in (False, True):
            status, answer_headers, answer = http_request(
                "POST" if data else "GET", url, headers | {"Authorization": f"Bearer {token}"}, data,
                timeout=timeout, limit=limit, wanted=wanted)
            if status == 200:
                try:
                    return json.loads(answer)
                except ValueError:
                    raise Ambiguous(status, "bad_answer") from None
            if status != 401 or last:
                raise _error(status, answer_headers, answer)
            token = self._token(refused=token)
        raise AssertionError("unreachable")


def _is_reply(message: Mapping[str, Any], reply_id: str) -> bool:
    headers: Sequence[Mapping[str, str]] = message.get("payload", {}).get("headers", [])
    return "SENT" in message.get("labelIds", []) and any(
        header["name"].lower() == REPLY_ID_HEADER.lower() and header["value"].strip() == reply_id for header in headers)
