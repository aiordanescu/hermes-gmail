"""The Gmail calls, once with the sign-in code of Hermes itself and once with a stand-in for it (see sign_ins.py)."""

import base64
import threading
import time
from types import SimpleNamespace

import pytest

import sign_ins
from fake_gmail import FakeGmail
from gmail.errors import Ambiguous, ApiError, AuthFailed, HistoryGone, MAX_RETRY_AFTER, NotFound, RateLimited, Unreachable
from gmail.gmail_api import GmailClient
from gmail.sign_in import Account, SignInNeeded, WrongProfile

REPLY = (b"From: agent@example.com\r\nTo: alice@example.com\r\nSubject: Re: Hello\r\nMessage-ID: <ours@example.com>\r\n"
         b"In-Reply-To: <mail-1@example.com>\r\nX-Hermes-Reply-Id: %s\r\n\r\nAn answer")


@pytest.fixture
def gmail():
    server = FakeGmail()
    yield server
    server.close()


@pytest.fixture(params=sign_ins.BOTH)
def hermes(request, gmail, tmp_path, monkeypatch):
    return sign_ins.make(request.param, gmail, tmp_path, monkeypatch)


@pytest.fixture
def client(gmail, hermes, monkeypatch):
    """It has just called Gmail, so the access token is fresh."""
    monkeypatch.setattr(GmailClient, "BACKOFF_SECONDS", (0.01, 0.01, 0.01))
    monkeypatch.setattr(GmailClient, "CALL_SECONDS", 0.5)
    client = GmailClient(Account(lambda: hermes.services, "gmail"))
    client.profile()
    client.bind(gmail.address)
    client.profile()
    gmail.calls.clear()
    return client


def answering(request, **status):
    """A client whose sign-in works and whose requests are answered by ``request``."""
    oauth = SimpleNamespace(request=request, status=lambda client: SimpleNamespace(
        **{"state": "signed_in", "expires_at": 1.0, "refreshable": True} | status))
    return GmailClient(Account(lambda: SimpleNamespace(oauth=oauth, cli_prefix="hermes"), "gmail"))


# -- Reading -------------------------------------------------------------------


def test_history_reads_every_page_and_only_the_inbox(gmail, client):
    gmail.page_size = 3
    start = client.profile()["historyId"]
    ids = [gmail.deliver() for _ in range(8)]
    gmail.deliver(labels=["SENT"])
    gmail.deliver(labels=["SPAM"])
    cursor, found = client.history(start)
    assert [gmail_id for gmail_id, _ in found] == ids and all(thread == gmail_id for gmail_id, thread in found)
    assert gmail.paths().count("/history") == 3
    assert client.history(cursor) == (cursor, [])


def test_mail_that_arrives_between_two_pages_is_not_skipped(gmail, client):
    gmail.page_size = 2
    start = client.profile()["historyId"]
    ids = [gmail.deliver() for _ in range(3)]
    late = []
    gmail.on_call = lambda call: late.append(gmail.deliver()) if "pageToken" in call.query else None
    cursor, first = client.history(start)
    gmail.on_call = lambda call: None
    _, second = client.history(cursor)
    assert late and {gmail_id for gmail_id, _ in first + second} == {*ids, *late}


def test_an_old_cursor_is_an_error_of_its_own(gmail, client):
    start = client.profile()["historyId"]
    gmail.deliver()
    gmail.expire_history()
    with pytest.raises(HistoryGone):
        client.history(start)
    with pytest.raises(NotFound):
        client.metadata("nobody")


def test_recent_mail_oldest_first(gmail, client):
    gmail.page_size = 2
    now = time.time()
    gmail.deliver(received_at=now - 7200)
    ids = [gmail.deliver(received_at=now - 100 + i) for i in range(5)]
    gmail.deliver(labels=["INBOX", "TRASH"])
    assert [gmail_id for gmail_id, _ in client.recent(now - 3600)] == ids


def test_metadata_has_every_header_and_no_text(gmail, client):
    gmail_id = gmail.deliver(text="private text", headers={"X-Twice": ["1", "2"], "Reply-To": None})
    found = client.metadata(gmail_id)
    names = [header["name"] for header in found["payload"]["headers"]]
    assert names.count("X-Twice") == 2 and "Authentication-Results" in names
    assert found["labelIds"] == ["INBOX", "UNREAD"] and found["threadId"] == gmail_id and int(found["internalDate"])
    assert "private" not in str(found) and gmail.bodies_read() == []


