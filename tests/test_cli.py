"""The commands against the fake Gmail. ``test_gateway.py`` runs them through ``hermes`` itself."""

import functools
import json
import time
from types import SimpleNamespace

import pytest

from fake_gmail import FakeGmail
from harness import needs_hermes

pytestmark = needs_hermes


@pytest.fixture
def gmail():
    fake = FakeGmail()
    yield fake
    fake.close()


@pytest.fixture
def ctx(gmail, tmp_path, monkeypatch):
    from gmail import cli
    monkeypatch.setattr(cli, "GmailClient", functools.partial(cli.GmailClient, base_url=gmail.url))
    gmail.write_token(tmp_path / "google_token.json")
    extra = {"address": gmail.address, "allow_from": ["alice@example.com"]}
    services = SimpleNamespace(
        data_dir=tmp_path / "data", profile_home=tmp_path, secrets={}, extra=extra,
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


def test_check_without_a_sign_in(ctx, gmail):
    from gmail import cli
    gmail.refresh_tokens = set()
    result = cli.check(ctx, {})
    assert result.status == 1 and "Cannot read the mailbox" in result.text and "refresh-1" not in result.text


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
