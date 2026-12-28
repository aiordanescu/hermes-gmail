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

from .errors import Ambiguous, ApiError, AuthFailed, NotFound, RateLimited, Unreachable, refusal
from .sign_in import SignInNeeded

if TYPE_CHECKING:
    from .config import Settings
    from .sign_in import Account

logger = logging.getLogger(__name__)

BASE_URL = "https://pubsub.googleapis.com/v1/"
CALL_SECONDS = 10.0
# States that somebody has to act on. The others are connecting, streaming, reconnecting and stopped.
BROKEN = frozenset({"bad_credentials", "permission_denied", "not_found", "bad_request"})


def _ask(account: "Account", settings: "Settings", verb: str = "", body: dict[str, Any] | None = None,
         timeout: float = CALL_SECONDS) -> dict[str, Any]:
    url = BASE_URL + quote(settings.subscription, safe="/:") + verb
    answer = account.request("POST" if verb else "GET", url, body, timeout=timeout)
    if answer.status != 200:
        raise refusal(answer.status, answer.headers, answer.body)
    try:
        return json.loads(answer.body)
    except ValueError:
        raise Ambiguous(answer.status, "bad_answer") from None


def _broken_state(exc: Exception) -> str:
    """The state for an error that waiting does not cure, or "" for one that passes."""
    if isinstance(exc, AuthFailed):
        return "permission_denied" if exc.status else "bad_credentials"
    if isinstance(exc, NotFound):
        return "not_found"
    passes = not isinstance(exc, ApiError) or isinstance(exc, (Ambiguous, RateLimited, Unreachable))
    return "" if passes else "bad_request"


def subscription_problem(account: "Account", settings: "Settings") -> str:
    """For ``check``: why the subscription cannot work, as a state name, ``wrong_topic`` or ``unreachable``; "" when it
    is fine. ``permission_denied`` may only mean that this sign-in can read messages but not look at the settings."""
    try:
        found = _ask(account, settings)
    except ApiError as exc:
        return _broken_state(exc) or "unreachable"
    return "" if found.get("topic") == settings.watch_topic else "wrong_topic"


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
    PULL_SECONDS = 60.0  # then we hang up and pull again, so no thread is left for longer
    HELD_SECONDS = 20  # a pull that waited this long did its work, however it ended
    EMPTY_SECONDS = 10  # the least time between two pulls that bring nothing
    STOP_SECONDS = 0.5

    def __init__(self, account: "Account", settings: "Settings", on_wake: Callable[[], None],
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
        while not self._pulling.acquire(timeout=0.2):  # an earlier subscriber still has a pull out
            if self._stopping.is_set():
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
                logger.log(logging.ERROR if broken and broken != self._state else logging.DEBUG,
                           "[gmail] Push does not work (%s). Mail is still found by polling.%s", broken or
                           type(exc).__name__, f" {exc}" if isinstance(exc, SignInNeeded) else "")
            if self._stopping.is_set():
                break
            if self._lived:
                pause = first
            if broken or not self._lived:  # one connection that breaks is no news
                self._report(broken or "reconnecting")
            self._stopping.wait(self.SIGN_IN_RETRY_SECONDS if broken == "bad_credentials" else
                                self.BROKEN_RETRY_SECONDS if broken else pause * random.uniform(0.75, 1.25))
            pause = min(pause * 2, most)

    def _listen(self) -> None:
        """Pull until something goes wrong or :meth:`stop` ends it."""
        self._pull(wait=False)  # answered at once, so it shows whether the subscription can be read
        self._report("streaming")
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
