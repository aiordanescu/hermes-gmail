"""The agent's markdown as an HTML mail and as readable plain text.

The input is never treated as HTML: whatever reaches the page is escaped text or part of a tag written here. Styles are
inline and set no colors of their own, so a mail program's dark mode works. Nothing is loaded from anywhere.
"""

import html
import re
from collections.abc import Callable, Iterator
from urllib.parse import urlsplit

# Not allowed in HTML, or not encodable at all.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_FENCE_RE = re.compile(r"\s*(```|~~~)")
_HEADING_RE = re.compile(r"\s{0,3}(#{1,6})\s+(.*\S)")
_ITEM_RE = re.compile(r"(\s*)(?:[-*+•]|(\d{1,9})[.)])\s+(.*\S)")
_RULE_RE = re.compile(r"\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})")
_DELIMITER_RE = re.compile(r"(:?)-+(:?)")
# A price, a rating, a weight: short, and it starts with its number. "N/A" and dashes fit in such a column too.
_NUMBER_RE = re.compile(r"[^\w(]{0,3}(?:[A-Z]{2,3} ?)?\d.{0,13}|\W{0,3}|n/a", re.IGNORECASE)

MAX_COLUMNS, MAX_ROWS = 20, 500

_URL = r"https?://(?:[^\s<>\"()]|\([^\s<>\"()]*\))+"
# At the same place the earlier one wins. The limits are for a model going round in circles: without them every mark that
# is never closed is looked for up to the end of the text.
_INLINE = {kind: re.compile(pattern, re.IGNORECASE) for kind, pattern in {
    "escape": r"\\([\\`*_{}\[\]()#+.!|~$>-])",
    "code": r"`([^`\n]+)`",
    # A picture becomes a link too: nothing is loaded from outside.
    "link": rf"!?\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]\(\s*<?({_URL})>?(?:\s+\"[^\"\n]*\")?\s*\)",
    "bold": r"\*\*(\S(?:[^\n]{0,1000}?\S)?)\*\*(?!\*)",
    "struck": r"~~(\S(?:[^\n]{0,1000}?\S)?)~~",
    "italic": r"(?<![\w*])\*(\S(?:[^*\n]{0,1000}\S)?)\*(?![\w*])|(?<!\w)_(?!_)(\S(?:[^_\n]{0,1000}\S)?)_(?!\w)",
    "url": r"<(https?://[^\s<>\"]+)>|https?://[^\s<>\"]+",
    "break": r"<br\s*/?>",
}.items()}

_FONT = "font-family:Arial,Helvetica,sans-serif;font-size:16px;line-height:1.5"
_WRAP = "overflow-wrap:anywhere;word-break:break-word"
_MONO = "font-family:Menlo,Consolas,monospace;font-size:14px"
_LINE = "1px solid #999999"


# -- Blocks -------------------------------------------------------------------


def _blocks(markdown: str) -> Iterator[tuple]:
    """``("text" | "quote" | "code", lines)``, ``("heading", level, text)``, ``("rule",)``,
    ``("list", [[indent, number or None, text], ...])`` or ``("table", alignments, rows)``."""
    lines = _CONTROL_RE.sub("", markdown.replace("\r\n", "\n").replace("\r", "\n")).split("\n")
    at = 0

    def take(wanted: Callable[[str], object]) -> list[str]:
        nonlocal at
        start = at
        while at < len(lines) and wanted(lines[at]):
            at += 1
        return lines[start:at]

    while at < len(lines):
        line = lines[at]
        if fence := _FENCE_RE.match(line):
            at += 1
            yield "code", take(lambda text: text.strip() != fence[1])
            at += 1
        elif not line.strip():
            at += 1
        elif heading := _HEADING_RE.fullmatch(line.rstrip()):
            at += 1
            text = heading[2].rstrip("#")  # "# Title #", but not "# C#"
            yield "heading", len(heading[1]), text.rstrip() if text.endswith(" ") else heading[2]
        elif _RULE_RE.fullmatch(line):
            at += 1
            yield ("rule",)
        elif alignments := _table_at(lines, at):
            head = _cells(line)
            at += 2
            rows = take(lambda text: "|" in text)
            if len(rows) > MAX_ROWS:  # no answer but a model going round in circles
                yield "code", rows
            else:
                yield "table", alignments, [head, *map(_cells, rows)]
        elif line.lstrip().startswith(">"):
            yield "quote", [re.sub(r"^\s*> ?", "", text) for text in take(lambda text: text.lstrip().startswith(">"))]
        elif _ITEM_RE.fullmatch(line.rstrip()):
            items: list[list] = []
            # A line that is set in belongs to the item above it.
            for text in take(lambda text: _ITEM_RE.fullmatch(text.rstrip()) or text.strip() and text[0] in " \t"
                             and not _FENCE_RE.match(text)):
                if item := _ITEM_RE.fullmatch(text.rstrip()):
                    items.append([len(item[1].expandtabs(4)), item[2] and int(item[2]), item[3]])
                else:
                    items[-1][2] += "\n" + text.strip()
            yield "list", items
        else:
            at += 1
            text = [line]
            while at < len(lines) and lines[at].strip() and not _starts_block(lines, at):
                text.append(lines[at])
                at += 1
            yield "text", text


