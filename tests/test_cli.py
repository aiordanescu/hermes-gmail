"""The commands against the fake Gmail. ``test_gateway.py`` runs them through ``hermes`` itself."""

import json
import time
from types import SimpleNamespace

import pytest

import sign_ins
from fake_gmail import CLIENT, FakeGmail
from fake_pubsub import FakePubSub
from harness import needs_hermes

pytestmark = needs_hermes


@pytest.fixture
def gmail():
    fake = FakeGmail()
    yield fake
    fake.close()


@pytest.fixture
def hermes(gmail, tmp_path, monkeypatch):
    return sign_ins.make("hermes", gmail, tmp_path, monkeypatch)


@pytest.fixture
def ctx(gmail, hermes, tmp_path, monkeypatch):
    extra = {"address": gmail.address, "allow_from": ["alice@example.com"]}
    services = SimpleNamespace(
        data_dir=tmp_path / "data", profile_home=tmp_path, secrets=dict(CLIENT), extra=extra,
        oauth=hermes.oauth, cli_prefix="hermes -p mail",
        profiles=SimpleNamespace(names=("default",), active="default"),
        settings=SimpleNamespace(platform=lambda name: SimpleNamespace(extra=extra)))
    return SimpleNamespace(services=services)


def store(ctx):
    from gmail.cli import store_path
    from gmail.store import Store
    made = Store(store_path(ctx.services))
    made.bind("agent@example.com")
    return made


def with_reply(ctx, gmail_id):
    made = store(ctx)
    made.advance("100", [(gmail_id, "t")])
    made.admit(gmail_id, "alice@example.com", f"<{gmail_id}@example.com>")
    made.claim(gmail_id)
    made.ready(gmail_id, b"secret text", "r")
    made.sending(gmail_id)
    return made


def test_status_of_a_healthy_mailbox(ctx):
    from gmail import cli
    with_reply(ctx, "a").sent("a", "s")
    result = cli.status(ctx, {})
    assert result.status == 0 and "mailbox: agent@example.com" in result.text and "1 sent" in result.text
    found = json.loads(cli.status(ctx, {"json": True}).text)
    assert found["problems"] == [] and found["mails"]["sent"] == 1 and found["last_push"] is None


def test_status_names_what_needs_attention(ctx):
    from gmail import cli
    assert cli.status(ctx, {}).status == 1  # there is no store yet
    assert not (ctx.services.data_dir / "gmail.db").exists()
    ctx.services.extra |= {"watch_topic": "projects/example-project/topics/mail",
                           "subscription": "projects/example-project/subscriptions/mail"}
    made = with_reply(ctx, "a")
    made.mark("a", "uncertain", "unconfirmed")
    made.set_meta("stream", "not_found")
    made.set_meta("last_sync", str(int(time.time()) - 86_400))
    result = cli.status(ctx, {})
    assert result.status == 1 and "uncertain: a" in result.text
    for problem in ("not confirmed", "not_found", "hermes gmail renew", "not read lately"):
        assert problem in result.text
    assert "alice" not in result.text and "secret" not in result.text


def test_status_with_a_damaged_store(ctx):
    from gmail import cli
    ctx.services.data_dir.mkdir()
    (ctx.services.data_dir / "gmail.db").write_bytes(b"garbage" * 1000)
    result = cli.status(ctx, {})
    assert result.status == 1 and "makes one" not in result.text


def test_check(ctx, gmail):
    from gmail import cli
    result = cli.check(ctx, {})
    assert result.status == 0, result.text
    assert set(gmail.paths()) == {"/token", "/profile"} and not (ctx.services.data_dir / "gmail.db").exists()
    ctx.services.extra |= {"address": "other@example.com", "allowed_domains": ["example.org"], "ignore_rules": True}
    result = cli.check(ctx, {})  # all problems at once
    assert result.status == 1 and result.text.count("PROBLEM") == 3
    for problem in ("another mailbox", "GMAIL_ALLOW_ALL_USERS=true", "gateway.profile_routes"):
        assert problem in result.text
    ctx.services.extra["typo"] = 1
    assert "unknown setting: typo" in cli.check(ctx, {}).text


