import base64
import socket
import ssl
import threading
import time

import pytest

from fake_gmail import FakeGmail
from gmail import gmail_api
from gmail.credentials import TokenSource
from gmail.gmail_api import (
    Ambiguous, ApiError, AuthFailed, GmailClient, HistoryGone, NotFound, RateLimited, Unreachable)

REPLY = (b"From: agent@example.com\r\nTo: alice@example.com\r\nSubject: Re: Hello\r\nMessage-ID: <ours@example.com>\r\n"
         b"In-Reply-To: <mail-1@example.com>\r\nX-Hermes-Reply-Id: %s\r\n\r\nAn answer")


@pytest.fixture
def gmail():
    server = FakeGmail()
    yield server
    server.close()


@pytest.fixture
def client(gmail, tmp_path, monkeypatch):
    monkeypatch.setattr(GmailClient, "BACKOFF_SECONDS", (0.01, 0.01, 0.01))
    monkeypatch.setattr(GmailClient, "CALL_SECONDS", 0.5)
    file = gmail.write_token(tmp_path / "token.json")
    client = GmailClient(TokenSource(file, file), gmail.url)
    client.profile()
    gmail.calls.clear()
    return client


class Fixed:
    """An access token without a token endpoint."""

    def get(self, refused=""):
        return "token", "sign-in"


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


def test_a_huge_attachment_is_not_downloaded_to_its_end(gmail, client):
    gmail_id = gmail.deliver(attachments=[("a.bin", "application/zip", b"x" * 30_000_000)])
    attachment_id = client.full(gmail_id)["payload"]["parts"][1]["body"]["attachmentId"]
    with pytest.raises(ApiError, match="too_large"):
        client.attachment(gmail_id, attachment_id, 1000)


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
    assert time.monotonic() - started < 0.5 and error.value.retry_after == gmail_api.MAX_RETRY_AFTER


def test_the_whole_read_is_bounded(gmail, client, monkeypatch):
    monkeypatch.setattr(GmailClient, "READ_SECONDS", 2.5)
    monkeypatch.setattr(GmailClient, "BACKOFF_SECONDS", (0.2,) * 50)
    gmail.fail("/profile", delay=5, times=None)
    started = time.monotonic()
    with pytest.raises(Ambiguous):
        client.profile()
    assert time.monotonic() - started < 2.5 and 2 <= len(gmail.calls) <= 4


def test_a_slow_drip_is_cut_off():
    with raw_server(lambda conn: [conn.recv(65536), conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 999\r\n\r\n"),
                                  drip(conn)]) as url:
        started = time.monotonic()
        with pytest.raises(Ambiguous):
            gmail_api.http_request("GET", f"{url}/x", {}, timeout=0.4)
        assert time.monotonic() - started < 1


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
    assert gmail.paths() == ["/profile", "/token", "/profile"]
    gmail.calls.clear()
    gmail.fail("/profile", status=401, reason="authError", times=None)
    with pytest.raises(AuthFailed):
        client.profile()
    assert gmail.paths() == ["/profile", "/token", "/profile"]


# -- Sending -------------------------------------------------------------------


def send(gmail, client, reply_id="r-1"):
    gmail_id = next(iter(gmail.mails), None) or gmail.deliver(headers={"Message-ID": "<mail-1@example.com>"})
    return gmail_id, lambda: client.send(REPLY % reply_id.encode(), gmail_id)


def test_a_reply_joins_the_thread_and_is_found_by_its_id(gmail, client):
    thread_id, go = send(gmail, client)
    answer = go()
    assert gmail.paths() == ["/messages/send"] and answer["threadId"] == thread_id
    sent = client.sent_metadata(answer["id"])
    headers = {header["name"]: header["value"] for header in sent["payload"]["headers"]}
    assert headers["X-Hermes-Reply-Id"] == "r-1" and headers["Message-ID"] != "<ours@example.com>"
    assert "SENT" in sent["labelIds"] and gmail.sent()[0].text == "An answer"
    assert client.find_reply(thread_id, "r-1", 0)["id"] == answer["id"]
    assert client.find_reply(thread_id, "r-2", 0) is None and gmail.bodies_read() == []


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
    assert gmail.paths() == ["/messages/send"] and len(gmail.sent()) == arrives
    assert bool(client.find_reply(thread_id, "r-1", 0)) == arrives