def _starts_block(lines: list[str], at: int) -> bool:
    line = lines[at].rstrip()
    return bool(_FENCE_RE.match(line) or _HEADING_RE.fullmatch(line) or _RULE_RE.fullmatch(line)
                or _ITEM_RE.fullmatch(line) or line.lstrip().startswith(">") or _table_at(lines, at))


def _table_at(lines: list[str], at: int) -> list[str]:
    """The alignment of each column when a table starts here: a row with a pipe, then the row of dashes."""
    if at + 1 >= len(lines) or "|" not in lines[at] or "|" not in lines[at + 1]:
        return []
    marks = [_DELIMITER_RE.fullmatch(cell) for cell in _cells(lines[at + 1])]
    if not all(marks):
        return []
    return ["center" if mark[1] and mark[2] else "right" if mark[2] else "left" if mark[1] else "" for mark in marks]


def _cells(row: str) -> list[str]:
    row = row.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", row)]


def _square(rows: list[list[str]]) -> list[list[str]]:
    """Every row as wide as the widest. Cells the header has no column for are kept, empty ones at the end are not.
    What is too wide goes into the last column, so that a few characters cannot make an endless table."""
    rows = [[*row[:MAX_COLUMNS - 1], " ".join(filter(None, row[MAX_COLUMNS - 1:]))] if len(row) > MAX_COLUMNS else row
            for row in rows]
    width = max(max((number for number, cell in enumerate(row, 1) if cell), default=0) for row in rows)
    width = max(width, len(rows[0]))
    return [(row + [""] * width)[:width] for row in rows]


# -- Text inside a block ------------------------------------------------------


def _inline(text: str) -> Iterator[tuple[str, str, str]]:
    """``(kind, text, address)``, in order. Plain text has the kind ""."""
    at = 0
    # The next match of each kind stays valid until we pass it. Searching anew each time takes quadratic time.
    found = {kind: pattern.search(text) for kind, pattern in _INLINE.items()}
    while True:
        for kind, match in found.items():
            if match and match.start() < at:
                found[kind] = _INLINE[kind].search(text, at)
        kind, match = min(((kind, match) for kind, match in found.items() if match),
                          key=lambda pair: pair[1].start(), default=("", None))
        if match is None:
            yield "", text[at:], ""
            return
        yield "", text[at:match.start()], ""
        at = match.end()
        if kind == "link":
            yield "link", match[1], match[2]
        elif kind == "url":
            url = match[1] or _trimmed(match[0])
            if not match[1]:
                at = match.start() + len(url)
            yield "url" if _host(url) else "", url, url
        else:
            yield kind, next(filter(None, match.groups()), ""), ""


def _trimmed(url: str) -> str:
    """Without the punctuation that belongs to the sentence."""
    while url[-1] in ".,;:!?'*_~|" or url[-1] == ")" and url.count(")") > url.count("("):
        url = url[:-1]
    return url


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return ""


def _label(label: str, url: str) -> str:
    """The name of a link. One that looks like another address gets the real host behind it."""
    host = _host(url)
    if len(label) > 300:
        return f"{label} ({host})"
    shown = re.search(r"(?:https?://)?((?:[\w-]+\.)+[a-z]{2,})(?=[/:?\s]|$)", label, re.IGNORECASE)
    if shown and not f".{host}".endswith("." + shown[1].lower().removeprefix("www.")):
        return f"{label} ({host})"
    return label or host


# -- HTML ---------------------------------------------------------------------


def to_html(markdown: str) -> str:
    body = "\n".join(_html_block(*block) for block in _blocks(markdown))
    return ('<!DOCTYPE html>\n<html>\n<head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="color-scheme" content="light dark"></head>\n'
            f'<body>\n<div style="{_FONT};{_WRAP}">\n{body}\n</div>\n</body>\n</html>\n')


def _html(text: str, links: bool = True) -> str:
    out = []
    for kind, inner, url in _inline(text):
        if kind in ("link", "url") and links:
            name = _html(_label(inner, url), links=False) if kind == "link" else html.escape(inner)
            out.append(f'<a href="{html.escape(url)}">{name}</a>')
        elif kind in ("bold", "italic", "struck"):
            tag = {"bold": "strong", "italic": "em", "struck": "del"}[kind]
            out.append(f"<{tag}>{_html(inner, links)}</{tag}>")
        elif kind == "code":
            out.append(f'<code style="{_MONO}">{html.escape(inner)}</code>')
        elif kind == "break":
            out.append("<br>")
        else:
            out.append(html.escape(inner).replace("\n", "<br>"))
    return "".join(out)


