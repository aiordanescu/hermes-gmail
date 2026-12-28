from pathlib import Path

import pytest

from gmail.config import FALLBACK_TEXT, READING_TOOLS, ConfigError, ScriptRule, expand_path, load

HOME = Path("/srv/hermes")
BASE = {"address": "agent@example.com", "allow_from": ["alice@example.com"]}


def settings(**extra):
    return load({**BASE, **extra}, HOME)


def problem(**extra):
    """The message of the refusal. It never quotes a value."""
    with pytest.raises(ConfigError) as caught:
        settings(**extra)
    text = str(caught.value)
    assert "@example" not in text and "secret" not in text
    return text


def test_defaults():
    found = settings()
    assert (found.address, found.allow_from, found.allowed_domains) == (
        "agent@example.com", {"alice@example.com"}, frozenset())
    assert found.token_file == HOME / "google_token.json"
    assert found.client_secret_file == HOME / "google_client_secret.json"
    assert (found.watch_topic, found.subscription, found.pubsub_mode, found.pubsub_file) == ("", "", "adc", None)
    assert (found.poll_interval, found.max_concurrency, found.max_message_age, found.turn_timeout) == (
        300, 2, 48 * 3600, 3600)
    assert (found.authserv_id, found.accept_spf_only, found.ignore_rules, found.no_memory_writes) == (
        "mx.google.com", False, False, False)
    assert (found.tools.allow, found.tools.scripts, found.tools.commands) == (READING_TOOLS, (), frozenset())


def test_everything_set():
    found = settings(
        address="Agent@Example.com", allowed_domains=["Example.org"], token_file="/etc/agent/token.json",
        client_secret_file="${HERMES_HOME}/client.json",
        watch_topic="projects/example-project/topics/mail", subscription="projects/example-project/subscriptions/mail-1",
        pubsub_credentials={"mode": "authorized_user", "file": "$HERMES_HOME/pubsub.json"},
        max_message_age_hours=1, turn_timeout_minutes=2, max_attachments=0, max_attachment_bytes=1000,
        instructions="  Be brief.\n", default_language="en", languages={"ro": "(?i)\\bsalut\\b", "de": "\\bhallo\\b"},
        tools={"allow": ["terminal", "web_search"], "commands": ["date", "date -u"],
               "scripts": [{"path": "$HERMES_HOME/a.py"}, {"path": "/opt/b.py", "request_id_flag": "--request-id"}],
               "browser_blocked_hosts": ["Shop.example.net"]})
    assert found.address == "agent@example.com" and found.allowed_domains == {"example.org"}
    assert found.token_file == Path("/etc/agent/token.json") and found.client_secret_file == HOME / "client.json"
    assert found.pubsub_mode == "authorized_user" and found.pubsub_file == HOME / "pubsub.json"
    assert (found.poll_interval, found.max_message_age, found.turn_timeout) == (900, 3600, 120)
    assert found.instructions == "Be brief."
    assert [found.language(text) for text in ("SALUT!", "Hallo", "hello")] == ["ro", "de", "en"]
    assert found.tools.scripts == (ScriptRule("/srv/hermes/a.py", ""), ScriptRule("/opt/b.py", "--request-id"))
    assert found.tools.commands == {"date", "date -u"} and found.tools.browser_blocked_hosts == {"shop.example.net"}


# -- The lists ----------------------------------------------------------------


@pytest.mark.parametrize("entry", [
    "*", "*@example.com", "@example.com", "example.com", "alice", "alice@", "alice@com", "alice@localhost",
    "alice@example.com.", "alice@.example.com", "alice@example..com", "alice@-example.com", "alice@exa mple.com",
    "a@b@example.com", "Alice <alice@example.com>", "<alice@example.com>", '"alice"@example.com', ".alice@example.com",
    "al..ice@example.com", "alice@[192.0.2.1]", "alice@192.0.2.1", "alic\u00e9@example.com", "alice@ex\u0430mple.com",
    "\u212aate@example.com", "alice@example.com\nbob@example.com", "a" * 65 + "@example.com", "", "  ", None, 5, True,
    ["alice@example.com"], {"alice@example.com": None}, "alice%example.org@example.com", "?lice@example.com"])
