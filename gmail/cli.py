"""``hermes gmail status | check | renew | resync``. Prints no address but the mailbox's own, nothing of any mail."""

import json
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from hermes_sdk import CliArgument, CliContext, CliResult, Plugin, Services
from hermes_sdk.commands import CliValue

from . import config, launch_profile, routes
from .errors import ApiError
from .gmail_api import GmailClient
from .gmail_push import BROKEN, UNCHECKED, UNCHECKED_NOTE, pubsub_account, subscription_problem
from .sign_in import CLIENT_VARIABLES, Account, SignInNeeded
from .store import UNFINISHED, Store, StoreError, open_readonly

commands = Plugin()
RECENT_SECONDS = 7 * 86_400  # how long a reply that went wrong counts as something to look at


def store_path(services: Services) -> Path:
    return services.data_dir / "gmail.db"


def _settings(services: Services) -> config.Settings:
    return config.load(services.settings.platform("gmail").extra, services.profile_home)


def _account(ctx: CliContext, client: str) -> Account:
    return Account(lambda: ctx.services, client)


def _sign_in_problem(account: Account) -> str:
    """What is wrong with a sign-in as far as Hermes knows."""
    try:
        found = account.status()
    except SignInNeeded as exc:
        return f"No working sign-in for {account.client}. Run: {exc.command}"
    except ApiError as exc:
        return f"Cannot look at the sign-in for {account.client}: {exc.reason}"
    return "" if found.refreshable else (
        f"The sign-in for {account.client} ends within the hour, because Google gave nothing to renew it with."
        f" Run: {account.command}")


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
            settings = _settings(ctx.services)
            if settings.subscription:
                found["pubsub_auth"] = settings.pubsub_auth
            problems += _overdue(store, settings)
            if found["push_stream"] == "bad_credentials" and settings.pubsub_auth == "oauth":
                problems.append(f"Run: {_account(ctx, 'pubsub').command}")
        except config.ConfigError as exc:
            problems.append(f"Bad setting: {exc}")
    notes = [UNCHECKED_NOTE] if found.get("push_stream") == UNCHECKED else []
    found |= {"problems": problems, "notes": notes}
    if args.get("json"):
        return CliResult(json.dumps(found, indent=2), int(bool(problems)))
    lines = [f"{name.replace('_', ' ')}: {_plain(value)}" for name, value in found.items()
             if name not in ("problems", "notes")]
    return CliResult("\n".join([*lines, *(f"PROBLEM: {problem}" for problem in problems),
                                *(f"NOTE: {note}" for note in notes)]), int(bool(problems)))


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
        state = found["push_stream"]
        problems.append(f"Push notifications do not work ({state}): {BROKEN[state]}")
    return found, problems


def _overdue(store: Store, settings: config.Settings) -> list[str]:
    problems = _watch_problem(settings, float(store.meta("watch_expiry") or 0) / 1000)
    if float(store.meta("last_sync") or 0) < time.time() - 3 * settings.poll_interval - 300:
        problems.append("The mailbox was not read lately. Is the gateway running?")
    late = time.time() - settings.turn_timeout - 3600
    if waiting := [row for row in store.pending() if row.state in UNFINISHED and row.updated_at < late]:
        problems.append(f"{len(waiting)} mails wait for their reply longer than a turn may take")
    return problems


def _other_stores(services: Services, address: str) -> list[str]:
    """A mailbox that moved without its store loses its place in the inbox."""
    root, profiles = routes.root_home(services), services.profiles
    notes = []
    for name in profiles.names:
        if name == profiles.active:
            continue
        home = root if name == "default" else root / "profiles" / name
        path = home / "plugin-data" / config.PLUGIN / "gmail.db"
        if not path.is_file() or path.resolve() == store_path(services).resolve():
            continue
        try:
            if open_readonly(path).meta("mailbox") == address:
                notes.append(f"{name} still has a store for this mailbox. Check the move before starting the gateway.")
        except StoreError:
            notes.append(f"Could not check the Gmail store in {name}.")
    return notes


@commands.cli_command("gmail check", "Try the settings, the sign-ins, the subscription and the watch; changes nothing")
def check(ctx: CliContext, args: Mapping[str, CliValue]) -> CliResult:
    try:
        settings = _settings(ctx.services)
    except config.ConfigError as exc:
        return CliResult(f"PROBLEM: bad setting: {exc}", 1)
    problems, notes = [], _other_stores(ctx.services, settings.address)
    allow_all = (ctx.services.secrets.get("GMAIL_ALLOW_ALL_USERS") or "").strip().lower()
    if settings.allowed_domains and allow_all not in ("1", "true", "yes", "on"):
        problems.append("allowed_domains needs GMAIL_ALLOW_ALL_USERS=true, which opens only Hermes's own second gate")
    try:
        if problem := launch_profile.problem(ctx.services):
            problems.append(problem)
        elif warning := launch_profile.warning(ctx.services):
            notes.append(warning)
        found = routes.check(settings, ctx.services)
        notes.extend(routes.version_notes(settings, ctx.services, found))
    except config.ConfigError as exc:
        problems.append(f"Bad setting: {exc}")
    for name in CLIENT_VARIABLES:
        if not (ctx.services.secrets.get(name) or "").strip():
            problems.append(f"{name} is not set. Put it into the .env file of this profile")
    gmail = _account(ctx, "gmail")
    if problem := _sign_in_problem(gmail):
        problems.append(problem)
    else:
        try:
            if str(GmailClient(gmail).profile().get("emailAddress", "")).lower() != settings.address:
                problems.append(f"The sign-in for gmail belongs to another mailbox than address. Run: {gmail.command}")
        except ApiError as exc:
            problems.append(f"Cannot read the mailbox: {exc}")
    if settings.subscription:
        pubsub = pubsub_account(settings, lambda: ctx.services)
        if isinstance(pubsub, Account) and (problem := _sign_in_problem(pubsub)):
            problems.append(problem)
        elif state := subscription_problem(pubsub, settings):
            if state == UNCHECKED:
                notes.append(UNCHECKED_NOTE)
            else:
                why = BROKEN.get(state, "no answer from Google")
                problems.append(f"The Pub/Sub subscription does not work ({state}): {why}")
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
        client = GmailClient(_account(ctx, "gmail"))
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
