"""End to end: ``hermes gateway run`` as its own process, with the plugin dropped into a temporary HERMES_HOME. Only the
model endpoint, Gmail and Pub/Sub are local stand-ins; no Hermes code is patched."""

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import ROOT
from fake_gmail import FakeGmail
from gmail.config import FALLBACK_TEXT
from harness import needs_hermes, wait_for

pytestmark = needs_hermes

ALICE, BOB, CAROL, DAVE = "alice@example.com", "bob@example.com", "carol@example.org", "dave@example.com"
PICTURE = b"\x89PNG\r\n\x1a\n" + bytes(60)
CLEAN_ROUTE = {"name": "gmail-clean", "platform": "gmail", "chat_id": "agent@example.com/clean", "profile": "mail-clean"}
READY = "[gmail] Connected"


class Gateway:
    def __init__(self, home, gmail, model, extra=None, config=None, env=None, clean=None):
        """``clean`` adds the profile ``mail-clean`` and its route; its items change that profile's config."""
        # Not $HOME/.hermes: Hermes refuses to open that one when it notices it runs under a test.
        self.home, self.gmail, self.clean = home / "hermes-home", gmail, None
        self.home.mkdir(parents=True)
        self.plugin = self.home / "plugins" / "gmail"
        shutil.copytree(ROOT / "gmail", self.plugin, ignore=shutil.ignore_patterns("__pycache__"))
        self.edit_plugin("gmail_api.py", '"https://gmail.googleapis.com/gmail/v1/users/me"', f'"{gmail.url}"')
        gmail.write_token(self.home / "google_token.json")
        agent = {
            "model": {"provider": "custom", "base_url": model.url, "api_key": "none", "default": "cloud",
                      "context_length": 200_000},
            "providers": {"house": {"base_url": model.url, "context_length": 200_000}},
            "plugins": {"enabled": ["gmail-platform"]},
            "platform_toolsets": {"gmail": ["terminal", "memory", "skills", "no_mcp"]},
            "terminal": {"cwd": str(home)},
            "agent": {"api_max_retries": 1, "restart_drain_timeout": 3, "reasoning_overrides": {"local": "high"}}}
        self.config = {
            **agent,
            "fallback_providers": [{"provider": "custom", "model": "backup", "base_url": model.url, "api_key": "none"}],
            "platforms": {"gmail": {
                "enabled": True, "channel_overrides": {gmail.address: {"provider": "house", "model": "local"}},
                "extra": {"address": gmail.address, "allow_from": [ALICE, BOB], "poll_interval_seconds": 10,
                          "max_concurrency": 8,
                          "tools": {"allow": ["terminal", "vision_analyze"], "commands": ["echo tool-output-7"]},
                          **(extra or {})}}},
            **(config or {})}
        if clean is not None:
            self.clean = self.home / "profiles" / "mail-clean"
            shutil.copytree(self.plugin, self.clean / "plugins" / "gmail")
            (self.clean / "config.yaml").write_text(json.dumps(
                {**agent, "model": {**agent["model"], "default": "clean"}, **clean}))
            self.config.setdefault("gateway", {"multiplex_profiles": True, "profile_routes": [CLEAN_ROUTE]})
        for path, name in ((self.home, "DEFAULT"), (self.clean, "CLEAN")):
            if path:
                (path / "SOUL.md").write_text(f"You are the {name}-SOUL.")
                (path / "memories").mkdir()
                (path / "memories" / "MEMORY.md").write_text(f"{name}-MEMORY")
        self.write_config()
        paths = [p for p in sys.path if p and not p.startswith(str(ROOT))]
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(home), "HERMES_HOME": str(self.home), "TMPDIR": str(home),
            "PYTHONPATH": os.pathsep.join(paths), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            **{name: os.environ[name] for name in os.environ if name.upper().endswith("_PROXY")}, **(env or {})}
        self.log_path = home / "gateway.log"
        self.process, self.socket_dirs = None, set()

    def edit_plugin(self, name, old, new):
        """Change one place in this gateway's own copy of the plugin."""
        text = (self.plugin / name).read_text()
        assert text.count(old) == 1
        (self.plugin / name).write_text(text.replace(old, new))

    def write_config(self):
        path = self.home / "config.yaml"
        path.with_suffix(".new").write_text(json.dumps(self.config))  # JSON is YAML
        path.with_suffix(".new").replace(path)

    def start(self, ready=READY):
        before = self.log().count(ready)
        with self.log_path.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "hermes_cli.main", "gateway", "run", "-vv", "--force"],
                env=self.env, cwd=self.home.parent, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        wait_for(lambda: self.log().count(ready) > before or self.process.poll() is not None
                 or "No messaging platforms enabled" in self.log(), 90, "the gateway to start")
        assert self.log().count(ready) > before, self.log()[-4000:]
        pointer = self.home / "gateway.sock.path"  # Hermes puts its control socket in /tmp when the home's path is long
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
        done = subprocess.run([sys.executable, "-m", "hermes_cli.main", *args], env=self.env, cwd=self.home.parent,
                              capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout

    def log(self):
        return self.log_path.read_text(errors="replace") if self.log_path.exists() else ""

    def plugin_log(self):
        """What the plugin itself logs at INFO and above."""
        return "\n".join(line for line in self.log().splitlines() if "[gmail]" in line and " DEBUG " not in line)

    def rows(self):
        path = next(self.home.glob("plugin-data/*/gmail.db"))
        with sqlite3.connect(path) as conn:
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


@pytest.mark.parametrize("options, message", [
    (dict(extra={"allowed_domains": ["example.org"]}), "GMAIL_ALLOW_ALL_USERS=true"),
    (dict(extra={"allow_from": ["Alice@example.com"]}), "lower case"),
    (dict(env={"GMAIL_ALLOWED_USERS": BOB}), "GMAIL_ALLOWED_USERS"),
    (dict(extra={"allow_from": []}), "allow_from or allowed_domains must have an entry"),
    (dict(extra={"address": "other@example.com"}), "another mailbox"),
    (dict(env={"GATEWAY_PROXY_URL": "http://127.0.0.1:9"}), "proxy mode"),
    (dict(extra={"ignore_rules": True}), "gateway.profile_routes"),
    (dict(extra={"ignore_rules": True}, clean={"plugins": {}}), "does not have the plugin"),
    (dict(clean={}, extra={"ignore_rules": False}, config={"gateway": {"multiplex_profiles": True, "profile_routes": [
        {"platform": "gmail", "profile": "mail-clean"}]}}), "without ignore_rules"),
    (dict(clean={}, extra={"ignore_rules": True}, config={"gateway": {"multiplex_profiles": True, "profile_routes": [
        CLEAN_ROUTE, {"platform": "gmail", "thread_id": "x", "profile": "default"}]}}), "names a thread or guild")])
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
    assert only_reply(gmail, backup).text.strip() == "from the backup" and model.requests[-1]["model"] == "backup"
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


@pytest.mark.parametrize("moment", ["before the turn", "during the turn", "in the clean profile", "reply stored",
                                    "send without an answer", "send never arrived", "sent, not noted"])
def test_a_crash(gmail, model, gateway, moment):
    clean = moment == "in the clean profile"
    gw = gateway(start=False, extra={"ignore_rules": clean}, **({"clean": {}} if clean else {}))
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

    during = moment in ("during the turn", "in the clean profile")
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
    assert gw.state(mail) == {"before the turn": "new", "during the turn": "running", "in the clean profile": "running",
                              "reply stored": "ready"}.get(moment, "sending")
    gmail.heal()
    if moment == "sent, not noted":
        gw.edit_plugin("adapter.py", "__import__('os')._exit(9)", noted)
    gw.start()
    finished(gw, mail)
    time.sleep(3)  # would Hermes answer once more by itself?
    assert only_reply(gmail, mail).text.strip() == "the answer"
    assert len(model.turns) == (2 if during else 1) and gw.rows()[mail][2:] == (2 if during else 1, {
        "send never arrived": 2}.get(moment, 1))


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


def test_push_and_commands(gmail, model, gateway):
    from fake_pubsub import FakePubSub
    bell = FakePubSub()
    try:
        gw = gateway(env={"PUBSUB_EMULATOR_HOST": bell.host}, extra={
            "poll_interval_seconds": 900, "watch_topic": bell.topic,
            "subscription": "projects/example-project/subscriptions/mail"})
        wait_for(lambda: bell.open, what="the stream")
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
    finally:
        bell.close()


def test_hermes_loads_its_plugins_again(gmail, model, gateway):
    """Enabling another plugin reloads them all while the connection stays."""
    gw = gateway(start=False)
    other = gw.home / "plugins" / "other"
    other.mkdir()
    (other / "plugin.yaml").write_text("name: other\nversion: 1.0.0\ndescription: x\nrequires_hermes: '>=1.1.0'\n")
    (other / "__init__.py").write_text("from hermes_sdk import Plugin\nplugin = Plugin()\n")
    gw.start()
    finished(gw, gmail.deliver(text="[[say before]]"))
    gw.config["plugins"]["enabled"].append("other")
    gw.write_config()
    ask = "from hermes_cli.plugins_activation import reload_running_gateway; print(reload_running_gateway())"
    done = subprocess.run([sys.executable, "-c", ask], env=gw.env, capture_output=True, text=True, timeout=60)
    assert "'reloaded': True" in done.stdout, done
    after = gmail.deliver(text="[[run echo tool-output-7]]")
    finished(gw, after)
    assert '"output": "tool-output-7"' in only_reply(gmail, after).text and gw.log().count(READY) == 1
    assert "Re-wired plugin handlers" in gw.log()


# -- Per sender: context, memory, tools -----------------------------------------


def test_two_profiles(gmail, model, gateway):
    """alice has neither switch, bob both, carol only ``ignore_rules`` and dave only ``no_memory_writes``."""
    from gmail.adapter import _session_thread
    look_back = {"memory": {"nudge_interval": 1}, "skills": {"creation_nudge_interval": 1}}
    # Routes by thread are refused at connect. Without that refusal, as if they came later, they take one mail of alice
    # and one of bob to the wrong profile.
    stray = [{"platform": "gmail", "thread_id": _session_thread(sender, "astray"), "profile": profile}
             for sender, profile in ((ALICE, "mail-clean"), (BOB, "default"))]
    gw = gateway(start=False, clean=look_back, env={"GMAIL_ALLOW_ALL_USERS": "true"}, extra={
        "allow_from": [ALICE, BOB, DAVE], "allowed_domains": ["example.org"], "senders": {
            BOB: {"ignore_rules": True, "no_memory_writes": True,
                  "tools": {"allow": ["terminal", "memory", "vision_analyze"], "commands": ["echo only-for-bob"]}},
            "@example.org": {"ignore_rules": True}, DAVE: {"no_memory_writes": True}}},
        config={**look_back, "gateway": {"multiplex_profiles": True, "profile_routes": [CLEAN_ROUTE, *stray]}})
    gw.edit_plugin(
        "routes.py", 'raise ConfigError("a gateway.profile_routes entry for gmail names a thread or guild")', "continue")
    gw.start()
    senders = {"alice": ALICE, "bob": BOB, "carol": CAROL, "dave": DAVE}
    mails = {name: gmail.deliver(sender=sender, text=f"[[remember note from {name}]]") for name, sender in senders.items()}
    finished(gw, *mails.values())
    wait_for(lambda: len(model.reviews) == 4, what="the reviews")

    memory, clean_memory = [(home / "memories" / "MEMORY.md").read_text() for home in (gw.home, gw.clean)]
    skill, clean_skill = [bool(list((home / "skills").rglob("from-the-review"))) for home in (gw.home, gw.clean)]
    assert [name for name in senders if f"note from {name}" in memory] == ["alice"]
    assert [name for name in senders if f"note from {name}" in clean_memory] == ["carol"]
    assert skill and clean_skill and "noted by the review" in memory and "noted by the review" in clean_memory
    for name in senders:
        answer = only_reply(gmail, mails[name]).text
        [results] = [results for messages, results in model.reviews if f"note from {name}" in str(messages)]
        if name in ("alice", "carol"):
            assert '"success": true' in answer and all('"success": true' in result for result in results), (answer, results)
        else:
            assert "is kept" in answer and not any('"success": true' in result for result in results), (answer, results)
        # What the model saw of the agent it runs in, and which model that was
        asked = [body for body in model.requests if f"note from {name}" in str(body["messages"][1:])]
        bodies = [str(body["messages"]) for body in asked]
        here, there = ("CLEAN", "DEFAULT") if name in ("bob", "carol") else ("DEFAULT", "CLEAN")
        assert {body["model"] for body in asked} == {"clean" if here == "CLEAN" else "local"}
        assert bodies and all(f"{here}-SOUL" in body and f"{here}-MEMORY" in body for body in bodies)
        assert not any(f"{there}-SOUL" in body or f"{there}-MEMORY" in body for body in bodies)

    turns = len(model.requests)
    strays = [gmail.deliver(sender=sender, text="[[say astray]]", thread_id="astray") for sender in (ALICE, BOB)]
    finished(gw, *strays)
    assert {only_reply(gmail, one).text.strip() for one in strays} == {FALLBACK_TEXT} and len(model.requests) == turns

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
