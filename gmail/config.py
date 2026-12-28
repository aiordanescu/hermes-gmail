"""``platforms.gmail.extra`` from config.yaml, checked once at connect.

Everything unknown, empty or doubtful is an error: a typo must stop the gateway, not quietly open it. Messages name the
setting and never its value, because they end up in logs and on the dashboard.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PLUGIN = "gmail-platform"
FALLBACK_TEXT = "Sorry, I could not work out an answer to this message. Please try again later."

# Tools that only look things up: the web, the pictures of the message, the installed skills. Reading files and
# earlier conversations is not among them, because whatever is read can end up in a web address or a reply.
FILE_TOOLS = {"vision_analyze": "image_url", "video_analyze": "video_url"}  # and the argument that can be a path
READING_TOOLS = frozenset({"web_search", "web_extract", "vision_analyze", "skills_list", "skill_view"})

# One command without anything a shell would act on: plain words, '...', and "..." without $ ` or \.
SIMPLE_COMMAND_RE = re.compile(r"""(?:[\w@%+=:,./ -]|'[^'\r\n]*'|"[^"$`\\\r\n]*")+""")

# Settings of Hermes itself that it reads from the same place. Its access settings (dm_policy, allowed_users, group_*)
# are left out on purpose: they do nothing for this platform, and whoever writes one expects that they do.
_HERMES_KEYS = frozenset({
    "allow_admin_from", "allow_silence", "channel_prompts", "channel_skill_bindings", "cron_continuable_surface",
    "gateway_restart_notification", "group_sessions_per_user", "notice_delivery", "reply_in_thread", "reply_prefix",
    "skip_context_files", "text_batch_delay_seconds", "text_batch_split_delay_seconds", "thread_sessions_per_user",
    "typing_indicator", "typing_status_text", "unauthorized_dm_behavior", "user_allowed_commands"})
# Anybody can get an address there, so allowing the domain would allow everybody.
_PUBLIC_MAIL = frozenset({
    "aol.com", "gmail.com", "gmx.com", "gmx.net", "googlemail.com", "hotmail.com", "icloud.com", "live.com", "mail.com",
    "me.com", "msn.com", "outlook.com", "proton.me", "protonmail.com", "yahoo.com", "yandex.com", "zoho.com"})

_DOMAIN = r"(?=[^@]{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?=[a-z])[a-z0-9-]{0,62}[a-z0-9]"
_DOMAIN_RE = re.compile(_DOMAIN)
_ADDRESS_RE = re.compile(r"(?=[^@]{1,64}@)[a-z0-9_'+&=-]+(?:\.[a-z0-9_'+&=-]+)*@" + _DOMAIN)
_TOPIC_RE = re.compile(r"projects/[a-z0-9.:-]+/topics/[A-Za-z][\w.~+%-]{2,254}")
_SUBSCRIPTION_RE = re.compile(r"projects/[a-z0-9.:-]+/subscriptions/[A-Za-z][\w.~+%-]{2,254}")
# Settings of version 1, and which sign-in took their place.
_GONE = {"token_file": "gmail", "client_secret_file": "gmail", "pubsub_credentials": "pubsub"}
_REPLY_TO = (re.compile("sender|all"), "sender or all")
_LANGUAGE_RE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")
_HOME_RE = re.compile(r"\$(?:HERMES_HOME|\{HERMES_HOME\})(?=/)")


class ConfigError(ValueError):
    pass


def sign_in_command(client: str, hermes: str = "hermes") -> str:
    """What a person has to run to sign in. ``client`` is an id under ``oauth:`` in plugin.yaml."""
    return f"{hermes} auth add {PLUGIN}:{client}"


def plain_address(text: str) -> str:
    """The address in lower case, or "" when it is anything but a plain ASCII user@domain."""
    # isascii first: some non-ASCII letters turn into ASCII ones in lower().
    return text.lower() if text.isascii() and _ADDRESS_RE.fullmatch(text.lower()) else ""


def _plain_domain(text: str) -> str:
    return text.lower() if text.isascii() and _DOMAIN_RE.fullmatch(text.lower()) else ""


def expand_path(path: str, hermes_home: Path) -> Path:
    """The path with a leading $HERMES_HOME or ${HERMES_HOME} filled in."""
    return Path(_HOME_RE.sub(lambda _: str(hermes_home), path, count=1) if path.startswith("$") else path)


@dataclass(frozen=True, slots=True)
class ScriptRule:
    path: str
    request_id_flag: str  # "" when the script takes none


