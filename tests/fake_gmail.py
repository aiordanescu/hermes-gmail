"""A Gmail mailbox on 127.0.0.1, with the token endpoint: the only part of Google these tests talk to.

    gmail = FakeGmail()
    hermes = RealHermes(gmail, home, monkeypatch)  # or StandIn(gmail), see sign_ins.py
    hermes.sign_in()                              # a stored grant whose access token has run out
    client = GmailClient(Account(lambda: hermes.services, "gmail"))
    gmail_id = gmail.deliver(text="Hello")        # from alice@example.com, passes authentication
    gmail.fail("/messages/send", status=503)      # the next send; times=None: until heal()
    gmail.fail("/messages/send", drop="after")    # sent, but the connection dies before the answer
    assert gmail.bodies_read() == []              # nobody read the text of a mail
    gmail.sent()                                  # what the agent sent, as FakeMail

It behaves like Gmail where that matters here: a sent mail gets another Message-ID and keeps its X- headers, it joins a
thread only when it refers to a mail in it, the metadata format has no body but a snippet, and history ids only grow.

The server is also an HTTPS proxy: ``CONNECT gmail.googleapis.com:443`` ends here, with a certificate of a test CA. So
the real sign-in code of Hermes can talk to the real host names. See ``proxy_env``.
"""

import base64
import functools
import hashlib
import json
import re
import select
import socket
import ssl
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

try:
    import gmail  # noqa: F401
except ImportError:  # Hermes is not installed here. Only the adapter needs it, so go around the package's __init__.
    _package = module_from_spec(spec_from_loader("gmail", None, is_package=True))
    _package.__path__ = [str(Path(__file__).resolve().parent.parent / "gmail")]
    sys.modules["gmail"] = _package

PREFIX = "/gmail/v1/users/me"
HOSTS = ("gmail.googleapis.com", "pubsub.googleapis.com", "oauth2.googleapis.com")
CLIENT = {"GMAIL_OAUTH_CLIENT_ID": "client-1", "GMAIL_OAUTH_CLIENT_SECRET": "client-secret-1"}


