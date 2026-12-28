"""``hermes gmail status | check | renew | resync``. Prints no address but the mailbox's own, nothing of any mail."""

import json
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from hermes_sdk import CliArgument, CliContext, CliResult, Plugin, Services
from hermes_sdk.commands import CliValue

from . import config, routes
from .credentials import TokenSource
from .gmail_api import ApiError, GmailClient
from .gmail_push import BROKEN, subscription_problem
from .store import UNFINISHED, Store, StoreError, open_readonly

commands = Plugin()
RECENT_SECONDS = 7 * 86_400  # how long a reply that went wrong counts as something to look at


def store_path(services: Services) -> Path:
    return services.data_dir / "gmail.db"


def _settings(services: Services) -> config.Settings:
    return config.load(services.settings.platform("gmail").extra, services.profile_home)


def _client(settings: config.Settings) -> GmailClient:
    return GmailClient(TokenSource(settings.token_file, settings.client_secret_file))


def _no_store(services: Services, exc: StoreError) -> str:
    if store_path(services).exists():
        return str(exc)
    return "There is no store yet. The gateway makes one when it connects."


def _moment(epoch: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds") if epoch else None


def _watch_problem(settings: config.Settings, expiry: float) -> list[str]:
    return ["The Gmail watch has run out, so there are no push notifications. Run: hermes gmail renew"] if (
        settings.watch_topic and expiry < time.time()) else []


@commands.cli_command("gmail status", "Show the state of the Gmail channel; exit 1 when something needs attention",
                      arguments=(CliArgument("--json", "Print JSON", flag=True),))
def status(ctx: CliContext, args: Mapping[str, CliValue]) -> CliResult:
    try:
        store = open_readonly(store_path(ctx.services))
        found, problems = _state(store)
    except StoreError as exc:
        found, problems = {}, [_no_store(ctx.services, exc)]
    else:
        try:
            problems += _overdue(store, _settings(ctx.services))
        except config.ConfigError as exc:
            problems.append(f"Bad setting: {exc}")
    found["problems"] = problems
    if args.get("json"):
        return CliResult(json.dumps(found, indent=2), int(bool(problems)))
    lines = [f"{name.replace('_', ' ')}: {_plain(value)}" for name, value in found.items() if name != "problems"]
    return CliResult("\n".join([*lines, *(f"PROBLEM: {problem}" for problem in problems)]), int(bool(problems)))


def _plain(value: Any) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{count} {name}" for name, count in value.items() if count) or "none"
    return ", ".join(value) or "none" if isinstance(value, list) else value or "never"


def _state(store: Store) -> tuple[dict[str, Any], list[str]]:
    def moment(key: str) -> Optional[str]:
        return _moment(float(store.meta(key) or 0))

    found: dict[str, Any] = {
        "mailbox": store.meta("mailbox"), "last_sync": moment("last_sync"), "last_push": moment("last_push"),
        "push_stream": store.meta("stream") or "off",
        "watch_expires": _moment(float(store.meta("watch_expiry") or 0) / 1000),
        "mails": store.counts(), "uncertain": store.ids("uncertain"), "mismatch": store.ids("mismatch")}
    recent = [one for state in ("uncertain", "mismatch") for one in found[state]
              if (row := store.get(one)) and row.updated_at > time.time() - RECENT_SECONDS]
    problems = [f"{len(recent)} replies of the last days are not confirmed or not as meant"] if recent else []
    if found["push_stream"] in BROKEN:
        problems.append(f"Push notifications do not work: {found['push_stream']}")
    return found, problems


def _overdue(store: Store, settings: config.Settings) -> list[str]:
    problems = _watch_problem(settings, float(store.meta("watch_expiry") or 0) / 1000)
    if float(store.meta("last_sync") or 0) < time.time() - 3 * settings.poll_interval - 300:
        problems.append("The mailbox was not read lately. Is the gateway running?")
    late = time.time() - settings.turn_timeout - 3600
    if waiting := [row for row in store.pending() if row.state in UNFINISHED and row.updated_at < late]:
        problems.append(f"{len(waiting)} mails wait for their reply longer than a turn may take")
    return problems


@commands.cli_command("gmail check", "Try the settings, the sign-in, the subscription and the watch; changes nothing")
def check(ctx: CliContext, args: Mapping[str, CliValue]) -> CliResult:
    try:
        settings = _settings(ctx.services)
    except config.ConfigError as exc:
        return CliResult(f"PROBLEM: bad setting: {exc}", 1)
    problems, notes = [], []
    allow_all = (ctx.services.secrets.get("GMAIL_ALLOW_ALL_USERS") or "").strip().lower()
    if settings.allowed_domains and allow_all not in ("1", "true", "yes", "on"):
        problems.append("allowed_domains needs GMAIL_ALLOW_ALL_USERS=true, which opens only Hermes's own second gate")
    if problem := routes.problem(settings, ctx.services):
        problems.append(problem[0].upper() + problem[1:])
    try:
        if str(_client(settings).profile().get("emailAddress", "")).lower() != settings.address:
            problems.append("The sign-in in token_file belongs to another mailbox than address")
    except ApiError as exc:
        problems.append(f"Cannot read the mailbox: {exc}")
    if settings.subscription and (state := subscription_problem(settings)):
        if state == "permission_denied":  # reading messages and looking at the subscription are separate rights
            notes.append("This sign-in may not look at the subscription, so its topic was not compared")
        else:
            problems.append(f"The Pub/Sub subscription does not work: {state}")
    try:
        store = open_readonly(store_path(ctx.services))
        if store.meta("mailbox") not in (None, settings.address):
            problems.append("The store belongs to another mailbox than address")
        problems += _watch_problem(settings, float(store.meta("watch_expiry") or 0) / 1000)
    except StoreError as exc:
        (problems if store_path(ctx.services).exists() else notes).append(_no_store(ctx.services, exc))
    lines = [*(f"PROBLEM: {problem}" for problem in problems), *(f"NOTE: {note}" for note in notes)]
    if not problems:
        lines.append("Everything that was checked works.")
    return CliResult("\n".join(lines), int(bool(problems)))


@commands.cli_command("gmail renew", "Ask Gmail for a new watch now")
def renew(ctx: CliContext, args: Mapping[str, CliValue]) -> CliResult:
    try:
        settings, store = _settings(ctx.services), _existing_store(ctx.services)
        if not settings.watch_topic:
            return CliResult("There is no watch_topic, so there is no watch. The gateway polls.", 1)
        client = _client(settings)
        if str(client.profile().get("emailAddress", "")).lower() != settings.address:
            return CliResult("The watch was not renewed: the sign-in belongs to another mailbox than address.", 1)
        _, expiry = client.watch(settings.watch_topic)
        store.set_meta("watch_expiry", str(expiry))
    except (config.ConfigError, StoreError, ApiError) as exc:
        return CliResult(f"The watch was not renewed: {exc}", 1)
    return CliResult(f"The watch runs until {_moment(expiry / 1000)}.")


@commands.cli_command("gmail resync", "Have the gateway list the inbox again; nothing is answered twice",
                      arguments=(CliArgument("--hours", "How far back (default: the maximum message age)", kind=int),))
def resync(ctx: CliContext, args: Mapping[str, CliValue]) -> CliResult:
    try:
        most = _settings(ctx.services).max_message_age // 3600
        hours = most if args.get("hours") is None else args["hours"]
        if not 1 <= hours <= most:
            return CliResult(f"--hours must be from 1 to {most}, the maximum message age.", 1)
        _existing_store(ctx.services).set_meta("resync", str(hours))
    except (config.ConfigError, StoreError) as exc:
        return CliResult(f"Not possible: {exc}", 1)
    return CliResult(f"The gateway lists the last {hours} hours again within a minute, or when it starts.")


def _existing_store(services: Services) -> Store:
    path = store_path(services)
    if not path.exists():
        raise StoreError("There is no store yet; the gateway makes one when it connects")
    return Store(path)
