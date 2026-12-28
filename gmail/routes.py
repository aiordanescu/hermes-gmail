"""Which profile runs a sender's mail. A sender with ``ignore_rules`` writes in a chat of their own,
``<mailbox>/clean``. ``gateway.profile_routes`` has to send the two chats of the mailbox to two profiles. A chat without
a route runs in the profile that has the mailbox.

hermes_sdk has no way to ask for the routes or for another profile's plugins, so both are read from the config files."""

import os
from pathlib import Path
from typing import Any

from hermes_sdk import Services
from ruamel.yaml import YAML, YAMLError

from .config import PLUGIN, ConfigError, Settings, expand_path
from .tool_policy import check_terminal

_CLEAN = "/clean"
_WEIGHTS = {"user_id": 16, "chat_id": 4}  # Hermes takes the most specific route


def chat_id(settings: Settings, sender: str) -> str:
    return settings.address + _CLEAN * settings.ignores_rules(sender)


def mailbox(chat: str) -> str:
    return chat.removesuffix(_CLEAN)


def _load(home: Path, filename: str = "config.yaml") -> dict[str, Any]:
    try:
        config = YAML(typ="safe").load(home / filename)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError, YAMLError) as exc:
        raise ConfigError(f"cannot read {filename} of a profile ({type(exc).__name__})") from None
    return config if isinstance(config, dict) else {}


def _read(home: Path, key: str) -> dict[str, Any]:
    section = _load(home).get(key)
    return section if isinstance(section, dict) else {}


def root_home(services: Services) -> Path:
    """The home of the default profile. Its config.yaml is the one of the gateway."""
    home = services.profile_home
    return home if services.profiles.active == "default" else home.parent.parent


def multiplexes(services: Services, root: Path) -> bool:
    """Whether one gateway serves several profiles. Hermes switches that on by itself when there is a second profile,
    and writes it into config.yaml before it connects anything."""
    def yes(value: Any) -> bool:
        return value is True or str(value or "").strip().lower() in ("1", "true", "yes", "on")

    config = _load(root)
    gateway = config.get("gateway")
    return (yes(services.secrets.get("GATEWAY_MULTIPLEX_PROFILES")) or yes(config.get("multiplex_profiles"))
            or isinstance(gateway, dict) and yes(gateway.get("multiplex_profiles")))


def standalone(home: Path) -> bool:
    value = _read(home, "gateway").get("standalone")
    return value.strip().lower() in ("1", "true", "yes", "on") if isinstance(value, str) else bool(value)


def _routes(services: Services) -> list:
    """Hermes keeps the routes it started with. A top-level list, even an empty one, wins."""
    root = root_home(services)
    if not multiplexes(services, root):
        return []
    config = _load(root)
    found = config.get("profile_routes")
    if found is None and isinstance(config.get("gateway"), dict):
        found = config["gateway"].get("profile_routes")
    return found if isinstance(found, list) else []


def _profile(routes: list, own: str, chat: str, sender: str) -> str:
    """The profile Hermes picks for this mail, as gateway/profile_routing.py does."""
    best, found = -1, own
    for route in routes:
        if (not isinstance(route, dict) or route.get("platform") != "gmail" or not route.get("enabled", True)
                or (route.get("bot_profile") or "default") != own or not isinstance(route.get("profile"), str)):
            continue
        if route.get("thread_id") or route.get("guild_id"):  # it would beat the route of the clean profile
            raise ConfigError("a gateway.profile_routes entry for gmail names a thread or guild")
        weight = sum(_WEIGHTS[key] for key in _WEIGHTS if route.get(key))
        matches = all(route.get(key) in (None, value) for key, value in (("chat_id", chat), ("user_id", sender)))
        if matches and weight > best:
            best, found = weight, route["profile"].strip().lower()
    return found