PUSH = {"watch_topic": "projects/example-project/topics/mail",
        "subscription": "projects/example-project/subscriptions/mail"}


def test_check_names_every_missing_sign_in(ctx, gmail, hermes):
    from gmail import cli
    hermes.sign_out()
    gmail_line = "PROBLEM: No working sign-in for gmail. Run: hermes -p mail auth add gmail-platform:gmail"
    assert cli.check(ctx, {}).text.splitlines()[0] == gmail_line
    ctx.services.extra |= PUSH
    result = cli.check(ctx, {})
    assert result.status == 1 and result.text.splitlines()[:2] == [
        gmail_line, "PROBLEM: No working sign-in for pubsub. Run: hermes -p mail auth add gmail-platform:pubsub"]
    assert gmail.requests == []


def test_check_with_a_revoked_sign_in(ctx, gmail):
    from gmail import cli
    gmail.refresh_tokens = set()
    result = cli.check(ctx, {})
    assert result.status == 1 and "Run: hermes -p mail auth add gmail-platform:gmail" in result.text
    assert "refresh-1" not in result.text


def test_check_without_the_client(ctx, gmail, monkeypatch):
    from gmail import cli
    ctx.services.secrets.clear()
    monkeypatch.delenv("GMAIL_OAUTH_CLIENT_ID")
    result = cli.check(ctx, {})
    assert result.status == 1 and gmail.requests == []
    for name in CLIENT:
        assert f"{name} is not set" in result.text


def test_check_with_a_client_that_google_does_not_know(ctx, gmail, monkeypatch):
    from gmail import cli
    monkeypatch.setenv("GMAIL_OAUTH_CLIENT_SECRET", "another-secret")
    monkeypatch.setattr(cli.GmailClient, "BACKOFF_SECONDS", (0.01,))
    result = cli.check(ctx, {})
    assert result.status == 1 and "invalid_client" in result.text and "another-secret" not in result.text


def test_check_with_a_sign_in_that_cannot_be_renewed(ctx, gmail, hermes):
    from gmail import cli
    hermes.sign_in(refresh_token="", access_token="access-x", seconds=3000)
    result = cli.check(ctx, {})
    assert result.status == 1 and "within the hour" in result.text and "auth add gmail-platform:gmail" in result.text


def test_check_of_push(ctx, gmail, hermes):
    from gmail import cli
    ctx.services.extra |= PUSH
    bell = FakePubSub(gmail)
    hermes.sign_in("pubsub", "pubsub-refresh-1")
    store(ctx).set_meta("watch_expiry", str(int(time.time() + 86_400) * 1000))
    assert cli.check(ctx, {}).status == 0, cli.check(ctx, {}).text
    bell.viewer = False
    result = cli.check(ctx, {})
    assert result.status == 0 and "NOTE: The subscription's topic was not compared" in result.text
    bell.fail(404)
    assert "The Pub/Sub subscription does not work (not_found): the subscription does not exist" in cli.check(ctx, {}).text
    bell.heal()
    bell.viewer, bell.topic = True, "projects/example-project/topics/other"
    assert "(wrong_topic)" in cli.check(ctx, {}).text and cli.check(ctx, {}).status == 1
    assert bell.pulls == 0 and bell.acked == []


def test_service_account_diagnostics_never_suggest_pubsub_oauth(ctx, hermes):
    from gmail import cli
    from gmail.service_account import KEY
    ctx.services.extra |= PUSH | {"pubsub_auth": "service_account", "pubsub_key_sha256": "a" * 64}
    hermes.sign_in("pubsub", "pubsub-refresh-1")
    made = store(ctx)
    made.set_meta("watch_expiry", str(int(time.time() + 86_400) * 1000))
    result = cli.check(ctx, {})
    assert result.status == 1 and KEY in result.text and "missing_key" in result.text
    for state in ("bad_credentials", "missing_key", "wrong_key", "key_rejected"):
        made.set_meta("stream", state)
        result = cli.status(ctx, {"json": True})
        assert result.status == 1 and "auth add" not in result.text
        assert json.loads(result.text)["pubsub_auth"] == "service_account"


