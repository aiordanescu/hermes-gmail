import logging
import threading
import time
from types import SimpleNamespace

import pytest

import sign_ins
from fake_gmail import FakeGmail
from fake_pubsub import FakePubSub
from gmail import gmail_push
from gmail.errors import Ambiguous
from gmail.gmail_push import Subscriber, subscription_problem
from gmail.sign_in import Account
from harness import wait_for

SETTINGS = SimpleNamespace(subscription="projects/example-project/subscriptions/mail",
                           watch_topic="projects/example-project/topics/mail")


@pytest.fixture
def google():
    server = FakeGmail()
    yield server
    server.pubsub.drop()
    server.close()


@pytest.fixture
def pubsub(google, monkeypatch):
    monkeypatch.setattr(Subscriber, "BACKOFF_SECONDS", (0.05, 0.2))
    monkeypatch.setattr(Subscriber, "EMPTY_SECONDS", 0.1)
    monkeypatch.setattr(Subscriber, "SIGN_IN_RETRY_SECONDS", 0.1)
    monkeypatch.setattr(gmail_push, "CALL_SECONDS", 2.0)
    return FakePubSub(google)


@pytest.fixture(params=sign_ins.BOTH)
def hermes(request, google, pubsub, tmp_path, monkeypatch):
    hermes = sign_ins.make(request.param, google, tmp_path, monkeypatch)
    hermes.sign_in("pubsub", "pubsub-refresh-1")
    return hermes


@pytest.fixture
def account(hermes):
    return Account(lambda: hermes.services, "pubsub")


@pytest.fixture
def make(account):
    """Factory. All subscribers of a test belong to one process, and all are stopped at its end."""
    made, pulls = [], {}

    def build(on_wake=None, on_state=None):
        one = Subscriber(account, SETTINGS, on_wake or (lambda: one.wakes.append(1)), on_state or (
            lambda state: one.states.append(state)), pulls)
        one.states, one.wakes = [], []
        made.append(one)
        return one
    yield build
    for one in made:
        one.stop()


@pytest.fixture
def subscriber(make):
    return make()


def test_a_notification_wakes_and_is_acknowledged(google, pubsub, subscriber, caplog):
    caplog.set_level(logging.DEBUG, "gmail")
    subscriber.start()
    wait_for(lambda: pubsub.open)
    ids = []
    for number, data in enumerate(("eyJlbWFpbCI6ICJhbGljZUBleGFtcGxlLmNvbSJ9", "not base64", ""), 1):
        ids.append(pubsub.publish(data))
        wait_for(lambda: len(subscriber.wakes) == number and pubsub.open)
    assert pubsub.acked == ids and subscriber.states == ["connecting", "streaming"]
    time.sleep(pubsub.lease + 0.3)
    assert len(subscriber.wakes) == 3 and pubsub.most_open == 1 and "example.com" not in caplog.text


def test_it_is_acknowledged_before_and_whatever_happens_to_the_wake_up(pubsub, make):
    acked = []

    def wake():
        acked.append(list(pubsub.acked))
        raise RuntimeError("the event loop is closed")

    make(wake, lambda state: 1 / 0).start()
    first = pubsub.publish()
    wait_for(lambda: acked == [[first]])
    second = pubsub.publish()
    wait_for(lambda: acked == [[first], [first, second]])


def test_a_notification_that_cannot_be_acknowledged_still_wakes(google, pubsub, subscriber):
    subscriber.start()
    wait_for(lambda: pubsub.open)
    google.fail(":acknowledge", status=503)
    pubsub.publish()
    wait_for(lambda: len(subscriber.wakes) == 2 and pubsub.acked)  # Google hands it out once more


@pytest.mark.parametrize("ends", ["by Google", "with an error", "by us"])
def test_the_end_of_a_long_wait_is_no_news(google, pubsub, subscriber, monkeypatch, ends):
    monkeypatch.setattr(Subscriber, "HELD_SECONDS", 0.2)
    if ends == "by us":
        monkeypatch.setattr(Subscriber, "PULL_SECONDS", 0.3)
    else:
        pubsub.hold = 0.3
    subscriber.start()
    for waits in range(1, 4):
        wait_for(lambda: pubsub.waited >= waits and pubsub.open)
        if ends == "with an error":
            time.sleep(0.25)
            pubsub.drop()
    pubsub.publish()
    wait_for(lambda: subscriber.wakes)
    assert subscriber.states == ["connecting", "streaming"]


def test_a_line_that_died_during_the_wait_is_news(google, pubsub, subscriber, monkeypatch):
    monkeypatch.setattr(Subscriber, "HELD_SECONDS", 0.2)
    subscriber.start()
    wait_for(lambda: pubsub.open)
    time.sleep(0.3)
    google.fail(":pull", status=503, times=None)
    pubsub.drop()
    wait_for(lambda: subscriber.states[-1] == "reconnecting")
    google.heal()
    wait_for(lambda: subscriber.states[-1] == "streaming")


