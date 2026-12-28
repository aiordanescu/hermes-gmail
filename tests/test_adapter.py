"""The transport against the fake Gmail, with a stand-in for the gateway's side of the connection."""

import asyncio
import contextlib
import dataclasses
import json
import logging
import time
from types import SimpleNamespace

import pytest

import sign_ins
from fake_gmail import FakeGmail
from fake_pubsub import FakePubSub
from gmail.config import FALLBACK_TEXT
from harness import needs_hermes, wait_for

pytestmark = needs_hermes

ALICE, BOB = "alice@example.com", "bob@example.com"


class Host:
    """The gateway's side of one connection: runs each message through ``brain`` and records what is reported."""

    def __init__(self, brain=None, allowed=True):
        self.brain, self.allowed = brain, allowed
        self.messages, self.commands, self.failures, self.states = [], [], [], []
        self._tasks = set()

    async def dispatch(self, message):
        if message.kind == "command":
            self.commands.append(message)
            return
        self.messages.append(message)
        if self.brain:
            task = asyncio.create_task(self.brain(message))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def report_failure(self, reason, *, retryable):
        self.failures.append((reason, retryable))

    async def report_status(self, state, detail=None):
        self.states.append(state)

    async def authorized(self, user_id, chat_type="dm", chat_id=None):
        return self.allowed

    async def connect(self, adapter):
        return await adapter.connect(self.dispatch, report_failure=self.report_failure, is_reconnect=False,
                                     authorized=self.authorized, report_status=self.report_status)

    @contextlib.asynccontextmanager
    async def connected(self, adapter):
        assert await self.connect(adapter), self.failures
        try:
            yield
        finally:
            await adapter.disconnect()


@pytest.fixture
def gmail():
    fake = FakeGmail()
    yield fake
    fake.close()


@pytest.fixture
def hermes(gmail, tmp_path, monkeypatch):
    """Signed in to the mailbox, with Hermes's own code."""
    return sign_ins.make("hermes", gmail, tmp_path, monkeypatch)


@pytest.fixture
def make(gmail, hermes, tmp_path, monkeypatch):
    """Factory: ``make(**extra)`` gives a transport for the mailbox. All of one test share the store."""
    from hermes_sdk.platform import PlatformSettings
    from gmail import adapter
    monkeypatch.setattr(adapter.GmailClient, "BACKOFF_SECONDS", (0.01,))
    monkeypatch.setattr(adapter, "BACKOFF_SECONDS", (0.05,))
    adapter._HOOKED[tmp_path.resolve()] = object()
    deliver = gmail.deliver

    def deliver_and_ring(*args, **kwargs):
        mail = deliver(*args, **kwargs)
        for one in adapter._TRANSPORTS.values():
            one._wake.set()
        return mail
    gmail.deliver = deliver_and_ring

    def build(secrets=None, profile="default", **extra):
        extra = {"address": gmail.address, "allow_from": [ALICE, BOB], **extra}
        services = SimpleNamespace(
            data_dir=tmp_path / "data", secrets=secrets or {}, **vars(hermes.services),
            profile_home=tmp_path if profile == "default" else tmp_path / "profiles" / profile,
            profiles=SimpleNamespace(names=("default",), active=profile),
            settings=SimpleNamespace(platform=lambda name: SimpleNamespace(extra=extra)))
        build.extra = extra
        one = adapter.GmailTransport(services, PlatformSettings(enabled=True, extra=extra))
        one.TICK_SECONDS = one.SETTLE_SECONDS = 0.05
        one.TURNED_AWAY_SECONDS, one.RESEND_SECONDS, one.INTERRUPTED_SECONDS = (0, 0, 0, 0), 0.2, 0.2
        one.START_SECONDS = one.FINISH_SECONDS = 1
        return one

    yield build
    adapter._HOOKED.pop(tmp_path.resolve(), None)
    adapter._TRANSPORTS.clear()


@pytest.fixture
def store(make, tmp_path):
    from gmail.store import Store
    made = Store(tmp_path / "data" / "gmail.db")
    made.bind("agent@example.com")
    made.advance("1000", [])  # what the fake mailbox starts with
    return made


async def until(check, timeout=10):
    await asyncio.to_thread(wait_for, check, timeout)


async def reaches(store, gmail_id, *states):
    await until(lambda: (row := store.get(gmail_id)) and row.state in (states or ("sent",)))


def ctx(chat="agent@example.com", thread="t", sender=ALICE, platform="gmail", home=None, fork=""):
    origin = SimpleNamespace(platform=platform, chat_id=chat, thread_id=thread, user_id=sender)
    services = SimpleNamespace(profile_home=home, host_settings={})
    return SimpleNamespace(session=SimpleNamespace(origin=origin, fork_origin=fork), services=services)


def of(message, home):
    return ctx(message.chat_id, message.thread_id, message.user_id, home=home)


def brain(adapter, *steps, answer="Fine.", home=None, **ended):
    """What Hermes does with one mail: begins its turn, does ``steps``, reports the answer and the end."""
    from hermes_sdk.hooks import TurnEnded, TurnInput, TurnReply
    from gmail import adapter as module

    async def run(message):
        where = of(message, home or adapter.services.profile_home)
        await adapter.processing_started(message.chat_id, message.message_id)
        blocked = await asyncio.to_thread(module._before_model, where, TurnInput(
            platform="gmail", turn_id="t-1", user_message=message.text, conversation_history=[], is_first_turn=True))
        if blocked is None:
            for step in steps:
                await step(message)
            module._after_model(where, TurnReply(platform="gmail", turn_id="t-1", user_message="", conversation_history=[],
                                                 assistant_response=answer))
            module._turn_ended(where, TurnEnded(platform="gmail", turn_id="t-1", **{
                "completed": True, "turn_exit_reason": "text_response(finish_reason=stop)", **ended}))
        await adapter.send(final(message, blocked.message if blocked else answer))
        await adapter.processing_finished(message.chat_id, message.message_id, "success")
    return run


def final(message, text="", **fields):
    from hermes_sdk.platform import Outbound
    return Outbound(message.chat_id, text, **{"reply_to": message.message_id, "thread_id": message.thread_id,
                                              "metadata": {"notify": True}, **fields})


def answers(gmail):
    return [mail.text.strip() for mail in gmail.sent()]


# -- Connecting -----------------------------------------------------------------


@pytest.mark.parametrize("options, retryable, message", [
    ({"typo": 1}, False, "unknown setting: typo"), ({"address": "other@example.com"}, False, "another mailbox"),
    ({"token_file": "/nowhere/token.json"}, False, "hermes auth add gmail-platform:gmail"),
    ({"secrets": {"GATEWAY_PROXY_URL": "http://127.0.0.1:9"}}, False, "proxy mode")])
def test_a_refused_connection_leaves_the_store_as_it_is(make, store, tmp_path, options, retryable, message):
    before = (tmp_path / "data" / "gmail.db").read_bytes()
    host = Host()
    assert asyncio.run(host.connect(make(**options))) is False
    [(reason, again)] = host.failures
    assert message in reason and again is retryable and "example.com" not in reason
    assert (tmp_path / "data" / "gmail.db").read_bytes() == before


@pytest.mark.parametrize("how", ["missing", "revoked"])
def test_no_sign_in_at_the_start(gmail, make, hermes, how):
    """Hermes tries again by itself, so the connection comes once somebody has signed in."""
    hermes.sign_out() if how == "missing" else gmail.refresh_tokens.clear()
    host = Host()
    assert asyncio.run(host.connect(make())) is False
    [(reason, again)] = host.failures
    assert "Run: hermes auth add gmail-platform:gmail" in reason and again
    assert set(gmail.paths()) == ({"/token"} if how == "revoked" else set())