def test_a_bad_address_is_refused(entry):
    assert "allow_from" in problem(allow_from=["bob@example.org", entry])


@pytest.mark.parametrize("entry", [
    "*", "*.example.com", "com", "localhost", ".example.com", "example.com.", "@example.com", "alice@example.com",
    "example", "exa_mple.com", "example..com", "http://example.com", "example.com/", "192.0.2.1", "ex\u0430mple.com",
    "", None, 7, "example.com example.org", "gmail.com", "Outlook.com"])
def test_a_bad_domain_is_refused(entry):
    assert "allowed_domains" in problem(allowed_domains=["example.net", entry])


@pytest.mark.parametrize("value", ["", None, {}, 0, True, {"alice@example.com": True}, ",", "alice@example.com,", " "])
@pytest.mark.parametrize("key", ["allow_from", "allowed_domains"])
def test_a_list_must_be_a_list_with_entries(key, value):
    assert key in problem(**{key: value})


def test_one_of_the_lists_is_needed():
    with pytest.raises(ConfigError, match="allow_from or allowed_domains"):
        load({"address": "agent@example.com"}, HOME)
    assert load({"address": "agent@example.com", "allowed_domains": ["example.com"]}, HOME).allow_from == frozenset()


def test_an_empty_list_means_nobody():
    assert not settings(allowed_domains=[]).admits("bob@example.com")
    assert not settings(allow_from=[], allowed_domains=["example.org"]).admits("alice@example.com")
    assert "allow_from or allowed_domains" in problem(allow_from=[], allowed_domains=[])


def test_a_comma_separated_text_is_a_list_too():
    assert settings(allow_from="alice@example.com, Bob@Example.org").allow_from == {
        "alice@example.com", "bob@example.org"}
    assert settings(allowed_domains="example.org").allowed_domains == {"example.org"}
    problem(allow_from="alice@example.com bob@example.org")
    problem(allow_from='["alice@example.com"]')


def test_the_mailbox_cannot_write_to_itself():
    assert "own address" in problem(allow_from=["alice@example.com", "AGENT@example.com"])
    assert not settings(allowed_domains=["example.com"]).admits("agent@example.com")


def test_admits():
    found = settings(allowed_domains=["example.org"])
    for address in ("alice@example.com", "ALICE@Example.COM", "anyone@example.org", "a.b+c@EXAMPLE.org"):
        assert found.admits(address), address
    for address in (
            "bob@example.com", "alice+x@example.com", "a.lice@example.com", "x@mail.example.org", "x@notexample.org",
            "x@example.org.evil.net", "x@example.org.", "example.org", "@example.org", "", "x@evil.net@example.org",
            "alice@example.com ", "alice@example.com\n", "x@ex\u0430mple.org", "x@xn--exmple-4nf.org"):
        assert not found.admits(address), address


# -- Everything else ----------------------------------------------------------


@pytest.mark.parametrize("extra", [
    {"allow_form": ["bob@example.com"]}, {"allowed_users": ["bob@example.com"]}, {"dm_policy": "open"},
    {"Allow_from": []}, {"tools": {"alow": ["web_search"]}}, {"tools": {"scripts": [{"path": "/a.py", "flag": "x"}]}},
    {"pubsub_credentials": {"modes": "adc"}}, {"senders": {"alice@example.com": {"fallbacks": {"en": "x"}}}}])
def test_unknown_keys_are_refused(extra):
    assert "unknown setting" in problem(**extra)


def test_an_unknown_key_that_is_an_address_is_not_repeated():
    assert "(not a name)" in problem(**{"bob@example.com": {"name": "Bob"}})


def test_settings_of_hermes_are_ignored():
    settings(_enabled_explicit=True, channel_prompts={"x": "y"}, typing_indicator=False, skip_context_files=True)


