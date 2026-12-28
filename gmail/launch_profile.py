"""Hermes up to 1.1.2 cannot renew the gateway launch profile's sign-in once the process has opened
another profile. The SDK names the serving profile, not the one that started the gateway. When a released
Hermes has the fix, raise requires_hermes and delete this module with its callers.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_sdk import Services

ADVICE = ("Hermes up to 1.1.2 cannot renew a sign-in of the profile that started the gateway once it opens another"
          " profile. The mailbox needs another profile. Start the gateway in default and put the mailbox in a"
          " named profile. README: Several profiles")


def problem(services: "Services") -> str:
    """Why the sign-ins of this profile cannot be renewed, or ""."""
    from . import routes  # here, because sign_in also works where hermes_sdk is not installed
    default = services.profiles.active == "default"
    if not default and routes.standalone(services.profile_home):
        return "Remove gateway.standalone from the mailbox profile. " + ADVICE
    return ADVICE if default and routes.multiplexes(services, services.profile_home) else ""


def warning(services: "Services") -> str:
    """What depends on how the gateway is started and which profiles its web server opens."""
    if services.profiles.active != "default":
        return ("Start the gateway with hermes -p default gateway run. If you start it in this profile, Hermes"
                " cannot renew its sign-in once the gateway opens another profile.")
    if any(name != "default" for name in services.profiles.names):
        return ("There is another profile. Even if the gateway serves only this one, its web server can open the"
                " other one. " + ADVICE)
    return ""


def is_it(words: str) -> bool:
    """Whether Hermes refused a request for this reason. A second profile may appear while the gateway runs."""
    return "an internal profile-scoping bug" in words