@functools.cache
def certificates() -> Path:
    """A folder with the CA of these tests and what it signed for Google's hosts."""
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    def make(name, issuer, signer, *extensions):
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
        built = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer or subject)
                 .public_key(key.public_key()).serial_number(x509.random_serial_number())
                 .not_valid_before(now - datetime.timedelta(1)).not_valid_after(now + datetime.timedelta(30)))
        extensions += ((x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False),)
        for extension, critical in extensions:
            built = built.add_extension(extension, critical)
        return key, built.sign(signer or key, hashes.SHA256())

    usage = x509.KeyUsage(True, False, False, False, False, True, True, False, False)
    ca_key, ca = make("Test CA", None, None, (x509.BasicConstraints(True, None), True), (usage, True))
    key, cert = make(HOSTS[0], ca.subject, ca_key,  # macOS wants the purpose spelled out
                     (x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), False),
                     (x509.SubjectAlternativeName([x509.DNSName(host) for host in HOSTS]), False),
                     (x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False))
    folder = Path(tempfile.mkdtemp(prefix="hermes-gmail-ca-"))
    (folder / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (folder / "server.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    # Hermes takes the CAs for the token endpoint from certifi. This goes into PYTHONPATH of a Hermes under test.
    (folder / "sitecustomize.py").write_text(
        "import certifi, os\ncertifi.where = lambda: os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ca.pem')\n")
    # Route the direct TLS connection into the test proxy too, without adding a proxy setting to the plugin.
    with (folder / "sitecustomize.py").open("a") as out:
        out.write("""
if 'TEST_PUBSUB_PORT' in os.environ:
    import http.client
    original = http.client.HTTPSConnection.connect
    def connect(connection):
        if connection.host == 'pubsub.googleapis.com':
            connection.host, connection.port = '127.0.0.1', int(os.environ['TEST_PUBSUB_PORT'])
            connection.set_tunnel('pubsub.googleapis.com', 443)
        original(connection)
    http.client.HTTPSConnection.connect = connect
""")
    return folder


@dataclass
class FakeMail:
    id: str
    thread_id: str
    labels: list[str]
    headers: list[tuple[str, str]]
    content: EmailMessage  # body and MIME headers
    received_at: float
    history_id: int
    attachments: dict[str, bytes] = field(default_factory=dict)

    def header(self, name: str) -> str | None:
        return next((value for key, value in self.headers if key.lower() == name.lower()), None)

    @property
    def text(self) -> str:
        part = self.content.get_body(("plain", "html"))
        return part.get_content() if part else ""


@dataclass(frozen=True)
class Call:
    method: str
    path: str  # without the prefix, /token for the token endpoint
    format: str
    query: Mapping[str, str]


@dataclass
class _Failure:
    path: str
    status: int
    reason: str
    headers: Mapping[str, str]
    drop: str
    delay: float
    processed: bool
    times: int | None


class _Refused(Exception):
    def __init__(self, status: int, reason: str):
        self.status, self.reason = status, reason


class FakeGmail:
    def __init__(self, address: str = "agent@example.com", page_size: int = 100):
        self.address, self.page_size = address, page_size
        self.mails: dict[str, FakeMail] = {}  # in order of arrival
        self.calls: list[Call] = []
        self.watches: list[dict] = []
        self.refresh_tokens = {"refresh-1", "pubsub-refresh-1"}
        self.access_tokens: set[str] = set()  # one for Pub/Sub begins with "pubsub-" and is no good for Gmail
        self.codes: dict[str, str] = {}  # of the browser sign-in, with the PKCE challenge
        self.requests: list[str] = []  # every request as it came, for tests that look for what must not be there
        self.strangers: list[str] = []  # other hosts that somebody wanted to reach through the proxy
        self.pubsub_public_key = None
        self.pubsub = None  # a FakePubSub puts itself here
        self.hidden: set[str] = set()  # "/threads" or "/messages": where sent mail does not show up yet
        self.rotate_to = ""  # the refresh token that the next refresh hands out
        self.on_call: Callable[[Call], None] = lambda call: None  # runs before a call is answered
        self._count, self._history_id, self._oldest_history = 0, 1000, 0
        self._failures: list[_Failure] = []
        self._lock = threading.RLock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self.root = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # -- For tests ----------------------------------------------------------

    def proxy_env(self) -> dict[str, str]:
        """What leads a Hermes under test here instead of to Google."""
        return {name: self.root for name in ("HTTPS_PROXY", "https_proxy")} | {
            "SSL_CERT_FILE": str(certificates() / "ca.pem")}

    def deliver(self, sender: str = "alice@example.com", subject: str = "Hello", text: str | None = "Hi there",
                html: str | None = None, *, headers: Mapping[str, str | Iterable[str] | None] | None = None,
                thread_id: str = "", labels: Iterable[str] = ("INBOX", "UNREAD"),
                attachments: Iterable[tuple[str, str, bytes]] = (), content: EmailMessage | None = None,
                received_at: float | None = None) -> str:
        """Put a mail in the mailbox and return its Gmail id. It passes authentication for the domain of ``sender``.
        ``headers`` replaces headers of the default set; a list repeats one and None leaves it out."""
        if content is None:
            content = EmailMessage(policy=policy.SMTP)
            if text is not None or html is None:
                content.set_content(text or "")
            if html is not None:
                content.add_alternative(html, subtype="html") if text is not None else content.set_content(
                    html, subtype="html")
            for name, mime_type, data in attachments:
                main, _, sub = mime_type.partition("/")
                content.add_attachment(data, maintype=main, subtype=sub, filename=name)
        with self._lock:
            chosen: dict[str, str | Iterable[str] | None] = {
                "Delivered-To": self.address,
                "Received": "from mail.example.net (mail.example.net. [192.0.2.1]) by mx.google.com with ESMTPS id x1",
                "Return-Path": f"<{sender}>",
                "Authentication-Results": self.authentication_results(sender),
                "MIME-Version": "1.0", "From": f"Somebody <{sender}>", "To": self.address, "Subject": subject,
                "Date": formatdate(received_at), "Message-ID": f"<mail-{self._count + 1}@{sender.rpartition('@')[2]}>"}
            for name, value in (headers or {}).items():
                chosen = {key: old for key, old in chosen.items() if key.lower() != name.lower()} | {name: value}
            pairs = [(name, one) for name, value in chosen.items() if value is not None
                     for one in ([value] if isinstance(value, str) else value)]
            return self._add(pairs, content, labels, thread_id, received_at).id

    @staticmethod
    def authentication_results(sender: str) -> str:
        domain = sender.rpartition("@")[2]
        return (f'mx.google.com; dkim=pass header.i=@{domain} header.s=google header.b="abc/+123"; arc=pass (i=1); '
                f"spf=pass (google.com: domain of {sender} designates 192.0.2.1 as permitted sender) "
                f"smtp.mailfrom={sender}; dara=neutral header.i=@{domain}")

    def sent(self) -> list[FakeMail]:
        return [mail for mail in self.mails.values() if "SENT" in mail.labels]

    def set_labels(self, gmail_id: str, *labels: str) -> None:
        self.mails[gmail_id].labels = list(labels)

    def fail(self, path: str, *, status: int = 0, reason: str = "backendError", headers: Mapping[str, str] = {},
             drop: str = "", delay: float = 0, processed: bool = False, times: int | None = 1) -> None:
        """Spoil the next ``times`` calls whose path contains ``path``: with a ``status``, by closing the connection
        ``drop="before"`` or ``"after"`` the call was carried out, or with an answer that comes ``delay`` seconds after
        it was. With ``processed`` the call is also carried out before the ``status``."""
        with self._lock:
            self._failures.append(_Failure(path, status, reason, headers, drop, delay, processed, times))

    def heal(self) -> None:
        with self._lock:
            self._failures.clear()

    def expire_history(self) -> None:
        """From now on every cursor so far is too old."""
        self._history_id += 1
        self._oldest_history = self._history_id

    def expire_access(self) -> None:
        """Google answers 401 to every access token it gave out so far."""
        self.access_tokens.clear()

    def bodies_read(self) -> list[Call]:
        """Calls that got text or attachments of a mail."""
        return [call for call in self.calls if call.method == "GET" and (
            "/attachments/" in call.path or (re.match(r"/(messages|threads)/.", call.path)
                                             and call.format not in ("metadata", "minimal")))]

    def paths(self, method: str = "") -> list[str]:
        return [call.path for call in self.calls if method in ("", call.method)]

    # -- The mailbox --------------------------------------------------------

    def _add(self, headers, content, labels, thread_id, received_at=None) -> FakeMail:
        self._count += 1
        self._history_id += 7
        gmail_id = f"{0x19a000000000 + self._count:016x}"
        mail = FakeMail(gmail_id, thread_id or gmail_id, list(labels), headers, content,
                        time.time() if received_at is None else received_at, self._history_id)
        self.mails[gmail_id] = mail
        return mail

    def _send(self, body: dict) -> dict:
        raw = message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=policy.default)
        thread_id = body.get("threadId", "")
        thread = [mail for mail in self.mails.values() if mail.thread_id == thread_id]
        if thread_id and not thread:
            raise _Refused(404, "notFound")
        known = {mail.header("Message-ID") for mail in thread}
        if not known & set(f"{raw['In-Reply-To']} {raw['References']}".split()):
            thread_id = ""  # Gmail starts a new thread for a mail that does not refer to this one
        headers = [(name, str(value)) for name, value in raw.items()
                   if name.lower() != "message-id" and not name.lower().startswith("content-")]
        headers.append(("Message-ID", f"<CAreplaced{self._count + 1}@mail.example.net>"))
        mail = self._add(headers, raw, ["SENT"], thread_id)
        return {"id": mail.id, "threadId": mail.thread_id, "labelIds": mail.labels}

    def _resource(self, mail: FakeMail, query: Mapping[str, str], wanted: list[str]) -> dict:
        shape = query.get("format", "full")
        found = {"id": mail.id, "threadId": mail.thread_id, "labelIds": list(mail.labels),
                 "snippet": mail.text[:100], "historyId": str(mail.history_id), "sizeEstimate": 1000,
                 "internalDate": str(int(mail.received_at * 1000))}
        if shape == "minimal":
            return found
        payload = _payload(mail, mail.content, "")
        payload["headers"] = [{"name": name, "value": value} for name, value in mail.headers] + payload["headers"]
        if shape == "metadata":
            payload = {"mimeType": payload["mimeType"], "headers": payload["headers"]}
            if wanted:
                payload["headers"] = [h for h in payload["headers"] if h["name"].lower() in wanted]
        return found | {"payload": payload}

    def _page(self, items: list, query: Mapping[str, str]) -> tuple[list, dict]:
        start = int(query.get("pageToken", "0"))
        end = start + min(int(query.get("maxResults", "100")), self.page_size)
        return items[start:end], {"nextPageToken": str(end)} if end < len(items) else {}

    def _answer(self, call: Call, query: Mapping[str, list[str]], body: dict) -> dict:
        one = call.query
        if call.path == "/token":
            if (body.get("client_id"), body.get("client_secret")) != tuple(CLIENT.values()):
                raise _Refused(401, "invalid_client")
            refresh, scope = body.get("refresh_token", ""), {}
            if body.get("grant_type") == "authorization_code":
                proof = base64.urlsafe_b64encode(hashlib.sha256(body.get("code_verifier", "").encode()).digest())
                if self.codes.pop(body.get("code"), None) != proof.decode().rstrip("="):
                    raise _Refused(400, "invalid_grant")
                refresh = "refresh-1"
                scope = {"refresh_token": refresh, "scope": "https://www.googleapis.com/auth/gmail.send "
                                                            "https://www.googleapis.com/auth/gmail.readonly"}
            if refresh not in self.refresh_tokens:
                raise _Refused(400, "invalid_grant")
            self._count += 1
            token = f"{'pubsub-' * refresh.startswith('pubsub-')}access-{self._count}"
            self.access_tokens.add(token)
            answer = {"access_token": token, "expires_in": 3599, "token_type": "Bearer"} | scope
            if self.rotate_to:
                self.refresh_tokens = {self.rotate_to}
                answer["refresh_token"], self.rotate_to = self.rotate_to, ""
            return answer
        if call.path == "/profile":
            return {"emailAddress": self.address, "messagesTotal": len(self.mails), "historyId": str(self._history_id)}
        if call.path == "/watch":
            self.watches.append(body)
            self._history_id += 1
            return {"historyId": str(self._history_id), "expiration": str(int((time.time() + 7 * 86400) * 1000))}
        if call.path == "/history":
            start = int(one["startHistoryId"])
            if start < self._oldest_history:
                raise _Refused(404, "notFound")
            page, _, end = one.get("pageToken", "").partition("-")
            end = end or str(self._history_id)  # later pages show the same stretch, although the answer has a newer id
            mails, more = self._page([m for m in self.mails.values() if start < m.history_id <= int(end)
                                      and one.get("labelId", "INBOX") in m.labels], one | {"pageToken": page or "0"})
            if more:
                more["nextPageToken"] += f"-{end}"
            records = [{"id": str(m.history_id), "messagesAdded": [
                {"message": {"id": m.id, "threadId": m.thread_id, "labelIds": m.labels}}]} for m in mails]
            return {"historyId": str(self._history_id)} | ({"history": records} if records else {}) | more
        if call.path == "/messages":
            after = re.search(r"after:(\d+)", one.get("q", ""))
            mails, more = self._page([m for m in reversed(self.mails.values())
                                      if set(query.get("labelIds", [])) <= set(m.labels)
                                      and not ("/messages" in self.hidden and "SENT" in m.labels)
                                      and not {"SPAM", "TRASH"} & set(m.labels)
                                      and (not after or m.received_at > int(after[1]))], one)
            return ({"messages": [{"id": m.id, "threadId": m.thread_id} for m in mails]} if mails else {}) | more
        if call.path == "/messages/send" and call.method == "POST":
            return self._send(body)
        kind, _, rest = call.path.lstrip("/").partition("/")
        wanted = [name.lower() for name in query.get("metadataHeaders", [])]
        if kind == "threads":
            mails = [m for m in self.mails.values() if m.thread_id == rest
                     and not ("/threads" in self.hidden and "SENT" in m.labels)]
            if mails:
                return {"id": rest, "messages": [self._resource(m, one, wanted) for m in mails]}
        gmail_id, _, attachment_id = rest.partition("/attachments/")
        if kind == "messages" and gmail_id in self.mails:
            mail = self.mails[gmail_id]
            if not attachment_id:
                return self._resource(mail, one, wanted)
            if attachment_id in mail.attachments:
                data = mail.attachments[attachment_id]
                return {"size": len(data), "data": base64.urlsafe_b64encode(data).decode()}
        raise _Refused(404, "notFound")

    # -- HTTP ---------------------------------------------------------------

    @staticmethod
    @functools.cache
    def _tls() -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificates() / "server.pem")
        return context

    def _failure(self, path: str) -> _Failure | None:
        with self._lock:
            for failure in self._failures:
                if failure.path in path:
                    if failure.times is not None:
                        failure.times -= 1
                        if not failure.times:
                            self._failures.remove(failure)
                    return failure
        return None

    def _handler(self):
        gmail = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_CONNECT(self):
                host = self.path.partition(":")[0]
                if host not in HOSTS:
                    gmail.strangers.append(host)
                    return self.send_error(403)
                self.send_response(200)
                self.end_headers()
                self.connection = gmail._tls().wrap_socket(self.connection, server_side=True)
                self.rfile, self.wfile = self.connection.makefile("rb"), self.connection.makefile("wb", 0)
                self.close_connection = False

            def do_GET(self):
                self._handle({})

            def do_POST(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                form = "urlencoded" in self.headers.get("Content-Type", "")
                self._handle({key: values[0] for key, values in parse_qs(data.decode()).items()} if form
                             else json.loads(data or "{}"))

            def _handle(self, body):
                gmail.requests.append(f"{self.command} {self.path}\n{self.headers}{json.dumps(body)}")
                parts = urlsplit(self.path)
                query = parse_qs(parts.query)
                one = {key: values[0] for key, values in query.items()}
                path = unquote(parts.path.removeprefix(PREFIX))
                call = Call(self.command, path, one.get("format", ""), one)
                gmail.calls.append(call)
                failure = gmail._failure(path)  # first, because on_call may kill the caller and the test then heal()s
                gmail.on_call(call)
                headers = {}
                try:
                    if failure and failure.drop == "before":
                        return self._hang_up()
                    if failure and failure.status and not failure.processed:
                        raise _Refused(failure.status, failure.reason)
                    token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    if path.startswith("/v1/") and gmail.pubsub_public_key is not None:
                        import jwt
                        try:
                            claims = jwt.decode(token, gmail.pubsub_public_key, algorithms=["RS256"],
                                                audience="https://pubsub.googleapis.com/",
                                                issuer="bell@example.iam.gserviceaccount.com")
                            assert claims["sub"] == claims["iss"] and claims["exp"] - claims["iat"] == 3600
                            assert jwt.get_unverified_header(token)["kid"] == "test-key-id"
                        except (jwt.PyJWTError, AssertionError, KeyError):
                            raise _Refused(401, "authError")
                        token = "pubsub-verified"
                    elif path != "/token" and token not in gmail.access_tokens:
                        raise _Refused(401, "authError")
                    if path != "/token" and token.startswith("pubsub-") != path.startswith("/v1/"):
                        raise _Refused(403, "insufficientPermissions")
                    if path.startswith("/v1/"):
                        answer = gmail.pubsub.answer(self.command, path, body, self._gone)
                        if answer is None:
                            return self._hang_up()
                    else:
                        with gmail._lock:
                            answer = gmail._answer(call, query, body)
                    if failure and failure.status:
                        raise _Refused(failure.status, failure.reason)
                    status, answer = 200, _only(answer, one.get("fields", ""))
                except _Refused as exc:
                    status, headers = exc.status, failure.headers if failure else {}
                    answer = {"error": exc.reason} if path == "/token" else {"error": {
                        "code": status, "message": f"secret message for {gmail.address}",
                        "errors": [{"reason": exc.reason, "domain": "global"}]}}
                if failure and failure.drop == "after":
                    return self._hang_up()
                if failure:
                    time.sleep(failure.delay)
                self._reply(status, headers, json.dumps(answer).encode())

            def _gone(self):
                """Whether the caller hung up. Nobody sends a second request here before the first is answered."""
                poll = select.poll()
                poll.register(self.connection, select.POLLIN)
                return bool(poll.poll(0))

            def _hang_up(self):
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)

            def _reply(self, status, headers, data):
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:  # the caller did not wait
                    self.close_connection = True

        return Handler