@pytest.mark.parametrize("extra", [
    {"address": ""}, {"address": "agent"}, {"address": ["agent@example.com"]}, {"address": None},
    {"token_file": "token.json"}, {"token_file": "$HOME/token.json"}, {"token_file": "$HERMES_HOMES/token.json"},
    {"watch_topic": "projects/example-project/topics/mail"},
    {"subscription": "projects/example-project/subscriptions/mail"},
    {"watch_topic": "mail", "subscription": "projects/example-project/subscriptions/mail"},
    {"pubsub_credentials": {"mode": "secret"}}, {"pubsub_credentials": {"mode": "service_account"}},
    {"pubsub_credentials": {"file": "/secret.json"}}, {"pubsub_credentials": "adc"},
    {"poll_interval_seconds": 1}, {"poll_interval_seconds": "60"}, {"max_concurrency": 0}, {"max_concurrency": True},
    {"max_message_age_hours": 1.5}, {"turn_timeout_minutes": -1}, {"max_attachments": 1000},
    {"accept_spf_only": "false"}, {"accept_spf_only": 1}, {"accept_spf_only": None},
    {"authserv_id": "*"}, {"authserv_id": "mx.google.com."}, {"instructions": ["secret"]}, {"instructions": None},
    {"languages": {"ro": "(secret"}}, {"languages": {"Romanian": "x"}}, {"languages": {False: "nei"}},
    {"languages": ["ro"]}, {"default_language": "english"}, {"fallback": "secret"}, {"fallback": {"en": ""}},
    {"tools": {}}, {"tools": {"allow": []}}, {"tools": {"allow": ["*"]}}, {"tools": {"allow": ["web_*"]}},
    {"tools": {"commands": ["date; secret"]}}, {"tools": {"commands": ["date\nsecret"]}}, {"tools": {"commands": "date"}},
    {"tools": {"commands": ["echo $secret"]}}, {"tools": {"commands": [True]}},
    {"tools": {"scripts": ["/a.py"]}}, {"tools": {"scripts": [{}]}}, {"tools": {"scripts": [{"path": "a.py"}]}},
    {"tools": {"scripts": [{"path": "/a.py", "request_id_flag": "-r"}]}},
    {"tools": {"browser_blocked_hosts": ["*.example.net"]}}])
def test_bad_values_are_refused(extra):
    problem(**extra)


def test_a_missing_address_is_refused():
    with pytest.raises(ConfigError, match="address"):
        load({"allow_from": ["alice@example.com"]}, HOME)


def test_expand_path_replaces_only_the_start():
    assert expand_path("$HERMES_HOME/a", HOME) == HOME / "a" == expand_path("${HERMES_HOME}/a", HOME)
    assert expand_path("/x/$HERMES_HOME/a", HOME) == Path("/x/$HERMES_HOME/a")


# -- Per sender ---------------------------------------------------------------


def test_the_exact_address_beats_the_domain_and_nothing_is_merged():
    found = settings(
        allowed_domains=["example.org"], instructions="General.", no_memory_writes=False, tools={"allow": ["web_search"]},
        senders={"@Example.org": {"name": "Guest", "instructions": "Be polite.", "no_memory_writes": True,
                                  "tools": {"allow": ["skill_view"]}},
                 "Bob@example.org": {"name": "Bob"}})
    assert (found.sender("carol@example.org").name, found.sender("BOB@example.org").name) == ("Guest", "Bob")
    assert found.sender("bob@example.org").instructions == ""
    assert found.sender("alice@example.com") == found.sender("nobody@example.net") == found.sender("")
    assert found.sender("alice@example.com").name == ""
    assert found.tools_for("carol@example.org").allow == {"skill_view"}
    assert found.tools_for("bob@example.org") == found.tools_for("alice@example.com") == found.tools
    # Bob's entry says nothing about memory, so the general setting counts for him, not the one of his domain.
    assert [found.writes_memory(address) for address in ("carol@example.org", "bob@example.org")] == [False, True]