@dataclass(frozen=True, slots=True)
class ToolRules:
    allow: frozenset[str]
    scripts: tuple[ScriptRule, ...]
    commands: tuple[str, ...]  # keep entry numbers for settings errors
    browser_blocked_hosts: frozenset[str]
    local_files: frozenset[str] = frozenset()  # tools that may open any file, not only those of the mail


@dataclass(frozen=True, slots=True)
class SenderProfile:
    name: str = ""
    instructions: str = ""
    fallback: Mapping[str, str] = field(default_factory=dict)
    ignore_rules: bool | None = None  # None, here and below: as for everybody
    no_memory_writes: bool | None = None
    tools: ToolRules | None = None
    reply_to: str = ""  # "": as for everybody


@dataclass(frozen=True, slots=True)
class Settings:
    address: str
    allow_from: frozenset[str]
    allowed_domains: frozenset[str]
    watch_topic: str
    subscription: str
    pubsub_auth: str
    pubsub_key_sha256: str
    poll_interval: int
    max_concurrency: int
    max_message_age: int
    turn_timeout: int
    max_attachment_bytes: int
    max_attachments: int
    authserv_id: str
    accept_spf_only: bool
    instructions: str
    senders: Mapping[str, SenderProfile]  # by address or "@domain"
    fallback: Mapping[str, str]
    languages: tuple[tuple[str, re.Pattern[str]], ...]
    default_language: str
    ignore_rules: bool
    no_memory_writes: bool
    tools: ToolRules
    reply_to: str  # "sender" or "all"

    def admits(self, address: str) -> bool:
        """The plugin's own gate: a listed address, or one at exactly a listed domain. Never the mailbox itself."""
        address = plain_address(address)
        return bool(address) and address != self.address and (
            address in self.allow_from or address.partition("@")[2] in self.allowed_domains)

    def sender(self, address: str) -> SenderProfile:
        """The entry of this address, else the one of its domain, else an empty one. Entries are not merged."""
        address = plain_address(address)
        return self.senders.get(address) or self.senders.get("@" + address.partition("@")[2]) or SenderProfile()

    def tools_for(self, address: str) -> ToolRules:
        return self.sender(address).tools or self.tools

    def ignores_rules(self, address: str) -> bool:
        """Whether the session of this address starts without the agent's own context."""
        own = self.sender(address).ignore_rules
        return self.ignore_rules if own is None else own

    def writes_memory(self, address: str) -> bool:
        """Whether mail of this address may leave something in the agent's memory and skills."""
        own = self.sender(address).no_memory_writes
        return not (self.no_memory_writes if own is None else own)

    def replies_to_all(self, address: str) -> bool:
        """Whether the listed people in To and Cc of this sender's mail get a copy of the reply."""
        return (self.sender(address).reply_to or self.reply_to) == "all"

    def copies_happen(self) -> bool:
        """Whether a reply can reach somebody besides the sender it was written for."""
        return "all" in (self.reply_to, *(profile.reply_to for profile in self.senders.values()))

    def language(self, text: str) -> str:
        return next((name for name, pattern in self.languages if pattern.search(text)), self.default_language)

    def fallback_text(self, address: str, language: str) -> str:
        """The right language matters more than the sender's own wording."""
        sources = (self.sender(address).fallback, self.fallback)
        return next((source[name] for name in (language, self.default_language) for source in sources
                     if name in source), FALLBACK_TEXT)