def test_empty_answers_do_not_make_a_storm(pubsub, subscriber, monkeypatch):
    monkeypatch.setattr(Subscriber, "EMPTY_SECONDS", 0.4)
    pubsub.hold = 0
    subscriber.start()
    time.sleep(1)
    assert 2 <= pubsub.pulls <= 5


# -- Stopping ------------------------------------------------------------------


def test_stop_is_quick_and_a_pull_that_waits_does_nothing_any_more(pubsub, subscriber):
    subscriber.start()
    wait_for(lambda: pubsub.open)
    started = time.monotonic()
    subscriber.stop()
    assert time.monotonic() - started < 1 and subscriber.states[-1] == "stopped"
    ack_id = pubsub.publish()
    subscriber._thread.join(5)
    assert not subscriber._thread.is_alive()
    assert subscriber.wakes == [] and ack_id not in pubsub.acked and subscriber.states[-1] == "stopped"


def test_only_one_pulls_however_often_we_connect_again(pubsub, make):
    """The new one waits for the pull of the old one, and gets what that one left."""
    first = make()
    first.start()
    wait_for(lambda: pubsub.open)
    first.stop()
    for _ in range(5):
        one = make()
        one.start()
        one.stop()
        assert one.states == ["connecting", "stopped"]
    last = make()
    last.start()
    time.sleep(0.5)
    assert last.states == ["connecting"] and pubsub.open == 1
    pubsub.publish()
    wait_for(lambda: last.wakes and last.states == ["connecting", "streaming"])
    assert first.wakes == [] and pubsub.most_open == 1
    last.stop()
    pubsub.drop()
    wait_for(lambda: not [one for one in threading.enumerate() if one.name == "gmail-push"])


@pytest.mark.parametrize("trouble", ["offline", "not found"])
def test_stop_ends_a_pause(google, pubsub, subscriber, monkeypatch, trouble):
    monkeypatch.setattr(Subscriber, "BACKOFF_SECONDS", (30, 30))
    if trouble == "offline":
        google.fail(":pull", drop="before", times=None)
    else:
        pubsub.fail(404)
    subscriber.start()
    wait_for(lambda: subscriber.states[-1:] == [{"offline": "reconnecting", "not found": "not_found"}[trouble]])
    subscriber.stop()
    subscriber._thread.join(1)
    assert not subscriber._thread.is_alive()


def test_stop_before_and_right_after_the_start(pubsub, make):
    make().stop()
    quick = make()
    quick.start()
    quick.stop()
    quick._thread.join(5)
    assert quick.states[-1] == "stopped" and not quick._thread.is_alive()


def test_nothing_is_read_after_stop_when_a_long_wait_fails(google, pubsub, subscriber, monkeypatch):
    """Another pull would take messages away from whoever pulls next."""
    monkeypatch.setattr(Subscriber, "HELD_SECONDS", 0)
    subscriber.start()
    wait_for(lambda: pubsub.open)
    subscriber.stop()
    pulls = pubsub.pulls
    pubsub.drop()
    subscriber._thread.join(5)
    assert not subscriber._thread.is_alive() and pubsub.pulls == pulls


# -- The right subscription ------------------------------------------------------


def test_nothing_is_read_from_a_subscription_of_another_topic(pubsub, subscriber, monkeypatch, caplog):
    monkeypatch.setattr(Subscriber, "BROKEN_RETRY_SECONDS", 0.1)
    right, pubsub.topic = pubsub.topic, "projects/example-project/topics/other"
    ack_id = pubsub.publish()
    subscriber.start()
    wait_for(lambda: "wrong_topic" in subscriber.states)
    time.sleep(0.5)
    assert pubsub.pulls == 0 and pubsub.acked == [] and subscriber.states == ["connecting", "wrong_topic"]
    assert "another topic than watch_topic" in caplog.text
    pubsub.topic = right
    wait_for(lambda: ack_id in pubsub.acked)
    assert subscriber.states[-1] == "streaming"


def test_a_sign_in_that_may_only_pull_still_works(pubsub, subscriber, caplog):
    pubsub.viewer = False
    pubsub.publish()
    subscriber.start()
    wait_for(lambda: subscriber.wakes and pubsub.waited)
    assert subscriber.states == ["connecting", "streaming_unchecked"]
    assert caplog.text.count("not compared with watch_topic") == 1


def test_two_mailboxes_on_one_subscription(pubsub, make, monkeypatch, caplog):
    monkeypatch.setattr(Subscriber, "TAKEN_SECONDS", 0.5)
    first, second = make(), make()
    first.start()
    wait_for(lambda: pubsub.open)
    second.start()
    wait_for(lambda: second.states == ["connecting", "in_use"])
    time.sleep(0.5)
    assert pubsub.most_open == 1 and caplog.text.count("another mailbox in this gateway") == 1
    first.stop()
    pubsub.drop()
    wait_for(lambda: second.states[-1] == "streaming")


# -- Trouble -------------------------------------------------------------------


def test_a_lost_connection_comes_back_as_one(pubsub, subscriber):
    subscriber.start()
    for waits in range(1, 5):
        wait_for(lambda: pubsub.waited == waits and pubsub.open == 1)
        pubsub.drop()
    pubsub.publish()
    wait_for(lambda: subscriber.wakes)
    assert pubsub.most_open == 1