@pytest.mark.parametrize("how", ["missing", "revoked"])
def test_a_sign_in_that_ends_while_we_run_and_comes_back(gmail, make, store, hermes, how):
    async def run():
        adapter = make()
        host = Host(brain(adapter))

        async def end(message):  # after the mail was read and before the reply goes out
            hermes.sign_out() if how == "missing" else (gmail.refresh_tokens.clear(), gmail.expire_access())
        host.brain = brain(adapter, end)
        async with host.connected(adapter):
            mail = gmail.deliver()
            await until(lambda: "retrying" in host.states)
            await asyncio.sleep(0.3)
            assert store.get(mail).state in ("ready", "sending") and gmail.sent() == []
            host.brain = brain(adapter)
            gmail.refresh_tokens.add("refresh-1")
            hermes.sign_in()
            await reaches(store, mail)
            await reaches(store, gmail.deliver())
        assert len(gmail.sent()) == 2 and store.get(mail).sends == 1 and host.states[-1] == "connected"
    asyncio.run(run())


def test_another_mailbox_signed_in_while_we_run(gmail, make, store, hermes):
    """Its mail is neither read nor answered, and nothing here is forgotten."""
    async def run():
        adapter = make()
        host = Host(brain(adapter))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver())
            gmail.refresh_tokens.add("refresh-2")
            hermes.sign_in(refresh_token="refresh-2")
            gmail.address, cursor = "other@example.com", store.cursor()
            theirs = gmail.deliver()
            await until(lambda: "retrying" in host.states)
            await asyncio.sleep(0.3)
            assert store.get(theirs) is None and store.cursor() == cursor and len(gmail.sent()) == 1
            gmail.address = "agent@example.com"
            hermes.sign_in()
            await reaches(store, theirs)
    asyncio.run(run())


def test_a_store_of_another_mailbox_is_not_touched(gmail, make, store):
    gmail.address = "other@example.com"
    host = Host()
    assert asyncio.run(host.connect(make(address="other@example.com"))) is False
    assert "another mailbox" in host.failures[0][0] and store.cursor() == "1000" and store.meta("mailbox") != gmail.address


def test_disconnect_does_not_wait_for_a_stuck_call(gmail, make, store):
    async def run():
        gmail.fail("/history", delay=30)
        adapter, host = make(), Host()
        assert await host.connect(adapter)
        await until(lambda: "/history" in gmail.paths())
        began = time.monotonic()
        await adapter.disconnect()
        assert time.monotonic() - began < 1
    asyncio.run(run())


# -- Intake ---------------------------------------------------------------------


def test_the_first_start_answers_nothing_old(gmail, make, tmp_path):
    async def run():
        from gmail.store import open_readonly
        gmail.deliver()
        adapter = make()
        host = Host(brain(adapter))
        async with host.connected(adapter):
            store = open_readonly(tmp_path / "data" / "gmail.db")
            new = gmail.deliver()
            await reaches(store, new)
        assert len(host.messages) == 1 and list(store.counts().values()).count(1) == 1
    asyncio.run(run())


def test_every_page_and_every_duplicate(gmail, make, store):
    async def run():
        gmail.page_size = 2
        mails = [gmail.deliver(headers={"Message-ID": f"<{number}@example.com>"}) for number in range(5)]
        copy = gmail.deliver(headers={"Message-ID": "<3@example.com>"})
        adapter = make()
        host = Host(brain(adapter))
        async with host.connected(adapter):
            for one in mails:
                await reaches(store, one)
            for _ in range(3):  # notifications without anything new
                adapter._pushed(asyncio.get_running_loop())
                await asyncio.sleep(0.1)
        assert store.get(copy).reason == "duplicate" and len(host.messages) == len(gmail.sent()) == 5
    asyncio.run(run())


def test_a_cursor_that_is_too_old(gmail, make, store):
    async def run():
        store.set_meta("last_sync", str(int(time.time()) - 2 * 3600))
        store.set_meta("first_start", str(int(time.time()) - 9 * 3600))
        gmail.deliver(received_at=time.time() - 5 * 3600)  # seen long ago
        missed = [gmail.deliver(received_at=time.time() - 60 * minutes) for minutes in (100, 50, 1)]
        gmail.page_size = 1
        gmail.expire_history()
        adapter = make()
        host = Host(brain(adapter))
        async with host.connected(adapter):
            for one in missed:
                await reaches(store, one)
        assert len(host.messages) == 3 and int(store.cursor()) >= gmail._oldest_history
    asyncio.run(run())


def test_an_outage_is_waited_out(gmail, make, store):
    async def run():
        for path in ("/history", "/messages/0", "/messages/send"):
            gmail.fail(path, status=429 if "send" in path else 503, times=5)  # more than one call's own tries
        adapter = make()
        host = Host(brain(adapter))
        async with host.connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail)
        assert answers(gmail) == ["Fine."] and len(host.messages) == 1
        assert "retrying" in host.states and host.states[-1] == "connected"
    asyncio.run(run())


def test_the_watch(gmail, make, store):
    async def run():
        topic = {"watch_topic": "projects/example-project/topics/mail",
                 "subscription": "projects/example-project/subscriptions/mail"}
        adapter = make(**topic)
        adapter.settings = SimpleNamespace(watch_topic=topic["watch_topic"])
        adapter._store = store
        adapter._client = SimpleNamespace(watch=lambda topic: ("9999", int((time.time() + left) * 1000)))
        left = 7 * 86_400
        assert await adapter._renew_watch() == adapter.WATCH_RENEW_SECONDS
        left = 2.5 * 86_400  # runs out sooner than usual
        assert 43_000 < await adapter._renew_watch() < 43_300
        assert store.cursor() == "1000" and float(store.meta("watch_expiry")) / 1000 > time.time() + 2 * 86_400

        def refused(topic):
            from gmail.gmail_api import Unreachable
            raise Unreachable("no")
        adapter._client = SimpleNamespace(watch=refused)
        assert await adapter._renew_watch() == 300
    asyncio.run(run())


@pytest.mark.parametrize("change, state, reason", [
    (lambda mail: mail.labels.append("TRASH"), "ignored", "label"),
    (lambda mail: setattr(mail, "thread_id", "other"), "ignored", "changed"),
    (lambda mail: mail.headers.append(("From", BOB)), "ignored", None)])
def test_a_mail_that_changes_after_the_gate(gmail, make, store, change, state, reason):
    async def run():
        mail = gmail.deliver()
        gmail.on_call = lambda call: change(gmail.mails[mail]) if call.format == "full" else None
        host = Host()
        async with host.connected(make()):
            await reaches(store, mail, state)
        assert host.messages == [] and gmail.sent() == [] and reason in (None, store.get(mail).reason)
    asyncio.run(run())


def test_a_mail_that_had_to_wait_is_still_answered(gmail, make, store):
    async def run():
        old, waiting = [gmail.deliver(received_at=time.time() - 49 * 3600) for _ in range(2)]
        store.advance("1001", [(one, one) for one in (old, waiting)])
        store.admit(waiting, ALICE, "<x@example.com>")  # before the outage
        adapter = make()
        async with Host(brain(adapter)).connected(adapter):
            await reaches(store, waiting)
            await reaches(store, old, "stale")
        assert len(gmail.sent()) == 1
    asyncio.run(run())


