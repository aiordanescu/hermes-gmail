"""A profile-bound subscriber with no Google SDK, host login or network."""

import hashlib
import json
import ssl
import threading
from contextvars import ContextVar
from types import SimpleNamespace

import jwt
import pytest

from fake_pubsub import service_key
from gmail import service_account
from gmail.config import ConfigError, load
from gmail.gmail_push import BROKEN, CONSUME, Subscriber, pubsub_account, subscription_problem
from gmail.service_account import KEY, KeyProblem, ServiceAccount
from gmail.sign_in import Account
from harness import wait_for

BASE = {"address": "agent@example.com", "allow_from": ["alice@example.com"]}
PUSH = {"watch_topic": "projects/example-project/topics/mail",
        "subscription": "projects/example-project/subscriptions/box"}


def pin(value):
    return hashlib.sha256(value.encode()).hexdigest()


def test_choice_is_explicit(tmp_path):
    for extra in ({}, PUSH, {**PUSH, "pubsub_auth": "oauth"}):
        settings = load(BASE | extra, tmp_path)
        assert isinstance(pubsub_account(settings, lambda: pytest.fail("read a secret")), Account)
    for extra in ({"pubsub_auth": "service_account"}, {**PUSH, "pubsub_auth": "automatic"},
                  {**PUSH, "pubsub_key_sha256": pin("x")}, {**PUSH, "pubsub_key_sha256": "secret"}):
        with pytest.raises(ConfigError) as caught:
            load(BASE | extra, tmp_path)
        assert "secret" not in str(caught.value)


@pytest.fixture
def keypair():
    return service_key()


@pytest.fixture
def settings(keypair, tmp_path):
    return load(BASE | PUSH | {"pubsub_auth": "service_account", "pubsub_key_sha256": pin(keypair[0])}, tmp_path)


@pytest.fixture
def wire(monkeypatch):
    sent = []
    replies = {}

    class Connection:
        def __init__(self, host, *, timeout, context):
            assert host == "pubsub.googleapis.com" and timeout in (10, 60)
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname and not context.keylog_filename

        def request(self, method, path, data, headers):
            path, _, self.verb = path.partition(":")
            assert path == "/v1/" + PUSH["subscription"]
            assert method == ("POST" if self.verb else "GET")
            sent.append((self.verb, json.loads(data) if data else None, headers["Authorization"]))

        def getresponse(self):
            status, body = replies.get(self.verb, (200, {"topic": PUSH["watch_topic"]}))
            if isinstance(body, Exception):
                raise body
            return SimpleNamespace(status=status, getheaders=lambda: [("Location", "https://trap.invalid")],
                                   read=lambda: json.dumps(body).encode())

        def close(self):
            pass

    monkeypatch.setattr(service_account, "HTTPSConnection", Connection)
    return sent, replies


def test_profile_survives_the_thread_and_renewal(settings, keypair, wire, monkeypatch):
    value, public = keypair
    sent, replies = wire
    replies["pull"] = (200, {"receivedMessages": [{"ackId": "ack"}]})
    active = ContextVar("active", default="other")
    reads = []

    def services():
        reads.append((threading.current_thread().name, active.get()))
        return SimpleNamespace(secrets={KEY: value if active.get() == "mail" else "another key"})

    token = active.set("mail")
    account = pubsub_account(settings, services)
    active.reset(token)
    now = [int(service_account.time.time())]
    monkeypatch.setattr(service_account, "time", SimpleNamespace(time=lambda: now[0]))
    wake = threading.Event()
    subscriber = Subscriber(account, settings, lambda: (wake.set(), subscriber._stopping.set()), lambda state: None)
    subscriber.start()
    try:
        wait_for(wake.is_set, timeout=3)
    finally:
        subscriber.stop()
    assert [verb for verb, _, _ in sent] == ["", "pull", "acknowledge"]
    assert sent[-1][1] == {"ackIds": ["ack"]} and len({auth for _, _, auth in sent}) == 1
    assert reads == [("gmail-push", "mail")]
    original = sent[0][2]
    claims = jwt.decode(original.removeprefix("Bearer "), public, algorithms=["RS256"],
                        audience="https://pubsub.googleapis.com/")
    assert claims == {"iss": "bell@example.iam.gserviceaccount.com", "sub": "bell@example.iam.gserviceaccount.com",
                      "aud": "https://pubsub.googleapis.com/", "iat": now[0], "exp": now[0] + 3600}
    now[0] += 55 * 60
    replies["testIamPermissions"] = (200, {"permissions": [CONSUME]})
    assert subscription_problem(account, settings) == ""
    assert reads[-1][1] == "mail" and len(reads) == 2 and sent[-1][2] != original


