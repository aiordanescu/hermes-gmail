import time
from email import message_from_bytes, policy

import pytest

import fake_gmail  # noqa: F401  (makes the plugin importable without Hermes)
from gmail import outbound
from gmail.gmail_api import REPLY_ID_HEADER
from gmail.gmail_parse import LOOP_HEADER, Mail

BOX, ALICE = "agent@example.com", "alice@example.com"


def asked(**changes):
    return Mail(**{"subject": "Hello", "message_id": "<one@example.com>", "references": (), "text": "Hi",
                   "truncated": False, "parts": (), **changes})


def reply(answer="Fine.", **changes):
    return message_from_bytes(outbound.compose(BOX, ALICE, asked(**changes), answer, "r-1"), policy=policy.default)


def test_the_headers():
    mail = reply(references=("<a@example.com>", "<b@example.com>"))
    assert (mail["From"], mail["To"], mail["Cc"], mail["Bcc"], mail["Reply-To"]) == (BOX, ALICE, None, None, None)
    assert (mail["Subject"], mail["In-Reply-To"]) == ("Re: Hello", "<one@example.com>")
    assert mail["References"] == "<a@example.com> <b@example.com> <one@example.com>"
    assert (mail["Auto-Submitted"], mail["X-Auto-Response-Suppress"]) == ("auto-replied", "All")
    assert (mail[LOOP_HEADER], mail[REPLY_ID_HEADER]) == ("1", "r-1")


def test_copies():
    many = [f"person-{number}@example.com" for number in range(200)]
    raw = outbound.compose(BOX, ALICE, asked(), "Fine.", "r-1", many)
    mail = message_from_bytes(raw, policy=policy.default)
    assert mail["To"] == ALICE and [one.addr_spec for one in mail["Cc"].addresses] == many
    one = outbound.compose(BOX, ALICE, asked(), "Fine.", "r-1", many[:1])
    for cc, problem in ((many[0].upper(), ""), (f"P <{many[0]}>", ""), (many[1], "copies"), (", ".join(many[:2]), "copies")):
        assert outbound.mismatch(header("Cc", cc), one, "t") == problem
    assert outbound.mismatch(SENT, one, "t") == "copies"
    sent = header("Cc", many[0])
    sent["payload"]["headers"].append({"name": "Bcc", "value": "eve@example.net"})
    assert outbound.mismatch(sent, one, "t") == "copies"


@pytest.mark.parametrize("subject, expected", [
    ("", "Re:"), ("Re: Hello", "Re: Hello"), ("RE: Hello", "RE: Hello"), ("Größe \u2028 für Ana", "Re: Größe für Ana"),
    ("Hello\r\nBcc: eve@example.net", "Re: Hello Bcc: eve@example.net")])
def test_the_subject(subject, expected):
    mail = reply(subject=subject)
    assert (mail["Subject"], mail["Bcc"]) == (expected, None)


def test_message_ids_stay_as_they_are():
    long = f"<{'x' * 300}@example.com>"
    earlier = tuple(f"<{number}@example.com>" for number in range(40)) + (long,)
    raw = outbound.compose(BOX, ALICE, asked(message_id=long, references=earlier), "Fine.", "r-1")
    assert f"In-Reply-To: {long}\r\n".encode() in raw
    references = message_from_bytes(raw, policy=policy.default)["References"].split()
    assert len(references) == 20 and references[-2:] == ["<39@example.com>", long]
    without = reply(message_id="")
    assert without["In-Reply-To"] is without["References"] is None


def test_both_versions_of_the_text():
    mail = reply("Prices:\n\n| Item | Price |\n|---|---|\n| Tea & milk | 3 € |\n\nSee [the shop](https://example.org/a).")
    assert mail.get_content_type() == "multipart/alternative"
    plain, html = [mail.get_body((kind,)).get_content() for kind in ("plain", "html")]
    assert "Tea & milk" in plain and "https://example.org/a" in plain and "|--" not in plain
    assert "<table" in html and "Tea &amp; milk" in html and 'href="https://example.org/a"' in html


@pytest.mark.parametrize("answer, paths, expected", [
    ("See ![a chart](https://example.com/a.png \"x\").", [], "See [a chart](https://example.com/a.png)."),
    ("See ![](https://example.com/a.png)", [], "See [image](https://example.com/a.png)"),
    ("See ![chart](/srv/private/a.png)", [], "See chart"),
    ("It is at /srv/private/a.pdf now", ["/srv/private/a.pdf"], "It is at a.pdf now"),
    ("Here.\nMEDIA:/srv/private/a.pdf", ["/srv/private/a.pdf"], "Here."),
    ("Nothing to cut", [], "Nothing to cut")])
def test_files_and_pictures_are_left_out(answer, paths, expected):
    assert outbound.without_files(answer, paths) == expected


SENT = {"id": "s", "threadId": "t", "labelIds": ["SENT"], "payload": {"headers": [
    {"name": "From", "value": f"Agent <{BOX}>"}, {"name": "To", "value": ALICE.upper()},
    {"name": "In-Reply-To", "value": "<one@example.com>"}, {"name": REPLY_ID_HEADER, "value": "r-1"}]}}


def header(name, value):
    others = [one for one in SENT["payload"]["headers"] if one["name"] != name]
    return {**SENT, "payload": {"headers": [*others, {"name": name, "value": value}]}}


@pytest.mark.parametrize("sent, problem", [
    (SENT, ""), ({**SENT, "labelIds": ["DRAFT"]}, "not_in_sent"), ({**SENT, "threadId": "other"}, "thread"),
    (header("Cc", "eve@example.net"), "copies"), (header("Bcc", "eve@example.net"), "copies"),
    (header("To", f"{ALICE}, eve@example.net"), "to"), (header("From", "eve@example.net"), "from"),
    (header("In-Reply-To", "<two@example.com>"), "in-reply-to"),
    (header(REPLY_ID_HEADER, "r-2"), REPLY_ID_HEADER.lower())])
def test_the_check_of_what_was_sent(sent, problem):
    assert outbound.mismatch(sent, outbound.compose(BOX, ALICE, asked(), "Fine.", "r-1"), "t") == problem


def test_long_answers_take_no_time():
    start = time.monotonic()
    for text in ("![" * 50_000, "![a](https://example.com/x " * 5_000, "![a](http://a.b" * 7_000, "![a](data:" * 10_000,
                 "![a](data:x " * 10_000, "![a](x " * 15_000, "`" * 100_000, "\"MEDIA:" * 15_000):
        outbound.without_files(text, ["/srv/a.png"])
    assert time.monotonic() - start < 10
    assert outbound.without_files(f"See ![a](data:image/png;base64,{'A' * 50_000}) here", []) == "See a here"