def test_an_unreachable_server_is_not_called_streaming(google, pubsub, subscriber):
    google.fail(":pull", drop="before", times=None)
    subscriber.start()
    wait_for(lambda: "reconnecting" in subscriber.states)
    time.sleep(0.5)
    assert "streaming" not in subscriber.states


@pytest.mark.parametrize("status, state", [
    (403, "permission_denied"), (404, "not_found"), (401, "permission_denied"), (400, "bad_request")])
def test_an_error_for_a_person_is_reported_and_retried_slowly(pubsub, subscriber, monkeypatch, caplog, status, state):
    monkeypatch.setattr(Subscriber, "BROKEN_RETRY_SECONDS", 1.0)
    pubsub.fail(status)
    subscriber.start()
    wait_for(lambda: state in subscriber.states)
    pulls = pubsub.pulls
    time.sleep(0.5)
    assert pubsub.pulls == pulls
    pubsub.heal()
    wait_for(lambda: subscriber.states[-1] == "streaming")
    assert subscriber.states == ["connecting", state, "streaming"]
    errors = [record.getMessage() for record in caplog.records if record.name == "gmail.gmail_push"]
    assert len(errors) == 1 and state in errors[0] and "secret" not in errors[0] and "example" not in errors[0]


def test_the_backoff_grows_to_its_limit(make, monkeypatch):
    waits, calls = [], []

    def listen(self):
        calls.append(1)
        if len(calls) == 6:
            self._lived = True
        if len(calls) == 8:
            self._stopping.set()
        raise Ambiguous(0, "ConnectError")

    monkeypatch.setattr(Subscriber, "_listen", listen)
    monkeypatch.setattr(gmail_push.random, "uniform", lambda low, high: 1)
    monkeypatch.setattr(Subscriber, "BACKOFF_SECONDS", (1, 10))
    subscriber = make()
    monkeypatch.setattr(subscriber._stopping, "wait", waits.append)
    subscriber._keep_listening()
    assert waits == [1, 2, 4, 8, 10, 1, 2]


# -- The sign-in ----------------------------------------------------------------


@pytest.mark.parametrize("how", ["missing", "revoked"])
def test_a_sign_in_that_is_missing_or_revoked_and_comes_back(google, pubsub, subscriber, hermes, caplog, how):
    if how == "missing":
        hermes.sign_out("pubsub")
    else:
        google.refresh_tokens.discard("pubsub-refresh-1")
    subscriber.start()
    wait_for(lambda: subscriber.states[-1:] == ["bad_credentials"])
    time.sleep(0.4)
    asked = len(google.calls)
    time.sleep(0.4)
    assert pubsub.pulls == 0 and len(google.calls) == asked <= 1  # Hermes knows; Google is not asked again and again
    [error] = [record.getMessage() for record in caplog.records if record.name == "gmail.gmail_push"]
    assert "hermes auth add gmail-platform:pubsub" in error
    google.refresh_tokens.add("pubsub-refresh-1")
    hermes.sign_in("pubsub", "pubsub-refresh-1")
    wait_for(lambda: subscriber.states[-1] == "streaming")


def test_a_sign_in_revoked_while_a_pull_waits(google, pubsub, subscriber):
    subscriber.start()
    wait_for(lambda: pubsub.open)
    google.refresh_tokens.discard("pubsub-refresh-1")
    google.expire_access()
    pubsub.drop()
    wait_for(lambda: subscriber.states[-1] == "bad_credentials")


def test_the_sign_in_for_the_mailbox_is_no_way_in(google, pubsub, subscriber, hermes):
    hermes.sign_out("pubsub")
    subscriber.start()
    wait_for(lambda: subscriber.states[-1:] == ["bad_credentials"])
    assert google.requests == []


# -- The check -----------------------------------------------------------------


def test_the_check_of_the_subscription(pubsub, account, hermes):
    assert subscription_problem(account, SETTINGS) == ""
    pubsub.topic = "projects/example-project/topics/other"
    assert subscription_problem(account, SETTINGS) == "wrong_topic"
    pubsub.viewer = False  # it may pull and acknowledge, which is all that the role Pub/Sub Subscriber gives
    assert subscription_problem(account, SETTINGS) == "streaming_unchecked"
    pubsub.fail(503)
    assert subscription_problem(account, SETTINGS) == "unreachable"
    hermes.sign_out("pubsub")
    assert subscription_problem(account, SETTINGS) == "bad_credentials"


def test_a_lock_free_at_the_deadline_is_not_reported_in_use(monkeypatch):
    states, clock = [], [0]

    class Lock:
        def acquire(self, timeout):
            if clock[0]:
                return True
            clock[0] = 100  # the owner let go while this thread was waiting to run again
            return False

        def release(self):
            pass

    monkeypatch.setattr(gmail_push, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    subscriber = Subscriber(None, SETTINGS, lambda: None, states.append, {SETTINGS.subscription: Lock()})
    subscriber._keep_listening = lambda: None
    subscriber._run()
    assert states == ["connecting"]
