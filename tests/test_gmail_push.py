import logging
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import fake_gmail  # noqa: F401  (makes the plugin importable without Hermes)
from conftest import ROOT
from gmail import gmail_push
from gmail.gmail_api import AuthFailed
from gmail.gmail_push import Subscriber, subscription_problem

pytest.importorskip("google.cloud.pubsub_v1")
import grpc
from google.auth.exceptions import RefreshError, TransportError

from fake_pubsub import FakePubSub

SETTINGS = SimpleNamespace(subscription="projects/example-project/subscriptions/mail",
                           watch_topic="projects/example-project/topics/mail", pubsub_mode="adc", pubsub_file=None)


def wait_for(check, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError("timed out")


@pytest.fixture
def pubsub(monkeypatch):
    server = FakePubSub()
    monkeypatch.setenv("PUBSUB_EMULATOR_HOST", server.host)
    monkeypatch.setattr(Subscriber, "BACKOFF_SECONDS", (0.05, 0.2))
    monkeypatch.setattr(Subscriber, "BEAT_SECONDS", 0.2)
    yield server
    server.close()


@pytest.fixture
def subscriber(pubsub):
    states, wakes = [], []
    subscriber = Subscriber(SETTINGS, lambda: wakes.append(1), states.append)
    subscriber.states, subscriber.wakes = states, wakes
    yield subscriber
    subscriber.stop()


def test_a_notification_wakes_and_is_acknowledged(pubsub, subscriber, caplog):
    caplog.set_level(logging.DEBUG, "gmail")
    subscriber.start()
    wait_for(lambda: pubsub.open)
    ids = [pubsub.publish(data) for data in (b'{"emailAddress": "alice@example.com"}', b"\xff not json", b"")]
    wait_for(lambda: len(subscriber.wakes) == 3 and sorted(pubsub.acked) == ids)
    wait_for(lambda: subscriber.states == ["connecting", "streaming"])
    beats = pubsub.beats
    wait_for(lambda: pubsub.beats > beats + 1)  # an idle stream shows that it lives
    assert pubsub.opened == pubsub.most_open == 1 and "example.com" not in caplog.text


def test_it_is_acknowledged_before_and_whatever_happens_to_the_wake_up(pubsub, monkeypatch):
    acked_before = []

    def wake():
        acked_before.append(True)
        raise RuntimeError("the event loop is closed")

    subscriber = Subscriber(SETTINGS, wake, lambda state: 1 / 0)
    subscriber.start()
    try:
        wait_for(lambda: pubsub.open)
        first = pubsub.publish()
        wait_for(lambda: first in pubsub.acked)
        second = pubsub.publish()
        wait_for(lambda: second in pubsub.acked and len(acked_before) == 2)
    finally:
        subscriber.stop()


@pytest.mark.parametrize("online", [True, False])
def test_stop_is_quick_and_leaves_no_thread(pubsub, subscriber, monkeypatch, online):
    monkeypatch.setattr(Subscriber, "BEAT_SECONDS", 30)  # nothing may sit through that
    if not online:
        pubsub.close()
    before = set(threading.enumerate())
    subscriber.start()
    if online:
        wait_for(lambda: pubsub.open)
        pubsub.publish()
        wait_for(lambda: subscriber.wakes)
    else:
        time.sleep(0.5)
    started = time.monotonic()
    subscriber.stop()
    assert time.monotonic() - started < 4 and subscriber.states[-1] == "stopped"
    wait_for(lambda: not [thread for thread in set(threading.enumerate()) - before
                          if "ThreadPoolExecutor" not in thread.name], timeout=3)  # those belong to the fake server


def test_stop_before_and_right_after_the_start(pubsub):
    states = []
    never = Subscriber(SETTINGS, lambda: None, states.append)
    never.stop()
    quick = Subscriber(SETTINGS, lambda: None, states.append)
    quick.start()
    quick.stop()
    assert states[-1] == "stopped" and not quick._thread.is_alive()
    wait_for(lambda: not pubsub.open)


def test_a_lost_stream_comes_back_as_one(pubsub, subscriber):
    subscriber.start()
    wait_for(lambda: pubsub.open)
    for lost in range(1, 4):
        pubsub.drop()
        wait_for(lambda: pubsub.opened > lost and pubsub.open == 1)
    pubsub.publish()
    wait_for(lambda: subscriber.wakes)
    assert pubsub.most_open == 1


def test_a_stream_that_google_ends_after_a_while_is_no_news(pubsub, subscriber):
    subscriber.start()
    for streams in (1, 2):
        wait_for(lambda: pubsub.opened == streams and pubsub.open and subscriber._lived)
        pubsub.drop()
    wait_for(lambda: pubsub.opened == 3)
    assert subscriber.states == ["connecting", "streaming"]


def test_an_unreachable_server_is_not_called_streaming(pubsub, subscriber):
    pubsub.close()
    subscriber.start()
    wait_for(lambda: "reconnecting" in subscriber.states)
    time.sleep(0.5)
    assert "streaming" not in subscriber.states


@pytest.mark.parametrize("code, state", [
    (grpc.StatusCode.PERMISSION_DENIED, "permission_denied"), (grpc.StatusCode.NOT_FOUND, "not_found"),
    (grpc.StatusCode.UNAUTHENTICATED, "permission_denied"), (grpc.StatusCode.INVALID_ARGUMENT, "bad_request")])
def test_an_error_for_a_person_is_reported_and_retried_slowly(pubsub, subscriber, monkeypatch, caplog, code, state):
    monkeypatch.setattr(Subscriber, "BROKEN_RETRY_SECONDS", 1.0)
    pubsub.fail(code)
    subscriber.start()
    wait_for(lambda: state in subscriber.states)
    opened = pubsub.opened
    time.sleep(0.5)
    assert pubsub.opened == opened
    pubsub.heal()
    wait_for(lambda: subscriber.states[-1] == "streaming")
    assert subscriber.states == ["connecting", state, "streaming"]
    errors = [record.getMessage() for record in caplog.records if record.name == "gmail.gmail_push"]
    assert len(errors) == 1 and state in errors[0] and "secret" not in errors[0] and "example-project" not in errors[0]


def test_the_backoff_grows_to_its_limit(monkeypatch):
    waits, calls = [], []

    def listen(self):
        calls.append(1)
        if len(calls) == 6:
            self._lived = True
        if len(calls) == 8:
            self._stopping.set()
        raise ConnectionError

    monkeypatch.setattr(Subscriber, "_listen", listen)
    monkeypatch.setattr(gmail_push.random, "uniform", lambda low, high: 1)
    monkeypatch.setattr(Subscriber, "BACKOFF_SECONDS", (1, 10))
    subscriber = Subscriber(SETTINGS, lambda: None, lambda state: None)
    monkeypatch.setattr(subscriber._stopping, "wait", waits.append)
    subscriber._run()
    assert waits == [1, 2, 4, 8, 10, 1, 2]


# -- Credentials ---------------------------------------------------------------


class Credentials:
    valid = False

    def __init__(self, error=None):
        self.error, self.refreshed = error, 0

    def refresh(self, request):
        self.refreshed += 1
        if self.error:
            raise self.error
        self.valid = True


@pytest.mark.parametrize("error, state", [
    (RefreshError("invalid_grant: secret"), "bad_credentials"), (TransportError("secret"), "reconnecting"),
    (RefreshError("secret", retryable=True), "reconnecting")])
def test_a_refused_sign_in_is_seen_before_the_stream_hides_it(pubsub, subscriber, monkeypatch, caplog, error, state):
    monkeypatch.setattr(gmail_push, "pubsub_credentials", lambda settings: Credentials(error))
    subscriber.start()
    wait_for(lambda: subscriber.states[-1] == state)
    assert pubsub.opened == 0 and "secret" not in caplog.text


def test_a_sign_in_revoked_later_is_seen_too(pubsub, subscriber, monkeypatch):
    credentials = Credentials()
    monkeypatch.setattr(gmail_push, "pubsub_credentials", lambda settings: credentials)
    subscriber.start()
    wait_for(lambda: subscriber.states[-1] == "streaming")
    assert credentials.refreshed == 1
    credentials.error, credentials.valid = RefreshError("invalid_grant"), False
    pubsub.drop()
    wait_for(lambda: subscriber.states[-1] == "bad_credentials")
    wait_for(lambda: not pubsub.open)


def test_a_bad_credentials_file(pubsub, subscriber, monkeypatch):
    def refuse(settings):
        raise AuthFailed(0, "pubsub_credentials_unreadable")

    monkeypatch.setattr(gmail_push, "pubsub_credentials", refuse)
    subscriber.start()
    wait_for(lambda: subscriber.states[-1] == "bad_credentials")


def test_without_the_library_the_state_says_so(subscriber, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "google.cloud", None)
    subscriber.start()
    subscriber._thread.join(5)
    assert not subscriber._thread.is_alive() and subscriber.states == ["connecting", "not_installed"]
    assert "not_installed" in caplog.text and subscription_problem(SETTINGS) == "not_installed"
    subscriber.stop()


def test_nothing_of_google_is_imported_for_polling():
    code = ("import sys, types; package = types.ModuleType('gmail'); package.__path__ = [sys.argv[1]];"
            "sys.modules['gmail'] = package; import gmail.gmail_push, gmail.gmail_api, gmail.credentials;"
            "print([name for name in sys.modules if name.startswith(('google', 'grpc', 'requests'))])")
    found = subprocess.run([sys.executable, "-c", code, str(ROOT / "gmail")], capture_output=True, text=True,
                           timeout=20)
    assert found.stdout.strip() == "[]", found.stderr


# -- The check -----------------------------------------------------------------


def test_the_check_of_the_subscription(pubsub):
    assert subscription_problem(SETTINGS) == ""
    pubsub.topic = "projects/example-project/topics/other"
    assert subscription_problem(SETTINGS) == "wrong_topic"
    pubsub.fail(grpc.StatusCode.PERMISSION_DENIED)
    assert subscription_problem(SETTINGS) == "permission_denied"
    pubsub.fail(grpc.StatusCode.UNAVAILABLE)
    assert subscription_problem(SETTINGS) == "unreachable"
