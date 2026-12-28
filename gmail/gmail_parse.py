"""Gmail message resources (``users.messages.get``) in, plain text and attachment references out."""

import base64
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.header import decode_header
from email.utils import getaddresses
from html.parser import HTMLParser
from mimetypes import guess_extension
from typing import Any

LOOP_HEADER = "X-Hermes-Gmail-Gateway"  # on every reply we send; mail that carries it is never answered

MAX_TEXT_CHARS = 100_000
MAX_HTML_CHARS = 2_000_000
MAX_DEPTH = 30
MAX_NESTING = 200  # of HTML elements; what lies deeper keeps its text and loses its form
MAX_QUOTES = 10  # of quotes in quotes; the marks of deeper ones are left out
MAX_LINE = 1000  # a longer one introduces no quote
TRUNCATED_NOTE = "[The message is longer. The rest was left out.]"

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_MESSAGE_ID_RE = re.compile(r"<[!-;=?-~]{1,480}>")  # printable ASCII without space, < and >
# Characters that change how a name looks or where it points: separators, reserved ones, bidi and zero-width marks.
_UNSAFE_NAME_RE = re.compile(r'[<>:"|?*\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\ud800-\udfff]')


@dataclass(frozen=True, slots=True)
class Part:
    attachment_id: str  # "" when Gmail sent the content along in ``data``
    filename: str
    mime_type: str
    size: int
    data: bytes | None


@dataclass(frozen=True, slots=True)
class Mail:
    subject: str
    message_id: str  # "" when missing or malformed
    references: tuple[str, ...]  # well-formed ids, oldest first
    text: str
    truncated: bool  # the text then ends with TRUNCATED_NOTE
    parts: tuple[Part, ...]


# -- Headers ------------------------------------------------------------------


def header_list(resource: Mapping[str, Any]) -> list[tuple[str, str]]:
    return _headers(resource.get("payload") or {})