def test_full_mail_and_attachment(gmail, client):
    gmail_id = gmail.deliver(text="Look", html="<p>Look</p>", attachments=[("a.png", "image/png", b"\x89PNG" * 100)])
    mail = client.full(gmail_id)
    image = mail["payload"]["parts"][1]
    assert image["filename"] == "a.png"
    attachment_id = image["body"]["attachmentId"]
    assert client.attachment(gmail_id, attachment_id, 400) == b"\x89PNG" * 100
    with pytest.raises(ApiError, match="too_large"):
        client.attachment(gmail_id, attachment_id, 399)
    assert [call.path.count("attachments") for call in gmail.bodies_read()] == [0, 1, 1]


def test_watch(gmail, client):
    history_id, expiry = client.watch("projects/example-project/topics/mail")
    assert history_id.isdecimal() and expiry / 1000 > time.time() + 6 * 86400
    assert gmail.watches == [{"topicName": "projects/example-project/topics/mail", "labelIds": ["INBOX"],
                              "labelFilterBehavior": "INCLUDE"}]


@pytest.mark.parametrize("trouble", [
    {"status": 500}, {"status": 503}, {"status": 429, "reason": "userRateLimitExceeded"},
    {"status": 403, "reason": "rateLimitExceeded"}, {"drop": "before"}, {"drop": "after"}, {"delay": 0.8}])
def test_reads_try_again_but_not_for_ever(gmail, client, trouble):
    gmail.fail("/profile", **trouble, times=3)
    assert client.profile()["emailAddress"] == gmail.address
    gmail.calls.clear()
    gmail.fail("/profile", **trouble, times=None)
    with pytest.raises((Ambiguous, RateLimited)):
        client.profile()
    assert gmail.paths() == ["/profile"] * 4


@pytest.mark.parametrize("status, kind", [(400, ApiError), (404, NotFound), (410, ApiError)])
def test_a_clear_refusal_is_not_repeated(gmail, client, status, kind):
    gmail.fail("/messages/x", status=status, reason="invalidArgument")
    with pytest.raises(ApiError) as error:
        client.metadata("x")
    assert type(error.value) is kind and (error.value.status, error.value.reason) == (status, "invalidArgument")
    assert len(gmail.calls) == 1


@pytest.mark.parametrize("status, reason", [(403, "insufficientPermissions"), (403, "forbidden"), (403, "domainPolicy"),
                                            (403, "accessNotConfigured"), (400, "failedPrecondition")])
def test_what_is_wrong_with_the_account_needs_a_person(gmail, client, status, reason):
    gmail.fail("/profile", status=status, reason=reason)
    with pytest.raises(AuthFailed):
        client.profile()


def test_retry_after_is_kept_within_limits(gmail, client):
    gmail.fail("/profile", status=429, headers={"Retry-After": "1"})
    started = time.monotonic()
    client.profile()
    assert 0.9 < time.monotonic() - started < 3
    gmail.fail("/profile", status=429, headers={"Retry-After": "7200"})
    started = time.monotonic()
    with pytest.raises(RateLimited) as error:
        client.profile()
    assert time.monotonic() - started < 0.5 and error.value.retry_after == MAX_RETRY_AFTER


def test_the_whole_read_is_bounded(gmail, client, monkeypatch):
    monkeypatch.setattr(GmailClient, "READ_SECONDS", 2.5)
    monkeypatch.setattr(GmailClient, "BACKOFF_SECONDS", (0.2,) * 50)
    gmail.fail("/profile", delay=5, times=None)
    started = time.monotonic()
    with pytest.raises(Ambiguous):
        client.profile()
    assert time.monotonic() - started < 2.5 and 2 <= len(gmail.calls) <= 4


def test_close_ends_a_wait(gmail, client, monkeypatch):
    monkeypatch.setattr(GmailClient, "BACKOFF_SECONDS", (30,))
    gmail.fail("/profile", status=500, times=None)
    threading.Timer(0.2, client.close).start()
    started = time.monotonic()
    with pytest.raises(Ambiguous):
        client.profile()
    assert time.monotonic() - started < 2


