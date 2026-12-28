"""The Gmail calls this plugin needs, over HTTP. No Google client library, and no call that changes or deletes mail.

Hermes sends every request, see sign_in.py. What a failure means for a send is in errors.py.
"""

import base64
import binascii
import json
import logging
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from .errors import Ambiguous, ApiError, AuthFailed, HistoryGone, NotFound, RateLimited, Unreachable, refusal

if TYPE_CHECKING:
    from .sign_in import Account

logger = logging.getLogger(__name__)

BASE_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
REPLY_ID_HEADER = "X-Hermes-Reply-Id"
# Without the snippet, which is text of the mail.
_METADATA_FIELDS = "id,threadId,labelIds,internalDate,payload/headers"


class GmailClient:
    """Synchronous and safe from several threads."""

    CALL_SECONDS = 30.0  # what Hermes waits for a connection, and again for each piece of an answer
    READ_SECONDS = 90.0  # after this a read is not tried again
    BACKOFF_SECONDS = (0.5, 1.5, 4.0)

    def __init__(self, account: "Account"):
        self._account = account
        self._closed = threading.Event()
        self._address, self._checked = "", None

    def bind(self, address: str) -> None:
        """Work for this mailbox only. Somebody may sign in again while we run, and with another mailbox."""
        self._address, self._checked = address, None

    def close(self) -> None:
        """End every wait between two attempts, so a shutdown does not sit through it. No send begins after this."""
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
        """The attachment, or ApiError ``too_large``. Hermes hands over whole answers only, so callers look at the size
        that Gmail names first."""
        path = f"/messages/{quote(gmail_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
        answer = self._read(path, {"fields": "data"})
        try:
            data = base64.urlsafe_b64decode(answer.get("data", "") + "==")
        except binascii.Error:
            raise ApiError(200, "bad_attachment") from None
        if len(data) > limit:
            raise ApiError(200, "too_large")
        return data

    def find_reply(self, thread_id: str, reply_id: str, original_id: str, received_at: int) -> dict[str, Any] | None:
        """Our sent mail with this reply id. Looks through the whole thread, then through mail sent since the original:
        Gmail begins a new thread when one is full or gone. Then through the thread once more, because the mail may have
        shown up meanwhile, and after this it is sent again."""
        return (self._in_thread(thread_id, reply_id) or self._in_sent(reply_id, original_id, received_at)
                or self._in_thread(thread_id, reply_id))

    def _in_thread(self, thread_id: str, reply_id: str) -> dict[str, Any] | None:
        try:
            thread = self._read(f"/threads/{quote(thread_id, safe='')}", {
                "format": "metadata", "metadataHeaders": REPLY_ID_HEADER, "fields": f"messages({_METADATA_FIELDS})"})
        except NotFound:
            return None
        return next((message for message in thread.get("messages", []) if _is_reply(message, reply_id)), None)

    def _in_sent(self, reply_id: str, original_id: str, received_at: int) -> dict[str, Any] | None:
        # The store's received_at is local time. Use Gmail's clock even for old rows. Allow a few minutes
        # of overlap between messages. If the original is gone, allow a day for clock skew.
        try:
            original = self._read(f"/messages/{quote(original_id, safe='')}",
                                  {"format": "metadata", "fields": "internalDate"})
        except NotFound:
            original = {}
        date = original.get("internalDate")
        since = int(date) - 300_000 if date else (received_at - 86400) * 1000
        query = {"format": "metadata", "metadataHeaders": REPLY_ID_HEADER, "fields": _METADATA_FIELDS}
        listing = {"labelIds": "SENT", "maxResults": "50"}
        while True:
            answer = self._read("/messages", listing)
            for sent in answer.get("messages", []):  # newest first
                try:
                    message = self._read(f"/messages/{quote(sent['id'], safe='')}", query)
                except NotFound:  # deleted in between
                    continue
                if _is_reply(message, reply_id):
                    return message
                if message.get("internalDate") and int(message["internalDate"]) < since:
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
        # First a call that does no harm. When the network, the sign-in or the token is the trouble, it shows here, where
        # the answer is a certain "not sent", and hardly ever in the send itself.
        self._check_mailbox(anew=True)
        if self._closed.is_set():
            raise Unreachable(0, "too_late")
        answer = self._call("/messages/send", {}, body, self.CALL_SECONDS)
        try:
            self._check_mailbox()
        except ApiError as exc:
            # When Google refuses the token, Hermes sends once more with the sign-in it has by then.
            if exc.reason == "other_mailbox":
                logger.error("[gmail] Somebody signed in to another mailbox while a reply went out. It may have been sent"
                             " from there")
        return answer

    # -- HTTP ---------------------------------------------------------------

    def _read(self, path: str, query: Mapping[str, str] = {}, *, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """A call that may be repeated."""
        end = time.monotonic() + self.READ_SECONDS
        for pause in (*self.BACKOFF_SECONDS, None):
            try:
                self._check_mailbox()
                return self._call(path, query, body, min(self.CALL_SECONDS, max(1.0, end - time.monotonic())),
                                  check=self._check_mailbox)
            except (Ambiguous, RateLimited, Unreachable) as exc:
                if pause is None:
                    raise
                wait = pause * random.uniform(0.75, 1.25) if exc.retry_after is None else exc.retry_after
                # A long Retry-After is for the caller, who has the time.
                if time.monotonic() + wait > end - 1 or self._closed.wait(wait):
                    raise
        raise AssertionError("unreachable")

    def _check_mailbox(self, *, anew: bool = False) -> None:
        """AuthFailed when the sign-in is of another mailbox than the one we work for.

        Hermes does not say whose a sign-in is, but it says when the access token runs out. That moment changes with
        every new sign-in, and with every refresh, so Gmail is asked again whenever it did: about once an hour. Any
        trouble is Unreachable, because the call this check is for was not made or was refused."""
        for _ in range(5):
            token = self._account.status().expires_at
            if not anew and (not self._address or token == self._checked is not None):
                return
            try:
                answer = self._send("GET", "/profile", {}, None, self.CALL_SECONDS)
            except (AuthFailed, RateLimited):
                raise
            except ApiError as exc:
                raise Unreachable(exc.status, exc.reason) from None
            if self._address and str(answer.get("emailAddress", "")).lower() != self._address:
                raise AuthFailed(0, "other_mailbox")
            if self._account.status().expires_at == token:  # so the answer is about this very sign-in
                self._checked = token
                return
        raise Unreachable(0, "sign_in_changes")

    def _call(self, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None, timeout: float,
              check: Callable[[], None] | None = None) -> dict[str, Any]:
        """One request. The sign-in can change between the check before it and the request. Another mailbox does not know
        our ids, so there a send is refused, but its refusals and its lists must not be taken for ours: look again."""
        try:
            answer = self._send("POST" if body is not None else "GET", path, query, body, timeout)
        except Ambiguous:
            raise
        except ApiError:
            self._check_mailbox()
            raise
        if check:
            check()
        return answer

    def _send(self, method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None,
              timeout: float) -> dict[str, Any]:
        url = f"{BASE_URL}{path}{'?' if query else ''}{urlencode(query)}"
        answer = self._account.request(method, url, body, timeout=timeout)
        if answer.status != 200:
            raise refusal(answer.status, answer.headers, answer.body)
        try:
            return json.loads(answer.body)
        except ValueError:
            raise Ambiguous(answer.status, "bad_answer") from None


def _is_reply(message: Mapping[str, Any], reply_id: str) -> bool:
    headers: Sequence[Mapping[str, str]] = message.get("payload", {}).get("headers", [])
    return "SENT" in message.get("labelIds", []) and any(
        header["name"].lower() == REPLY_ID_HEADER.lower() and header["value"].strip() == reply_id for header in headers)