def _headers(part: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [(str(item.get("name", "")), str(item.get("value", ""))) for item in part.get("headers") or []]


def one(headers: Sequence[tuple[str, str]], name: str) -> str | None:
    """The value of a header that is there exactly once. "From " with a space counts as From."""
    values = [value for key, value in headers if key.strip().lower() == name.lower()]
    return values[0] if len(values) == 1 else None


def recipients(headers: Sequence[tuple[str, str]]) -> tuple[list[str], bool]:
    """The addresses in To and Cc as they stand there, and whether every header could be read. One that can't gives no
    address at all. The sender wrote them, so they prove nothing."""
    found: list[str] = []
    readable = True
    for value in (value for key, value in headers if key.strip().lower() in ("to", "cc")):
        try:
            addresses = [address for _, address in getaddresses([value]) if address]
        except Exception:  # the parser of the standard library has no error of its own; deep nesting ends its stack
            addresses = []
        readable = readable and bool(addresses)
        found += addresses
    return found, readable


def _decoded(value: str) -> str:
    """A header as one readable line."""
    if value.isascii():  # else Gmail decoded it already
        try:
            value = "".join(piece if isinstance(piece, str) else _characters(piece, charset or "")
                            for piece, charset in decode_header(value))
        except (HeaderParseError, ValueError):  # broken base64
            pass
    return " ".join(_CONTROL_RE.sub(" ", value).split())


def _characters(data: bytes, charset: str) -> str:
    """Gmail hands text over as UTF-8 and leaves the old charset in the header, so the header is asked second."""
    for name in ("utf-8-sig", charset):
        try:
            return data.decode(name)
        except (LookupError, ValueError):
            pass
    return data.decode("cp1252", errors="replace")


# -- Text and attachments -----------------------------------------------------


def parse(resource: Mapping[str, Any], *, keep_history: bool = False) -> Mail:
    """``keep_history`` leaves the quoted copy of our own last mail in the text."""
    headers = header_list(resource)
    subject = _decoded(one(headers, "Subject") or "")
    body = _Body()
    text = body.read(resource.get("payload") or {})
    long = len(text) > 4 * MAX_TEXT_CHARS  # with more quoted history than anybody reads
    text = _tidy(text[:4 * MAX_TEXT_CHARS])
    if not keep_history and not re.match(r"(?:fwd?|wg|tr|rv|enc|i)\s*:", subject, re.IGNORECASE):
        text = _without_history(text, _mailboxes(headers))
    truncated = body.incomplete or long or len(text) > MAX_TEXT_CHARS
    if truncated:
        text = f"{text[:MAX_TEXT_CHARS].rstrip()}\n\n{TRUNCATED_NOTE}".strip()
    message_ids = _MESSAGE_ID_RE.findall(one(headers, "Message-ID") or "")
    # Some programs send only In-Reply-To.
    references = one(headers, "References") or one(headers, "In-Reply-To") or ""
    return Mail(subject, message_ids[0] if len(message_ids) == 1 else "",
                tuple(dict.fromkeys(_MESSAGE_ID_RE.findall(references))), text, truncated, tuple(body.parts))


class _Body:
    """Walks the MIME tree once: returns the text to read and collects everything else."""

    def __init__(self) -> None:
        self.parts: list[Part] = []
        self.incomplete = False

    def read(self, part: Mapping[str, Any], depth: int = 0) -> str:
        mime = str(part.get("mimeType") or "").lower()
        children = part.get("parts") or []
        if depth > MAX_DEPTH:
            self.incomplete = True
            return ""
        if mime == "message/rfc822":
            return self._attached_message(part, children, depth)
        if mime.startswith("multipart/"):
            texts = [(str(child.get("mimeType")).lower(), self.read(child, depth + 1)) for child in children]
            texts = [(kind, text) for kind, text in texts if text.strip()]
            if mime == "multipart/alternative" and texts:
                return next((text for kind, text in texts if kind == "text/plain"), texts[-1][1])
            return "\n\n".join(text.strip("\n") for _, text in texts)
        if mime in ("text/plain", "text/html") and not part.get("filename") and not _is_attachment(part):
            return self._text(part, mime)
        self._collect(part, mime)
        return ""

    def _text(self, part: Mapping[str, Any], mime: str) -> str:
        body = part.get("body") or {}
        if not body.get("data"):  # Gmail keeps very long text out of the message, like an attachment
            self.incomplete = self.incomplete or bool(body.get("attachmentId"))
            return ""
        charset = re.search(r"charset\s*=\s*[\"']?([\w.:-]+)", one(_headers(part), "Content-Type") or "", re.IGNORECASE)
        text = _characters(_decode(body["data"]), charset[1] if charset else "")
        if mime == "text/plain":
            return text
        self.incomplete = self.incomplete or len(text) > MAX_HTML_CHARS
        return html_to_text(text[:MAX_HTML_CHARS])

    def _attached_message(self, part: Mapping[str, Any], children: Sequence[Mapping[str, Any]], depth: int) -> str:
        """A mail attached as a file. Its text is shown, set apart; its own attachments are not offered."""
        self._collect(part, "message/rfc822")
        inner = _Body()
        text = "\n\n".join(filter(None, (_tidy(inner.read(child, depth + 1)) for child in children)))
        self.incomplete = self.incomplete or inner.incomplete
        # Gmail puts the headers of the attached mail on the part or on its first child.
        headers = [pair for source in (part, *children[:1]) for pair in _headers(source)]
        subject = _decoded(one(headers, "Subject") or "")
        return f"[Attached message: {subject or 'no subject'}]\n{text}\n[End of the attached message]" if text else ""

    def _collect(self, part: Mapping[str, Any], mime: str) -> None:
        body = part.get("body") or {}
        data = _decode(body["data"]) if body.get("data") else None
        attachment_id = str(body.get("attachmentId") or "")
        if data is None and not attachment_id:
            return
        mime = mime if re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime, re.ASCII) else "application/octet-stream"
        name = _safe_name(str(part.get("filename") or ""), mime)
        self.parts.append(Part(attachment_id, name, mime, int(body.get("size") or 0), None) if data is None
                          else Part("", name, mime, len(data), data))