def test_status_says_how_to_repair_push(ctx):
    from gmail import cli
    made = with_reply(ctx, "a")
    command = "Run: hermes -p mail auth add gmail-platform:pubsub"
    for state, words in {"bad_credentials": command, "wrong_topic": "another topic than watch_topic",
                         "in_use": "another mailbox", "wrong_profile": "needs another profile"}.items():
        made.set_meta("stream", state)
        result = cli.status(ctx, {})
        assert result.status == 1 and f"({state})" in result.text and words in result.text
        assert (command in result.text) is (state == "bad_credentials")
    made.set_meta("stream", "streaming_unchecked")
    result = cli.status(ctx, {})
    assert "NOTE: " in result.text and "not compared with watch_topic" in result.text and "Push" not in result.text


def test_check_of_a_mailbox_in_the_default_profile(ctx, gmail):
    """Hermes up to 1.1.2 cannot renew its sign-in once one gateway serves several profiles."""
    from gmail import cli
    home = ctx.services.profile_home
    (home / "profiles" / "work").mkdir(parents=True)
    assert cli.check(ctx, {}).text.count("another profile") == 0
    (home / "profiles" / "work" / "config.yaml").write_text("{}")
    ctx.services.profiles.names = ("default", "work")
    result = cli.check(ctx, {})  # Hermes may switch it on at the next start
    assert result.status == 0 and "NOTE: There is another profile" in result.text and "web server" in result.text
    (home / "config.yaml").write_text("gateway: {multiplex_profiles: true}")
    result = cli.check(ctx, {})
    assert result.status == 1 and "PROBLEM: Hermes up to 1.1.2 cannot renew" in result.text and "NOTE: There is another" not in result.text
    ctx.services.profiles.active, ctx.services.profile_home = "work", home / "profiles" / "work"
    assert "hermes -p default gateway" in cli.check(ctx, {}).text
    (home / "config.yaml").write_text("[")
    assert "cannot read config.yaml" in cli.check(ctx, {}).text


def test_renew(ctx, gmail):
    from gmail import cli
    assert cli.renew(ctx, {}).status == 1  # no topic
    ctx.services.extra |= {"watch_topic": "projects/example-project/topics/mail",
                           "subscription": "projects/example-project/subscriptions/mail"}
    assert "no store yet" in cli.renew(ctx, {}).text and gmail.watches == []
    made = store(ctx)
    made.advance("100", [])
    assert cli.renew(ctx, {}).status == 0
    assert made.cursor() == "100" and float(made.meta("watch_expiry")) / 1000 > time.time() + 6 * 86_400
    watches, gmail.address = len(gmail.watches), "other@example.com"
    result = cli.renew(ctx, {})
    assert result.status == 1 and "another mailbox" in result.text and len(gmail.watches) == watches


@pytest.mark.parametrize("hours, code, noted", [(None, 0, "48"), (3, 0, "3"), (0, 1, None), (49, 1, None), (-1, 1, None)])
def test_resync(ctx, hours, code, noted):
    from gmail import cli
    assert cli.resync(ctx, {"hours": hours}).status == 1  # no store
    made = store(ctx)
    assert (cli.resync(ctx, {"hours": hours}).status, made.meta("resync")) == (code, noted)


def test_check_warns_about_a_named_launch_and_refuses_standalone(ctx):
    from gmail import cli
    home = ctx.services.profile_home / "profiles" / "mail"
    home.mkdir(parents=True)
    ctx.services.profiles.active, ctx.services.profile_home = "mail", home
    result = cli.check(ctx, {})
    assert result.status == 0 and "NOTE: Run the gateway in default" in result.text and "as a service" in result.text
    (home / "config.yaml").write_text("gateway: {standalone: true}")
    result = cli.check(ctx, {})
    assert result.status == 1 and "standalone" in result.text


