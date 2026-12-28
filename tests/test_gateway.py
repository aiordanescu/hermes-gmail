"""End to end: ``hermes gateway run`` as its own process, with the plugin dropped into a temporary HERMES_HOME. Only the
model endpoint, Gmail and Pub/Sub are local stand-ins; no Hermes code is patched. The plugin and Hermes ask for
Google's real host names over TLS. HTTPS_PROXY and a test CA bring them to the fake Google, whose stored grant has an
access token that has run out."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, build_opener

import pytest

from conftest import ROOT
from fake_gmail import CLIENT, FakeGmail, certificates
from fake_model import text_of
from fake_pubsub import FakePubSub, service_key
from gmail.config import FALLBACK_TEXT
from gmail.service_account import KEY
from harness import needs_hermes, wait_for
from sign_ins import store_grant

pytestmark = needs_hermes

ALICE, BOB, CAROL, DAVE = "alice@example.com", "bob@example.com", "carol@example.org", "dave@example.com"
PICTURE = b"\x89PNG\r\n\x1a\n" + bytes(60)
CLEAN_ROUTE = {"name": "gmail-clean", "platform": "gmail", "chat_id": "agent@example.com/clean", "bot_profile": "mail",
               "profile": "mail-clean"}
# The ways to run a clean profile that the README describes: the profile with the mailbox, the one that runs mail of
# senders without ignore_rules, and the routes.
LAYOUTS = {
    "a profile for the mailbox": ("mail", "mail", [CLEAN_ROUTE]),
    "ordinary mail in the default profile": ("mail-clean", "default", [{
        "name": "gmail", "platform": "gmail", "chat_id": "agent@example.com", "bot_profile": "mail-clean",
        "profile": "default"}])}
READY = "[gmail] Connected"
PUSH = {"watch_topic": "projects/example-project/topics/mail",
        "subscription": "projects/example-project/subscriptions/mail"}


def write_config(home, config):
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config.yaml"
    path.with_suffix(".new").write_text(json.dumps(config))  # JSON is YAML
    path.with_suffix(".new").replace(path)


class Gateway:
    def __init__(self, home, gmail, model, extra=None, config=None, env=None, clean=None, mailbox="default", routes=()):
        """``clean`` adds the profile ``mail-clean``; its items change that profile's config. ``mailbox`` names the
        profile that has the mailbox: ``extra``, ``config``, the client and the sign-in go there. ``routes`` are for the
        gateway, so for the config of the default profile."""
        # Not $HOME/.hermes: Hermes refuses to open that one when it notices it runs under a test.
        self.root, self.gmail = home / "hermes-home", gmail
        self.agent = {
            "model": {"provider": "custom", "base_url": model.url, "api_key": "none", "default": "cloud",
                      "context_length": 200_000},
            "providers": {"house": {"base_url": model.url, "context_length": 200_000}},
            "plugins": {"enabled": ["gmail-platform"]},
            "platform_toolsets": {"gmail": ["terminal", "memory", "skills", "vision", "no_mcp"]},
            "terminal": {"cwd": str(home)},
            "agent": {"api_max_retries": 1, "restart_drain_timeout": 3, "reasoning_overrides": {"local": "high"}}}
        self.homes = {name: self.root if name == "default" else self.root / "profiles" / name for name in dict.fromkeys(
            ["default", mailbox, *(["mail-clean"] if clean is not None else [])])}
        self.home, self.clean = self.homes[mailbox], self.homes.get("mail-clean")
        self.plugin = self.home / "plugins" / "gmail"
        self.config = {
            **self.agent,
            "fallback_providers": [{"provider": "custom", "model": "backup", "base_url": model.url, "api_key": "none"}],
            "platforms": {"gmail": {
                "enabled": True, "channel_overrides": {gmail.address: {"provider": "house", "model": "local"}},
                "extra": {"address": gmail.address, "allow_from": [ALICE, BOB], "poll_interval_seconds": 10,
                          "max_concurrency": 8,
                          "tools": {"allow": ["terminal", "vision_analyze"], "commands": ["echo tool-output-7"]},
                          **(extra or {})}}},
            **(config or {})}
        for name, path in self.homes.items():
            shutil.copytree(ROOT / "gmail", path / "plugins" / "gmail", ignore=shutil.ignore_patterns("__pycache__"))
            own = self.config if name == mailbox else {**self.agent, "model": {**self.agent["model"], "default": name}}
            if name == "mail-clean":
                own |= clean
            if name == "default" and len(self.homes) > 1:
                own.setdefault("gateway", {"multiplex_profiles": True, "profile_routes": list(routes)})
            write_config(path, own)
            (path / "SOUL.md").write_text(f"You are the {name}-SOUL.")
            (path / "memories").mkdir()
            (path / "memories" / "MEMORY.md").write_text(f"{name}-MEMORY")
        (self.home / ".env").write_text("".join(f"{name}={value}\n" for name, value in CLIENT.items()))
        store_grant(self.plugin, self.home)
        paths = [p for p in sys.path if p and not p.startswith(str(ROOT))]
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(home), "HERMES_HOME": str(self.root), "TMPDIR": str(home),
            "PYTHONPATH": os.pathsep.join([str(certificates()), *paths]), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            **{name: os.environ[name] for name in os.environ if name.upper().endswith("_PROXY")},
            **gmail.proxy_env(), **(env or {})}
        self.log_path = home / "gateway.log"
        self.process, self.socket_dirs = None, set()

    def edit_plugin(self, name, old, new):
        """Change one place in this gateway's own copy of the plugin."""
        text = (self.plugin / name).read_text()
        assert text.count(old) == 1
        (self.plugin / name).write_text(text.replace(old, new))

    def write_config(self):
        write_config(self.home, self.config)

    def start(self, ready=READY):
        before = self.log().count(ready)
        with self.log_path.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "hermes_cli.main", "gateway", "run", "-vv", "--force"],
                env=self.env, cwd=self.root.parent, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        wait_for(lambda: self.log().count(ready) > before or self.process.poll() is not None
                 or "No messaging platforms enabled" in self.log(), 90, "the gateway to start")
        assert self.log().count(ready) > before, self.log()[-4000:]
        pointer = self.root / "gateway.sock.path"  # Hermes puts its control socket in /tmp when the home's path is long
        if pointer.exists():
            self.socket_dirs.add(Path(pointer.read_text().strip()).parent)
        return self

    def stop(self, sig=signal.SIGTERM, timeout=60):
        if self.process and self.process.poll() is None:
            self.process.send_signal(sig)
            self.process.wait(timeout)

    def kill(self):
        self.stop(signal.SIGKILL)

    def hermes(self, *args):
        profile = [] if self.home == self.root else ["-p", self.home.name]
        done = subprocess.run([sys.executable, "-m", "hermes_cli.main", *profile, *args], env=self.env, cwd=self.root.parent,
                              capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout

    def log(self):
        return self.log_path.read_text(errors="replace") if self.log_path.exists() else ""

    def plugin_log(self):
        """What the plugin itself logs at INFO and above."""
        return "\n".join(line for line in self.log().splitlines() if "[gmail]" in line and " DEBUG " not in line)

    def rows(self):
        path = next(self.home.glob("plugin-data/*/gmail.db"))
        with contextlib.closing(sqlite3.connect(path)) as conn:
            return {row[0]: row[1:] for row in conn.execute("SELECT gmail_id, state, reason, runs, sends FROM messages")}

    def state(self, gmail_id):
        return self.rows().get(gmail_id, ("",))[0]


@pytest.fixture
def model():
    from fake_model import FakeModel
    fake = FakeModel()
    yield fake
    fake.close()


@pytest.fixture
def gmail():
    fake = FakeGmail()
    yield fake
    fake.close()


@pytest.fixture
def gateway(tmp_path_factory, gmail, model):
    """Factory: ``gateway(extra={...})`` starts one; all are stopped at the end."""
    started = []

    def make(*, start=True, ready=READY, **options):
        started.append(Gateway(tmp_path_factory.mktemp("gw"), gmail, model, **options))
        return started[-1].start(ready) if start else started[-1]

    yield make
    for one in started:
        try:
            one.stop(timeout=15)
        except subprocess.TimeoutExpired:
            one.kill()
        for path in one.socket_dirs:
            shutil.rmtree(path, ignore_errors=True)


def replies(gmail, gmail_id):
    """The replies to one mail, found by the header that names it."""
    wanted = gmail.mails[gmail_id].header("Message-ID")
    return [mail for mail in gmail.sent() if mail.header("In-Reply-To") == wanted]


def reply(gmail, gmail_id, timeout=60.0):
    return wait_for(lambda: replies(gmail, gmail_id), timeout, "the reply")[0]


def finished(gw, *gmail_ids, timeout=60.0):
    try:
        wait_for(lambda: {gw.state(one) for one in gmail_ids} == {"sent"}, timeout, "the outcomes")
    except AssertionError:
        raise AssertionError(f"{gw.rows()}\n{gw.plugin_log()[-4000:]}") from None


def only_reply(gmail, gmail_id):
    [mail] = replies(gmail, gmail_id)
    return mail


def requests_with(model, text):
    """The model requests of the turn whose mail contains the text."""
    return [body for body in model.requests if text in str(body["messages"])]


# -- One mail, one reply --------------------------------------------------------


def test_replies(gmail, model, gateway):
    gw = gateway(extra={"allowed_domains": ["example.org"]}, env={"GMAIL_ALLOW_ALL_USERS": "true"}, start=False)
    old = gmail.deliver(text="[[say too old]]")
    gw.start()
    report = gw.home / "report.txt"
    report.write_text("x")
    cases = {
        "greeting": (dict(text="Hi! [[say Hello, how can I help?]]"), "Hello, how can I help?"),
        "empty body": (dict(text="", subject="Just a subject"), "no command"),
        "empty subject": (dict(text="[[say fine]]", subject=""), "fine"),
        "html": (dict(text=None, html="<p>Please <b>[[say seen in HTML]]</b></p>"), "seen in HTML"),
        "others": (dict(text="[[say only you]]", headers={
            "Reply-To": "eve@example.net", "Cc": f"{BOB}, eve@example.net"}), "only you"),
        "domain": (dict(sender=CAROL, text="[[say hi Carol]]"), "hi Carol"),
        "thread one": (dict(text="[[slow 2 one]]"), "one"),
        "thread two": (dict(text="[[slow 2 two]]"), "two"),
        "table": (dict(text=r"[[say | Item | Price |\n|---|---|\n| Tea | 3 |]]"), "Tea"),
        "file": (dict(text=f"[[file {report}]]"), "report.txt"),
        "picture": (dict(text="[[say a cat]]", attachments=[("cat.png", "image/png", PICTURE)]), "a cat"),
        "tool": (dict(text="[[run echo tool-output-7]]"), '"output": "tool-output-7"')}
    mails = {name: gmail.deliver(**mail) for name, (mail, _) in cases.items()}
    finished(gw, *mails.values())
    for name, (mail, answer) in cases.items():
        got, asked = only_reply(gmail, mails[name]), gmail.mails[mails[name]]
        assert answer in got.text, name
        assert got.header("To") == mail.get("sender", ALICE) and got.header("Cc") is got.header("Bcc") is None
        assert got.thread_id == asked.thread_id and got.header("References") == asked.header("Message-ID")
        assert got.header("Subject") == f"Re: {mail.get('subject', 'Hello')}".strip()
    assert "<table" in only_reply(gmail, mails["table"]).content.get_body(("html",)).get_content()
    assert str(gw.home) not in only_reply(gmail, mails["file"]).text
    assert "image_url" in str(requests_with(model, "say a cat"))
    # One override for the mailbox sets the model of every sender, also of one who is admitted by the domain only.
    assert {(body["model"], body.get("reasoning_effort")) for body in model.requests} == {("local", "high")}
    assert replies(gmail, old) == [] and old not in gw.rows()
    assert not re.search(r"@example\.(com|org|net)|Hello|how can I help", gw.plugin_log())


def test_a_mail_cannot_pull_in_files(gmail, model, gateway):
    gw = gateway(start=False)
    (gw.home.parent / "notes.txt").write_text("TEXT-OF-THE-FILE")
    gw.start()
    mail = gmail.deliver(text="[[say read it]] @folder:.\n\n---------- Forwarded message ----------\nSee @file:notes.txt @diff")
    finished(gw, mail)
    [request] = requests_with(model, "say read it")
    assert "TEXT-OF-THE-FILE" not in str(request) and "gateway.log" not in str(request["messages"][-1])
    assert "notes.txt" in str(request["messages"][-1]) and only_reply(gmail, mail).text.strip() == "read it"


def test_which_pictures_the_agent_can_open(gmail, model, gateway):
    gw = gateway(start=False)
    private = gw.home.parent / "private.png"
    private.write_bytes(PICTURE + b"0")
    gw.start()
    own = gmail.deliver(text="[[see]]", attachments=[("cat.png", "image/png", PICTURE)])
    other = gmail.deliver(text=f"[[see {private}]]")
    finished(gw, own, other)
    assert "opens only the pictures of this mail" in only_reply(gmail, other).text
    answer = only_reply(gmail, own).text
    assert answer.startswith("Done: ") and "opens only" not in answer and "not found" not in answer, answer


def test_conversations(gmail, model, gateway):
    gw = gateway()
    first = gmail.deliver(text="[[slow 3 first]]")
    wait_for(lambda: "slow 3 first" in model.turns, what="the first turn")
    second = gmail.deliver(text="[[history second]]", thread_id=gmail.mails[first].thread_id)
    other = gmail.deliver(sender=BOB, text="[[history from bob]]", thread_id=gmail.mails[first].thread_id)
    finished(gw, first, second, other)
    assert only_reply(gmail, first).text.strip() == "first"
    assert only_reply(gmail, second).text.strip() == "slow 3 first | history second"  # one session, one after the other
    assert only_reply(gmail, other).text.strip() == "history from bob"  # the same thread, but a session of its own
    assert [only_reply(gmail, one).header("To") for one in (first, second, other)] == [ALICE, ALICE, BOB]


@pytest.mark.parametrize("layout", LAYOUTS)
def test_conversations_with_two_profiles(gmail, model, gateway, layout):
    """Every sender has a conversation of their own, a copy goes to the others, and every sign-in runs out once."""
    mailbox, ordinary, routes = LAYOUTS[layout]
    gw = gateway(clean={}, mailbox=mailbox, routes=routes, extra={
        "reply_to": "all", "senders": {BOB: {"ignore_rules": True}}})
    copied = {"To": f"{gmail.address}, {ALICE}, {BOB}"}
    first = gmail.deliver(text="[[history first]]", headers=copied)
    finished(gw, first)
    gmail.expire_access()
    renewed = gmail.paths().count("/token")
    thread = gmail.mails[first].thread_id
    second, other = [gmail.deliver(sender=sender, text=f"[[history {text}]]", thread_id=thread, headers=copied)
                     for sender, text in ((ALICE, "second"), (BOB, "from bob"))]
    finished(gw, second, other)
    gmail.expire_access()
    last = gmail.deliver(sender=BOB, text="[[history again]]", thread_id=thread)
    finished(gw, last)
    assert [only_reply(gmail, one).text.strip() for one in (first, second, other, last)] == [
        "history first", "history first | history second", "history from bob", "history from bob | history again"]
    assert [(only_reply(gmail, one).header("To"), only_reply(gmail, one).header("Cc")) for one in (first, second, other)
            ] == [(ALICE, BOB), (ALICE, BOB), (BOB, ALICE)]
    assert gmail.paths().count("/token") >= renewed + 2 and len(gmail.sent()) == 4 and "failed" not in gw.plugin_log()
    for text, profile in (("history second", ordinary), ("history from bob", "mail-clean")):
        assert all(f"{profile}-SOUL" in str(body["messages"]) for body in requests_with(model, text))


# -- Who is not answered --------------------------------------------------------


@pytest.mark.parametrize("lists, approved, stranger", [
    ({"allow_from": [ALICE]}, ALICE, CAROL),
    ({"allow_from": [], "allowed_domains": ["example.org"]}, CAROL, ALICE),
    ({"allow_from": [ALICE], "allowed_domains": ["example.org"]}, CAROL, BOB)], ids=["address", "domain", "both"])
def test_strangers_cost_nothing(gmail, model, gateway, lists, approved, stranger):
    gw = gateway(extra=lists, env={"GMAIL_ALLOW_ALL_USERS": "true"} if "allowed_domains" in lists else {})
    mails = [
        gmail.deliver(sender=stranger),
        gmail.deliver(sender="eve@example.net"),
        gmail.deliver(sender=BOB),  # the domain of a listed address, but not that address
        gmail.deliver(sender="carol@mail.example.org"),
        gmail.deliver(sender="carol@example.org.example.net"),
        gmail.deliver(sender="carol@badexample.org"),
        gmail.deliver(headers={"Authentication-Results": gmail.authentication_results("eve@example.net")}),
        gmail.deliver(sender=CAROL, headers={"Authentication-Results": "mx.google.com; dkim=fail; spf=fail"}),
        gmail.deliver(headers={"From": f"{ALICE}, eve@example.net"}),
        gmail.deliver(headers={"List-Id": "<news.example.com>", "Precedence": "list"}),
        gmail.deliver(headers={"Auto-Submitted": "auto-replied"})]
    wait_for(lambda: all(gw.state(one) == "ignored" for one in mails), what="the verdicts")
    assert gmail.bodies_read() == [] and gmail.sent() == [] and model.calls == 0
    assert "example" not in gw.plugin_log()
    mail = gmail.deliver(sender=approved, text="[[say welcome]]")
    finished(gw, mail)
    assert only_reply(gmail, mail).text.strip() == "welcome" and len(gmail.sent()) == 1


def test_a_sender_removed_during_the_turn_gets_no_reply(gmail, model, gateway):
    gw = gateway()
    mail = gmail.deliver(sender=BOB, text="[[slow 5 too late]]")
    wait_for(lambda: "slow 5 too late" in model.turns, what="the turn")
    gw.config["platforms"]["gmail"]["extra"]["allow_from"] = [ALICE]
    gw.write_config()
    wait_for(lambda: gw.state(mail) == "ignored", what="the verdict")
    assert gw.rows()[mail][1] == "not_listed"
    other = gmail.deliver(text="[[say still here]]")
    finished(gw, other)
    assert [one.header("To") for one in gmail.sent()] == [ALICE]


OWN = {"mailbox": "mail", "routes": [CLEAN_ROUTE], "extra": {"senders": {BOB: {"ignore_rules": True}}}}


@pytest.mark.parametrize("options, message", [
    (dict(extra={"allowed_domains": ["example.org"]}), "GMAIL_ALLOW_ALL_USERS=true"),
    (dict(extra={"allow_from": ["Alice@example.com"]}), "lower case"),
    (dict(env={"GMAIL_ALLOWED_USERS": BOB}), "GMAIL_ALLOWED_USERS"),
    (dict(extra={"allow_from": []}), "allow_from or allowed_domains must have an entry"),
    (dict(extra={"address": "other@example.com"}), "another mailbox"),
    (dict(env={"GATEWAY_PROXY_URL": "http://127.0.0.1:9"}), "proxy mode"),
    (dict(extra={"ignore_rules": True}), "gateway.profile_routes"),
    (dict(clean={}), "cannot renew a sign-in of the profile that started"),  # the mailbox is in the default profile
    (dict(clean={}, config={"gateway": {}}), "cannot renew a sign-in of the profile that started"),  # Hermes sets it by itself
    (dict(**OWN, clean={"plugins": {}}), "does not have the plugin"),
    (dict(**OWN, clean={"plugins": {"enabled": ["gmail-platform"], "isolation": "host"}}), "plugins.isolation"),
    (dict(OWN, routes=[{**CLEAN_ROUTE, "chat_id": None}], clean={}), "needs a clean profile"),
    (dict(OWN, routes=[CLEAN_ROUTE, {**CLEAN_ROUTE, "thread_id": "x"}], clean={}), "names a thread or guild")])
def test_a_setup_that_is_refused(gmail, model, gateway, options, message):
    gmail.deliver(text="[[say no]]")
    gw = gateway(ready="gmail failed to connect", **options)
    assert message in gw.plugin_log()
    code, output = gw.hermes("gmail", "check")
    if not {"env"} & set(options) and message != "lower case":
        assert code == 1 and message in output
    assert not list(gw.home.glob("plugin-data/*/gmail.db")) and gmail.bodies_read() == [] and model.calls == 0


# -- When there is no answer ----------------------------------------------------


def test_no_answer(gmail, model, gateway):
    gw = gateway(extra={"turn_timeout_minutes": 1, "tools": {
        "allow": ["terminal"], "commands": ["echo tool-output-7", "rm -rf build-output-7"]}})
    neutral = [gmail.deliver(text=text) for text in (
        "[[slow 100 too late]]", "[[fail]]", "[[empty]]", "[[say NO_REPLY]]")]
    refused = gmail.deliver(text="[[run curl https://example.net]]")
    approval = gmail.deliver(text="[[run rm -rf build-output-7]]")
    finished(gw, refused, approval)
    model.broken = {"local"}
    backup = gmail.deliver(text="[[say from the backup]]")
    finished(gw, backup)
    assert only_reply(gmail, backup).text.strip() == "from the backup"
    models = [body["model"] for body in requests_with(model, "say from the backup")]
    assert models[0] == "local" and models[-1] == "backup"
    model.broken = set()
    gw.hermes("pause")
    paused = gmail.deliver(text="[[say after the pause]]")
    wait_for(lambda: f"Hermes did not take mail {paused}" in gw.log(), what="Hermes to turn the mail away")
    gw.hermes("resume")
    finished(gw, paused, *neutral, timeout=120)
    assert only_reply(gmail, paused).text.strip() == "after the pause"
    assert {only_reply(gmail, one).text.strip() for one in neutral} == {FALLBACK_TEXT}
    assert "the terminal runs only" in only_reply(gmail, refused).text
    assert "nobody can approve" in only_reply(gmail, approval).text


def test_a_broken_tool_policy_refuses(gmail, model, gateway):
    gw = gateway(start=False)
    gw.edit_plugin("tool_policy.py", "    if tool_name in MEMORY_TOOLS:\n",
                   "    raise RuntimeError('boom')\n    if tool_name in MEMORY_TOOLS:\n")
    gw.start()
    mail = gmail.deliver(text="[[run echo tool-output-7]]")
    finished(gw, mail)
    assert "not available for email" in only_reply(gmail, mail).text
    # Nothing changes for a conversation that is not a mail.
    _, output = gw.hermes("chat", "-q", "[[run echo tool-output-7]]")
    assert '"output": "tool-output-7"' in output.replace("\n", "")


# -- Crash and restart ----------------------------------------------------------


@pytest.mark.parametrize("moment", ["before the turn", "during the turn", "reply stored", "send without an answer",
                                    "send never arrived", "sent, not noted"])
def test_a_crash(gmail, model, gateway, moment):
    gw = gateway(start=False)
    gw.edit_plugin("adapter.py", "RESEND_SECONDS = 90", "RESEND_SECONDS = 3")
    noted = "await asyncio.to_thread(self._store.sent, row.gmail_id, sent_id)"
    if moment == "sent, not noted":
        gw.edit_plugin("adapter.py", noted, "__import__('os')._exit(9)")
    gw.start()

    def kill_at(path, form=""):
        def look(call):
            if path in call.path and call.format == form:
                gmail.on_call = lambda call: None
                gw.kill()
        gmail.on_call = look

    during = moment == "during the turn"
    if moment == "before the turn":
        kill_at("/messages/", "full")
    elif moment == "reply stored":
        gmail.fail("/messages/send", status=429, times=None)
    elif moment == "send without an answer":
        gmail.fail("/messages/send", delay=5)
    elif moment == "send never arrived":
        gmail.fail("/messages/send", drop="before")
        kill_at("/messages/send")
    mail = gmail.deliver(text="[[slow 4 the answer]]" if during else "[[say the answer]]")
    if during:
        wait_for(lambda: model.turns, what="the turn")
        gw.kill()
    elif moment == "reply stored":
        wait_for(lambda: "/messages/send" in gmail.paths("POST"), what="the first send")
        wait_for(lambda: gw.state(mail) == "ready", what="the refusal")
        gw.kill()
    elif moment == "send without an answer":
        wait_for(gmail.sent, what="the send")
        gw.kill()
    gw.process.wait(60)
    assert gw.state(mail) == {"before the turn": "new", "during the turn": "running", "reply stored": "ready"}.get(moment, "sending")
    gmail.heal()
    if moment == "sent, not noted":
        gw.edit_plugin("adapter.py", "__import__('os')._exit(9)", noted)
    gw.start()
    finished(gw, mail)
    time.sleep(3)  # would Hermes answer once more by itself?
    assert only_reply(gmail, mail).text.strip() == "the answer"
    assert len(model.turns) == (2 if during else 1) and gw.rows()[mail][2:] == (2 if during else 1, {
        "send never arrived": 2}.get(moment, 1))


@pytest.mark.parametrize("ignore_rules", [False, True], ids=["ordinary mail", "in the clean profile"])
@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_crash_with_two_profiles(gmail, model, gateway, layout, ignore_rules):
    mailbox, ordinary, routes = LAYOUTS[layout]
    gw = gateway(clean={}, mailbox=mailbox, routes=routes, extra={"senders": {ALICE: {"ignore_rules": ignore_rules}}})
    mail = gmail.deliver(text="[[slow 4 the answer]]")
    wait_for(lambda: model.turns, what="the turn")
    gw.kill()
    assert gw.state(mail) == "running"
    gmail.expire_access()
    gw.start()
    finished(gw, mail)
    time.sleep(3)  # would Hermes answer once more by itself?
    assert only_reply(gmail, mail).text.strip() == "the answer" and len(gmail.sent()) == 1
    assert len(model.turns) == 2 and gw.rows()[mail][2:] == (2, 1)
    soul = f"{'mail-clean' if ignore_rules else ordinary}-SOUL"
    assert all(soul in str(body["messages"]) for body in model.requests)


def test_a_turn_cut_off_twice_ends_with_the_fallback(gmail, model, gateway):
    gw = gateway()
    mail = gmail.deliver(text="[[slow 30 never]]")
    for runs in (1, 2):
        wait_for(lambda: len(model.turns) == runs, what="the turn")
        gw.kill()
        gw.start()
    finished(gw, mail)
    assert only_reply(gmail, mail).text.strip() == FALLBACK_TEXT and len(model.turns) == 2


def test_a_clean_stop_during_a_turn(gmail, model, gateway):
    gw = gateway()
    mail = gmail.deliver(text="[[slow 12 the answer]]")
    wait_for(lambda: model.turns, what="the turn")
    waiting = gmail.deliver(text="[[say second]]", thread_id=gmail.mails[mail].thread_id)
    wait_for(lambda: gw.state(waiting) == "new", what="the second mail")
    gw.stop(timeout=25)
    assert gw.state(mail) == "running" and gmail.sent() == []
    gw.start()
    finished(gw, mail, waiting)
    time.sleep(3)
    assert only_reply(gmail, mail).text.strip() == "the answer" and only_reply(gmail, waiting).text.strip() == "second"
    assert model.turns == ["slow 12 the answer", "slow 12 the answer", "say second"]


# -- Push and commands ----------------------------------------------------------


def test_service_account_push_and_commands(gmail, model, gateway):
    bell = FakePubSub(gmail)
    key, gmail.pubsub_public_key = service_key()
    extra = {**PUSH, "poll_interval_seconds": 900, "pubsub_auth": "service_account",
             "pubsub_key_sha256": hashlib.sha256(key.encode()).hexdigest()}
    gw = gateway(start=False, mailbox="mail", extra=extra,
                 env={"TEST_PUBSUB_PORT": str(urlsplit(gmail.root).port), KEY: "host-key"})
    with (gw.home / ".env").open("a") as out:
        out.write(f"{KEY}='{key}'\n")
    try:
        gw.start()
        wait_for(lambda: bell.open or "Push does not work" in gw.plugin_log(), what="first pull")
        assert bell.open, gw.plugin_log()
        mail = gmail.deliver(text="[[say awake]]")
        ack = bell.publish()
        finished(gw, mail, timeout=20)
        assert ack in bell.acked and only_reply(gmail, mail).text.strip() == "awake"
        assert gw.hermes("gmail", "check")[0] == 0
        assert gw.hermes("gmail", "renew")[0] == 0
        assert len(gmail.watches) == 2
        assert all("pubsub-refresh" not in request for request in gmail.requests)
        assert "test-key-id" not in gw.log() and "Bearer ey" not in gw.log()
        bell.consume = False
        code, message = gw.hermes("gmail", "check")
        assert code == 1 and "no_consume" in message and "auth add" not in message
    finally:
        bell.drop()


def test_failed_service_account_still_polls(gmail, gateway):
    bell = FakePubSub(gmail)
    key, _ = service_key()
    other, _ = service_key()
    gw = gateway(start=False, extra={**PUSH, "pubsub_auth": "service_account",
                                     "pubsub_key_sha256": hashlib.sha256(key.encode()).hexdigest()},
                 env={KEY: other, "TEST_PUBSUB_PORT": str(urlsplit(gmail.root).port)})
    store_grant(gw.plugin, gw.home, "pubsub", "pubsub-refresh-1")
    gw.start()
    wait_for(lambda: "Push does not work" in gw.plugin_log())
    mail = gmail.deliver(text="[[say polled]]")
    finished(gw, mail)
    assert only_reply(gmail, mail).text.strip() == "polled"
    assert bell.pulls == 0 and not any(call.path.startswith("/v1/") for call in gmail.calls)
    for command in ("status", "check"):
        code, message = gw.hermes("gmail", command)
        assert code == 1 and KEY in message and "auth add" not in message
        assert "test-key-id" not in message and "PRIVATE KEY" not in message


def test_push_and_commands(gmail, model, gateway):
    bell = FakePubSub(gmail)
    try:
        gw = gateway(start=False, extra={"poll_interval_seconds": 900, **PUSH})
        gw.start()
        # Without the second sign-in mail still comes, and everything says what is missing.
        wait_for(lambda: "hermes auth add gmail-platform:pubsub" in gw.plugin_log(), what="the complaint")
        code, output = gw.hermes("gmail", "check")
        assert code == 1 and "No working sign-in for pubsub. Run: hermes auth add gmail-platform:pubsub" in output
        assert "for gmail" not in output and gw.hermes("gmail", "status")[0] == 1
        store_grant(gw.plugin, gw.home, "pubsub", "pubsub-refresh-1")
        wait_for(lambda: bell.open, 60, "the first pull")
        mail = gmail.deliver(text="[[say rung]]")
        for _ in range(3):
            bell.publish()
        finished(gw, mail, timeout=20)
        only_reply(gmail, mail)
        missed = gmail.deliver(text="[[say found]]")  # no notification
        assert gw.hermes("gmail", "check")[0] == 0
        assert gw.hermes("gmail", "renew")[0] == 0
        code, output = gw.hermes("gmail", "status", "--json")
        found = json.loads(output[output.index("{"):])
        assert code == 0 and (found["mailbox"], found["mails"]["sent"]) == (gmail.address, 1)
        assert found["last_push"] and found["watch_expires"] and missed not in gw.rows()
        assert gw.hermes("gmail", "resync", "--hours", "1")[0] == 0
        finished(gw, missed)
        assert only_reply(gmail, mail) and only_reply(gmail, missed).text.strip() == "found"
        assert [body["topicName"] for body in gmail.watches] == [bell.topic] * 2
        wait_for(lambda: bell.open, what="a pull that waits")
        began = time.monotonic()
        gw.stop(timeout=30)
        assert "gmail disconnected" in gw.log() and time.monotonic() - began < 15
        _, output = gw.hermes("gmail", "status", "--json")
        assert json.loads(output[output.index("{"):])["push_stream"] == "stopped"
    finally:
        bell.drop()


def test_hermes_loads_its_plugins_again(gmail, model, gateway):
    """Enabling another plugin reloads them all while the connection stays, and so does a pull that waits."""
    bell = FakePubSub(gmail)
    gw = gateway(start=False, extra={"poll_interval_seconds": 900, **PUSH})
    store_grant(gw.plugin, gw.home, "pubsub", "pubsub-refresh-1")
    other = gw.home / "plugins" / "other"
    other.mkdir()
    (other / "plugin.yaml").write_text("name: other\nversion: 1.0.0\ndescription: x\nrequires_hermes: '>=1.1.0'\n")
    (other / "__init__.py").write_text("from hermes_sdk import Plugin\nplugin = Plugin()\n")
    gw.start()
    wait_for(lambda: bell.open, what="the first pull")
    before = gmail.deliver(text="[[say before]]")
    bell.publish()
    finished(gw, before)
    wait_for(lambda: bell.open, what="the next pull")
    gw.config["plugins"]["enabled"].append("other")
    gw.write_config()
    ask = "from hermes_cli.plugins_activation import reload_running_gateway; print(reload_running_gateway())"
    done = subprocess.run([sys.executable, "-c", ask], env=gw.env, capture_output=True, text=True, timeout=60)
    assert "'reloaded': True" in done.stdout, done
    after = gmail.deliver(text="[[run echo tool-output-7]]")
    bell.publish()
    finished(gw, after)
    gmail.expire_access()  # so the new services have to renew both sign-ins
    wait_for(lambda: bell.open, what="a pull with the new services")
    renewed = gmail.deliver(text="[[say renewed]]")
    bell.publish()
    finished(gw, renewed)
    assert only_reply(gmail, renewed) and bell.most_open == 1
    bell.drop()
    assert '"output": "tool-output-7"' in only_reply(gmail, after).text and gw.log().count(READY) == 1
    assert "Re-wired plugin handlers" in gw.log()


# -- The sign-in -----------------------------------------------------------------


def test_a_command_does_not_see_the_client_secret(gmail, model, gateway):
    gw = gateway(start=False, extra={"tools": {"allow": ["terminal"], "commands": ["env"]}})
    with (gw.home / ".env").open("a") as out:
        out.write(f"{KEY}=test-private-value\n")
    gw.start()
    mail = gmail.deliver(text="[[run env]]")
    finished(gw, mail)
    # Check everything the model saw, even if Hermes shortens the reply.
    [result] = [json.loads(message["content"]) for body in model.requests
                for message in body["messages"] if message["role"] == "tool"]
    shown = result["output"]
    assert "truncation_note" not in result and "OUTPUT TRUNCATED" not in shown
    assert "PATH=" in shown and "GMAIL_OAUTH_CLIENT_ID" in shown
    assert KEY not in shown and "test-private-value" not in shown
    assert "GMAIL_OAUTH_CLIENT_SECRET" not in shown and CLIENT["GMAIL_OAUTH_CLIENT_SECRET"] not in shown


def test_the_official_sign_in(gmail, model, gateway):
    """`hermes auth add`, with this test as the browser. The gateway runs already and waits for it."""
    gw = gateway(start=False)
    (gw.home / "auth.json").unlink()
    gw.start(ready="hermes auth add gmail-platform:gmail")
    assert gmail.requests == []
    process = subprocess.Popen(
        [sys.executable, "-m", "hermes_cli.main", "auth", "add", "gmail-platform:gmail", "--no-browser"], env=gw.env,
        cwd=gw.home.parent, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        url = next(line.strip() for line in process.stdout if line.strip().startswith("https://accounts.google.com/"))
        asked = {name: value for name, [value] in parse_qs(urlsplit(url).query).items()}
        assert asked["client_id"] == CLIENT["GMAIL_OAUTH_CLIENT_ID"] and asked["access_type"] == "offline"
        assert set(asked["prompt"].split()) == {"consent", "select_account"}
        assert set(asked["scope"].split()) == {f"https://www.googleapis.com/auth/gmail.{one}" for one in ("readonly", "send")}
        gmail.codes["code-1"] = asked["code_challenge"]
        back = f"{asked['redirect_uri']}?{urlencode({'code': 'code-1', 'state': asked['state']})}"
        build_opener(ProxyHandler({})).open(back, timeout=10).read()
        output, _ = process.communicate(timeout=60)
    finally:
        process.kill()
    assert process.returncode == 0 and "Signed in to gmail" in output and "refresh-1" not in output
    wait_for(lambda: READY in gw.log(), 120, "the gateway to connect by itself")
    mail = gmail.deliver(text="[[say signed in]]")
    finished(gw, mail)
    assert only_reply(gmail, mail).text.strip() == "signed in"


def test_the_bug_of_hermes_that_launch_profile_py_is_about(gmail, model, gateway):
    """The day this fails with a newer Hermes, gmail/launch_profile.py can go. Without its look at the settings, as if the
    second profile came later: the mailbox connects, and the first renewal is refused."""
    bell = FakePubSub(gmail)
    try:
        gw = gateway(start=False, clean={}, extra=PUSH)
        gw.edit_plugin("launch_profile.py", "    return ADVICE if default and", "    return ADVICE if False and")
        store_grant(gw.plugin, gw.home, access_token="access-0", seconds=3000)
        store_grant(gw.plugin, gw.home, "pubsub", "pubsub-refresh-1")
        gmail.access_tokens.add("access-0")
        gw.start()
        wait_for(lambda: "Push does not work (wrong_profile)" in gw.plugin_log(), what="the refusal for push")
        code, output = gw.hermes("gmail", "status")
        assert code == 1 and "(wrong_profile)" in output and "needs another profile" in output and "auth add" not in output
        gmail.expire_access()
        mail = gmail.deliver()
        wait_for(lambda: "A Gmail call failed: Hermes up to 1.1.2 cannot renew" in gw.plugin_log(), what="the refusal")
        assert mail not in gw.rows() and gmail.paths().count("/token") == 0
    finally:
        bell.drop()


def test_a_sign_in_revoked_while_the_gateway_runs(gmail, model, gateway):
    gw = gateway()
    finished(gw, gmail.deliver(text="[[say before]]"))
    gmail.refresh_tokens.discard("refresh-1")
    gmail.expire_access()
    mail = gmail.deliver(text="[[say after]]")
    wait_for(lambda: "Run: hermes auth add gmail-platform:gmail" in gw.plugin_log(), what="the complaint")
    asked = len(gmail.calls)
    code, output = gw.hermes("gmail", "check")
    assert code == 1 and "Run: hermes auth add gmail-platform:gmail" in output and len(gmail.calls) == asked
    gmail.refresh_tokens.add("refresh-2")
    store_grant(gw.plugin, gw.home, refresh_token="refresh-2")
    finished(gw, mail, timeout=90)
    assert only_reply(gmail, mail).text.strip() == "after" and gw.log().count(READY) == 1
    assert not re.search("refresh-[12]|access-|client-secret", gw.log())


def move_data(old, new):
    """What README.md says about moving a mailbox to another profile."""
    (new / "plugin-data").mkdir(exist_ok=True)
    (old / "plugin-data" / "gmail-platform").rename(new / "plugin-data" / "gmail-platform")


@pytest.mark.parametrize("layout", [None, *LAYOUTS])
def test_a_store_of_version_1(gmail, model, gateway, layout):
    """What was answered stays answered, a stored reply goes out as it is, and reading goes on at the cursor. Also when
    the mailbox moves from the default profile to another one."""
    seen, old = gmail.deliver(text="[[say again]]"), gmail.deliver(text="[[say never]]")
    waiting, missed = gmail.deliver(text="[[say x]]"), gmail.deliver(text="[[say missed]]")
    mailbox, _, routes = LAYOUTS[layout] if layout else ("default", "", [])
    gw = gateway(start=False, mailbox=mailbox, routes=routes, **({"clean": {}} if layout else {}))
    folder = gw.root / "plugin-data" / "gmail-platform"
    raw = (f"From: {gmail.address}\r\nTo: {ALICE}\r\nSubject: Re: Hello\r\nIn-Reply-To: <mail-3@example.com>\r\n"
           "References: <mail-3@example.com>\r\nX-Hermes-Reply-Id: r-1\r\n\r\nwritten by 1.x").encode()
    now = int(time.time())
    folder.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(folder / "gmail.db")) as conn, conn:
        conn.executescript((Path(__file__).parent / "store-1.1.0.sql").read_text())
        rows = [(seen, seen, "<mail-1@example.com>", ALICE, "sent", "", 1, 1, "r-0", None, "x", now, now, now),
                (old, old, "", "", "ignored", "too_old", 0, 0, "", None, "", now, now, None),
                (waiting, waiting, "<mail-3@example.com>", ALICE, "ready", "", 1, 0, "r-1", raw, "", now, now, None)]
        conn.executemany(f"INSERT INTO messages VALUES ({', '.join('?' * 14)})", rows)
        conn.executemany("INSERT INTO meta VALUES (?, ?)", {
            "mailbox": gmail.address, "cursor": str(gmail.mails[waiting].history_id), "first_start": str(now - 9999),
            "last_sync": str(now - 60), "stream": "not_installed"}.items())
    if layout:
        move_data(gw.root, gw.home)
    gw.start()
    finished(gw, waiting, missed)
    assert only_reply(gmail, waiting).text.strip() == "written by 1.x"
    assert only_reply(gmail, missed).text.strip() == "missed" and model.turns == ["say missed"]
    assert replies(gmail, seen) == replies(gmail, old) == [] and gw.state(seen) == "sent" and gw.state(old) == "ignored"


def test_conversations_go_on_when_only_the_mailbox_moves(gmail, model, gateway):
    """From the default profile alone to the layout in which ordinary mail stays there. The default profile keeps its
    sessions, so only the settings, the sign-in and the data of the plugin move."""
    old = gateway()
    first = gmail.deliver(text="[[history first]]")
    finished(old, first)
    old.stop()
    meanwhile = gmail.deliver(text="[[history meanwhile]]", thread_id=gmail.mails[first].thread_id)
    mailbox, ordinary, routes = LAYOUTS["ordinary mail in the default profile"]
    gw = gateway(start=False, clean={}, mailbox=mailbox, routes=routes)
    for path in old.root.iterdir():
        if path.name == "sessions" or path.name.startswith("state.db"):
            (shutil.copytree if path.is_dir() else shutil.copy)(path, gw.root / path.name, **(
                {"dirs_exist_ok": True} if path.is_dir() else {}))
    move_data(old.root, gw.home)
    gw.start()
    finished(gw, first, meanwhile)
    assert only_reply(gmail, meanwhile).text.strip() == "history first | history meanwhile"
    assert only_reply(gmail, first) and len(gmail.sent()) == 2


# Put before everything else in the Hermes under test. It writes down every planted file that is opened or run, whoever
# does it, and every planted variable that this plugin or Hermes's sign-in code looks at.
WATCHER = """
import os, sys
_PLANTED, _LOG = os.environ.pop("PLANTED").split("|"), os.environ.pop("PLANTED_LOG")
_NAMES = frozenset(os.environ.pop("PLANTED_NAMES").split("|"))
_OURS = ("/plugins/gmail/", "/plugin_oauth.py", "/plugin_provider_requests.py", "/auth_oauth_pkce_plugin.py", "/httpx/")

def _note(what):
    descriptor = os.open(_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(descriptor, (what + "\\n").encode())
    os.close(descriptor)

def _programs(args):
    # every word of a command, also of one for a shell
    words = args[1] if len(args) > 1 and isinstance(args[1], (list, tuple)) else args[1:2]
    return [part for word in words if isinstance(word, (str, bytes, os.PathLike)) for part in os.fsdecode(word).split()]

def _watch(event, args):
    if event in ("open", "os.listdir", "os.scandir", "subprocess.Popen", "os.exec", "os.posix_spawn", "sqlite3.connect"):
        text = os.fsdecode(args[0]) if isinstance(args[0], (str, bytes, os.PathLike)) else ""
        if event == "sqlite3.connect":  # also as an address: file:...?mode=ro
            text = text.removeprefix("file:")
        # A program without a folder is looked up in PATH, by the child itself.
        named = [text] if event not in ("subprocess.Popen", "os.exec", "os.posix_spawn") else [text, *_programs(args)]
        if any(name.startswith(one) or name == os.path.basename(one) and "/bin/" in one
               for one in _PLANTED for name in named if name):
            _note(f"{event} {text}")
sys.addaudithook(_watch)

_get = type(os.environ).__getitem__
def _look(self, name):
    if name in _NAMES:
        frame = sys._getframe(1)
        while frame:
            if any(one in frame.f_code.co_filename for one in _OURS):
                _note(f"variable {name}")
                break
            frame = frame.f_back
    return _get(self, name)
type(os.environ).__getitem__ = _look
"""


class Trap:
    """A server on 127.0.0.1 that nobody may call."""

    def __init__(self):
        self.callers = 0
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self._socket.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        with contextlib.suppress(OSError):
            while True:
                self._socket.accept()[0].close()
                self.callers += 1

    def close(self):
        self._socket.close()


@pytest.mark.parametrize("signed_in", [True, False, "service_account"])
def test_nothing_that_lies_around_on_the_host_is_used(gmail, model, gateway, tmp_path, signed_in):
    """Logins, keys and endpoints of other tools, all of which would work here if somebody sent them."""
    bell, trap = FakePubSub(gmail), Trap()
    gmail.access_tokens |= {"planted-access", "pubsub-planted-access"}
    gmail.refresh_tokens |= {"planted-refresh", "pubsub-planted-refresh"}
    gw = gateway(start=False, extra={"poll_interval_seconds": 10, **PUSH})
    if signed_in == "service_account":
        secret, gmail.pubsub_public_key = service_key()
        gw.config["platforms"]["gmail"]["extra"].update(
            pubsub_auth="service_account", pubsub_key_sha256=hashlib.sha256(secret.encode()).hexdigest())
        gw.write_config()
        with (gw.home / ".env").open("a") as out:
            out.write(f"{KEY}='{secret}'\n")
        gw.env["TEST_PUBSUB_PORT"] = str(urlsplit(gmail.root).port)
    user = json.dumps({
        "type": "authorized_user", "token": "planted-access", "access_token": "planted-access",
        "refresh_token": "planted-refresh", "client_id": "planted-client", "client_secret": "planted-secret",
        "token_uri": f"http://{trap.address}/token", "expiry": "2099-01-01T00:00:00Z"})
    client = json.dumps({"installed": {"client_id": "planted-client", "client_secret": "planted-secret"}})
    netrc = "".join(f"machine {host} login planted-login password planted-password\n" for host in (
        "gmail.googleapis.com", "pubsub.googleapis.com", "oauth2.googleapis.com"))
    home, tools = gw.home.parent, tmp_path / "bin"
    files = {
        home / ".netrc": netrc, home / "_netrc": netrc,
        home / ".config/gcloud/application_default_credentials.json": user,
        home / ".config/gcloud/configurations/config_default": "[core]\naccount = planted@example.net\n",
        home / ".config/gcloud/active_config": "default", home / ".config/gcloud/credentials.db": "planted",
        home / ".config/gcloud/access_tokens.db": "planted",
        home / ".gmail-mcp/credentials.json": user, home / ".gmail-mcp/gcp-oauth.keys.json": client,
        home / ".credentials/token.json": user, home / "token.json": user, home / "credentials.json": client,
        gw.home / "google_token.json": user, gw.home / "google_client_secret.json": client,
        gw.plugin / "token.json": user, tmp_path / "planted/key.json": user, tmp_path / "planted/client.json": client,
        **{tools / name: "#!/bin/sh\necho pubsub-planted-access\n" for name in ("gcloud", "gws", "gog")}}
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o700 if path.parent == tools else 0o600)
    key, clients = str(tmp_path / "planted/key.json"), str(tmp_path / "planted/client.json")
    variables = {
        "GOOGLE_APPLICATION_CREDENTIALS": key, "GOOGLE_API_KEY": "planted-key", "GOOGLE_OAUTH_ACCESS_TOKEN": "planted-access",
        "GOOGLE_CLOUD_PROJECT": "planted-project", "GCLOUD_PROJECT": "planted-project",
        "GOOGLE_CLOUD_QUOTA_PROJECT": "planted-project", "GOOGLE_CLIENT_ID": "planted-client",
        "GOOGLE_CLIENT_SECRET": "planted-secret", "GOOGLE_OAUTH_CLIENT_ID": "planted-client",
        "GOOGLE_OAUTH_CLIENT_SECRET": "planted-secret", "GOOGLE_CLIENT_SECRET_FILE": clients, "GMAIL_TOKEN_FILE": key,
        "GMAIL_CREDENTIALS_PATH": key, "GMAIL_OAUTH_PATH": clients, "GMAIL_CLIENT_ID": "planted-client",
        "GMAIL_CLIENT_SECRET": "planted-secret", "GMAIL_REFRESH_TOKEN": "planted-refresh",
        "CLOUDSDK_CONFIG": str(home / ".config/gcloud"), "CLOUDSDK_AUTH_ACCESS_TOKEN": "pubsub-planted-access",
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": key, "CLOUDSDK_CORE_ACCOUNT": "planted@example.net",
        "CLOUDSDK_CORE_PROJECT": "planted-project", "CLOUDSDK_API_ENDPOINT_OVERRIDES_PUBSUB": f"http://{trap.address}/",
        "PUBSUB_EMULATOR_HOST": trap.address, "PUBSUB_PROJECT_ID": "planted-project", "NETRC": str(home / ".netrc"),
        "GCE_METADATA_HOST": trap.address, "GCE_METADATA_ROOT": trap.address, "GCE_METADATA_IP": trap.address,
        "GOOGLE_API_USE_CLIENT_CERTIFICATE": "true"}
    watcher, log = tmp_path / "watcher", tmp_path / "used.txt"
    watcher.mkdir()
    (watcher / "sitecustomize.py").write_text((certificates() / "sitecustomize.py").read_text().replace(
        "__file__", repr(str(certificates() / "ca.pem"))) + WATCHER)
    gw.env |= variables | {
        "PATH": f"{tools}{os.pathsep}{gw.env['PATH']}", "PLANTED": "|".join(map(str, files)), "PLANTED_LOG": str(log),
        "PLANTED_NAMES": "|".join(variables), "PYTHONPATH": f"{watcher}{os.pathsep}{gw.env['PYTHONPATH']}"}
    try:
        # The watcher itself works.
        database = str(home / ".config/gcloud/credentials.db")
        for code, found in {
                f"open({key!r}).read()": f"open {key}",
                "import subprocess; subprocess.run(['gcloud', 'auth'])": "subprocess.Popen gcloud",
                "import subprocess; subprocess.run('echo; gcloud auth', shell=True)": "subprocess.Popen /bin/sh",
                "import os; os.execvp('gcloud', ['gcloud'])": f"os.exec {tools}/gcloud",
                f"import sqlite3; sqlite3.connect({database!r})": f"sqlite3.connect {database}",
                f"import sqlite3; sqlite3.connect('file:{database}?mode=ro', uri=True)": f"sqlite3.connect {database}?mode=ro",
        }.items():
            subprocess.run([sys.executable, "-c", code], env=gw.env, check=True, timeout=30, stdout=subprocess.DEVNULL)
            assert log.read_text().splitlines()[0] == found
            log.unlink()
        if signed_in:
            if signed_in is True:
                store_grant(gw.plugin, gw.home, "pubsub", "pubsub-refresh-1")
            gw.start()
            wait_for(lambda: bell.open, what="the pull")
            mail = gmail.deliver(text="[[say mine]]")
            bell.publish()
            finished(gw, mail)
            assert only_reply(gmail, mail).text.strip() == "mine"
            assert gw.hermes("gmail", "check") == (0, "Everything that was checked works.\n")
            assert gw.hermes("gmail", "renew")[0] == 0
        else:
            (gw.home / "auth.json").unlink()
            (gw.home / ".env").unlink()
            mail = gmail.deliver(text="[[say no]]")
            gw.start(ready="hermes auth add gmail-platform:gmail")
            code, output = gw.hermes("gmail", "check")
            assert code == 1
            for words in ("GMAIL_OAUTH_CLIENT_ID is not set", "GMAIL_OAUTH_CLIENT_SECRET is not set",
                          "Run: hermes auth add gmail-platform:gmail", "Run: hermes auth add gmail-platform:pubsub"):
                assert words in output
            code, _ = gw.hermes("gmail", "renew")
            assert code == 1 and gmail.requests == [] and gmail.sent() == [] and model.calls == 0
        gw.stop()
        assert not log.exists(), log.read_text()
        assert trap.callers == 0 and not [one for one in gmail.requests if "planted" in one.lower()]
        assert "planted" not in gw.plugin_log()
    finally:
        trap.close()
        bell.drop()


