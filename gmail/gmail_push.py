"""Google Pub/Sub: a doorbell for the intake.

A notification only says that something changed in the mailbox. What changed comes from the history, so a notification
is acknowledged at once and its content is never looked at. A lost one costs time until the next poll and nothing else.
google-cloud-pubsub is imported when a stream starts; without it polling still works.
"""

import logging
import random
import threading
from collections.abc import Callable, Iterator
from functools import partial
from queue import Empty, SimpleQueue
from typing import TYPE_CHECKING, Any

from .credentials import pubsub_credentials
from .gmail_api import AuthFailed

if TYPE_CHECKING:
    from .config import Settings

logger = logging.getLogger(__name__)

# States that somebody has to act on. The others are connecting, streaming, reconnecting and stopped.
BROKEN = frozenset({"not_installed", "bad_credentials", "permission_denied", "not_found", "bad_request"})


def _client(settings: "Settings") -> Any:
    from google.cloud import pubsub_v1
    credentials = pubsub_credentials(settings)
    if credentials is None:
        return pubsub_v1.SubscriberClient()
    if not credentials.valid:  # a revoked sign-in shows here; from the stream it would look like an outage
        from google.auth.transport.requests import Request
        credentials.refresh(partial(Request(), timeout=10))
    return pubsub_v1.SubscriberClient(credentials=credentials)


def _broken_state(exc: Exception) -> str:
    """The state for an error that waiting does not cure, or "" for one that passes."""
    if isinstance(exc, ImportError):
        return "not_installed"
    if isinstance(exc, AuthFailed):
        return "bad_credentials"
    from google.api_core import exceptions as api
    from google.auth import exceptions as auth
    if isinstance(exc, (auth.DefaultCredentialsError, auth.RefreshError)):
        return "" if getattr(exc, "retryable", False) else "bad_credentials"
    for kind, state in ((api.Forbidden, "permission_denied"), (api.Unauthorized, "permission_denied"),
                        (api.NotFound, "not_found"), (api.BadRequest, "bad_request")):
        if isinstance(exc, kind):
            return state
    return ""


def subscription_problem(settings: "Settings") -> str:
    """For ``check``: why the subscription cannot work, as a state name, ``wrong_topic`` or ``unreachable``; "" when it
    is fine. ``permission_denied`` may only mean that this sign-in can read messages but not look at the settings."""
    try:
        with _client(settings) as client:
            found = client.get_subscription(subscription=settings.subscription, timeout=10, retry=None)
    except Exception as exc:
        return _broken_state(exc) or "unreachable"
    return "" if found.topic == settings.watch_topic else "wrong_topic"


class Subscriber:
    """One stream, kept open by one thread until :meth:`stop`. Serves once; make a new one to start again.

    ``on_wake`` and ``on_state`` are called from threads of this class and must not wait for the thread that calls
    :meth:`stop`. ``on_state`` gets a state when it changes.

    This uses the plain StreamingPull call and not ``client.subscribe()``. That one is made for work that takes time: it
    hides a lost connection, retries it by itself and can then need 10 seconds to stop."""

    BACKOFF_SECONDS = (1, 300)  # doubles from the first to the second
    BROKEN_RETRY_SECONDS = 900
    BEAT_SECONDS = 10  # between signs of life on an idle stream; one that got this far counts as open
    STOP_SECONDS = 4

    def __init__(self, settings: "Settings", on_wake: Callable[[], None], on_state: Callable[[str], None]):
        self._settings, self._on_wake, self._on_state = settings, on_wake, on_state
        self._stopping = threading.Event()
        self._lock = threading.Lock()  # guards _call; a stream that is over reports nothing
        self._call: Any = None  # the open stream
        self._lived = False  # whether the last stream was open for a while
        self._state = ""
        self._thread = threading.Thread(target=self._run, name="gmail-push", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Close the stream and wait for its threads, but not longer than ``STOP_SECONDS``."""
        self._stopping.set()
        with self._lock:
            if self._call is not None:
                self._call.cancel()
        if self._thread.is_alive():
            self._thread.join(self.STOP_SECONDS)

    def _run(self) -> None:
        first, most = self.BACKOFF_SECONDS
        pause = first
        self._report("connecting")
        while not self._stopping.is_set():
            self._lived, broken = False, ""
            try:
                self._listen()
            except Exception as exc:
                broken = _broken_state(exc)
                logger.log(logging.ERROR if broken and broken != self._state else logging.DEBUG,
                           "[gmail] The push stream ended (%s). Mail is still found by polling.",
                           broken or type(exc).__name__)
            if self._stopping.is_set():
                break
            if self._lived:
                pause = first
            if broken or not self._lived:  # Google ends every stream after a while; that is no news
                self._report(broken or "reconnecting")
            if broken == "not_installed":
                return
            self._stopping.wait(self.BROKEN_RETRY_SECONDS if broken else pause * random.uniform(0.75, 1.25))
            pause = min(pause * 2, most)
        self._report("stopped")

    def _listen(self) -> None:
        """Hold one stream open until it breaks or :meth:`stop` ends it."""
        acks: SimpleQueue[list[str] | None] = SimpleQueue()
        with _client(self._settings) as client:
            with self._lock:
                if self._stopping.is_set():
                    return
                self._call = client.streaming_pull(
                    self._requests(acks), retry=None, timeout=None,
                    metadata=(("x-goog-request-params", f"subscription={self._settings.subscription}"),))
            try:
                for answer in self._call:
                    if answer.received_messages:
                        acks.put([message.ack_id for message in answer.received_messages])
                        self._wake()
            finally:
                with self._lock:
                    self._call = None
                acks.put(None)

    def _requests(self, acks: "SimpleQueue[list[str] | None]") -> Iterator[Any]:
        """Our side of the stream. gRPC asks for the next request only once the one before is on its way, so with the
        second one the connection stands."""
        from google.pubsub_v1.types import StreamingPullRequest
        yield StreamingPullRequest(subscription=self._settings.subscription, stream_ack_deadline_seconds=60,
                                   max_outstanding_messages=100)
        while True:
            try:
                ack_ids = acks.get(timeout=self.BEAT_SECONDS)
            except Empty:
                ack_ids = []
            if ack_ids is None:
                return
            with self._lock:
                if self._call is not None:
                    self._lived = True
                    self._report("streaming")
            yield StreamingPullRequest(ack_ids=ack_ids)

    def _wake(self) -> None:
        try:
            if not self._stopping.is_set():
                self._on_wake()
        except Exception as exc:
            logger.warning("[gmail] Could not pass on a notification (%s)", type(exc).__name__)

    def _report(self, state: str) -> None:
        if state != self._state:
            self._state = state
            try:
                self._on_state(state)
            except Exception as exc:
                logger.warning("[gmail] Could not report the push state (%s)", type(exc).__name__)
