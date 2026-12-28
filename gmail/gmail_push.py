"""Google Pub/Sub: a doorbell for the intake.

A notification only says that something changed in the mailbox. What changed comes from the history, so a notification
is acknowledged at once and its content is never looked at. A lost one costs time until the next poll and nothing else.
"""

import json
import logging
import random
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from . import launch_profile
from .errors import Ambiguous, ApiError, AuthFailed, NotFound, RateLimited, Unreachable, refusal
from .service_account import KEY, KeyProblem, ServiceAccount
from .sign_in import Account, SignInNeeded, WrongProfile

if TYPE_CHECKING:
    from hermes_sdk import Services

    from .config import Settings

logger = logging.getLogger(__name__)

CONSUME = "pubsub.subscriptions.consume"
BASE_URL = "https://pubsub.googleapis.com/v1/"
CALL_SECONDS = 10.0
# States that somebody has to act on, and what is wrong. The others are connecting, streaming, reconnecting and stopped.
BROKEN = {
    "bad_credentials": "there is no working sign-in for pubsub",
    "missing_pin": "set pubsub_key_sha256 in the mailbox profile and restart the gateway",
    "wrong_key": f"{KEY} does not match pubsub_key_sha256 in the mailbox profile",
    "missing_key": f"set {KEY} in the mailbox profile and restart the gateway",
    "invalid_key": f"cannot read or sign with {KEY}. Check the service account JSON in the mailbox profile",
    "key_rejected": f"Google refused the service account signature. Check {KEY} and the clock",
    "no_consume": f"the subscription is missing or the service account lacks {CONSUME}",
    "wrong_profile": launch_profile.ADVICE,
    "permission_denied": "access to the Pub/Sub subscription was denied",
    "not_found": "the subscription does not exist",
    "bad_request": "Google does not accept the request",
    "wrong_topic": "the subscription belongs to another topic than watch_topic, so nothing is read from it",
    "in_use": "another mailbox in this gateway reads the same subscription. Give each mailbox its own topic and subscription"}
# Streaming too, but without the right to look at the subscription nobody can say whether it is the right one.
UNCHECKED = "streaming_unchecked"
UNCHECKED_NOTE = ("The subscription's topic was not compared with watch_topic. To check it, grant"
                  " pubsub.subscriptions.get on this subscription (for example, Pub/Sub Viewer)")


def pubsub_account(settings: "Settings", services: "Callable[[], Services]") -> Account | ServiceAccount:
    if settings.pubsub_auth == "service_account":
        return ServiceAccount(services, settings.pubsub_key_sha256)
    return Account(services, "pubsub")


class WrongTopic(ApiError):
    """Its messages are somebody else's."""


def _ask(account: Account | ServiceAccount, settings: "Settings", verb: str = "", body: dict[str, Any] | None = None,
         timeout: float = CALL_SECONDS) -> dict[str, Any]:
    url = BASE_URL + quote(settings.subscription, safe="/:") + verb
    answer = account.request("POST" if verb else "GET", url, body, timeout=timeout)
    if answer.status != 200:
        raise refusal(answer.status, answer.headers, answer.body)
    try:
        data = json.loads(answer.body)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except ValueError:
        raise Ambiguous(answer.status, "bad_answer") from None


def _broken_state(exc: Exception) -> str:
    """The state for an error that waiting does not cure, or "" for one that passes."""
    if isinstance(exc, KeyProblem):
        return exc.reason
    if isinstance(exc, WrongTopic):
        return "wrong_topic"
    if isinstance(exc, WrongProfile):
        return "wrong_profile"
    if isinstance(exc, AuthFailed):
        return "permission_denied" if exc.status else "bad_credentials"
    if isinstance(exc, NotFound):
        return "not_found"
    passes = not isinstance(exc, ApiError) or isinstance(exc, (Ambiguous, RateLimited, Unreachable))
    return "" if passes else "bad_request"


def _compare_topic(account: Account | ServiceAccount, settings: "Settings") -> bool:
    """WrongTopic when the subscription belongs to another topic. False when this sign-in may not look at that, which is
    a right of its own: the role Pub/Sub Subscriber does not have it."""
    try:
        found = _ask(account, settings)
    except AuthFailed as exc:
        if exc.status != 403:
            raise
        return False
    if found.get("topic") != settings.watch_topic:
        raise WrongTopic(0, "wrong_topic")
    return True


def subscription_problem(account: Account | ServiceAccount, settings: "Settings") -> str:
    """For ``check``: why the subscription cannot work, as one of ``BROKEN`` or ``unreachable``; ``UNCHECKED`` when this
    sign-in cannot tell, "" when it is fine."""
    try:
        compared = _compare_topic(account, settings)
        if isinstance(account, ServiceAccount):
            # A successful GET only proves view access. Never pull a notification in a diagnostic.
            grants = _ask(account, settings, ":testIamPermissions", {"permissions": [CONSUME]})
            permissions = grants.get("permissions", [])
            if not isinstance(permissions, list) or CONSUME not in permissions:
                return "no_consume"
        return "" if compared else UNCHECKED
    except ApiError as exc:
        return _broken_state(exc) or "unreachable"