def test_a_sender_removed_while_the_mail_waited(gmail, make, store):
    async def run():
        mail = gmail.deliver()
        store.advance("1001", [(mail, mail)])
        store.admit(mail, ALICE, "<x@example.com>")
        async with Host().connected(make(allow_from=[BOB])):
            await reaches(store, mail, "ignored")
        assert store.get(mail).reason == "not_listed" and gmail.bodies_read() == []
    asyncio.run(run())


@pytest.mark.parametrize("path", ["/messages/", "full"])
def test_a_repairable_refusal_costs_no_mail(gmail, make, store, path):
    async def run():
        adapter = make()
        host = Host(brain(adapter))
        if path == "full":  # the call after the look at the headers
            def look(call):
                if call.format == "metadata":
                    gmail.on_call = lambda call: None
                    gmail.fail("/messages/", status=403, reason="domainPolicy")
            gmail.on_call = look
        else:
            gmail.fail(path, status=403, reason="accessNotConfigured")
        async with host.connected(adapter):
            await reaches(store, gmail.deliver())
        assert answers(gmail) == ["Fine."] and "retrying" in host.states
    asyncio.run(run())


def test_listing_again_does_not_reach_back_before_the_first_start(gmail, make, store):
    async def run():
        before = gmail.deliver(received_at=time.time() - 3600)
        store.set_meta("first_start", str(int(time.time()) - 1800))
        store.advance("2000", [])
        store.set_meta("resync", "12")
        adapter = make()
        async with Host(brain(adapter)).connected(adapter):
            await until(lambda: store.meta("resync") == "")
        assert store.get(before) is None
    asyncio.run(run())


# -- The turn -------------------------------------------------------------------


def test_what_hermes_gets(gmail, make, store, tmp_path):
    async def run():
        adapter = make(instructions="Be kind.", max_attachment_bytes=1000, senders={
            ALICE: {"name": "Alice Example", "instructions": "She likes tea."}})
        saved = []

        async def look(message):
            saved.extend((item, open(item.path, "rb").read()) for item in message.media)
        host = Host(brain(adapter, look))
        async with host.connected(adapter):
            mail = gmail.deliver(subject="Tea", text="Which one?", attachments=[
                ("cat.png", "image/png", b"small"), ("big.png", "image/png", bytes(2000)), ("a.pdf", "application/pdf", b"%PDF")])
            await reaches(store, mail)
        [message] = host.messages
        assert (message.chat_id, message.user_id, message.chat_type) == (gmail.address, ALICE, "dm")
        assert message.user_name == "Alice Example" and not message.allow_gateway_control and ":" not in message.thread_id
        for text in ("Be kind.", "She likes tea.", "The sender is Alice Example."):
            assert text in message.channel_prompt
        for text in ("Subject: Tea", "Which one?", "picture, included", "big.png (image/png, not opened)", "a.pdf"):
            assert text in message.text
        [(item, data)] = saved
        assert data == b"small" and item.path.startswith(str(tmp_path / "data")) and not list((tmp_path / "data").rglob("*.png"))
    asyncio.run(run())


@pytest.mark.parametrize("extra, fetched", [
    ({"max_attachments": 2}, 2), ({"tools": {"allow": ["web_search"]}}, 0), ({"tools": {"allow": ["vision_analyze"]}}, 3)])
def test_which_pictures_are_fetched(gmail, make, store, extra, fetched):
    """A failed one counts too. Without vision_analyze there is no picture for Hermes to describe before the turn."""
    async def run():
        adapter = make(**extra)
        host = Host(brain(adapter))
        gmail.fail("/attachments/", status=400, times=None)
        async with host.connected(adapter):
            await reaches(store, gmail.deliver(attachments=[(f"{n}.png", "image/png", b"x" * 9000) for n in range(3)]))
        assert len([path for path in gmail.paths() if "/attachments/" in path]) == fetched
        assert host.messages[0].text.count("not opened") == 3 and not host.messages[0].media
    asyncio.run(run())


@pytest.mark.parametrize("answer, ended, expected", [
    ("Fine.", {}, "Fine."),
    ("Noted.", {"turn_exit_reason": "fallback_prior_turn_content"}, "Noted."),
    ("NO_REPLY", {}, FALLBACK_TEXT), ("", {}, FALLBACK_TEXT), ("Error", {"failed": True}, FALLBACK_TEXT),
    ("No reply: try /model", {"turn_exit_reason": "empty_response_exhausted"}, FALLBACK_TEXT),
    ("Half an", {"turn_exit_reason": "partial_stream_recovery"}, FALLBACK_TEXT),
    ("Stopped", {"turn_exit_reason": None}, FALLBACK_TEXT)])
def test_only_what_the_model_wrote_is_sent(gmail, make, store, answer, ended, expected):
    async def run():
        adapter = make()
        host = Host(brain(adapter, answer=answer, **ended))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver())
        assert answers(gmail) == [expected] and len(host.messages) == 1
    asyncio.run(run())


@pytest.mark.parametrize("notice", [True, False])
def test_a_turn_that_never_begins(gmail, make, store, notice):
    """Hermes answers with a notice of its own, or does nothing at all."""
    async def run():
        adapter = make()
        adapter.START_SECONDS = 0.2

        async def turn_away(message):
            if notice:
                await adapter.send(final(message, "The gateway is paused"))
        host = Host(turn_away)
        async with host.connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail)
        assert answers(gmail) == [FALLBACK_TEXT] and store.get(mail).runs == 0
        assert len({message.message_id for message in host.messages}) == 5  # Hermes runs a message id only once
    asyncio.run(run())


def test_a_dispatch_error_is_not_the_end(gmail, make, store):
    async def run():
        adapter = make()
        host, works = Host(), brain(adapter)

        async def fails_once(message):
            host.messages.append(message)
            if len(host.messages) == 1:
                raise RuntimeError("secret detail")
            await works(message)
        host.dispatch = fails_once
        async with host.connected(adapter):
            await reaches(store, gmail.deliver())
        assert answers(gmail) == ["Fine."]
    asyncio.run(run())


def test_a_turn_that_takes_too_long(gmail, make, store):
    async def run():
        adapter = make()
        host = Host(brain(adapter, lambda message: asyncio.sleep(3), answer="Too late."))
        async with host.connected(adapter):
            adapter.settings = dataclasses.replace(adapter.settings, turn_timeout=0.5)
            await reaches(store, gmail.deliver())
        [stop] = host.commands
        assert (stop.text, stop.thread_id) == ("/stop", host.messages[0].thread_id) and answers(gmail) == [FALLBACK_TEXT]
    asyncio.run(run())


def test_a_turn_that_somebody_stops_runs_once_more(gmail, make, store):
    async def run():
        adapter = make()
        host = Host(brain(adapter, interrupted=True))
        async with host.connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail)
        assert answers(gmail) == [FALLBACK_TEXT] and store.get(mail).runs == len(host.messages) == 2
    asyncio.run(run())


def test_one_at_a_time_and_oldest_first(gmail, make, store):
    async def run():
        adapter = make(max_concurrency=2)
        running, most = set(), []

        async def work(message):
            running.add(message.thread_id)
            most.append(len(running))
            await asyncio.sleep(0.2)
            running.discard(message.thread_id)
        host = Host(brain(adapter, work))
        first = gmail.deliver(text="number 1")
        mails = [first, *(gmail.deliver(text=f"number {n}", thread_id=first) for n in (2, 3)), gmail.deliver(), gmail.deliver()]
        async with host.connected(adapter):
            for one in mails:
                await reaches(store, one)
        in_thread = [message.text for message in host.messages if message.thread_id.endswith(first)]
        assert max(most) == 2 and all(f"number {n}" in text for n, text in enumerate(in_thread, 1))
    asyncio.run(run())