def _is_attachment(part: Mapping[str, Any]) -> bool:
    return (one(_headers(part), "Content-Disposition") or "").strip().lower().startswith("attachment")


def _decode(data: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except ValueError:
        return b""


def _safe_name(name: str, mime: str) -> str:
    """A bare file name: no folder, nothing invisible, at most 200 bytes with its ending kept."""
    name = re.split(r"[/\\]", _decoded(name))[-1]
    name = _UNSAFE_NAME_RE.sub("_", name).strip(". ")
    if not name:
        return "attachment" + (guess_extension(mime) or "")
    stem, dot, ending = name.rpartition(".")
    if not stem or len(ending) > 10:
        stem, dot, ending = name, "", ""
    room = 200 - len((dot + ending).encode())
    return stem.encode()[:room].decode(errors="ignore") + dot + ending


def _tidy(text: str) -> str:
    text = _CONTROL_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " "))
    return _spaced(line.rstrip() for line in text.split("\n"))


def _spaced(lines: Iterable[str]) -> str:
    """The lines with at most one empty line in a row."""
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")


# -- Quoted history -----------------------------------------------------------

_FORWARD_RE = re.compile(r"\s*(?:-{8,}\s*[^\s-].*[^\s-]\s*-{8,}|Begin forwarded message:)\s*")
# Both begin at the start of a word only: from every letter of a long one they would read to its end again.
_ADDRESS_RE = re.compile(r"(?<![^\s<>,;:\"()])[^\s<>,;:\"()@]+@[^\s<>,;:\"()]+")
_WITH_AT_RE = re.compile(r"(?<!\S)[^\s@]*@\S*")
_HEADER_LINE_RE = re.compile(r"[\s*]*[^\W\d_][\w -]{0,20}[\s*]*:(?:[\s*].*)?")


def _mailboxes(headers: Sequence[tuple[str, str]]) -> set[str]:
    """Our own address as this message has it. With several recipients in To there is no telling which one is us."""
    found = set()
    for name in ("Delivered-To", "To"):
        addresses = _ADDRESS_RE.findall(one(headers, name) or "")
        if len(set(addresses)) == 1:
            found.add(addresses[0].lower())
    return found


def _without_history(text: str, mailboxes: set[str]) -> str:
    """Cut the quoted copy of our own last mail from the end. Whatever quotes somebody else is news and stays."""
    lines = text.split("\n")
    quoted = [False] * (len(lines) + 1)  # from this line on there is a quote and nothing else
    empty = True
    for at in reversed(range(len(lines))):
        blank = not lines[at].strip()
        quoted[at] = quoted[at + 1] if blank else lines[at].startswith(">") and (empty or quoted[at + 1])
        empty = empty and blank
    for number, line in enumerate(lines):
        if len(line) > MAX_LINE:
            continue
        if _FORWARD_RE.fullmatch(line):
            break
        if (any(re.search(rf"(?<![\w.+-]){re.escape(address)}(?![\w-]|\.\w)", line.lower()) for address in mailboxes)
                and (start := _history_start(lines, quoted, number)) is not None):
            above = "\n".join(lines[:start]).rstrip()
            return above or text
    return text


def _history_start(lines: Sequence[str], quoted: Sequence[bool], number: int) -> int | None:
    """Where the quote begins that line ``number`` introduces, or None when it introduces none."""
    # Outlook: "From: <us>", then at least two more header lines. Everything below is the old mail.
    if _HEADER_LINE_RE.fullmatch(lines[number]) and (number == 0 or not _HEADER_LINE_RE.fullmatch(lines[number - 1])):
        following = lines[number + 1:number + 5]
        if sum(bool(_HEADER_LINE_RE.fullmatch(line)) for line in following) >= 2:
            start = number
            while start and re.fullmatch(r"\s*(?:[_-]{5,}.*)?", lines[start - 1]):
                start -= 1
            return start
    # Gmail, Apple Mail, Thunderbird: "On ... <us> wrote:", in any language and wrapped over up to three lines, then
    # nothing but quoted lines. An answer written between or below them keeps the quote.
    end = next((at for at in range(number, min(number + 3, len(lines))) if lines[at].rstrip().endswith(":")), None)
    if end is None or lines[number].startswith(">") or not quoted[end + 1]:
        return None
    # The date may have ended up on the line above. Any other line above is the answer itself.
    dated = re.search(r"\d", _WITH_AT_RE.sub("", " ".join(lines[number:end + 1])))
    return number - 1 if number and not dated and re.search(r"\d", lines[number - 1]) else number