class Subscriber:
    """Pulls the subscription in one thread until :meth:`stop`. Serves once; make a new one to start again.

    ``on_wake`` and ``on_state`` are called from threads and must not wait for the thread that calls :meth:`stop`.
    ``on_state`` gets a state when it changes.

    A pull waits at Google until there is a notification, and nothing can call it back from there. So :meth:`stop` does
    not wait for it: its thread ends with its pull, does nothing any more, and nobody else pulls before that. ``pulls``
    has to be the same for all subscribers of the process, also for those of a newer copy of this module."""

    BACKOFF_SECONDS = (1, 300)  # doubles from the first to the second
    BROKEN_RETRY_SECONDS = 900
    SIGN_IN_RETRY_SECONDS = 30  # looking for a sign-in asks only Hermes
    SIGNATURE_RETRY_SECONDS = 60  # a 401 clears the cached signature, so the next request signs again
    PULL_SECONDS = 60.0  # then we hang up and pull again, so no thread is left for longer
    HELD_SECONDS = 20  # a pull that waited this long did its work, however it ended
    EMPTY_SECONDS = 10  # the least time between two pulls that bring nothing
    STOP_SECONDS = 0.5
    # An earlier subscriber of this mailbox lets go when its last pull ends. Whoever holds on for longer is another one.
    TAKEN_SECONDS = PULL_SECONDS + 3 * CALL_SECONDS

    def __init__(self, account: Account | ServiceAccount, settings: "Settings", on_wake: Callable[[], None],
                 on_state: Callable[[str], None], pulls: dict[str, threading.Lock] | None = None):
        self._account, self._settings, self._on_wake, self._on_state = account, settings, on_wake, on_state
        self._pulling = ({} if pulls is None else pulls).setdefault(settings.subscription, threading.Lock())
        self._stopping = threading.Event()
        self._reporting = threading.Lock()  # so that nothing is reported after "stopped"
        self._lived = False  # whether a pull waited since the last trouble
        self._state = ""
        self._thread = threading.Thread(target=self._run, name="gmail-push", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._report("stopped")
        if self._thread.is_alive():
            self._thread.join(self.STOP_SECONDS)

    def _run(self) -> None:
        self._report("connecting")
        deadline = time.monotonic() + self.TAKEN_SECONDS
        while not self._stopping.is_set():
            late = time.monotonic() >= deadline
            if self._pulling.acquire(timeout=0.2):
                break
            if late and self._state == "connecting" and not self._stopping.is_set():
                self._trouble("in_use")
        else:
            return
        try:
            self._keep_listening()
        finally:
            self._pulling.release()

    def _keep_listening(self) -> None:
        first, most = self.BACKOFF_SECONDS
        pause = first
        while not self._stopping.is_set():
            self._lived, broken = False, ""
            try:
                self._listen()
            except Exception as exc:
                broken = _broken_state(exc)
                if broken and broken != self._state and not self._stopping.is_set():
                    self._trouble(broken, exc)
                else:
                    logger.debug("[gmail] Push does not work (%s)", broken or type(exc).__name__)
            if self._stopping.is_set():
                break
            if self._lived:
                pause = first
            if broken or not self._lived:  # one connection that breaks is no news
                self._report(broken or "reconnecting")
            if broken == "bad_credentials":
                delay = self.SIGN_IN_RETRY_SECONDS
            elif broken == "key_rejected":
                delay = self.SIGNATURE_RETRY_SECONDS
            else:
                delay = self.BROKEN_RETRY_SECONDS if broken else pause * random.uniform(0.75, 1.25)
            self._stopping.wait(delay)
            pause = min(pause * 2, most)

    def _trouble(self, state: str, exc: Exception | None = None) -> None:
        logger.error("[gmail] Push does not work (%s): %s. Mail is still found by polling.", state,
                     exc if isinstance(exc, SignInNeeded) else BROKEN[state])
        self._report(state)

    def _listen(self) -> None:
        """Pull until something goes wrong or :meth:`stop` ends it."""
        compared = _compare_topic(self._account, self._settings)  # what we pull is gone for everybody else
        self._pull(wait=False)  # answered at once, so it shows whether the subscription can be read
        if not compared and self._state != UNCHECKED:
            logger.warning("[gmail] %s", UNCHECKED_NOTE)
        self._report("streaming" if compared else UNCHECKED)
        while not self._stopping.is_set():
            began = time.monotonic()
            try:
                rang = self._pull(wait=True)
            except Ambiguous:
                # Google ended the wait, or we did, or the line is dead: only another call can tell.
                if time.monotonic() - began < self.HELD_SECONDS:
                    raise
                rang = self._pull(wait=False)
            self._lived = True
            if not rang:
                self._stopping.wait(began + self.EMPTY_SECONDS - time.monotonic())

    def _pull(self, *, wait: bool) -> bool:
        """Whether there was a notification. After :meth:`stop` it is left for whoever pulls next."""
        if self._stopping.is_set():
            return False
        body: dict[str, Any] = {"maxMessages": 100} | ({} if wait else {"returnImmediately": True})
        answer = _ask(self._account, self._settings, ":pull", body, self.PULL_SECONDS if wait else CALL_SECONDS)
        ids = [message["ackId"] for message in answer.get("receivedMessages", [])]
        if not ids or self._stopping.is_set():
            return False
        try:
            _ask(self._account, self._settings, ":acknowledge", {"ackIds": ids})
        finally:
            self._wake()
        return True

    def _wake(self) -> None:
        try:
            if not self._stopping.is_set():
                self._on_wake()
        except Exception as exc:
            logger.warning("[gmail] Could not pass on a notification (%s)", type(exc).__name__)

    def _report(self, state: str) -> None:
        with self._reporting:
            if state == self._state or (self._stopping.is_set() and state != "stopped"):
                return
            self._state = state
            try:
                self._on_state(state)
            except Exception as exc:
                logger.warning("[gmail] Could not report the push state (%s)", type(exc).__name__)