def _html_block(kind: str, *block) -> str:
    if kind == "heading":
        level, text = min(block[0], 3), block[1]
        return f'<h{level} style="margin:20px 0 8px;font-size:{(22, 19, 17)[level - 1]}px">{_html(text)}</h{level}>'
    if kind == "code":
        code = html.escape("\n".join(block[0]))
        return f'<pre style="margin:12px 0;white-space:pre-wrap"><code style="{_MONO}">{code}</code></pre>'
    if kind == "rule":
        return f'<hr style="border:0;border-top:{_LINE};margin:16px 0">'
    if kind == "quote":
        inner = _html("\n".join(block[0]))
        return f'<blockquote style="margin:12px 0;padding-left:12px;border-left:3px solid #999999">{inner}</blockquote>'
    if kind == "list":
        return _html_list(block[0])
    if kind == "table":
        return _html_table(*block)
    text = _html("\n".join(block[0]))
    return f'<p style="margin:12px 0">{text}</p>'


def _html_list(items: list[list]) -> str:
    """Items set in deeper than the first one become a list inside the item above them."""
    out, at = [], 0
    ordered = items[0][1] is not None
    while at < len(items):
        indent, number, text = items[at]
        if at and (number is not None) != ordered:  # "-" after "1.": another list
            break
        end = at + 1
        while end < len(items) and items[end][0] > items[0][0] + 1:
            end += 1
        inner = _html_list(items[at + 1:end]) if end > at + 1 else ""
        out.append(f'<li style="margin:4px 0">{_html(text)}{inner}</li>')
        at = end
    tag = f'ol start="{items[0][1]}"' if ordered else "ul"
    rest = _html_list(items[at:]) if at < len(items) else ""
    return f'<{tag} style="margin:8px 0;padding-left:28px">{"".join(out)}</{tag[:2]}>{rest}'


def _html_table(alignments: list[str], rows: list[list[str]]) -> str:
    rows = _square(rows)
    styles = []
    for number, column in enumerate(zip(*rows)):
        numeric = all(_NUMBER_RE.fullmatch(_plain(cell)) for cell in column[1:])
        align = (alignments[number] if number < len(alignments) else "") or ("right" if numeric else "left")
        # Five columns just about fit on a phone. Where they don't, the table can be moved sideways.
        width = "white-space:nowrap" if numeric else f"min-width:{88 if number == 0 else 62}px;{_WRAP}"
        styles.append(f"padding:8px 5px;border-bottom:{_LINE};vertical-align:top;text-align:{align};{width}")

    def line(tag: str, row: list[str], more: str = "") -> str:
        cells = (f'<{tag} style="{style}{more}">{_html(cell)}</{tag}>' for style, cell in zip(styles, row))
        return f"<tr>{''.join(cells)}</tr>"

    body = "\n".join(line("td", row) for row in rows[1:])
    return ('<div style="overflow-x:auto;margin:12px 0">'
            '<table style="border-collapse:collapse;width:100%;font-size:14px">\n'
            f"<thead>{line('th', rows[0], ';border-bottom-width:2px')}</thead>\n"
            f"<tbody>\n{body}\n</tbody></table></div>")


# -- Plain text ---------------------------------------------------------------


def to_text(markdown: str) -> str:
    return "\n\n".join(_text_block(*block) for block in _blocks(markdown)).strip() + "\n"


def _plain(text: str) -> str:
    out = []
    for kind, inner, url in _inline(text):
        if kind == "link":
            name = _plain(inner)
            out.append(url if name in ("", url) else f"{name} ({url})")
        elif kind == "struck":
            out.append(f"~~{_plain(inner)}~~")  # without a mark an old price would read like a valid one
        elif kind == "break":
            out.append("\n")
        else:
            out.append(_plain(inner) if kind in ("bold", "italic") else inner)
    return "".join(out)


def _text_block(kind: str, *block) -> str:
    if kind == "heading":
        return _plain(block[1])
    if kind == "code":
        return "\n".join(block[0])
    if kind == "rule":
        return "-" * 20
    if kind == "quote":
        return "\n".join(f"> {line}".rstrip() for line in _plain("\n".join(block[0])).split("\n"))
    if kind == "list":
        lines = []
        for indent, number, text in block[0]:
            mark = " " * (indent - block[0][0][0]) + ("- " if number is None else f"{number}. ")
            lines.append(mark + _plain(text).replace("\n", "\n" + " " * len(mark)))
        return "\n".join(lines)
    if kind == "table":
        head, *rows = _square(block[1])
        return "\n\n".join(filter(None, (_text_row(head, row) for row in rows))) or _plain(" / ".join(head))
    return _plain("\n".join(block[0]))


def _text_row(head: list[str], row: list[str]) -> str:
    """A row as a small paragraph: the first cell, then one line for every other one that says something."""
    lines = []
    for name, cell in zip(head, row):
        value = ", ".join(filter(None, map(str.strip, _plain(cell).split("\n"))))
        if value and lines:
            value = f"  {_plain(name)}: {value}" if name else f"  {value}"
        lines += [value] if value else []
    return "\n".join(lines)