def test_only_the_final_answer_of_the_open_turn_is_taken(gmail, make, store):
    from hermes_sdk.platform import ApprovalCard, Media

    async def run():
        adapter, taken = make(), {}

        async def talk(message):
            for name, outbound in {
                    "final": final(message), "interim": final(message, interim=True),
                    "no reply": final(message, reply_to=None), "other mail": final(message, reply_to="x"),
                    "status": final(message, metadata=None), "other thread": final(message, thread_id="x"),
                    "file": final(message, payload=Media("image", "/srv/private/a.png")),
                    "approval": final(message, payload=ApprovalCard("s", None, ()))}.items():
                taken[name] = (await adapter.send(outbound)).success
        host = Host(brain(adapter, talk, answer="It is /srv/private/a.png"))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver())
            late = await adapter.send(final(host.messages[0], "again"))
        assert {name for name, success in taken.items() if success} == {"final", "file", "approval"} and not late.success
        assert [command.text.split()[0] for command in host.commands] == ["/deny"] and answers(gmail) == ["It is a.png"]
    asyncio.run(run())


# -- Replying -------------------------------------------------------------------


@pytest.mark.parametrize("failure, state, reason, sent", [
    (dict(drop="before", times=None), "uncertain", "unconfirmed", 0),
    (dict(drop="after"), "sent", "", 1), (dict(status=503, processed=True), "sent", "", 1),
    (dict(drop="before"), "sent", "", 1), (dict(status=400), "uncertain", "refused_400", 0),
    (dict(status=401), "sent", "", 1), (dict(status=429, times=3), "sent", "", 1), (dict(status=500), "sent", "", 1),
    (dict(status=403, reason="domainPolicy"), "sent", "", 1), (dict(status=404), "uncertain", "refused_404", 0)])
def test_a_send_that_goes_wrong(gmail, make, store, failure, state, reason, sent):
    async def run():
        adapter = make()
        gmail.fail("/messages/send", **failure)
        host = Host(brain(adapter))
        async with host.connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail, state)
            await asyncio.sleep(0.3)
        row = store.get(mail)
        assert (row.reason, len(gmail.sent())) == (reason, sent) and row.sends <= 3 and len(host.messages) == 1
    asyncio.run(run())


def test_a_search_started_before_the_deadline_cannot_authorize_a_resend(gmail, make, store, monkeypatch):
    from gmail import adapter as module

    async def run():
        adapter = make()
        clock = [10.0]
        monkeypatch.setattr(module, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
        gmail.fail("/messages/send", drop="after")
        gmail.hidden = {"/threads", "/messages"}
        async with Host(brain(adapter)).connected(adapter):
            find = adapter._client.find_reply

            def slow(*args):
                result = find(*args)
                gmail.hidden.clear()
                clock[0] += 91
                return result
            adapter._client.find_reply = slow
            await reaches(store, gmail.deliver())
        assert gmail.paths("POST").count("/messages/send") == 1
    asyncio.run(run())


@pytest.mark.parametrize("deleted", [False, True])
def test_a_stored_reply_when_gmails_clock_is_behind(gmail, make, store, deleted):
    """An existing sending row has a local received_at. Gmail put the reply in a new thread."""
    now = time.time() - 7200
    mail = gmail.deliver(received_at=now)
    store.advance("1001", [(mail, mail)])
    store.admit(mail, ALICE, "")
    store.ready(mail, b"X-Hermes-Reply-Id: saved\r\n\r\nAnswer", "saved")
    store.sending(mail)
    sent = gmail.deliver(labels=["SENT"], received_at=now + 1, headers={"X-Hermes-Reply-Id": "saved"})
    gmail.deliver(labels=["SENT"], received_at=now + 2)
    if deleted:
        del gmail.mails[mail]

    async def run():
        async with Host().connected(make()):
            await reaches(store, mail, "mismatch", "uncertain")
        assert store.get(mail).sent_id == sent and "/messages/send" not in gmail.paths()
    asyncio.run(run())


def test_another_send_since_the_search_prevents_a_resend(gmail, make, store):
    async def run():
        adapter = make()
        mail = gmail.deliver()
        store.advance("1001", [(mail, mail)])
        store.admit(mail, ALICE, "")
        store.ready(mail, b"X-Hermes-Reply-Id: saved\r\n\r\nAnswer", "saved")
        store.sending(mail)
        adapter.RESEND_SECONDS = 0

        async def listed(sender):
            assert store.sending(mail, 1)  # another connection claimed the retry after our search
            return True
        adapter._listed = listed
        adapter._intake = adapter._closing.wait
        async with Host().connected(adapter):
            await adapter._deliver(mail)
        assert "/messages/send" not in gmail.paths()
    asyncio.run(run())


def test_a_new_send_while_waiting_gets_its_own_deadline(gmail, make, store, monkeypatch):
    from gmail import adapter as module

    async def run():
        adapter = make()
        adapter._intake = adapter._closing.wait
        clock = [1.0]
        monkeypatch.setattr(module, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
        mail = gmail.deliver()
        store.advance("1001", [(mail, mail)])
        store.admit(mail, ALICE, "")
        store.ready(mail, b"X-Hermes-Reply-Id: saved\r\n\r\nAnswer", "saved")
        store.sending(mail)
        async with Host().connected(adapter):
            find = adapter._client.find_reply

            def slow(*args):
                result = find(*args)
                clock[0] += 91
                if store.get(mail).sends == 1:
                    assert store.sending(mail, 1)  # a different connection has just sent the reply
                elif not gmail.sent():
                    gmail.deliver(labels=["SENT"], headers={"X-Hermes-Reply-Id": "saved"})
                return result
            adapter._client.find_reply = slow
            await adapter._deliver(mail)
        assert "/messages/send" not in gmail.paths() and store.get(mail).sends == 2
    asyncio.run(run())


def test_the_wait_before_a_second_send_counts_from_the_end_of_the_first(gmail, make, store):
    """Gmail shows the mail late, and the first send took longer than that wait."""
    async def run():
        adapter = make()
        adapter.RESEND_SECONDS = 1
        find, begun = type(adapter)._send, []

        def slow(self, row):
            begun.append(time.monotonic())
            time.sleep(1.2)
            try:
                return find(self, row)
            finally:
                begun.append(time.monotonic())
        adapter._send = slow.__get__(adapter)
        gmail.fail("/messages/send", drop="before")
        async with Host(brain(adapter)).connected(adapter):
            await reaches(store, gmail.deliver())
        assert len(begun) == 4 and begun[2] - begun[1] >= 1 and len(gmail.sent()) == 1
    asyncio.run(run())


def test_a_reply_that_is_not_in_its_thread_yet_is_not_sent_again(gmail, make, store):
    """The answer to the send got lost, and Gmail has the mail only in its list of sent mail."""
    async def run():
        adapter = make()
        gmail.hidden = {"/threads"}
        gmail.fail("/messages/send", drop="after")
        async with Host(brain(adapter)).connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail)
            await asyncio.sleep(0.3)
        assert len(gmail.sent()) == 1 and store.get(mail).sends == 1
    asyncio.run(run())


def test_a_send_that_outlives_its_connection_is_waited_for(gmail, make, store):
    """The plugin was updated or the gateway connected again while Gmail took its time. A thread can't be stopped."""
    async def run():
        first = make()
        first.CLOSE_SECONDS = 0.1
        gmail.fail("/messages/send", delay=2.5)
        arrived = []
        gmail.on_call = lambda call: arrived.append(time.monotonic()) if call.path == "/messages/send" else None
        async with Host(brain(first)).connected(first):
            mail = gmail.deliver()
            await until(lambda: arrived)
        hidden = gmail.sent
        second = make()
        second.RESEND_SECONDS = 0.1  # over long before the first send is
        looked = []
        find = second._gmail

        async def look(fn, *args):
            if fn.__name__ == "find_reply":
                looked.append(time.monotonic())
            return await find(fn, *args)
        second._gmail = look
        async with Host(brain(second)).connected(second):
            await reaches(store, mail)
        assert len(arrived) == 1 and looked[0] - arrived[0] > 2.4 and len(hidden()) == 1
    asyncio.run(run())


def test_a_reply_that_gmail_changed_is_reported(gmail, make, store):
    async def run():
        def tamper(call):
            for mail in gmail.sent():
                mail.headers.append(("Cc", "eve@example.net"))
        adapter = make()
        gmail.on_call = tamper
        async with Host(brain(adapter)).connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail, "mismatch")
        assert store.get(mail).reason == "copies" and len(gmail.sent()) == 1
    asyncio.run(run())