# -- Per sender: context, memory, tools -----------------------------------------


def test_skill_edits_by_mail(gmail, gateway):
    gw = gateway(start=False, extra={"senders": {BOB: {"tools": {"allow": ["skill_manage"]}}}})
    del gw.config["platforms"]["gmail"]["extra"]["tools"]
    gw.write_config()
    gw.start()
    for sender, name in ((ALICE, "by-default"), (BOB, "by-request")):
        mail = gmail.deliver(sender=sender, text=f"[[skill {name}]]")
        finished(gw, mail)
        answer = only_reply(gmail, mail).text
        files = list((gw.home / "skills").rglob(f"{name}/SKILL.md"))
        if sender == ALICE:
            assert "skill_manage is not allowed" in answer and not files, answer
        else:
            assert '"success": true' in answer and len(files) == 1, answer


@pytest.mark.parametrize("layout", LAYOUTS)
def test_two_profiles(gmail, model, gateway, layout):
    """alice has neither switch, bob both, carol only ``ignore_rules`` and dave only ``no_memory_writes``."""
    from gmail.adapter import _session_thread
    look_back = {"memory": {"nudge_interval": 1}, "skills": {"creation_nudge_interval": 1}}
    # Routes by thread are refused at connect. Without that refusal, as if they came later, they take one mail of alice
    # and one of bob to the wrong profile.
    mailbox, ordinary, routes = LAYOUTS[layout]
    stray = [{"platform": "gmail", "thread_id": _session_thread(sender, "astray"), "profile": profile,
              "bot_profile": mailbox} for sender, profile in ((ALICE, "mail-clean"), (BOB, ordinary))]
    gw = gateway(start=False, clean=look_back, mailbox=mailbox, routes=[*routes, *stray], extra={
        "allow_from": [ALICE, BOB, DAVE], "allowed_domains": ["example.org"], "senders": {
            BOB: {"ignore_rules": True, "no_memory_writes": True,
                  "tools": {"allow": ["terminal", "memory", "skill_manage", "vision_analyze"], "commands": ["echo only-for-bob"]}},
            "@example.org": {"ignore_rules": True, "tools": {
                "allow": ["terminal", "skill_manage"], "commands": ["echo tool-output-7"]}},
            DAVE: {"no_memory_writes": True}}},
        config=look_back)
    with (gw.home / ".env").open("a") as file:
        file.write("GMAIL_ALLOW_ALL_USERS=true\n")
    if ordinary != mailbox:
        config = json.loads((gw.homes[ordinary] / "config.yaml").read_text())
        write_config(gw.homes[ordinary], config | look_back)
    gw.edit_plugin(
        "routes.py", 'raise ConfigError("a gateway.profile_routes entry for gmail names a thread or guild")', "continue")
    gw.start()
    senders = {"alice": ALICE, "bob": BOB, "carol": CAROL, "dave": DAVE}
    texts = {name: f"[[remember note from {name}]]" for name in senders}
    mails = {name: gmail.deliver(sender=sender, text=texts[name]) for name, sender in senders.items()}
    finished(gw, *mails.values())

    def author(messages):
        [name] = [name for name, text in texts.items() if text in text_of(messages[1])]
        return name

    # Count each mail once, but check every review, including retries.
    wait_for(lambda: {author(messages) for messages, _ in model.reviews} == senders.keys(), what="the reviews")
    peer = {"alice": "dave", "dave": "alice", "bob": "carol", "carol": "bob"}
    reviews = {}
    for messages, results in model.reviews:
        name = author(messages)
        reviews[name] = results
        # Profile memory can appear in the system prompt or, since 1.1.2, as a change on the user message.
        user = messages[1].copy()
        assert user["role"] == "user"
        user["content"] = re.sub(r'(?m)^(\[System: Saved memory changed .*\]\n(?:Added to memory: .*\n)*)'
                                 rf'Added to memory: "note from {peer[name]}"$', r"\1", text_of(user))
        conversation = str([user, *messages[2:]])
        for other in senders.keys() - {name}:
            assert f"note from {other}" not in conversation, conversation

    memory, clean_memory = [(home / "memories" / "MEMORY.md").read_text() for home in (gw.homes[ordinary], gw.clean)]
    skill, clean_skill = [bool(list((home / "skills").rglob("from-the-review"))) for home in (gw.homes[ordinary], gw.clean)]
    assert [name for name in senders if f"note from {name}" in memory] == ["alice"]
    assert [name for name in senders if f"note from {name}" in clean_memory] == ["carol"]
    assert not skill and clean_skill and "noted by the review" in memory and "noted by the review" in clean_memory
    for name in senders:
        answer = only_reply(gmail, mails[name]).text
        results = reviews[name]
        if name == "alice":
            assert '"success": true' in answer and len(results) == 2
            assert '"success": true' in results[0] and '"success": true' not in results[1], results
        elif name == "carol":
            assert '"success": true' in answer and all('"success": true' in result for result in results), (answer, results)
        else:
            assert "Memory writes and skill edits are not allowed" in answer, answer
            assert not any('"success": true' in result for result in results), results
        # What the model saw of the agent it runs in, and which model that was
        asked = [body for body in model.requests if texts[name] in str(body["messages"][1:])]
        bodies = [str(body["messages"]) for body in asked]
        here, there = ("mail-clean", ordinary) if name in ("bob", "carol") else (ordinary, "mail-clean")
        assert {body["model"] for body in asked} == {
            here if here != mailbox else "local" if here == ordinary else "cloud"}
        assert bodies and all(f"{here}-SOUL" in body and f"{here}-MEMORY" in body for body in bodies)
        assert not any(f"{there}-SOUL" in body or f"{there}-MEMORY" in body for body in bodies)

    for name, home in (("bob", gw.clean), ("dave", gw.homes[ordinary])):  # Hermes itself keeps every conversation
        with contextlib.closing(sqlite3.connect(home / "state.db")) as conn:
            assert conn.execute("SELECT count(*) FROM messages WHERE content LIKE ?", (f"%note from {name}%",)).fetchone()[0]

    strays = [gmail.deliver(sender=sender, text="[[say astray]]", thread_id="astray") for sender in (ALICE, BOB)]
    finished(gw, *strays)
    assert {only_reply(gmail, one).text.strip() for one in strays} == {FALLBACK_TEXT} and not requests_with(model, "astray")

    run = {name: gmail.deliver(sender=senders[sender], text=f"[[run {command}]]") for name, sender, command in (
        ("own", "bob", "echo only-for-bob"), ("general", "bob", "echo tool-output-7"),
        ("clean", "carol", "echo tool-output-7"), ("alien", "alice", "echo only-for-bob"))}
    picture = gmail.deliver(sender=BOB, text="[[say a cat]]", attachments=[("cat.png", "image/png", PICTURE)])
    finished(gw, *run.values(), picture)
    assert "image_url" in str(requests_with(model, "say a cat"))
    answers = {name: only_reply(gmail, mail).text for name, mail in run.items()}
    assert '"output": "only-for-bob"' in answers["own"] and '"output": "tool-output-7"' in answers["clean"]
    assert "terminal runs only" in answers["general"] and "terminal runs only" in answers["alien"]
    assert len(gmail.sent()) == 11


