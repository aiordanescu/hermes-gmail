"""Who wrote this message, decided from its headers alone.

The sender controls every header except the ones Google's receiving server adds, so there is one narrow way through and
everything unusual is refused. The proof is a DKIM signature of the exact domain in From, as that server reports it.
SPF alone proves less: it passes for every customer of a shared sending service.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .config import Settings, plain_address
from .gmail_api import REPLY_ID_HEADER
from .gmail_parse import LOOP_HEADER, one

# A tab is ordinary white space. Other control characters, line breaks included, have no business in these headers.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
# A bare address, or a name and one <address>. An unquoted @ , ; : ( or [ in the name would mean a second address, a
# group, a route or a comment.
_MAILBOX_RE = re.compile(r'(?:"(?:[^"\\]|\\.)*"|[^"\\<>()\[\]@,;:])*<([^<>\s]+)>|([^<>\s]+)')
_RETURN_PATH_RE = re.compile(r"<([^<>\s]*)>|([^<>\s]+)")
# method=result, then reason=... or type.property=value. Two verdicts in one clause do not fit.
_VALUE = r'(?:"[^"]*"|[^\s"]+)'
_CLAUSE_RE = re.compile(rf"([\w-]+)(?:/\d+)?\s*=\s*([\w-]+)((?:\s+(?:reason|[\w-]+\.[\w.-]+)={_VALUE})*)")
_PROPERTY_RE = re.compile(rf"([\w.-]+)=({_VALUE})")

_AUTOMATED = frozenset({"x-autoreply", "x-autorespond", "x-auto-response-suppress", "x-loop", "feedback-id"})


@dataclass(frozen=True, slots=True)
class Verdict:
    sender: str  # "" when refused
    reason: str  # "" when accepted, else a short code


def check(headers: Sequence[tuple[str, str]], settings: Settings) -> Verdict:
    sender = _mailbox(one(headers, "From"))
    if not sender:
        return Verdict("", "from")
    if sender == settings.address:
        return Verdict("", "own_address")
    if not settings.admits(sender):
        return Verdict("", "not_listed")
    reason = _automated(headers) or _envelope(headers, sender, settings) or _unproven(headers, sender, settings)
    return Verdict("" if reason else sender, reason)


def _mailbox(value: str | None, pattern: re.Pattern[str] = _MAILBOX_RE) -> str:
    """The one address in a header, or ""."""
    if value is None or _CONTROL_RE.search(value):
        return ""
    match = pattern.fullmatch(value.strip())
    return plain_address(match[1] or match[2] or "") if match else ""


def _automated(headers: Sequence[tuple[str, str]]) -> str:
    for name, value in headers:
        name, value = name.strip().lower(), value.strip().lower()
        if name in (LOOP_HEADER.lower(), REPLY_ID_HEADER.lower()):
            return "own_reply"
        if name.startswith("list-"):
            return "list_mail"
        if (name in _AUTOMATED or name.startswith("resent-")
                or name == "auto-submitted" and not re.fullmatch(r"no\s*(?:[(;].*)?", value)
                or name == "precedence" and value in ("bulk", "junk", "list")
                or name == "content-type" and value.startswith("multipart/report")):  # bounces and read receipts
            return "automated"
    return ""


def _envelope(headers: Sequence[tuple[str, str]], sender: str, settings: Settings) -> str:
    path = one(headers, "Return-Path")
    if path is not None and path.strip() == "<>":
        return "bounce"
    if _mailbox(path, _RETURN_PATH_RE) != sender:
        return "return_path"
    if any(name.strip().lower() == "sender" for name, _ in headers) and _mailbox(one(headers, "Sender")) != sender:
        return "sender_header"
    by = re.compile(rf"(?:^|\s)by {re.escape(settings.authserv_id)}(?:\s|$)")
    received = (_clauses(value) for name, value in headers if name.strip().lower() == "received")
    return "" if any(clauses and by.search(clauses[0]) for clauses in received) else "received"


def _unproven(headers: Sequence[tuple[str, str]], sender: str, settings: Settings) -> str:
    """"" when the receiving server vouches for the sender's domain, else why not."""
    server, *clauses = _clauses(one(headers, "Authentication-Results") or "") or [""]
    if server.lower().split() not in ([settings.authserv_id], [settings.authserv_id, "1"]):
        return "auth_results"
    if clauses and not clauses[-1].strip():  # a semicolon at the end
        clauses.pop()
    seen: dict[str, list[tuple[str, dict[str, str]]]] = {}
    for clause in clauses:
        match = _CLAUSE_RE.fullmatch(clause.strip())
        pairs = [(key.lower(), value) for key, value in _PROPERTY_RE.findall(match[3])] if match else []
        if not match or len(dict(pairs)) != len(pairs):
            return "auth_results"
        seen.setdefault(match[1].lower(), []).append((match[2].lower(), dict(pairs)))
    if len(seen.get("spf", [])) > 1 or len(seen.get("dmarc", [])) > 1:
        return "auth_results"
    if any(result not in ("pass", "none") for result, _ in seen.get("dmarc", [])):
        return "dmarc"
    domain = sender.partition("@")[2]
    if any(result == "pass" and _signed_by(found, domain) for result, found in seen.get("dkim", [])):
        return ""
    if settings.accept_spf_only and any(result == "pass" and plain_address(found.get("smtp.mailfrom", "")) == sender
                                        for result, found in seen.get("spf", [])):
        return ""
    return "dkim"


def _clauses(value: str) -> list[str] | None:
    """The header split at its semicolons, without (comments). None when it is odd in any way.

    The receiving server copies the envelope sender into a comment. With a quote or a backslash in there, two readers
    can disagree about where the comment ends, and the rest of it could then pass for a verdict.
    """
    if not value.isascii() or _CONTROL_RE.search(value) or "\\" in value:
        return None
    parts: list[list[str]] = [[]]
    depth, quoted = 0, False
    for char in value:
        if depth:
            if char == '"':
                return None
            depth += {"(": 1, ")": -1}.get(char, 0)
        elif quoted or char not in "();":
            parts[-1].append(char)
            quoted ^= char == '"'
        elif char == "(":
            depth = 1
            parts[-1].append(" ")
        elif char == ";":
            parts.append([])
        else:
            return None
    return None if depth or quoted else ["".join(part) for part in parts]


def _signed_by(found: dict[str, str], domain: str) -> bool:
    """Every identity the clause names is exactly this domain. Gmail reports header.i, other servers header.d."""
    names = [found[key] for key in ("header.i", "header.d") if key in found]
    return bool(names) and all(re.sub(r"^[^@]*@", "", name).lower() == domain for name in names)