@pytest.mark.parametrize("extra, headers, copies", [
    ({}, {"Cc": BOB}, None),
    ({"reply_to": "all"}, {}, None),
    ({"reply_to": "all"}, {"Cc": f"Bob <{BOB.upper()}>, eve@example.net, {ALICE}, agent@example.com"}, BOB),
    ({"reply_to": "all"}, {"To": f"agent@example.com, {BOB}", "Cc": BOB}, BOB),
    ({"reply_to": "all"}, {"To": BOB, "Cc": "Agent@example.com"}, BOB),
    ({"reply_to": "all"}, {"To": BOB}, None),  # the agent was in Bcc
    ({"reply_to": "all"}, {"Cc": [BOB, "(" * 480 + ")" * 480]}, BOB),
    ({"reply_to": "all"}, {"To": "a:" * 2000, "Cc": BOB}, None),
    ({"reply_to": "all"}, {"Cc": f'"{BOB}" <eve@example.net>', "Reply-To": BOB, "Bcc": BOB}, None),
    ({"reply_to": "all", "allow_from": [ALICE, "kim@example.com"]}, {"Cc": "\u212aim@example.com"}, None),
    ({"reply_to": "all", "senders": {ALICE: {"reply_to": "sender"}}}, {"Cc": BOB}, None),
    ({"senders": {ALICE: {"reply_to": "all"}}}, {"Cc": BOB}, BOB)])
def test_who_gets_the_reply(gmail, make, store, extra, headers, copies):
    async def run():
        adapter = make(**extra)
        host = Host(brain(adapter))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver(headers=headers))
        [reply] = gmail.sent()
        assert (reply.header("To"), reply.header("Cc"), reply.header("Bcc")) == (ALICE, copies, None)
        assert ("also goes to 1 person," in host.messages[0].channel_prompt) is bool(copies)
        assert BOB not in host.messages[0].channel_prompt
    asyncio.run(run())


def test_a_fallback_goes_to_the_same_people(gmail, make, store):
    async def run():
        adapter = make(reply_to="all", senders={BOB: {"name": "Bob"}})
        host = Host(brain(adapter, answer=""))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver(headers={"Cc": BOB}))
        [reply] = gmail.sent()
        assert reply.header("Cc") == BOB and FALLBACK_TEXT in reply.text
        assert "also goes to Bob," in host.messages[0].channel_prompt
    asyncio.run(run())


def test_a_crowd(gmail, make, store):
    async def run():
        people = [f"p{number}@example.org" for number in range(60)]
        adapter = make(reply_to="all", allowed_domains=["example.org"], senders={BOB: {"name": "Bob"}})
        host = Host(brain(adapter))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver(headers={"Cc": ", ".join([BOB, *people])}))
        [reply] = gmail.sent()
        assert reply.header("Cc").replace("\n", "").split(", ") == [BOB, *people[:49]]
        assert "also goes to Bob, 49 more people," in host.messages[0].channel_prompt
    asyncio.run(run())


@pytest.mark.parametrize("extra, kept", [({}, False), ({"reply_to": "all"}, True), ({"senders": {ALICE: {"reply_to": "all"}}}, True)])
def test_an_answer_to_a_copy_keeps_the_quote(gmail, make, store, extra, kept):
    async def run():
        adapter = make(**extra)
        host = Host(brain(adapter))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver(BOB, text=(
                "Take the second one.\n\nOn Thu, Jan 1, 2026 at 10:00 AM Agent <agent@example.com> wrote:\n\n> 1. Tea\n> 2. Coffee\n")))
        assert "Take the second one." in host.messages[0].text and ("2. Coffee" in host.messages[0].text) is kept
    asyncio.run(run())


def test_the_quote_does_not_choose_the_language(gmail, make, store):
    async def run():
        adapter = make(reply_to="all", languages={"de": "hallo"}, fallback={"en": "Sorry.", "de": "Leider nicht."})
        async with Host(brain(adapter, answer="")).connected(adapter):
            await reaches(store, gmail.deliver(BOB, text=(
                "And in black?\n\nOn Thu, Jan 1, 2026 at 10:00 AM Agent <agent@example.com> wrote:\n\n> Hallo Alice\n")))
        assert "Sorry." in gmail.sent()[0].text
    asyncio.run(run())


def test_a_copy_for_somebody_who_was_removed_meanwhile(gmail, make, store):
    async def run():
        adapter = make(reply_to="all")

        async def remove(message):
            make.extra["allow_from"] = [ALICE]  # in config.yaml
        async with Host(brain(adapter, remove)).connected(adapter):
            await reaches(store, gmail.deliver(headers={"Cc": BOB}))
        [reply] = gmail.sent()
        assert (reply.header("To"), reply.header("Cc")) == (ALICE, None)
    asyncio.run(run())


def test_a_sender_removed_before_the_reply_goes_out(gmail, make, store):
    async def run():
        adapter = make()

        async def remove(message):
            make.extra["allow_from"] = [BOB]  # in config.yaml
        async with Host(brain(adapter, remove)).connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail, "ignored")
        assert store.get(mail).reason == "not_listed" and gmail.sent() == []
    asyncio.run(run())


def test_the_log_names_nobody(gmail, make, store, caplog):
    async def run():
        adapter = make()
        gmail.fail("/messages/send", drop="after")
        async with Host(brain(adapter, answer="secret answer")).connected(adapter):
            stranger = gmail.deliver(sender="eve@example.net", subject="secret subject")
            await reaches(store, gmail.deliver(subject="secret subject", text="secret text"))
            await reaches(store, stranger, "ignored")
    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert "[gmail]" in caplog.text and "example" not in caplog.text and "secret" not in caplog.text


# -- Hooks ----------------------------------------------------------------------


def propose(where, tool="terminal", **args):
    from hermes_sdk.hooks import ToolProposed
    from gmail import adapter
    blocked = adapter._guard_tool(where, ToolProposed(tool_name=tool, args=args))
    return blocked and blocked.message