@pytest.mark.parametrize("closed", [True, False])
def test_a_reply_does_not_leave_late(gmail, client, closed):
    """Getting the token took so long that the connection was closed, or that somebody else may be sending by now."""
    thread_id, go = send(gmail, client)
    get = client._tokens.get

    def slow(refused=""):
        client.close() if closed else time.sleep(0.1)
        return get(refused)
    client._tokens.get, client.SEND_BEGINS_SECONDS = slow, 25 if closed else 0.05
    with pytest.raises(Unreachable, match="too_late"):
        go()
    assert gmail.sent() == [] and gmail.paths("POST") == []


def test_another_sign_in_is_only_used_for_the_same_mailbox(gmail, client, tmp_path):
    client.bind(gmail.address)
    gmail.refresh_tokens |= {"refresh-2", "refresh-3"}
    thread_id, go = send(gmail, client)
    gmail.write_token(tmp_path / "token.json", refresh_token="refresh-2")  # somebody signed in again
    go()
    assert gmail.paths().count("/profile") == 1 and len(gmail.sent()) == 1
    gmail.write_token(tmp_path / "token.json", refresh_token="refresh-3")
    gmail.address = "other@example.com"
    for call in (go, client.profile, lambda: client.metadata(thread_id)):
        with pytest.raises(AuthFailed, match="other_mailbox"):
            call()
    assert len(gmail.sent()) == 1


def test_another_sign_in_during_a_refresh(gmail, client, tmp_path, monkeypatch):
    """A thread gets a token of the old sign-in. Before it goes on, another one reads the new sign-in from the file."""
    client.bind(gmail.address)
    client.profile()
    source, once = client._tokens, []
    get = source.get

    def interrupted(refused=""):
        found = get(refused)
        if not once:
            once.append(gmail.write_token(tmp_path / "token.json", refresh_token="refresh-2"))
            get()
        return found

    gmail.refresh_tokens |= {"refresh-2"}
    monkeypatch.setattr(source, "get", interrupted)
    client.profile()
    gmail.address = "other@example.com"
    with pytest.raises(AuthFailed, match="other_mailbox"):
        client.profile()


def test_a_new_sign_in_with_a_token_that_no_longer_works(gmail, client, tmp_path):
    client.bind(gmail.address)
    gmail.refresh_tokens |= {"refresh-2"}
    gmail.write_token(tmp_path / "token.json", refresh_token="refresh-2", token="worn-out", expiry="2099-01-01T00:00:00Z")
    assert client.profile()["emailAddress"] == gmail.address


def test_an_answer_that_cannot_be_read_may_still_mean_sent():
    for answer in (b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{\"id\"",
                   b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nhtml",
                   b"nonsense\r\n\r\n", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\n{\"id\"\r\n"):
        with raw_server(lambda conn: [conn.recv(65536), conn.sendall(answer)]) as url:
            with pytest.raises(Ambiguous):
                GmailClient(Fixed(), url).send(b"x", "t")


def test_a_connection_that_is_reset_is_ambiguous():
    def reset(conn):
        conn.recv(65536)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")

    with raw_server(reset) as url, pytest.raises(Ambiguous):
        GmailClient(Fixed(), url).send(b"x", "t")


def test_only_a_refused_token_is_repeated_and_only_once(gmail, client):
    _, go = send(gmail, client)
    gmail.expire_access()
    go()
    assert gmail.paths() == ["/messages/send", "/token", "/messages/send"] and len(gmail.sent()) == 1
    gmail.calls.clear()
    gmail.fail("/messages/send", status=401, times=None)
    with pytest.raises(AuthFailed):
        go()
    assert gmail.paths().count("/messages/send") == 2 and len(gmail.sent()) == 1


def test_no_token_means_not_sent(gmail, client):
    _, go = send(gmail, client)
    gmail.expire_access()
    gmail.refresh_tokens.clear()
    with pytest.raises(AuthFailed):
        go()
    assert not gmail.sent()


@pytest.mark.parametrize("where", ["refused", "name", "timeout", "proxy", "tls_silent", "tls_plain", "tls_untrusted"])
def test_nothing_was_sent_when_the_connection_never_stood(monkeypatch, tmp_path, where):
    monkeypatch.setattr(GmailClient, "CALL_SECONDS", 0.4)
    seen = []

    def client(url):
        with pytest.raises(Unreachable) as error:
            GmailClient(Fixed(), url).send(b"x", "t")
        return str(error.value)

    if where == "refused":
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
        assert "ConnectionRefusedError" in client(f"http://127.0.0.1:{port}")
    elif where in ("name", "timeout"):
        problem = socket.gaierror(8, "secret.example.com") if where == "name" else TimeoutError("secret")
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(problem))
        assert "secret" not in client("http://mail.example.com")
    elif where == "proxy":  # conftest points to a closed one
        client("https://gmail.example.com")
        with raw_server(lambda conn: [seen.append(conn.recv(65536)), conn.sendall(b"HTTP/1.1 403 No\r\n\r\n")]) as url:
            monkeypatch.setenv("https_proxy", url.replace("http://", "http://user:pass@"))
            client("https://gmail.example.com")
        assert seen[0].startswith(b"CONNECT gmail.example.com:443") and b"Basic dXNlcjpwYXNz" in seen[0]
        assert b"Bearer" not in seen[0]
    elif where == "tls_silent":
        with raw_server(lambda conn: [conn.recv(65536), time.sleep(0.8)]) as url:
            client(url.replace("http", "https"))
    elif where == "tls_plain":
        with raw_server(lambda conn: [conn.recv(65536), conn.sendall(b"HTTP/1.1 400 Bad\r\n\r\n")]) as url:
            client(url.replace("http", "https"))
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self_signed(tmp_path))

        def serve(conn):
            with context.wrap_socket(conn, server_side=True) as tls:
                seen.append(tls.recv(65536))

        with raw_server(serve) as url:
            assert "SSLCertVerificationError" in client(url.replace("http", "https"))
        assert not any(seen)