def test_a_refused_access_token_is_replaced_once(gmail, client):
    gmail.expire_access()
    client.profile()
    assert gmail.paths()[:3] == ["/profile", "/token", "/profile"]
    gmail.calls.clear()
    gmail.fail("/history", status=401, reason="authError", times=None)
    with pytest.raises(AuthFailed):
        client.history("1")
    assert gmail.paths()[:3] == ["/history", "/token", "/history"] and gmail.paths().count("/history") == 2


# -- Sending -------------------------------------------------------------------


def send(gmail, client, reply_id="r-1"):
    gmail_id = next(iter(gmail.mails), None) or gmail.deliver(headers={"Message-ID": "<mail-1@example.com>"})
    return gmail_id, lambda: client.send(REPLY % reply_id.encode(), gmail_id)


def test_a_reply_joins_the_thread_and_is_found_by_its_id(gmail, client):
    thread_id, go = send(gmail, client)
    answer = go()
    assert gmail.paths() == ["/profile", "/messages/send"] and answer["threadId"] == thread_id
    sent = client.sent_metadata(answer["id"])
    headers = {header["name"]: header["value"] for header in sent["payload"]["headers"]}
    assert headers["X-Hermes-Reply-Id"] == "r-1" and headers["Message-ID"] != "<ours@example.com>"
    assert "SENT" in sent["labelIds"] and gmail.sent()[0].text == "An answer"
    assert client.find_reply(thread_id, "r-1", thread_id, int(time.time()))["id"] == answer["id"]
    assert client.find_reply(thread_id, "r-2", thread_id, int(time.time())) is None and gmail.bodies_read() == []


@pytest.mark.parametrize("trouble, kind, arrives", [
    ({"status": 500}, Ambiguous, False),
    ({"status": 500, "processed": True}, Ambiguous, True),
    ({"status": 502}, Ambiguous, False),
    ({"status": 503, "processed": True}, Ambiguous, True),
    ({"status": 408}, Ambiguous, False),
    ({"drop": "before"}, Ambiguous, False),
    ({"drop": "after"}, Ambiguous, True),
    ({"delay": 1.0}, Ambiguous, True),
    ({"status": 429, "reason": "rateLimitExceeded"}, RateLimited, False),
    ({"status": 403, "reason": "userRateLimitExceeded"}, RateLimited, False),
    ({"status": 400, "reason": "invalidArgument"}, ApiError, False),
    ({"status": 403, "reason": "forbidden"}, AuthFailed, False),
    ({"status": 404, "reason": "notFound"}, NotFound, False),
])
def test_one_attempt_and_what_its_failure_means(gmail, client, trouble, kind, arrives):
    thread_id, go = send(gmail, client)
    gmail.fail("/messages/send", **trouble)
    with pytest.raises(ApiError) as error:
        go()
    assert type(error.value) is kind
    assert gmail.paths() == ["/profile", "/messages/send"] and len(gmail.sent()) == arrives
    assert bool(client.find_reply(thread_id, "r-1", thread_id, int(time.time()))) == arrives


@pytest.mark.parametrize("trouble, kind", [
    ({"status": 503}, Unreachable), ({"drop": "before"}, Unreachable), ({"drop": "after"}, Unreachable),
    ({"delay": 1.0}, Unreachable), ({"status": 429}, RateLimited), ({"status": 403, "reason": "domainPolicy"}, AuthFailed)])
def test_trouble_before_the_send_is_found_by_the_look_at_the_mailbox(gmail, client, trouble, kind):
    _, go = send(gmail, client)
    gmail.fail("/profile", **trouble)
    with pytest.raises(kind):
        go()
    assert gmail.paths("POST") == [] and gmail.sent() == []


@pytest.mark.parametrize("trouble", [
    {"status": 503}, {"status": 429}, {"status": 401}, {"drop": "before"}, {"drop": "after"}])
def test_passing_trouble_with_the_token_means_not_sent(gmail, client, trouble):
    _, go = send(gmail, client)
    gmail.expire_access()
    gmail.fail("/token", **trouble)
    with pytest.raises(Unreachable):
        go()
    assert gmail.paths("POST") == ["/token"] and gmail.sent() == []


def test_a_closed_client_sends_nothing(gmail, client):
    _, go = send(gmail, client)
    gmail.on_call = lambda call: client.close()  # while it looks at the mailbox
    with pytest.raises(Unreachable, match="too_late"):
        go()
    assert gmail.sent() == [] and gmail.paths("POST") == []


def expire_before_the_send(gmail):
    """The token is still good for the look at the mailbox."""
    def look(call):
        if call.path == "/messages/send":
            gmail.on_call = lambda call: None
            gmail.expire_access()
    gmail.on_call = look