def test_the_tool_guard(gmail, make, store, tmp_path, monkeypatch):
    from gmail import adapter as module

    async def run():
        adapter, seen = make(tools={"allow": ["terminal"], "commands": ["date"]}, senders={
            BOB: {"no_memory_writes": True, "tools": {"allow": ["web_search", "skill_manage"]}}}), {}

        async def use_tools(message):
            here = of(message, tmp_path)
            seen[message.user_id] = [name for name in ("terminal", "memory", "skill_manage", "web_search", "write_file")
                                     if propose(here, name, command="date") is None]
            if message.user_id == ALICE:
                here.services.host_settings["terminal.cwd"] = str(tmp_path / "skills/shop")
                seen["cwd"] = propose(here, command="date")
                with monkeypatch.context() as patch:
                    patch.setattr(module.tool_policy, "refusal", lambda *args: 1 / 0)
                    seen["broken"] = propose(here, command="date")
                    seen["elsewhere"] = propose(ctx(platform="telegram"), command="date")
        async with Host(brain(adapter, use_tools)).connected(adapter):
            for sender in (BOB, ALICE):
                mail = gmail.deliver(sender=sender)
                await reaches(store, mail)
            thread = module._session_thread(ALICE, mail)
            after = {fork: [name for name in ("terminal", "memory", "skill_manage") if propose(
                ctx(thread=thread, home=tmp_path, fork=fork), name, command="date") is None] for fork in ("", "background_review")}
            assert after == {"": [], "background_review": ["memory"]}
            for sender in (BOB, "eve@example.net", ""):
                assert propose(ctx(sender=sender, home=tmp_path, fork="background_review"), "memory")
        assert seen[ALICE] == ["terminal", "memory"] and seen[BOB] == ["web_search"]
        assert "skill folder" in seen["cwd"] and str(tmp_path) not in seen["cwd"]
        assert seen["broken"] == "This tool is not available for email." and seen["elsewhere"] is None
        assert propose(ctx(home=tmp_path), command="date")  # no longer connected
    asyncio.run(run())


def test_the_guard_and_conversations_that_are_no_mail():
    class NoSession:
        @property
        def session(self):
            raise RuntimeError("no session bound")
        services = SimpleNamespace(profile_home="here")

    class PutAway(NoSession):  # Hermes loads its plugins again, and this call was on its way already
        @property
        def services(self):
            raise RuntimeError("plugin activation has been disposed")
    assert propose(NoSession(), command="date") is None
    assert "Try again" in propose(PutAway(), command="date")
    assert propose(SimpleNamespace(session=SimpleNamespace(origin=None), services=NoSession.services), command="date") is None


def test_a_tool_call_of_a_turn_that_is_over(gmail, make, store, tmp_path):
    from hermes_sdk.hooks import ToolProposed
    from gmail import adapter as module

    def call(message, **ids):
        event = ToolProposed(tool_name="terminal", args={"command": "date"}, **ids)
        return module._guard_tool(of(message, tmp_path), event) is None

    async def run():
        adapter, seen = make(tools={"allow": ["terminal"], "commands": ["date"]}), {}

        async def look(message):
            turn = adapter.turns[message.thread_id]
            seen["own"], seen["earlier turn"] = call(message, turn_id="t-1"), call(message, turn_id="t-0")
            seen["subagent"] = call(message, turn_id="t-9", session_id="child")
            turn.timed_out = True
            seen["timed out"] = call(message, turn_id="t-1")
            turn.timed_out, turn.stopped = False, True
            seen["stopped"] = call(message, turn_id="t-1")
            turn.stopped = False
        async with Host(brain(adapter, look)).connected(adapter):
            await reaches(store, gmail.deliver())
        assert seen == {"own": True, "earlier turn": False, "subagent": True, "timed out": False, "stopped": False}
    asyncio.run(run())


def test_which_files_a_mail_can_open(gmail, make, store, tmp_path):
    """Its own pictures, and what browser_exec just made for it. Not a picture of the mail before."""
    from hermes_sdk.hooks import ToolFinished, ToolProposed
    from gmail import adapter as module
    private, shot, copy = [tmp_path / name for name in ("private.png", "shot.png", "cache/documents/files/blue-coat.png")]
    copy.parent.mkdir(parents=True)
    private.write_bytes(b"other bytes")

    def opens(message, path):
        event = ToolProposed(tool_name="vision_analyze", args={"image_url": str(path), "question": "?"}, turn_id="t-1")
        return module._guard_tool(of(message, tmp_path), event) is None

    def finished(message, tool, path, **ids):
        module._note_screenshot(of(message, tmp_path), ToolFinished(
            tool_name=tool, args={}, result=json.dumps({"output": "", "screenshot_path": str(path)}), **ids))

    async def run():
        adapter, seen, pictures = make(tools={"allow": ["vision_analyze", "browser_exec"]}), [], []

        async def look(message):
            pictures.extend(one.path for one in message.media)
            copy.write_bytes(open(pictures[-1], "rb").read())
            assert opens(message, copy) and opens(message, "/sandbox/.hermes/cache/documents/files/blue-coat.png")
            assert not opens(message, "/sandbox/.hermes/cache/documents/files/red-coat.png")
            finished(message, "terminal", private, turn_id="t-1")
            finished(message, "browser_exec", private, turn_id="t-0")
            seen.append([opens(message, one) for one in (*pictures, private, shot)])
            finished(message, "browser_exec", shot, turn_id="t-1")
            seen.append([opens(message, one) for one in (*pictures, private, shot)])
        async with Host(brain(adapter, look)).connected(adapter):
            for picture in (b"one", b"two"):
                await reaches(store, gmail.deliver(attachments=[("a.png", "image/png", picture)]))
        assert seen == [[True, False, False], [True, False, True], [False, True, False, False], [False, True, False, True]]
    asyncio.run(run())


def test_hermes_loads_its_plugins_again(gmail, make, store, tmp_path):
    """The connection stays, but the services it was made with are dead. The new copy may come before the old one goes."""
    from gmail import adapter as module

    class Dead:
        def __getattr__(self, name):
            raise RuntimeError("plugin activation has been disposed")

    async def run():
        adapter, cleanups = make(), []
        alive = adapter.services
        setup = SimpleNamespace(services=alive, on_cleanup=cleanups.append)
        module._hooks_in_place(setup)
        async with Host(brain(adapter)).connected(adapter):
            adapter.services = Dead()
            module._hooks_in_place(setup)
            cleanups[0]()
            assert adapter.services is alive and tmp_path.resolve() in module._HOOKED
            await reaches(store, gmail.deliver())
            cleanups[1]()
            assert tmp_path.resolve() not in module._HOOKED
    asyncio.run(run())


def test_a_reload_while_a_reply_waits_and_a_pull_is_out(gmail, make, store, hermes):
    """Neither the mailbox nor the doorbell may hold on to the services of before."""
    from gmail import adapter as module
    from gmail.gmail_push import Subscriber

    class Dead:
        def __getattr__(self, name):
            raise RuntimeError("plugin activation has been disposed")

    async def run():
        bell = FakePubSub(gmail)
        hermes.sign_in("pubsub", "pubsub-refresh-1")
        adapter = make(watch_topic=bell.topic, subscription="projects/example-project/subscriptions/mail")
        alive, host = adapter.services, Host(brain(adapter))
        Subscriber.BACKOFF_SECONDS, before = (0.05, 0.1), Subscriber.BACKOFF_SECONDS
        try:
            async with host.connected(adapter):
                await until(lambda: bell.open)
                gmail.fail("/messages/send", status=429, times=2)
                mail = gmail.deliver()
                await until(lambda: store.get(mail) and store.get(mail).state == "ready")
                adapter.services = Dead()
                bell.publish()
                await until(lambda: store.meta("stream") == "reconnecting")
                assert gmail.sent() == []
                module._hooks_in_place(SimpleNamespace(services=alive, on_cleanup=lambda undo: None))
                await reaches(store, mail)
                await until(lambda: store.meta("stream") == "streaming" and bell.open)
                assert len(gmail.sent()) == 1 and bell.most_open == 1
        finally:
            Subscriber.BACKOFF_SECONDS = before
            bell.drop()
    asyncio.run(run())