@pytest.mark.parametrize("general", [{}, {"ignore_rules": True}, {"no_memory_writes": True},
                                     {"ignore_rules": True, "no_memory_writes": True},
                                     {"ignore_rules": False, "no_memory_writes": False}])
@pytest.mark.parametrize("own", [{}, {"ignore_rules": True}, {"ignore_rules": False}, {"no_memory_writes": True},
                                 {"no_memory_writes": False}, {"ignore_rules": True, "no_memory_writes": True},
                                 {"ignore_rules": True, "no_memory_writes": False},
                                 {"ignore_rules": False, "no_memory_writes": True}])
@pytest.mark.parametrize("key", ["bob@example.org", "@example.org"])
def test_the_two_switches_are_independent_and_an_entry_wins(general, own, key):
    found = settings(allowed_domains=["example.org"], senders={key: own}, **general)
    for switches, address in ((general, "alice@example.com"), ({**general, **own}, "bob@example.org")):
        assert found.ignores_rules(address) is switches.get("ignore_rules", False)
        assert found.writes_memory(address) is not switches.get("no_memory_writes", False)


@pytest.mark.parametrize("value", ["true", "false", 1, 0, None, "", [], "yes"])
@pytest.mark.parametrize("key", ["ignore_rules", "no_memory_writes"])
def test_a_switch_is_true_or_false(key, value):
    assert key in problem(**{key: value})
    assert key in problem(senders={"alice@example.com": {key: value}})


def test_reply_to():
    assert not settings().replies_to_all("alice@example.com") and not settings().copies_happen()
    found = settings(allowed_domains=["example.org"], reply_to="all", senders={"@example.org": {"reply_to": "sender"}, "alice@example.com": {"name": "A"}})
    assert found.replies_to_all("alice@example.com") and not found.replies_to_all("bob@example.org")
    assert found.copies_happen()
    found = settings(senders={"alice@example.com": {"reply_to": "all"}})
    assert found.replies_to_all("Alice@example.com") and found.copies_happen()


@pytest.mark.parametrize("value", ["ALL", "everybody", "sender,all", True, None, "", ["all"]])
def test_a_bad_reply_to_is_refused(value):
    assert "reply_to" in problem(reply_to=value)
    assert "reply_to" in problem(senders={"alice@example.com": {"reply_to": value}})


@pytest.mark.parametrize("senders", [
    [], ["alice@example.com"], {"alice": {}}, {"@": {}}, {"@*": {}}, {"@com": {}}, {5: {}}, {"alice@example.com": None},
    {"alice@example.com": "secret"}, {"alice@example.com": {"tools": {"allow": ["*"]}}},
    {"alice@example.com": {"tools": None}}, {"alice@example.com": {"name": "A"}, "Alice@example.com": {"name": "B"}}])
def test_bad_sender_entries_are_refused(senders):
    assert "senders" in problem(senders=senders)


def test_a_domain_entry_needs_the_domain_in_the_list():
    entry = {"@example.org": {"name": "Guest"}}
    assert "allowed_domains" in problem(senders=entry)
    assert "allowed_domains" in problem(senders=entry, allowed_domains=["mail.example.org"])
    settings(senders=entry, allowed_domains=["example.org"])


def test_a_removed_sender_may_leave_an_entry_behind():
    found = settings(senders={"bob@example.org": {"name": "Bob"}})
    assert not found.admits("bob@example.org")


def test_fallback_text():
    found = settings(
        allow_from=["alice@example.com", "bob@example.org"], fallback={"en": "General", "ro": "Generală"},
        senders={"alice@example.com": {"fallback": {"en": "For Alice"}}})
    assert found.fallback_text("alice@example.com", "en") == "For Alice"
    assert found.fallback_text("alice@example.com", "ro") == "Generală"  # the language counts first
    assert found.fallback_text("alice@example.com", "de") == "For Alice"
    assert found.fallback_text("bob@example.org", "ro") == "Generală"
    assert settings().fallback_text("alice@example.com", "ro") == FALLBACK_TEXT