def test_a_token_refused_during_the_send_is_renewed_and_one_mail_goes_out(gmail, client):
    thread_id, go = send(gmail, client)
    expire_before_the_send(gmail)
    answer = go()
    assert gmail.paths("POST") == ["/messages/send", "/token", "/messages/send"]
    assert [mail.id for mail in gmail.sent()] == [answer["id"]]


@pytest.mark.parametrize("trouble, arrives", [({"drop": "after"}, True), ({"drop": "before"}, False),
                                              ({"status": 503, "processed": True}, True), ({"delay": 1.0}, True)])
def test_the_second_attempt_after_a_401_can_be_ambiguous_too(gmail, client, trouble, arrives):
    thread_id, go = send(gmail, client)
    expire_before_the_send(gmail)
    gmail.fail("/messages/send", status=401, reason="authError")
    gmail.fail("/messages/send", **trouble)
    with pytest.raises(Ambiguous):
        go()
    assert gmail.paths("POST").count("/messages/send") == 2 and len(gmail.sent()) == arrives
    assert bool(client.find_reply(thread_id, "r-1", thread_id, int(time.time()))) == arrives


def test_a_token_that_is_refused_twice_is_given_up(gmail, client):
    _, go = send(gmail, client)
    gmail.fail("/messages/send", status=401, times=None)
    with pytest.raises(AuthFailed):
        go()
    assert gmail.paths().count("/messages/send") == 2 and gmail.sent() == []


def test_a_sign_in_that_ends_between_the_look_and_the_send(gmail, client):
    """Gmail refuses the token, and Google does not renew it: a clear "not sent"."""
    _, go = send(gmail, client)
    expire_before_the_send(gmail)
    gmail.refresh_tokens.clear()
    with pytest.raises(SignInNeeded, match="hermes auth add gmail-platform:gmail"):
        go()
    assert gmail.sent() == [] and gmail.paths("POST") == ["/messages/send", "/token"]


def test_a_send_that_went_out_from_another_mailbox_is_reported(gmail, client, hermes, caplog):
    """Hermes sends once more after a 401, with the sign-in it has by then."""
    _, go = send(gmail, client)
    go()
    assert not caplog.records

    def look(call):
        if call.path == "/messages/send":
            gmail.on_call = lambda call: None
            gmail.expire_access()
            gmail.address = "other@example.com"
            hermes.sign_in(refresh_token="refresh-1")
    gmail.on_call = look
    assert go()["id"] and "another mailbox while a reply went out" in caplog.text and "example.com" not in caplog.text


@pytest.mark.parametrize("answer", [b"", b'{"id"', b"html", b"\xff"])
def test_an_answer_that_cannot_be_read_may_still_mean_sent(answer):
    def request(client, method, url, **options):
        return SimpleNamespace(status=200, headers={}, body=b'{"emailAddress": "a"}' if "profile" in url else answer)

    with pytest.raises(Ambiguous):
        answering(request).send(b"x", "t")


@pytest.mark.parametrize("reason, kind", [("failed", Ambiguous), (None, Ambiguous), ("refused", AuthFailed),
                                          ("sign_in_required", SignInNeeded)])
def test_what_hermes_says_during_a_send(reason, kind):
    """Hermes gives the same reason for a connection that never stood and an answer that got lost."""
    def request(client, method, url, **options):
        if "profile" in url:
            return SimpleNamespace(status=200, headers={}, body=b"{}")
        raise sign_ins.Failed("What Hermes says", reason) if reason else ValueError("private text")

    with pytest.raises(ApiError) as error:
        answering(request).send(b"x", "t")
    assert type(error.value) is kind and "private" not in str(error.value)
    assert ("What Hermes says" in str(error.value)) is (reason in ("failed", "refused"))


def test_a_hermes_that_cannot_renew_the_sign_in_is_told_from_a_missing_one():
    def request(client, method, url, **options):
        raise sign_ins.Failed("Hermes could not read it (an internal profile-scoping bug on the multiplexed gateway)", "refused")

    with pytest.raises(WrongProfile, match="profile that started"):
        answering(request).profile()


# -- Whose sign-in it is --------------------------------------------------------