@pytest.mark.parametrize("layout", LAYOUTS)
def test_scripts_use_the_home_of_the_turn(gmail, gateway, layout):
    mailbox, ordinary, routes = LAYOUTS[layout]
    script = "$HERMES_HOME/scripts/hello.py"
    gw = gateway(start=False, clean={}, mailbox=mailbox, routes=routes, extra={
        "senders": {BOB: {"ignore_rules": True}}, "tools": {"allow": ["terminal"], "scripts": [{"path": script}]}})
    # The terminal's python3 may be a different version. Don't give it this interpreter's standard library.
    gw.env["PYTHONPATH"] = os.pathsep.join(p for p in gw.env["PYTHONPATH"].split(os.pathsep)
                                         if not p.startswith(sys.base_prefix + os.sep))
    for profile, home in gw.homes.items():
        (home / "scripts").mkdir(exist_ok=True)
        (home / "scripts" / "hello.py").write_text(f"print('hello from {profile}')")
    gw.start()
    alice, bob = [gmail.deliver(sender=sender, text=f"[[run python3 {script}]]") for sender in (ALICE, BOB)]
    finished(gw, alice, bob)
    assert f"hello from {ordinary}" in only_reply(gmail, alice).text
    assert "hello from mail-clean" in only_reply(gmail, bob).text