def test_rejected_signature_is_replaced_after_a_minute(settings, keypair, wire, monkeypatch, tmp_path):
    sent, replies = wire
    replies[""] = (401, {})
    now = [int(service_account.time.time())]
    monkeypatch.setattr(service_account, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys"))
    account = pubsub_account(settings, lambda: SimpleNamespace(secrets={KEY: keypair[0]}))
    states = []

    def report(state):
        states.append(state)
        if state == "streaming":
            subscriber._stopping.set()

    def wait(delay):
        assert states == ["key_rejected"] and delay == 60
        now[0] += delay
        replies.clear()

    subscriber = Subscriber(account, settings, lambda: None, report)
    monkeypatch.setattr(subscriber._stopping, "wait", wait)
    subscriber._keep_listening()
    assert states == ["key_rejected", "streaming"]
    assert [verb for verb, _, _ in sent] == ["", "", "pull"]
    assert sent[0][2] != sent[1][2] == sent[2][2]
    assert not (tmp_path / "keys").exists()


@pytest.mark.parametrize("status, topic, grants, state", [
    (200, PUSH["watch_topic"], [CONSUME], ""), (403, "", [CONSUME], "streaming_unchecked"),
    (403, "", [], "no_consume"), (200, PUSH["watch_topic"], [], "no_consume"),
    (200, "other", [], "wrong_topic"), (401, "", [], "key_rejected"), (404, "", [], "not_found"),
    (503, "", [], "unreachable"), (302, "", [], "bad_request")])
def test_check_never_consumes_or_follows_redirects(settings, keypair, wire, status, topic, grants, state):
    sent, replies = wire
    replies[""] = (status, {"topic": topic})
    replies["testIamPermissions"] = (200, {"permissions": grants})
    account = pubsub_account(settings, lambda: SimpleNamespace(secrets={KEY: keypair[0]}))
    assert subscription_problem(account, settings) == state
    assert sent and all(verb in ("", "testIamPermissions") for verb, _, _ in sent)
    if len(sent) == 2:
        assert sent[-1][:2] == ("testIamPermissions", {"permissions": [CONSUME]})


@pytest.mark.parametrize("value, state", [
    ("", "missing_key"), ("/tmp/secret.json", "invalid_key"), ('{"type":"authorized_user"}', "invalid_key"),
    ('{"type":"external_account","credential_source":{"file":"secret"}}', "invalid_key"),
    ('{"type":"service_account","universe_domain":"trap.invalid"}', "invalid_key"),
    ('{"type":"service_account","private_key":"secret","private_key_id":"id","client_email":"a"}', "invalid_key")])
def test_bad_keys_do_not_leave_the_process(value, state, settings, wire, caplog, monkeypatch):
    monkeypatch.setenv(KEY, "host-secret")
    account = ServiceAccount(lambda: SimpleNamespace(secrets={KEY: value}), pin(value))
    assert subscription_problem(account, settings) == state
    assert subscription_problem(ServiceAccount(lambda: None, ""), settings) == "missing_pin"
    assert not wire[0] and "secret" not in caplog.text + BROKEN[state]


def test_errors_are_private_and_permission_denial_does_not_change_identity(settings, keypair, wire, caplog):
    sent, replies = wire
    account = pubsub_account(settings, lambda: SimpleNamespace(secrets={KEY: keypair[0]}))
    replies[""] = (200, RuntimeError("secret"))
    assert subscription_problem(account, settings) == "unreachable"
    replies[""] = (403, {})
    replies["pull"] = (403, {"error": {"message": "secret"}})
    states = []
    subscriber = Subscriber(account, settings, lambda: pytest.fail("unexpected wake"), states.append)
    subscriber.start()
    try:
        wait_for(lambda: "permission_denied" in states, timeout=3)
    finally:
        subscriber.stop()
    assert "secret" not in caplog.text and sent[-1][2] not in caplog.text and "auth add" not in caplog.text
    assert [verb for verb, _, _ in sent] == ["", "", "pull"]
    with pytest.raises(ValueError):
        account.request("GET", "https://trap.invalid/", timeout=10)
    with pytest.raises(KeyProblem) as caught:
        ServiceAccount(lambda: SimpleNamespace(secrets={KEY: "secret"}), pin("other"))._bearer()
    assert caught.value.reason == "wrong_key" and "secret" not in str(caught.value)