def test_no_sign_in_asks_google_nothing(gmail, client, hermes):
    thread_id, go = send(gmail, client)
    hermes.sign_out()
    for call in (go, client.profile, lambda: client.metadata(thread_id)):
        with pytest.raises(SignInNeeded, match="hermes auth add gmail-platform:gmail"):
            call()
    assert gmail.calls == []
    hermes.sign_in()
    assert go() and len(gmail.sent()) == 1


def test_another_sign_in_is_only_used_for_the_same_mailbox(gmail, client, hermes):
    thread_id, go = send(gmail, client)
    gmail.refresh_tokens |= {"refresh-2", "refresh-3"}
    hermes.sign_in(refresh_token="refresh-2")  # somebody signed in again
    go()
    assert len(gmail.sent()) == 1
    hermes.sign_in(refresh_token="refresh-3")
    gmail.address = "other@example.com"
    gmail.calls.clear()
    for call in (go, client.profile, lambda: client.metadata(thread_id)):
        with pytest.raises(AuthFailed, match="other_mailbox"):
            call()
    assert len(gmail.sent()) == 1 and set(gmail.paths()) == {"/token", "/profile"}


def test_the_mailbox_is_looked_up_once_per_access_token(gmail, client, hermes):
    thread_id, _ = send(gmail, client)
    for _ in range(3):
        client.metadata(thread_id)
    assert "/profile" not in gmail.paths()
    hermes.sign_in()  # its access token has run out
    client.metadata(thread_id)
    assert 1 <= gmail.paths().count("/profile") <= 2


@pytest.mark.parametrize("path, call", [
    ("/history", lambda client, thread_id: client.history("1")),
    ("/messages/", lambda client, thread_id: client.metadata("nobody")),
    ("/messages/send", lambda client, thread_id: client.send(REPLY % b"r", "nobody"))])
def test_another_mailbox_signed_in_right_before_a_call_is_not_believed(gmail, client, hermes, path, call):
    """What it says about our ids, such as "not found", would end a mail or move the cursor."""
    thread_id, _ = send(gmail, client)
    gmail.refresh_tokens |= {"refresh-2"}

    def swap(made):
        if path in made.path:
            gmail.on_call = lambda made: None
            hermes.sign_in(refresh_token="refresh-2")
            gmail.address = "other@example.com"
    gmail.on_call = swap
    with pytest.raises(AuthFailed, match="other_mailbox"):
        call(client, thread_id)
    assert gmail.sent() == []


def test_a_sign_in_that_changes_during_the_look_is_looked_at_again(gmail, client, hermes):
    """The answer is about the sign-in before."""
    thread_id, _ = send(gmail, client)
    gmail.refresh_tokens |= {"refresh-2"}
    hermes.sign_in()
    looks = []

    def swap(call):
        if call.path == "/profile":
            looks.append(call)
            if len(looks) == 1:
                hermes.sign_in(refresh_token="refresh-2")
            else:
                gmail.address = "other@example.com"
    gmail.on_call = swap
    with pytest.raises(AuthFailed, match="other_mailbox"):
        client.metadata(thread_id)
    assert set(gmail.paths()) == {"/token", "/profile"}


def test_every_call_uses_the_services_of_the_moment(gmail, hermes):
    """After a reload of the plugins the old ones are dead."""
    class Dead:
        def __getattr__(self, name):
            raise RuntimeError("plugin activation has been disposed")

    now = [Dead()]
    client = GmailClient(Account(lambda: now[0], "gmail"))
    client.BACKOFF_SECONDS = ()
    with pytest.raises(Unreachable, match="RuntimeError"):
        client.send(b"x", "t")
    now[0] = hermes.services
    assert client.profile()["emailAddress"] == gmail.address


# -- Finding a reply -----------------------------------------------------------


def test_the_reply_is_found_in_a_long_thread(gmail, client):
    thread_id, go = send(gmail, client)
    sent_id = go()["id"]
    for number in range(150):
        gmail.deliver(thread_id=thread_id, subject=f"Re: {number}")
    assert client.find_reply(thread_id, "r-1", thread_id, int(time.time()))["id"] == sent_id


def test_a_reply_that_gmail_put_into_a_new_thread_is_found(gmail, client):
    thread_id, _ = send(gmail, client)
    sent = client.send(REPLY.replace(b"mail-1@", b"other@") % b"r-1", thread_id)
    assert sent["threadId"] != thread_id
    assert client.find_reply(thread_id, "r-1", thread_id, int(time.time()))["id"] == sent["id"]
    del gmail.mails[thread_id]
    assert client.find_reply(thread_id, "r-1", thread_id, int(time.time()))["id"] == sent["id"]