@pytest.mark.parametrize("previous, current", [("default", "mail"), ("mail", "default"), ("mail", "clean")])
def test_check_finds_the_same_mailbox_in_another_store(ctx, previous, current):
    from gmail import cli
    from gmail.store import Store
    root = ctx.services.profile_home
    homes = {"default": root, "mail": root / "profiles/mail", "clean": root / "profiles/clean"}
    ctx.services.profiles.active, ctx.services.profiles.names = current, tuple(homes)
    ctx.services.profile_home = homes[current]
    ctx.services.data_dir = homes[current] / "plugin-data/gmail-platform"
    old = Store(homes[previous] / "plugin-data/gmail-platform/gmail.db")
    old.bind("agent@example.com")
    other = next(home for home in homes.values() if home not in (homes[current], homes[previous]))
    Store(other / "plugin-data/gmail-platform/gmail.db").bind("other@example.com")
    for new in (False, True):
        if new:
            store(ctx)
        result = cli.check(ctx, {})
        assert result.status == 0 and result.text.count("still has a store for this mailbox") == 1
        assert f"NOTE: {previous} still has a store" in result.text


def test_check_looks_for_skills_in_the_profile_that_runs_the_mail(ctx):
    from gmail import cli
    root = ctx.services.profile_home
    ctx.services.profile_home = root / "profiles/mail"
    ctx.services.profiles.active = "mail"
    ctx.services.extra["tools"] = {"allow": ["terminal"], "scripts": [{"path": "$HERMES_HOME/scripts/run.py"}]}
    route = {"platform": "gmail", "bot_profile": "mail", "profile": "default"}
    (root / "config.yaml").write_text(json.dumps({
        "plugins": {"enabled": ["gmail-platform"]}, "multiplex_profiles": True, "profile_routes": [route]}))
    for home, status in ((ctx.services.profile_home, 0), (root, 1)):
        (home / "scripts").mkdir(parents=True)
        (home / "scripts/SKILL.md").touch()
        result = cli.check(ctx, {})
        assert result.status == status, result.text
    assert "tools.scripts" in result.text and "skill folder" in result.text


@pytest.mark.parametrize("routed", [True, False])
def test_check_covers_both_routes_of_an_allowed_domain(ctx, routed):
    from gmail import cli
    root = ctx.services.profile_home
    mail = root / "profiles/mail"
    ctx.services.profile_home = mail
    ctx.services.profiles.active = "mail"
    ctx.services.secrets["GMAIL_ALLOW_ALL_USERS"] = "true"
    ctx.services.extra.update(allowed_domains=["example.org"], senders={
        "@example.org": {"tools": {"allow": ["terminal"], "scripts": [{"path": "$HERMES_HOME/scripts/run.py"}]}},
        "anybody@example.org": {"tools": {"allow": ["web_search"]}}})
    route = {"platform": "gmail", "bot_profile": "mail", "user_id": "one@example.org", "profile": "default"}
    (root / "config.yaml").write_text(json.dumps({
        "plugins": {"enabled": ["gmail-platform"]}, "multiplex_profiles": True, "profile_routes": [route]}))
    folder = (root if routed else mail) / "scripts"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").touch()
    result = cli.check(ctx, {})
    assert result.status == 1 and "tools.scripts" in result.text, result.text


def test_check_protects_the_whole_create_dir_even_after_a_skill_loses_its_marker(ctx):
    from hermes_cli.plugins_loader import _plugin_home_scope
    from tools.skill_manager_tool import skill_manage
    from gmail import cli
    home = ctx.services.profile_home
    (home / "config.yaml").write_text("skills: {create_dir: shared}")
    script = home / "shared/shop/scripts/search.py"
    ctx.services.extra["tools"] = {"allow": ["terminal", "skill_manage"], "scripts": [{"path": str(script)}]}
    before = cli.check(ctx, {})
    with _plugin_home_scope(home):
        for action, args in (
                ("create", {"content": "---\nname: shop\ndescription: Shopping.\n---\n\nCompare prices."}),
                ("write_file", {"file_path": "scripts/search.py", "file_content": "print(42)"}),
                ("remove_file", {"file_path": "SKILL.md"})):
            result = json.loads(skill_manage(action=action, name="shop", **args))
            assert result["success"], result
    assert script.is_file() and not (script.parent.parent / "SKILL.md").exists()
    for result in (before, cli.check(ctx, {})):
        assert result.status == 1 and "tools.scripts" in result.text, result.text