# -- HTML ---------------------------------------------------------------------

_VOID = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})
_SKIPPED = frozenset({"head", "script", "style", "template", "title"})
_BLOCKS = frozenset({
    "address", "article", "blockquote", "div", "dl", "dt", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "li",
    "ol", "p", "pre", "section", "table", "tr", "ul"})
_SPACED = frozenset({"blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "ol", "p", "table", "ul"})
_UNCLOSED = frozenset({"li", "p", "td", "th", "tr"})  # the next one ends the one before
_HIDDEN_RE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d]*[1-9])", re.IGNORECASE)


def html_to_text(html: str) -> str:
    reader = _HtmlReader()
    reader.feed(html)
    reader.close()
    return reader.text()


class _HtmlReader(HTMLParser):
    """Readable text: links keep their address, quotes get "> ", text nobody would see is left out."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._open: list[tuple[str, int, bool, str]] = []  # tag, where its text starts, hidden, link address
        self._deeper = 0  # elements beyond MAX_NESTING that are open

    def text(self) -> str:
        while self._open:
            self._close_last()
        return self._from(0)

    def _from(self, start: int) -> str:
        return _spaced(line.strip(" ") for line in "".join(self._out[start:]).split("\n"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        if tag in _UNCLOSED and self._open and self._open[-1][0] == tag:
            self._close_last()
        self._break(tag)
        if tag in ("br", "hr"):
            self._out.append("\n")
        if tag in _VOID:
            return
        if len(self._open) >= MAX_NESTING:
            self._deeper += 1
            return
        hidden = (tag in _SKIPPED or "hidden" in attributes or bool(_HIDDEN_RE.search(attributes.get("style", "")))
                  or bool(self._open and self._open[-1][2]))
        self._open.append((tag, len(self._out), hidden, attributes.get("href", "").strip() if tag == "a" else ""))
        if tag == "li" and not hidden:
            self._out.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if self._deeper:
            self._deeper -= 1
        elif any(name == tag for name, *_ in self._open):
            while self._close_last() != tag:
                pass

    def handle_data(self, data: str) -> None:
        data = re.sub(r"[ \t\r\n\f]+", " ", data)
        if not (self._open and self._open[-1][2]) and not (data == " " and self._at_start()):
            self._out.append(data)

    def _at_start(self) -> bool:
        """Whether nothing stands on the current line yet."""
        return not self._out or self._out[-1] == "- " or self._out[-1].endswith("\n")

    def _break(self, tag: str) -> None:
        if tag in _SPACED and self._out and self._out[-1] != "- ":
            self._out.append("\n\n")
        elif tag in _BLOCKS and not self._at_start():
            self._out.append("\n")

    def _close_last(self) -> str:
        tag, start, hidden, link = self._open.pop()
        if hidden:
            return tag
        if tag in ("td", "th"):
            self._out.append("  ")
        elif tag == "blockquote" and sum(name == tag for name, *_ in self._open) < MAX_QUOTES:
            self._out[start:] = ["\n".join(f"> {line}".rstrip() for line in self._from(start).split("\n"))]
        elif link.lower().startswith(("http://", "https://")):
            label = "".join(self._out[start:]).strip()
            if label in link:  # the address itself, or a picture without any text
                self._out[start:] = [link] if label else []
            else:
                self._out.append(f" ({link})")
        self._break(tag)
        return tag
