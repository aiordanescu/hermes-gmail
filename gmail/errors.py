"""What a failure means, above all for a send. Until Google may have acted on a request it is safe to ask again; after that
only a clear refusal says that nothing happened, and everything else is Ambiguous.

Errors carry a status and a short reason, never an address, a token or text of a mail.
"""

import json
import re
from collections.abc import Mapping

MAX_RETRY_AFTER = 300.0
_LIMIT_CODES = frozenset({"dailyLimitExceeded", "quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded",
                          "RESOURCE_EXHAUSTED"})


class ApiError(Exception):
    """Google refused the request, so it did nothing. ``status`` is 0 when there was no HTTP answer."""

    def __init__(self, status: int, reason: str = "", *, retry_after: float | None = None):
        super().__init__(f"{type(self).__name__} (HTTP {status or 'none'}{', ' if reason else ''}{reason})")
        self.status, self.reason, self.retry_after = status, reason, retry_after


class NotFound(ApiError):
    pass


class HistoryGone(ApiError):
    """The cursor is too old. The mail since then has to be listed."""


class AuthFailed(ApiError):
    """Somebody has to sign in again or repair something in Google Cloud."""


class RateLimited(ApiError):
    """Refused for now. ``retry_after`` is what Google asked for, at most ``MAX_RETRY_AFTER`` seconds."""


class Ambiguous(ApiError):
    """The request may have been carried out."""


class Unreachable(ApiError):
    """The request certainly never left."""


def error_code(body: bytes) -> str:
    """Google's short code for an error. Its message is left out: it can name addresses and projects."""
    try:
        code = json.loads(body)["error"]
        code = code["errors"][0]["reason"] if code.get("errors") else code["status"]
    except (ValueError, LookupError, TypeError, AttributeError):
        return ""
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z_]{1,40}", code) else ""


def refusal(status: int, headers: Mapping[str, str], body: bytes) -> ApiError:
    """The error for an answer other than 200."""
    code = error_code(body)
    if status == 404:
        return NotFound(status, code)
    if status == 429 or (status == 403 and code in _LIMIT_CODES):
        wait = next((value for name, value in headers.items() if name.lower() == "retry-after"), "")
        return RateLimited(status, code, retry_after=min(float(wait), MAX_RETRY_AFTER) if wait.isdecimal() else None)
    if status in (401, 403) or code == "failedPrecondition":  # the sign-in, the API or the account, never one mail
        return AuthFailed(status, code)
    if status >= 500 or status == 408:
        return Ambiguous(status, code)
    return ApiError(status, code)