def _payload(mail: FakeMail, part: EmailMessage, part_id: str) -> dict:
    """A MIME part the way Gmail shows it: text inline, everything with a file name as an attachment id."""
    found = {"partId": part_id, "mimeType": part.get_content_type(), "filename": part.get_filename() or "",
             "headers": [{"name": name, "value": str(value)} for name, value in part.items()
                         if name.lower().startswith("content-")]}
    if part.is_multipart():
        prefix = f"{part_id}." if part_id else ""
        return found | {"body": {"size": 0}, "parts": [
            _payload(mail, child, f"{prefix}{number}") for number, child in enumerate(part.iter_parts())]}
    data = part.get_payload(decode=True) or b""
    if part.get_filename():
        attachment_id = f"attachment-{mail.id}-{part_id or '0'}"
        mail.attachments[attachment_id] = data
        return found | {"body": {"size": len(data), "attachmentId": attachment_id}}
    return found | {"body": {"size": len(data), "data": base64.urlsafe_b64encode(data).decode()}}


def _only(answer: dict, fields: str) -> dict:
    """The part of Google's ``fields`` syntax that is used here: ``a,b/c`` and ``messages(a,b/c)``."""
    if nested := re.fullmatch(r"messages\((.*)\)", fields):
        return {"messages": [_only(message, nested[1]) for message in answer["messages"]]}
    found: dict = {}
    for name in filter(None, fields.split(",")):
        outer, _, inner = name.partition("/")
        if outer in answer:
            found[outer] = {inner: answer[outer][inner]} if inner else answer[outer]
    return found if fields else answer