# -- Finding a reply -----------------------------------------------------------


def test_the_reply_is_found_in_a_long_thread(gmail, client):
    thread_id, go = send(gmail, client)
    sent_id = go()["id"]
    for number in range(150):
        gmail.deliver(thread_id=thread_id, subject=f"Re: {number}")
    assert client.find_reply(thread_id, "r-1", 0)["id"] == sent_id


def test_a_reply_that_gmail_put_into_a_new_thread_is_found(gmail, client):
    thread_id, _ = send(gmail, client)
    sent = client.send(REPLY.replace(b"mail-1@", b"other@") % b"r-1", thread_id)
    assert sent["threadId"] != thread_id
    assert client.find_reply(thread_id, "r-1", 0)["id"] == sent["id"]
    del gmail.mails[thread_id]
    assert client.find_reply(thread_id, "r-1", 0)["id"] == sent["id"]


def test_a_reply_in_a_new_thread_is_found_behind_much_newer_mail(gmail, client):
    thread_id, _ = send(gmail, client)
    sent = client.send(REPLY.replace(b"mail-1@", b"other@") % b"r-1", thread_id)
    begin = time.time()
    for mail in gmail.sent():
        mail.received_at = begin - 5
    for _ in range(60):
        gmail.deliver(labels=["SENT"])
    assert client.find_reply(thread_id, "r-1", begin - 60)["id"] == sent["id"]
    gmail.calls.clear()
    assert client.find_reply(thread_id, "r-2", begin - 1) is None
    assert gmail.paths().count("/messages") == 2 and len(gmail.calls) < 70  # it stops at mail that is older


def test_only_sent_mail_counts_as_our_reply(gmail, client):
    thread_id, _ = send(gmail, client)
    gmail.deliver(thread_id=thread_id, headers={"X-Hermes-Reply-Id": "r-1"})
    assert client.find_reply(thread_id, "r-1", 0) is None


def test_not_being_able_to_look_is_not_the_same_as_not_found(gmail, client):
    thread_id, _ = send(gmail, client)
    gmail.fail("/threads/", status=503, times=None)
    with pytest.raises(Ambiguous):
        client.find_reply(thread_id, "r-1", 0)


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


# -- Raw servers ---------------------------------------------------------------


class raw_server:
    """Hands one accepted connection to ``serve`` and closes it after that."""

    def __init__(self, serve):
        self._serve = serve
        self._socket = socket.create_server(("127.0.0.1", 0))

    def __enter__(self):
        threading.Thread(target=self._run, daemon=True).start()
        return f"http://127.0.0.1:{self._socket.getsockname()[1]}"

    def _run(self):
        try:
            conn, _ = self._socket.accept()
            with conn:
                self._serve(conn)
        except OSError:
            pass

    def __exit__(self, *exc):
        self._socket.close()


def drip(conn):
    for _ in range(40):
        time.sleep(0.05)
        conn.sendall(b"x")


def self_signed(tmp_path):
    import datetime
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(1)).not_valid_after(now + datetime.timedelta(1))
            .sign(key, hashes.SHA256()))
    file = tmp_path / "server.pem"
    file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    return file


def test_the_request_gmail_gets_is_the_mail_as_it_is(gmail, client, monkeypatch):
    seen = {}
    monkeypatch.setattr(gmail, "_send", lambda body: seen.update(body) or {"id": "1", "threadId": "t"})
    raw = bytes(range(256)) * 3
    client.send(raw, "t")
    assert base64.urlsafe_b64decode(seen["raw"]) == raw and seen["threadId"] == "t"