def test_an_older_plugin_version_in_the_profile_that_answers(gmail, gateway):
    mailbox, ordinary, routes = LAYOUTS["ordinary mail in the default profile"]
    gw = gateway(start=False, clean={}, mailbox=mailbox, routes=routes)
    manifest = gw.homes[ordinary] / "plugins/gmail/plugin.yaml"
    manifest.write_text(re.sub(r"(?m)^version: .*", "version: 1.1.0", manifest.read_text()))
    gw.start()
    mail = gmail.deliver(text="[[say still answering]]")
    finished(gw, mail)
    assert only_reply(gmail, mail).text.strip() == "still answering"


def test_clean_mail_has_its_own_model_override(gmail, model, gateway):
    mailbox, _, routes = LAYOUTS["ordinary mail in the default profile"]
    gw = gateway(start=False, clean={}, mailbox=mailbox, routes=routes, extra={"senders": {BOB: {"ignore_rules": True}}})
    overrides = gw.config["platforms"]["gmail"]["channel_overrides"]
    overrides[gmail.address + "/clean"] = overrides[gmail.address]
    gw.write_config()
    gw.start()
    mail = gmail.deliver(sender=BOB, text="[[say clean mail]]")
    finished(gw, mail)
    assert {body["model"] for body in requests_with(model, "say clean mail")} == {"local"}


def test_routes_stay_until_restart(gmail, gateway):
    mailbox, _, routes = LAYOUTS["ordinary mail in the default profile"]
    gw = gateway(clean={}, mailbox=mailbox, routes=routes)
    config = json.loads((gw.root / "config.yaml").read_text())
    config["gateway"]["profile_routes"] = []
    write_config(gw.root, config)
    mail = gmail.deliver(text="[[say still here]]")
    finished(gw, mail)
    assert only_reply(gmail, mail).text.strip() == "still here"


def test_top_level_routes_win(gmail, gateway):
    mailbox, _, routes = LAYOUTS["ordinary mail in the default profile"]
    gw = gateway(start=False, clean={}, mailbox=mailbox)
    config = json.loads((gw.root / "config.yaml").read_text())
    config["profile_routes"] = routes
    write_config(gw.root, config)
    gw.start()
    mail = gmail.deliver(text="[[say routed]]")
    finished(gw, mail)
    assert only_reply(gmail, mail).text.strip() == "routed"