@pytest.mark.parametrize("value", ["~/shared", "${TEST_SKILLS}", "${HERMES_HOME}/shared", ["other", "shared"]])
def test_external_skill_folders_in_commands(ctx, monkeypatch, value):
    from gmail import cli
    home = ctx.services.profile_home
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEST_SKILLS", str(home / "shared"))
    (home / "config.yaml").write_text(json.dumps({"skills": {"external_dirs": value}}))
    (home / "alias").symlink_to(home / "shared")
    ctx.services.extra["tools"] = {"allow": ["terminal"], "commands": [f"python3 {home}/alias/shop/run.py"]}
    result = cli.check(ctx, {})
    assert result.status == 1 and "tools.commands entry 1" in result.text, result.text


@pytest.mark.parametrize("section", ["skills:", "skills: {external_dirs: ['${UNDEFINED_SKILLS_DIR}/shared']}"])
def test_unused_skill_folders_do_not_stop_commands(ctx, section):
    from gmail import cli
    (ctx.services.profile_home / "config.yaml").write_text(section)
    ctx.services.extra["tools"] = {"allow": ["terminal"], "commands": ["date"]}
    assert cli.check(ctx, {}).status == 0


@pytest.mark.parametrize("value", [[42], {"bad": True}])
def test_bad_skill_paths_only_matter_for_terminal_rules(ctx, value):
    from gmail import cli
    (ctx.services.profile_home / "config.yaml").write_text(json.dumps({"skills": {"external_dirs": value}}))
    assert cli.check(ctx, {}).status == 0
    ctx.services.extra["tools"] = {"allow": ["terminal"], "commands": ["date"]}
    result = cli.check(ctx, {})
    assert result.status == 1 and "skills.external_dirs" in result.text and "UNDEFINED" not in result.text


def test_check_reads_the_current_top_level_routes(ctx):
    from gmail import cli
    root = ctx.services.profile_home
    ctx.services.profile_home = root / "profiles/mail"
    ctx.services.profiles.active = "mail"
    ctx.services.extra["ignore_rules"] = True
    route = {"platform": "gmail", "bot_profile": "mail", "profile": "default", "chat_id": "agent@example.com/clean"}
    config = {"plugins": {"enabled": ["gmail-platform"]}, "gateway": {"multiplex_profiles": True, "profile_routes": [route]}}
    for top, status in [(None, 0), ([], 1), ([route], 0)]:
        (root / "config.yaml").write_text(json.dumps(config | {"profile_routes": top}))
        assert cli.check(ctx, {}).status == status


@pytest.mark.parametrize("target", ["default", "mail-clean"])
def test_check_only_notes_a_different_version_in_a_routed_profile(ctx, target):
    from gmail import cli
    root = ctx.services.profile_home
    ctx.services.profile_home = root / "profiles/mail"
    ctx.services.profiles.active = "mail"
    route = {"platform": "gmail", "bot_profile": "mail", "profile": target}
    plugins = {"enabled": ["gmail-platform"]}
    (root / "config.yaml").write_text(json.dumps({"plugins": plugins, "multiplex_profiles": True, "profile_routes": [route]}))
    home = root if target == "default" else root / "profiles" / target
    if home != root:
        home.mkdir(parents=True)
        (home / "config.yaml").write_text(json.dumps({"plugins": plugins}))
    manifest = home / "plugins/gmail-platform/plugin.yaml"
    for version in (None, "2.2.0", "[", "1.1.0"):
        if version:
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(f"name: gmail-platform\nversion: {version}\n")
        result = cli.check(ctx, {})
        assert result.status == 0 and "PROBLEM" not in result.text
        if version == "1.1.0":
            assert f"NOTE: {target} has" in result.text and f"hermes -p {target} plugins update gmail-platform" in result.text
        else:
            assert "plugins update" not in result.text


def test_check_warns_even_if_the_second_profile_has_no_config_file(ctx):
    from gmail import cli
    ctx.services.profiles.names = ("default", "other")
    assert "web server" in cli.check(ctx, {}).text