def test_a_deleted_original_limits_the_search_to_a_day_before_receipt(gmail, client):
    received_at = int(time.time()) - 3 * 86400
    for i in range(100):
        gmail.deliver(labels=["SENT"], received_at=received_at - 86400 - 100 + i)
    original = gmail.deliver(received_at=received_at - 7200)
    del gmail.mails[original]
    # Gmail's clock is two hours behind the clock that wrote received_at.
    sent = gmail.deliver(labels=["SENT"], received_at=received_at - 7199, headers={"X-Hermes-Reply-Id": "r-1"})
    gmail.deliver(labels=["SENT"], received_at=received_at - 7198)
    assert client.find_reply(original, "r-1", original, received_at)["id"] == sent
    gmail.calls.clear()
    assert client.find_reply(original, "r-2", original, received_at) is None
    assert len(gmail.calls) < 10


def test_a_reply_in_a_new_thread_is_found_behind_much_newer_mail(gmail, client):
    thread_id, _ = send(gmail, client)
    for _ in range(10):
        gmail.deliver(labels=["SENT"], received_at=time.time() - 3600)
    sent = client.send(REPLY.replace(b"mail-1@", b"other@") % b"r-1", thread_id)
    for _ in range(60):
        gmail.deliver(labels=["SENT"])
    assert client.find_reply(thread_id, "r-1", thread_id, int(time.time()))["id"] == sent["id"]
    gmail.calls.clear()
    assert client.find_reply(thread_id, "r-2", thread_id, int(time.time())) is None
    assert gmail.paths().count("/messages") == 2 and len(gmail.calls) < 70  # it stops at mail that is older


@pytest.mark.parametrize("hidden, found", [({"/threads"}, True), ({"/messages"}, True), ({"/threads", "/messages"}, False)])
def test_a_reply_that_gmail_shows_in_one_place_only_is_found(gmail, client, hidden, found):
    thread_id, go = send(gmail, client)
    go()
    gmail.hidden = hidden
    assert bool(client.find_reply(thread_id, "r-1", thread_id, int(time.time()))) is found


def test_a_reply_that_shows_up_during_the_search_is_found(gmail, client):
    thread_id, go = send(gmail, client)
    go()
    gmail.hidden = {"/threads", "/messages"}

    def look(call):
        if gmail.paths()[-2:-1] == ["/messages"]:  # the thread is read after the list
            gmail.hidden = set()
    gmail.on_call = look
    assert client.find_reply(thread_id, "r-1", thread_id, int(time.time()))


def test_only_sent_mail_counts_as_our_reply(gmail, client):
    thread_id, _ = send(gmail, client)
    gmail.deliver(thread_id=thread_id, headers={"X-Hermes-Reply-Id": "r-1"})
    assert client.find_reply(thread_id, "r-1", thread_id, int(time.time())) is None


def test_not_being_able_to_look_is_not_the_same_as_not_found(gmail, client):
    thread_id, _ = send(gmail, client)
    gmail.fail("/threads/", status=503, times=None)
    with pytest.raises(Ambiguous):
        client.find_reply(thread_id, "r-1", thread_id, int(time.time()))


# -- What is said --------------------------------------------------------------


def test_errors_name_no_secrets(gmail, client):
    gmail.fail("/messages/send", status=400, reason="alice@example.com is unknown")
    for go in (lambda: client.send(b"private text", "thread-1"), lambda: client.metadata("alice@example.com")):
        with pytest.raises(ApiError) as error:
            go()
        text = f"{error.value} {error.value.reason} {error.value!r}"
        assert not any(word in text for word in ("example.com", "secret", "private", "thread-1", "access-", "http://"))


def test_ids_cannot_change_the_path(gmail, client):
    with pytest.raises(NotFound):
        client.metadata("../profile?x=")
    assert gmail.paths() == ["/messages/../profile?x="]


def test_the_request_gmail_gets_is_the_mail_as_it_is(gmail, client, monkeypatch):
    seen = {}
    monkeypatch.setattr(gmail, "_send", lambda body: seen.update(body) or {"id": "1", "threadId": "t"})
    raw = bytes(range(256)) * 3
    client.send(raw, "t")
    assert base64.urlsafe_b64decode(seen["raw"]) == raw and seen["threadId"] == "t"
