"""Which profile runs a sender's mail. A sender with ``ignore_rules`` writes in a chat of their own,
``<mailbox>/clean``, and one ``gateway.profile_routes`` entry sends that chat to a clean profile.

hermes_sdk has no way to ask for the routes or for another profile's plugins, so both are read from the config files."""

from pathlib import Path
from typing import Any, Optional

from hermes_sdk import Services
from ruamel.yaml import YAML, YAMLError

from .config import ConfigError, Settings

PLUGIN = "gmail-platform"
_CLEAN = "/clean"
_WEIGHTS = {"user_id": 16, "chat_id": 4}  # Hermes takes the most specific route


def chat_id(settings: Settings, sender: str) -> str:
    return settings.address + _CLEAN * settings.ignores_rules(sender)


def mailbox(chat: str) -> str:
    return chat.removesuffix(_CLEAN)


def _read(home: Path, key: str) -> dict[str, Any]:
    try:
        section = (YAML(typ="safe").load(home / "config.yaml") or {}).get(key)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError, YAMLError) as exc:
        raise ConfigError(f"cannot read config.yaml of a profile ({type(exc).__name__})") from None
    return section if isinstance(section, dict) else {}


def _profile(gateway: dict[str, Any], own: str, chat: str, sender: str) -> str:
    """The profile Hermes picks for this mail, as gateway/profile_routing.py does."""
    routes = gateway.get("profile_routes") if gateway.get("multiplex_profiles") else None
    best, found = -1, own
    for route in routes if isinstance(routes, list) else ():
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


def home(settings: Settings, services: Services, sender: str) -> Path:
    """The home of the profile that runs this sender's mail, resolved. ConfigError when that is not the right one."""
    own_home, own = services.profile_home, services.profiles.active
    root = own_home if own == "default" else own_home.parent.parent
    clean = settings.ignores_rules(sender)
    profile = _profile(_read(root, "gateway"), own, chat_id(settings, sender), sender)
    if not clean:
        if profile != own:
            raise ConfigError(
                "a gateway.profile_routes entry sends mail of senders without ignore_rules to another profile")
        return own_home.resolve()
    if profile == own:
        raise ConfigError(
            "ignore_rules needs a clean profile. Set gateway.multiplex_profiles: true and add to"
            ' gateway.profile_routes: {name: gmail-clean, platform: gmail, chat_id: "<address of the mailbox>/clean",'
            " profile: <the clean profile>}")
    target = root if profile == "default" else root / "profiles" / profile
    plugins = _read(target, "plugins")
    names = {PLUGIN, Path(__file__).parent.name}
    if not names & set(plugins.get("enabled") or ()) or names & set(plugins.get("disabled") or ()):
        raise ConfigError(
            f"the profile that runs mail of senders with ignore_rules does not have the plugin {PLUGIN} enabled")
    return target.resolve()


def problem(settings: Settings, services: Services) -> Optional[str]:
    """What is wrong with the routes for anybody the lists admit."""
    try:
        for sender in [*settings.allow_from, *(f"anybody@{domain}" for domain in settings.allowed_domains)]:
            home(settings, services, sender)
        # An exact entry may differ from its domain.
        for sender in settings.senders:
            if not sender.startswith("@") and settings.admits(sender):
                home(settings, services, sender)
    except ConfigError as exc:
        return str(exc)
    return None
