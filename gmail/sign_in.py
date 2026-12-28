"""Google with the sign-ins that Hermes keeps.

plugin.yaml declares two OAuth clients, ``gmail`` and ``pubsub``. Hermes signs in, stores and refreshes the grants, and
puts the token on the requests it sends for us. No token ever gets here, and no file of a sign-in is read.
"""

from collections.abc import Callable, Mapping
from contextvars import copy_context
from typing import TYPE_CHECKING, Any

from . import launch_profile
from .config import sign_in_command
from .errors import Ambiguous, ApiError, AuthFailed, Unreachable

if TYPE_CHECKING:
    from hermes_sdk import OAuthResponse, Services

CLIENT_VARIABLES = ("GMAIL_OAUTH_CLIENT_ID", "GMAIL_OAUTH_CLIENT_SECRET")


class SignInNeeded(AuthFailed):
    """Nobody is signed in, or Google ended the sign-in. ``command`` is what a person has to run."""

    def __init__(self, command: str):
        super().__init__(0, "sign_in_required")
        self.command = command

    def __str__(self) -> str:
        return f"Hermes has no working sign-in for this. Run: {self.command}"


class WrongProfile(AuthFailed):
    """This Hermes cannot renew a sign-in of this profile. Signing in again would not help."""

    def __init__(self):
        super().__init__(0, "wrong_profile")

    def __str__(self) -> str:
        return launch_profile.ADVICE


class Account:
    """One of the two sign-ins. Safe from several threads.

    ``services`` is asked at every call: when Hermes loads its plugins again, a connection stays, but the services it was
    made with are dead.

    Make it where Hermes calls for the profile that has the sign-in. In a gateway with several profiles the context says
    whose client variables count: a new thread has none, and a reply is sent from the turn of the sender's profile."""

    def __init__(self, services: "Callable[[], Services]", client: str):
        self._services, self.client, self._context = services, client, copy_context()

    @property
    def command(self) -> str:
        try:
            return sign_in_command(self.client, self._services().cli_prefix)
        except Exception:  # only the words before "auth add" are at stake
            return sign_in_command(self.client)

    def status(self) -> Any:
        """The stored sign-in, an ``OAuthStatus``, without asking Google. SignInNeeded when there is none that works."""
        try:
            found = self._context.copy().run(self._services().oauth.status, self.client)
        except Exception as exc:
            raise self._error(exc, Unreachable) from None
        if found.state != "signed_in":
            raise SignInNeeded(self.command)
        return found

    def request(self, method: str, url: str, body: Mapping[str, Any] | None = None, *,
                timeout: float) -> "OAuthResponse":
        """One request, and whatever Google answers. When Google refuses the token with 401, and so did nothing, Hermes
        gets a new one and sends the request once more.

        AuthFailed: Hermes did not send it, or Google had refused the token. Ambiguous: everything else. Hermes says
        ``failed`` for a request that never left as well as for an answer that got lost."""
        try:
            return self._context.copy().run(
                self._services().oauth.request, self.client, method, url, json=body,
                headers={"Accept": "application/json"}, timeout=timeout)
        except Exception as exc:
            raise self._error(exc, Ambiguous) from None

    def _error(self, exc: Exception, otherwise: type[ApiError]) -> ApiError:
        """``OAuthError`` goes by its ``reason``, so that this module also works where hermes_sdk is not installed.
        Hermes writes its text for people and keeps secrets out of it. Of any other error only the type is passed on."""
        if launch_profile.is_it(str(exc)):
            return WrongProfile()
        reason = getattr(exc, "reason", "")
        words = " ".join(str(exc).split())[:200] if reason in ("refused", "failed") else type(exc).__name__
        if reason == "sign_in_required":
            return SignInNeeded(self.command)
        return AuthFailed(0, words) if reason == "refused" else otherwise(0, words)