class _Section:
    """One mapping of the settings. Every key is taken once; what is left at the end is unknown."""

    def __init__(self, values: object, path: str = ""):
        if not isinstance(values, Mapping):
            raise ConfigError(f"{path or 'platforms.gmail.extra'} must be a mapping")
        self.name = path
        self._left, self._prefix = dict(values), f"{path}." if path else ""

    def error(self, key: str, problem: str) -> ConfigError:
        return ConfigError(f"{self._prefix}{key} {problem}")

    def take(self, key: str, default: Any = None) -> Any:
        if key not in self._left:
            return default
        value = self._left.pop(key)
        if value is None or value in ("", [], {}):
            raise self.error(key, "is empty; give it a value or remove it")
        return value

    def section(self, key: str) -> "_Section":
        return _Section(self.take(key, {}), self._prefix + key)

    def text(self, key: str, default: str = "") -> str:
        value = self.take(key, default)
        if not isinstance(value, str) or (value and not value.strip()):
            raise self.error(key, "must be text")
        return value.strip()

    def matching(self, key: str, pattern: re.Pattern[str], what: str, default: str = "") -> str:
        value = self.text(key, default)
        if value and not pattern.fullmatch(value):
            raise self.error(key, f"must be {what}")
        return value

    def number(self, key: str, default: int, low: int, high: int) -> int:
        value = self.take(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise self.error(key, f"must be a whole number from {low} to {high}")
        return value

    def flag(self, key: str, default: bool | None = False) -> bool | None:
        value = self.take(key, default)
        if value is not default and not isinstance(value, bool):
            raise self.error(key, "must be true or false")
        return value

    def path(self, key: str, hermes_home: Path) -> str | None:
        text = self.text(key)
        if text and not expand_path(text, hermes_home).is_absolute():
            raise self.error(key, "must be an absolute path or start with $HERMES_HOME/")
        return text or None  # expand it in the profile that runs the turn

    def items(self, key: str) -> list[Any]:
        value = self.take(key, [])
        if not isinstance(value, (list, tuple)):
            raise self.error(key, "must be a list")
        return list(value)

    def words(self, key: str, normal, what: str) -> frozenset[str]:
        """A list of texts, each accepted by ``normal``. No valid entry contains a comma, so "a, b" is a list too."""
        if isinstance(self._left.get(key), str) and self._left[key].strip():
            self._left[key] = self._left[key].split(",")
        found = [normal(item.strip()) if isinstance(item, str) else "" for item in self.items(key)]
        if not all(found):
            raise self.error(key, f"has a bad entry (number {found.index('') + 1}): {what}")
        return frozenset(found)

    def texts(self, key: str) -> dict[str, str]:
        """``{language: text}``."""
        section = self.section(key)
        return {name: section.text(name) for name in section.languages()}

    def languages(self) -> list[str]:
        for position, name in enumerate(self._left, 1):
            if not isinstance(name, str) or not _LANGUAGE_RE.fullmatch(name):  # YAML reads a bare `no` as false
                raise ConfigError(f'{self.name}: key number {position} is not a language code such as "en"')
        return list(self._left)

    def done(self) -> None:
        if self._left:
            # A wrongly indented address would be a key too.
            names = sorted(key if re.fullmatch(r"\w+", str(key)) else "(not a name)" for key in self._left)
            raise ConfigError(f"unknown setting: {', '.join(self._prefix + name for name in names)}")


def _pattern(section: _Section, name: str) -> re.Pattern[str]:
    try:
        return re.compile(section.text(name), re.IGNORECASE)
    except re.error:
        raise section.error(name, "is not a valid regular expression") from None


def _senders(top: _Section, domains: frozenset[str], hermes_home: Path) -> dict[str, SenderProfile]:
    profiles: dict[str, SenderProfile] = {}
    section = top.take("senders", {})
    if not isinstance(section, Mapping):
        raise ConfigError("senders must be a mapping with an address or @domain as the key")
    for position, (key, values) in enumerate(section.items(), 1):
        where = f"senders entry {position}"  # the key is an address, so it stays out of the message
        key = key if isinstance(key, str) else ""
        address = f"@{_plain_domain(key[1:])}" if key.startswith("@") else plain_address(key)
        if address in ("", "@") or address in profiles:
            raise ConfigError(f"{where} is not a plain address or @domain, or is there twice")
        if address[0] == "@" and address[1:] not in domains:
            raise ConfigError(f"{where} is for a domain that is not in allowed_domains")
        entry = _Section(values, where)
        tools = entry.section("tools") if "tools" in values else None
        profiles[address] = SenderProfile(
            entry.text("name"), entry.text("instructions"), entry.texts("fallback"), entry.flag("ignore_rules", None),
            entry.flag("no_memory_writes", None), tools and _tools(tools, hermes_home),
            entry.matching("reply_to", *_REPLY_TO))
        entry.done()
    return profiles


def _tools(tools: _Section, hermes_home: Path) -> ToolRules:
    scripts = []
    for position, values in enumerate(tools.items("scripts"), 1):
        entry = _Section(values, f"{tools.name}.scripts entry {position}")
        path = entry.path("path", hermes_home)
        if path is None:
            raise entry.error("path", "is missing")
        scripts.append(ScriptRule(path, entry.matching(
            "request_id_flag", re.compile(r"--[a-z][a-z0-9-]+"), "a long option such as --request-id")))
        entry.done()
    commands = [text.strip() if isinstance(text, str) else "" for text in tools.items("commands")]
    for position, command in enumerate(commands, 1):
        if not SIMPLE_COMMAND_RE.fullmatch(command):
            raise tools.error(f"commands entry {position}", "must be one command without shell operators, variables or wildcards")
    rules = ToolRules(
        tools.words("allow", lambda name: name if re.fullmatch(r"[\w.:-]+", name) else "",
                    "a tool name, no wildcards") or READING_TOOLS,
        tuple(scripts), tuple(commands),
        tools.words("browser_blocked_hosts", _plain_domain, "a host name such as shop.example.com"),
        tools.words("local_files", lambda name: name if name in FILE_TOOLS else "", " or ".join(FILE_TOOLS)))
    tools.done()
    return rules


def load(extra: Mapping[str, object], hermes_home: Path) -> Settings:
    if gone := [key for key in _GONE if key in extra]:
        commands = dict.fromkeys(sign_in_command(_GONE[key]) for key in gone)
        raise ConfigError(f"{', '.join(gone)}: gone since version 2.0, because Hermes itself now signs in to Google."
                          f" Remove it and run: {' and '.join(commands)}")
    # An empty list of who may write says "nobody", which is safe. Empty anywhere else is an error.
    top = _Section({key: value for key, value in extra.items() if not (
        str(key).startswith("_") or key in _HERMES_KEYS or key in ("allow_from", "allowed_domains") and value == [])})
    address = plain_address(top.text("address"))
    if not address:
        raise ConfigError("address must be the mailbox's own address")

    allow_from = top.words("allow_from", plain_address, "every entry is one full address, no wildcards")
    domains = top.words("allowed_domains", _plain_domain, "every entry is one full domain such as example.com")
    if not allow_from and not domains:
        raise ConfigError("allow_from or allowed_domains must have an entry")
    if address in allow_from:
        raise ConfigError("allow_from must not contain the mailbox's own address")
    if domains & _PUBLIC_MAIL:
        raise ConfigError("allowed_domains has a public mail service, where anybody can get an address;"
                          " list the addresses in allow_from instead")

    topic = top.matching("watch_topic", _TOPIC_RE, "projects/<project>/topics/<topic>")
    subscription = top.matching("subscription", _SUBSCRIPTION_RE, "projects/<project>/subscriptions/<subscription>")
    if bool(topic) != bool(subscription):
        raise ConfigError("watch_topic and subscription must be set together, or neither for polling only")

    pubsub_auth = top.matching("pubsub_auth", re.compile("oauth|service_account"), "oauth or service_account", "oauth")
    fingerprint = top.matching("pubsub_key_sha256", re.compile("[0-9a-f]{64}"), "a lowercase SHA-256 digest")
    if fingerprint and pubsub_auth != "service_account":
        raise ConfigError("pubsub_key_sha256 needs pubsub_auth service_account")
    if pubsub_auth == "service_account" and not subscription:
        raise ConfigError("pubsub_auth service_account needs watch_topic and subscription")

    senders = _senders(top, domains, hermes_home)
    fallback = top.texts("fallback")
    patterns = top.section("languages")
    languages = tuple((name, _pattern(patterns, name)) for name in patterns.languages())

    settings = Settings(
        address=address, allow_from=allow_from, allowed_domains=domains,
        watch_topic=topic, subscription=subscription, pubsub_auth=pubsub_auth, pubsub_key_sha256=fingerprint,
        poll_interval=top.number("poll_interval_seconds", 900 if subscription else 300, 10, 86_400),
        max_concurrency=top.number("max_concurrency", 2, 1, 20),
        max_message_age=top.number("max_message_age_hours", 48, 1, 720) * 3600,
        turn_timeout=top.number("turn_timeout_minutes", 60, 1, 1440) * 60,
        max_attachment_bytes=top.number("max_attachment_bytes", 10 * 1024 * 1024, 0, 25 * 1024 * 1024),
        max_attachments=top.number("max_attachments", 10, 0, 50),
        authserv_id=top.matching("authserv_id", _DOMAIN_RE, "a host name in lower case", "mx.google.com"),
        accept_spf_only=top.flag("accept_spf_only"),
        instructions=top.text("instructions"), senders=senders, fallback=fallback, languages=languages,
        default_language=top.matching("default_language", _LANGUAGE_RE, "a language code", "en"),
        ignore_rules=top.flag("ignore_rules"), no_memory_writes=top.flag("no_memory_writes"),
        tools=_tools(top.section("tools"), hermes_home), reply_to=top.matching("reply_to", *_REPLY_TO, "sender"))
    top.done()
    return settings