def home(settings: Settings, services: Services, sender: str, found: list) -> Path:
    """The home of the profile that runs this sender's mail, resolved. ConfigError when that is not the right one."""
    root, own = root_home(services), services.profiles.active
    profile = _profile(found, own, chat_id(settings, sender), sender)
    if settings.ignores_rules(sender):
        others = [one for one in _samples(settings, found) if not settings.ignores_rules(one)]
        if profile in {_profile(found, own, settings.address, one) for one in [sender, *others]}:
            raise ConfigError(
                "ignore_rules needs a clean profile, one that runs no other mail, and a gateway.profile_routes entry for the"
                " chat <address of the mailbox>/clean. README: Several profiles")
    if profile == own:
        return services.profile_home.resolve()
    target = root if profile == "default" else root / "profiles" / profile
    plugins = _read(target, "plugins")
    names = {PLUGIN, Path(__file__).parent.name}
    if not names & set(plugins.get("enabled") or ()) or names & set(plugins.get("disabled") or ()):
        raise ConfigError(f"a gateway.profile_routes entry sends mail to the profile {profile}, which does not have the"
                          f" plugin {PLUGIN} enabled")
    if _isolated(plugins) or _isolated(_read(services.profile_home, "plugins")):
        # What receives a mail and the hooks that guard its turn would be in two processes.
        raise ConfigError(f"mail for the profile {profile} needs plugins.isolation: in_process there and in the profile"
                          " with the mailbox. With host nobody would get an answer from the agent")
    return target.resolve()


def version_notes(settings: Settings, services: Services, found: list) -> list[str]:
    """Only for gmail check. Profiles update independently, and local copies may have other folder names."""
    def version(folder: Path) -> str:
        try:
            manifest = _load(folder, "plugin.yaml")
        except Exception:  # An unreadable or broken manifest must never fail gmail check.
            return ""
        value = manifest.get("version")
        return value if manifest.get("name") == PLUGIN and isinstance(value, str) else ""

    current = version(Path(__file__).parent)
    if not current:
        return []
    root, own = root_home(services), services.profiles.active
    targets = {_profile(found, own, chat_id(settings, sender), sender) for sender in _samples(settings, found)}
    notes = []
    for profile in sorted(targets - {own}):
        target = root if profile == "default" else root / "profiles" / profile
        for name in {PLUGIN, "gmail", Path(__file__).parent.name}:
            other = version(target / "plugins" / name)
            if other and other != current:
                notes.append(f"{profile} has a different version of {PLUGIN}."
                             f" Run: hermes -p {profile} plugins update {PLUGIN}")
                break
    return notes


def _isolated(plugins: dict[str, Any]) -> bool:
    return str(plugins.get("isolation") or "").strip().lower() == "host"


def _samples(settings: Settings, found: list) -> set[str]:
    """Cover each sender's rules in each possible profile, including routes for one address of a domain."""
    people = set(settings.allow_from)
    people.update(one for one in settings.senders if settings.admits(one))
    people.update(route["user_id"] for route in found if isinstance(route, dict) and route.get("platform") == "gmail"
                  and isinstance(route.get("user_id"), str) and route["user_id"] == route["user_id"].lower()
                  and settings.admits(route["user_id"]))
    for domain in settings.allowed_domains:
        # An exact sender or route must not mask the rules for the rest of this domain.
        sample = f"anybody@{domain}"
        while sample in people or sample == settings.address:
            sample = "x" + sample
        people.add(sample)
    return people


def _skill_roots(home: Path) -> tuple[Path, ...]:
    """Like Hermes's skill_utils, but protect even folders that have yet to be created."""
    skills = _read(home, "skills")
    roots = []
    for key in ("create_dir", "external_dirs"):
        raw = skills.get(key)
        if raw is None:
            continue
        entries = raw if key == "external_dirs" and isinstance(raw, list) else [raw]
        for entry in entries:
            try:
                if not isinstance(entry, str):
                    raise ValueError
                entry = entry.strip()
                if not entry:
                    continue
                # A routed profile and the gateway process can have different HERMES_HOME values.
                if entry.startswith(("$HERMES_HOME/", "${HERMES_HOME}/")):
                    roots.append(expand_path(entry, home).resolve())
                path = os.path.expandvars(entry)
                if path == "~" or path.startswith("~/"):
                    path = os.path.expandvars("${HOME}") + path[1:]
                if key == "external_dirs" and "$" in path:
                    continue  # Hermes skips entries with undefined variables.
                if "$" in path or path.startswith("~") or not path:
                    raise ValueError
                roots.append((home / path).resolve())
            except (ValueError, OSError, RuntimeError):
                raise ConfigError(f"skills.{key}: give a path the gateway can resolve to check terminal rules") from None
    return tuple(roots)


def check(settings: Settings, services: Services) -> list:
    """Return the routes for this connection. ConfigError when they are wrong for anybody the lists admit."""
    found = _routes(services)
    folders = {}
    for sender in _samples(settings, found):
        target = home(settings, services, sender, found)
        rules = settings.tools_for(sender)
        if rules.scripts or rules.commands:
            if target not in folders:
                folders[target] = _skill_roots(target), _read(target, "terminal").get("cwd")
            check_terminal(rules, target, *folders[target])
    return found
