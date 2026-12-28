"""One bug of Hermes up to 1.1.2, and everything this plugin does about it.

A gateway that serves several profiles cannot renew a sign-in of the ``default`` profile: Hermes does not find the client
variables of that profile then. The channel would stop within the hour, when the first access token has run out. The
profiles beside ``default`` are fine. hermes_sdk has no way to ask whether the running Hermes has the fix, so the setup
is refused. When a released Hermes has it, raise requires_hermes and delete this module with its callers.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_sdk import Services

ADVICE = ("Hermes up to 1.1.2 cannot renew a sign-in of the default profile while one gateway serves several profiles, so"
          " this mailbox needs another profile. Move platforms.gmail, the client variables, the sign-in and the store"
          " there; mail can still run in the default profile. README: Several profiles")
LATER = ("There is another profile. As soon as one gateway serves both, which Hermes switches on by itself, this mailbox"
         " will not connect. " + ADVICE)


def problem(services: "Services") -> str:
    """Why the sign-ins of this profile cannot be renewed, or ""."""
    from . import routes  # here, because sign_in also works where hermes_sdk is not installed
    default = services.profiles.active == "default"
    return ADVICE if default and routes.multiplexes(services, services.profile_home) else ""


def warning(services: "Services") -> str:
    """The same for a gateway that may serve several profiles from its next start on."""
    if services.profiles.active != "default" or problem(services):
        return ""
    folder = services.profile_home / "profiles"
    return LATER if folder.is_dir() and any((one / "config.yaml").is_file() for one in folder.iterdir()) else ""


def is_it(words: str) -> bool:
    """Whether Hermes refused a request for this reason. A second profile may appear while the gateway runs."""
    return "an internal profile-scoping bug" in words