def test_a_disconnect_does_not_wait_for_a_pull(gmail, make, store, hermes):
    async def run():
        bell = FakePubSub(gmail)
        hermes.sign_in("pubsub", "pubsub-refresh-1")
        adapter = make(watch_topic=bell.topic, subscription="projects/example-project/subscriptions/mail")
        async with Host().connected(adapter):
            await until(lambda: bell.open)
            began = time.monotonic()
        assert time.monotonic() - began < 1.5 and store.meta("stream") == "stopped"
        again = make(watch_topic=bell.topic, subscription="projects/example-project/subscriptions/mail")
        async with Host().connected(again):
            await asyncio.sleep(0.5)
            assert bell.open == bell.most_open == 1
            bell.drop()
            await until(lambda: store.meta("stream") == "streaming")
        bell.drop()
    asyncio.run(run())


def test_the_look_back_at_a_conversation(gmail, make, store):
    from hermes_sdk.hooks import BackgroundReview, SkipSkills
    from gmail import adapter as module

    def review(where, platform="gmail"):
        event = BackgroundReview(model="m", provider="p", routed=False, parent_model="m", parent_provider="p",
                                 review_memory=True, platform=platform)
        return isinstance(module._before_review(where, event), SkipSkills)

    async def run():
        tools = {"allow": ["skill_manage"]}
        async with Host().connected(make(tools=tools, senders={BOB: {"no_memory_writes": True}})):
            assert not review(ctx()) and review(ctx(sender=BOB)) and not review(ctx(sender=BOB), "telegram")
        # A look back that Hermes put off until after the settings were changed
        adapter = make(senders={BOB: {"no_memory_writes": True}})
        host = Host(brain(adapter))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver(sender=BOB))
        thread = host.messages[0].thread_id
        async with Host().connected(make(tools=tools)):
            assert review(ctx(sender=BOB, thread=thread)) and not review(ctx(sender=BOB, thread="later"))
            assert propose(ctx(sender=BOB, thread=thread, fork="background_review", home="x"), "memory")
        # A later opt-in must not turn the earlier conversation into a skill.
        adapter = make(senders={BOB: {"tools": tools}})
        host = Host(brain(adapter))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver())
            assert review(ctx()) and not review(ctx(sender=BOB))
            assert propose(ctx(sender=BOB, fork="background_review"), "skill_manage") is None
        thread = host.messages[0].thread_id
        async with Host().connected(make(tools=tools)):
            assert review(ctx(thread=thread)) and not review(ctx(thread="new"))
            fork = ctx(thread=thread, fork="background_review")
            assert propose(fork, "skill_manage") and propose(fork, "memory") is None
        assert review(ctx())  # not connected any more
    asyncio.run(run())


MARKS = ("@file:notes.txt", "@folder:.", "@url:https://example.com/", "@git:5", "@diff", "@staged", "@file:@diff",
         "(@file:`my notes.txt`)", "\"@diff\"", "@other-plugin:thing", "@FILE:x")


def test_marks_that_hermes_would_replace_lose_their_meaning(gmail, make, store):
    """Hermes puts files and pages in the place of such marks before the turn, where no tool policy is asked."""
    from agent.context_references import inert_references, parse_context_references

    async def run():
        adapter = make()
        host = Host(brain(adapter))
        async with host.connected(adapter):
            await reaches(store, gmail.deliver(subject="Look @file:a.txt", text="\n".join(MARKS)
                                               + "\n---------- Forwarded message ----------\n@file:b.txt @alice bob@example.com",
                                               attachments=[("@file:c.txt", "text/plain", b"x")]))
        text = host.messages[0].text
        assert all(parse_context_references(mark) for mark in MARKS[:7])
        assert parse_context_references(text) == [] and inert_references(text) == text
        assert "\uff20file:notes.txt" in text and "@alice bob@example.com" in text
    asyncio.run(run())


def test_only_the_message_of_the_open_mail_begins_its_turn(gmail, make, store, tmp_path):
    from hermes_sdk.hooks import TurnInput
    from gmail import adapter as module

    def blocked(where, text, platform="gmail"):
        return module._before_model(where, TurnInput(platform=platform, turn_id="t", user_message=text,
                                                     conversation_history=[], is_first_turn=True)) is not None

    async def run():
        adapter = make()
        host = Host()
        adapter.START_SECONDS = 30
        async with host.connected(adapter):
            mail = gmail.deliver()
            await until(lambda: host.messages)
            [message] = host.messages
            assert blocked(of(message, tmp_path), "")  # Hermes resumes the session by itself
            assert blocked(ctx(thread="other", home=tmp_path), message.text)
            assert not blocked(of(message, tmp_path), "", "subagent") and store.get(mail).state == "new"
            assert not blocked(of(message, tmp_path), message.text) and store.get(mail).state == "running"
    asyncio.run(run())


# -- Profiles -------------------------------------------------------------------


def test_a_turn_in_the_wrong_profile_is_not_worked_on(gmail, make, store, tmp_path):
    async def run():
        adapter = make()
        host = Host(brain(adapter, home=tmp_path / "profiles" / "other"))
        async with host.connected(adapter):
            mail = gmail.deliver()
            await reaches(store, mail)
        assert answers(gmail) == [FALLBACK_TEXT] and store.get(mail).runs == 0 and len(host.messages) == 1
    asyncio.run(run())


def a_profile(home, **config):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(json.dumps({"plugins": {"enabled": ["gmail-platform"]}, **config}))


CLEAN = {"platform": "gmail", "chat_id": "agent@example.com/clean", "bot_profile": "mail", "profile": "Mail-Clean"}
ORDINARY = {"platform": "gmail", "chat_id": "agent@example.com", "bot_profile": "mail", "profile": "default"}
NOT_CLEAN = "ignore_rules needs a clean profile"
HOST = {"enabled": ["gmail-platform"], "isolation": "host"}


@pytest.mark.parametrize("routes, change, homes", [
    ([CLEAN], {}, ("mail", "mail-clean")),
    ([CLEAN], {"mail-clean": {"plugins": {"enabled": ["gmail"]}}}, ("mail", "mail-clean")),
    ([ORDINARY, {**ORDINARY, "user_id": ALICE.upper(), "profile": "missing"}], {}, ("default", "mail")),
    ([ORDINARY], {}, ("default", "mail")),  # the mailbox is in the clean profile
    ([CLEAN, ORDINARY], {}, ("default", "mail-clean")),
    ([CLEAN, {**ORDINARY, "chat_id": None, "user_id": ALICE}], {}, ("default", "mail-clean")),
    ([CLEAN], {"mail-clean": {"plugins": {}}}, "does not have the plugin"),
    ([ORDINARY], {"default": {"plugins": {}}}, "does not have the plugin"),
    ([], {}, NOT_CLEAN), ([CLEAN], {"default": {"gateway": {"profile_routes": [CLEAN]}}}, NOT_CLEAN),
    ([{**CLEAN, "enabled": False}], {}, NOT_CLEAN), ([{**CLEAN, "platform": "telegram"}], {}, NOT_CLEAN),
    ([{**CLEAN, "bot_profile": "other"}], {}, NOT_CLEAN), ([{**CLEAN, "bot_profile": None}], {}, NOT_CLEAN),
    ([{**CLEAN, "profile": "mail"}], {}, NOT_CLEAN), ([{**CLEAN, "profile": "default"}, ORDINARY], {}, NOT_CLEAN),
    ([CLEAN, {**CLEAN, "chat_id": None, "user_id": BOB, "profile": "mail"}], {}, NOT_CLEAN),
    ([{**CLEAN, "chat_id": None}], {}, NOT_CLEAN),  # everybody goes to the clean profile
    ([CLEAN, {**CLEAN, "chat_id": None, "user_id": ALICE}], {}, NOT_CLEAN),  # or alice does
    ([CLEAN, {"platform": "gmail", "bot_profile": "mail", "thread_id": "x", "profile": "third"}], {},
     "names a thread or guild"),
    ([CLEAN], {"mail": {"plugins": HOST}}, "plugins.isolation"),
    ([CLEAN], {"mail-clean": {"plugins": HOST}}, "plugins.isolation"),
    ([ORDINARY], {"default": {"plugins": HOST}}, "plugins.isolation")])
