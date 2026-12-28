"""The reply as a finished mail, and a check of what Gmail made of it."""

import re
from collections.abc import Iterable, Mapping, Sequence
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formatdate, getaddresses
from pathlib import PurePath
from typing import Any

from .gmail_api import REPLY_ID_HEADER
from .gmail_parse import LOOP_HEADER, Mail, header_list
from .html_render import to_html, to_text

MAX_REFERENCES = 20
# The default line length would turn a long message id into an encoded word that no mail program recognizes.
_POLICY = policy.SMTP.clone(max_line_length=998)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]+")
# With limits, so that an answer full of brackets that never close takes no time either.
_IMAGE_RE = re.compile(r"!\[([^\]\n]{0,1000})\]\((https?://[^\s)]{1,4000})(?:[^\S\n][^)\n]{0,1000})?\)")
_LOCAL_IMAGE_RE = re.compile(r"!\[([^\]\n]{0,1000})\]\((?:data:[^()\[\]\s]*|(?!https?://)[^)\n]{0,4000})\)")
_MEDIA_TAG_RE = re.compile(r"(?<![\"'`])[\"'`]*MEDIA:\S+")


def without_files(answer: str, paths: Iterable[str]) -> str:
    """The answer without pictures and files, which a reply never carries. A picture on the web becomes a link to it;
    of a path on this machine at most the file's name is left."""
    text = _IMAGE_RE.sub(lambda found: f"[{found[1] or 'image'}]({found[2]})", answer)
    text = _MEDIA_TAG_RE.sub("", _LOCAL_IMAGE_RE.sub(r"\1", text))
    for path in sorted(paths, key=len, reverse=True):
        text = text.replace(path, PurePath(path).name)
    return text.strip()


def compose(address: str, to: str, mail: Mail, answer: str, reply_id: str, copies: Sequence[str] = ()) -> bytes:
    """The complete reply to ``mail``. ``to`` is its authenticated sender and ``copies`` are listed people; Reply-To of
    the mail plays no part."""
    subject = " ".join(_CONTROL_RE.sub(" ", mail.subject).split())
    reply = EmailMessage(policy=_POLICY)
    reply["From"] = address
    reply["To"] = to
    if copies:
        reply["Cc"] = ", ".join(copies)
    reply["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}".strip()
    reply["Date"] = formatdate()
    if mail.message_id:
        reply["In-Reply-To"] = mail.message_id
        earlier = [one for one in mail.references if one != mail.message_id]
        reply["References"] = " ".join([*earlier[-(MAX_REFERENCES - 1):], mail.message_id])
    reply["Auto-Submitted"] = "auto-replied"
    reply["X-Auto-Response-Suppress"] = "All"
    reply[LOOP_HEADER] = "1"
    reply[REPLY_ID_HEADER] = reply_id
    reply.set_content(to_text(answer))
    reply.add_alternative(to_html(answer), subtype="html")
    return reply.as_bytes()


def mismatch(sent: Mapping[str, Any], raw: bytes, thread_id: str) -> str:
    """What is wrong with the sent mail, by Gmail's own account of it, compared with ``raw``. "" when all is right."""
    wanted = message_from_bytes(raw, policy=_POLICY)
    found: dict[str, list[str]] = {}
    for name, value in header_list(sent):
        found.setdefault(name.lower(), []).append(value)

    def addresses(values: Iterable[str]) -> list[str]:
        return [address.lower() for _, address in getaddresses(list(values))]

    if "SENT" not in sent.get("labelIds", ()):
        return "not_in_sent"
    if sent.get("threadId") != thread_id:
        return "thread"
    if found.get("bcc") or sorted(addresses(found.get("cc", ()))) != sorted(addresses(wanted.get_all("Cc", []))):
        return "copies"
    for name in ("From", "To"):
        if addresses(found.get(name.lower(), ())) != addresses([wanted[name]]):
            return name.lower()
    for name in ("In-Reply-To", REPLY_ID_HEADER):
        if found.get(name.lower(), []) != wanted.get_all(name, []):
            return name.lower()
    return ""