def test_the_routes(make, store, tmp_path, routes, change, homes):
    """The mailbox is in the profile mail. bob has ``ignore_rules``, alice does not."""
    from gmail import routes as module
    folders = {"default": tmp_path, "mail": tmp_path / "profiles" / "mail", "mail-clean": tmp_path / "elsewhere"}
    a_profile(folders["mail-clean"])
    a_profile(folders["mail"])
    (tmp_path / "profiles" / "mail-clean").symlink_to(folders["mail-clean"])
    a_profile(tmp_path, gateway={"multiplex_profiles": True, "profile_routes": routes})
    for name, config in change.items():
        a_profile(folders[name], **{"gateway": {"multiplex_profiles": True, "profile_routes": routes}, **config}
                  if name == "default" else config)

    async def run():
        host, adapter = Host(), make(profile="mail", senders={BOB: {"ignore_rules": True}})
        connected = await host.connect(adapter)
        if isinstance(homes, tuple):
            assert connected, host.failures
            assert homes == tuple(next(name for name, home in folders.items() if home.resolve() == module.home(
                adapter.settings, adapter.services, sender, adapter._routes)) for sender in (ALICE, BOB))
            await adapter.disconnect()
        else:
            [(reason, retryable)] = host.failures
            assert not connected and homes in reason and not retryable and "@example.com" not in reason
    asyncio.run(run())


def test_isolation_is_no_trouble_while_all_mail_runs_beside_the_mailbox(make, store, tmp_path):
    a_profile(tmp_path, plugins=HOST)

    async def run():
        async with Host().connected(make()):
            pass
    asyncio.run(run())


def test_the_profile_for_a_mail_is_not_loaded_here(gmail, make, store, tmp_path, caplog):
    """For example because an administrator set plugins.isolation: host where we can't read it."""
    from gmail import adapter as module

    async def run():
        adapter = make()
        host = Host(brain(adapter))
        async with host.connected(adapter):
            del module._HOOKED[tmp_path.resolve()]
            await reaches(store, gmail.deliver())
        assert answers(gmail) == [FALLBACK_TEXT] and not host.messages and "plugins.isolation: host" in caplog.text
    asyncio.run(run())


@pytest.mark.parametrize("config, secrets, refused", [
    ({"gateway": {"multiplex_profiles": True}}, {}, True), ({"multiplex_profiles": "yes"}, {}, True),
    ({}, {"GATEWAY_MULTIPLEX_PROFILES": "1"}, True), ({}, {}, False),
    ({"gateway": {"multiplex_profiles": False}}, {"GATEWAY_MULTIPLEX_PROFILES": "0"}, False)])
def test_a_mailbox_in_the_default_profile_of_a_gateway_for_several(gmail, make, store, tmp_path, config, secrets, refused):
    a_profile(tmp_path, **config)
    host = Host()
    assert asyncio.run(host.connect(one := make(secrets=secrets))) is not refused
    if refused:
        [(reason, retryable)] = host.failures
        assert "needs another profile" in reason and not retryable and gmail.requests == []
        assert asyncio.run(host.connect(make(secrets=secrets, profile="mail"))) is True
    assert one is not None


def test_a_named_mailbox_that_has_its_own_gateway(make, tmp_path):
    a_profile(tmp_path / "profiles" / "mail", gateway={"standalone": True})
    host = Host()
    assert not asyncio.run(host.connect(make(profile="mail")))
    assert "standalone" in host.failures[0][0] and not host.failures[0][1]


def test_a_profile_error_at_connect_needs_a_different_gateway(make, monkeypatch):
    adapter = make(profile="mail")

    def refused(*args, **kwargs):
        raise sign_ins.Failed("Cannot renew (an internal profile-scoping bug on the multiplexed gateway)", "refused")
    monkeypatch.setattr(adapter.services.oauth, "request", refused)
    host = Host()
    assert not asyncio.run(host.connect(adapter))
    [(message, retryable)] = host.failures
    assert not retryable and "profile that started" in message and "of the default profile" not in message


@pytest.mark.parametrize("kind", ["scripts", "commands"])
def test_a_terminal_path_in_a_skill_stops_the_connection(make, tmp_path, kind):
    folder = tmp_path / "external"
    folder.mkdir()
    (folder / "SKILL.md").touch()
    entry = {"path": "$HERMES_HOME/external/run.py"} if kind == "scripts" else f"python3 {folder}/run.py"
    host = Host()
    assert not asyncio.run(host.connect(make(senders={BOB: {"tools": {"allow": ["terminal"], kind: [entry]}}})))
    [(reason, retryable)] = host.failures
    assert not retryable and f"tools.{kind}" in reason and "skill folder" in reason and "run.py" not in reason


def test_connect_checks_command_paths(make, command_list):
    commands, allowed = command_list
    adapter = make(tools={"allow": ["terminal"], "commands": commands})
    host = Host()

    async def run():
        if allowed:
            async with host.connected(adapter):
                return
        assert not await host.connect(adapter)
        [(reason, retryable)] = host.failures
        assert not retryable and "tools.commands entry 3" in reason and "skill folder" in reason and commands[-1] not in reason
    asyncio.run(run())


def test_terminal_folder_in_a_skill_of_the_routed_profile(make, tmp_path):
    work = tmp_path / "shop/scripts"
    work.mkdir(parents=True)
    (work.parent / "SKILL.md").touch()
    a_profile(tmp_path, gateway={"multiplex_profiles": True, "profile_routes": [ORDINARY]}, terminal={"cwd": str(work)})
    host = Host()
    assert not asyncio.run(host.connect(make(profile="mail", tools={
        "allow": ["terminal"], "commands": ["date"]})))
    [(reason, retryable)] = host.failures
    assert not retryable and "tools.commands entry 1" in reason and "skill folder" in reason and str(work.parent) in reason


def test_connect_checks_a_missing_script_in_the_routed_profile(make, tmp_path):
    a_profile(tmp_path, gateway={"multiplex_profiles": True, "profile_routes": [ORDINARY]},
              skills={"external_dirs": ["elsewhere", "shared"]})
    host = Host()
    assert not asyncio.run(host.connect(make(profile="mail", tools={
        "allow": ["terminal"], "scripts": [{"path": "$HERMES_HOME/shared/shop/scripts/run.py"}]})))
    assert "tools.scripts" in host.failures[0][0]


def test_a_route_still_works_with_older_hooks(make, tmp_path):
    """The default profile registered its hooks before the update."""
    (tmp_path / "plugins/gmail").mkdir(parents=True)
    (tmp_path / "plugins/gmail/plugin.yaml").write_text("name: gmail-platform\nversion: 2.0.0\n")
    a_profile(tmp_path, gateway={"multiplex_profiles": True, "profile_routes": [ORDINARY]})

    async def run():
        adapter = make(profile="mail")
        async with Host().connected(adapter):
            assert await adapter._home(SimpleNamespace(sender=ALICE, gmail_id="a")) == tmp_path.resolve()
    asyncio.run(run())
