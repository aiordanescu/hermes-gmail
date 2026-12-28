import base64
import time

import pytest

from gmail.gmail_parse import MAX_TEXT_CHARS, TRUNCATED_NOTE, header_list, html_to_text, one, parse, recipients


def encoded(data):
    return base64.urlsafe_b64encode(data.encode() if isinstance(data, str) else data).decode().rstrip("=")


def part(mime, data=None, *, filename="", headers=(), parts=None, attachment_id=None, size=None):
    body = {"size": size if size is not None else len(data or "")}
    if data is not None:
        body["data"] = encoded(data)
    if attachment_id:
        body["attachmentId"] = attachment_id
    found = {"mimeType": mime, "filename": filename, "body": body,
             "headers": [{"name": name, "value": value} for name, value in headers]}
    return {**found, "parts": parts} if parts is not None else found


def message(payload, **headers):
    values = {"From": "Alice <alice@example.com>", "To": "Agent <agent@example.com>", "Subject": "Hello", **headers}
    pairs = [{"name": name.replace("_", "-"), "value": value} for name, value in values.items()]
    return {"id": "1", "threadId": "1", "payload": {**payload, "headers": pairs + payload.get("headers", [])}}


def text_of(payload, **headers):
    return parse(message(payload, **headers)).text


def plain(text, **headers):
    return text_of(part("text/plain", text), **headers)


# -- Headers ------------------------------------------------------------------


def test_header_list_and_one():
    resource = message(part("text/plain", "x"), **{"X_Two": "a"})
    resource["payload"]["headers"].append({"name": "x-two ", "value": "b"})
    headers = header_list(resource)
    assert headers[0] == ("From", "Alice <alice@example.com>")
    assert one(headers, "subject") == "Hello"
    assert one(headers, "X-Two") is None and one(headers, "X-None") is None
    assert header_list({}) == header_list({"payload": None}) == header_list({"payload": {}}) == []


@pytest.mark.parametrize("raw, subject", [
    ("Hello", "Hello"), ("=?UTF-8?B?w45uIHNlYXJhIGFzdGE=?=", "\u00cen seara asta"), ("\u00cen seara asta", "\u00cen seara asta"),
    ("=?iso-8859-2?Q?=E3_=FE?= x", "\u0103 \u0163 x"), ("=?utf-8?q?a?= =?utf-8?q?b?=", "ab"), ("=?x-none?q?a=E9?=", "a\u00e9"),
    ("=?utf-8?q?a=0D=0ABcc:_x@example.org?=", "a Bcc: x@example.org"), ("a\u2028b\x85c\x00d\te", "a b c d e"),
    ("=?utf-8?b?!!!?=", "=?utf-8?b?!!!?="), ("", "")])
def test_subject_is_one_readable_line(raw, subject):
    found = parse(message(part("text/plain", "x"), Subject=raw)).subject
    assert found == subject or raw == "=?utf-8?b?!!!?=" and "\n" not in found


def test_recipients():
    found = recipients([("To", 'Agent <Agent@example.com>, "Doe, Bob" <bob@example.com>'), ("CC", "BOB@example.com, eve@example.net"),
                        ("cc", '"bob@example.com" <mallory@example.net>'), ("Bcc", "x@example.com"), ("Reply-To", "y@example.com"),
                        ("From", "z@example.com")])
    assert found == (["Agent@example.com", "bob@example.com", "BOB@example.com", "eve@example.net", "mallory@example.net"], True)
    assert recipients([]) == ([], True) and recipients([("To", "undisclosed-recipients:;")]) == ([], False)


@pytest.mark.parametrize("broken", ["(" * 2000 + ")" * 2000, "a:" * 5000, "", "bob@example.com <bob@example.com>"])
def test_a_header_that_cannot_be_read_spoils_no_other(broken):
    assert recipients([("Cc", broken), ("To", "agent@example.com")]) == (["agent@example.com"], False)


@pytest.mark.parametrize("value", ["a@example.com," * 8_000, "(" * 100_000, '"' * 100_000, "<" * 100_000, "a@" * 50_000, "\\" * 100_000,
                                   "(" * 50_000 + ")" * 50_000, "a:" * 50_000])
def test_odd_recipients_take_no_time(value):
    start = time.monotonic()
    recipients([("Cc", value)])
    assert time.monotonic() - start < 5


def test_message_ids():
    def ids(**headers):
        mail = parse(message(part("text/plain", "x"), **headers))
        return mail.message_id, mail.references

    assert ids() == ("", ())
    assert ids(Message_ID=" <a.b+c$1@mail.example.com> ", References="<1@example.com>\r\n <2@example.com> <1@example.com>") == (
        "<a.b+c$1@mail.example.com>", ("<1@example.com>", "<2@example.com>"))
    assert ids(In_Reply_To="<1@example.com>")[1] == ("<1@example.com>",)
    for bad in ("a@example.com", "<a b@example.com>", "<a@example.com", "<a\n@example.com>", "<\u0103@example.com>",
                "<a@example.com> <b@example.com>", "<" + "a" * 600 + ">", "<>"):
        assert ids(Message_ID=bad)[0] == "", bad
    assert ids(References="junk <1@example.com> <\x00> <a b>")[1] == ("<1@example.com>",)


# -- Which text ---------------------------------------------------------------


def test_plain_text_wins_over_html():
    both = part("multipart/alternative", parts=[part("text/plain", "plain"), part("text/html", "<p>html</p>")])
    assert text_of(both) == "plain"
    both["parts"].reverse()
    assert text_of(both) == "plain"
    both["parts"] = [part("text/plain", " \r\n"), part("text/html", "<p>html</p>")]
    assert text_of(both) == "html"


def test_nested_parts():
    mail = parse(message(part("multipart/mixed", parts=[
        part("multipart/related", parts=[
            part("multipart/alternative", parts=[part("text/plain", "The text"), part("text/html", "<b>no</b>")]),
            part("image/png", filename="logo.png", attachment_id="A1", size=10)]),
        part("application/pdf", filename="offer.pdf", attachment_id="A2", size=20),
        part("text/plain", "The footer"),
        part("text/plain", "not the body", filename="notes.txt"),
        part("text/plain", "nor this", headers=[("Content-Disposition", "Attachment")])])))
    assert mail.text == "The text\n\nThe footer" and not mail.truncated
    assert [(found.attachment_id, found.filename, found.mime_type, found.size, found.data) for found in mail.parts] == [
        ("A1", "logo.png", "image/png", 10, None), ("A2", "offer.pdf", "application/pdf", 20, None),
        ("", "notes.txt", "text/plain", 12, b"not the body"), ("", "attachment.txt", "text/plain", 8, b"nor this")]


def test_an_inline_picture_without_a_name():
    mail = parse(message(part("multipart/related", parts=[
        part("text/html", '<p>Look: <img src="cid:1"></p>'), part("image/jpeg", attachment_id="A1", size=5)])))
    assert mail.text == "Look:" and mail.parts[0].filename == "attachment.jpg"


@pytest.mark.parametrize("payload", [
    {}, part("text/plain"), part("text/plain", ""), part("text/plain", " \n\t"), part("multipart/mixed", parts=[]),
    part("multipart/alternative", parts=[]), part("text/html", "<html><head><title>x</title></head></html>"),
    part("text/plain", None, size=0)])
def test_empty_mail(payload):
    mail = parse(message(payload))
    assert (mail.text.strip(), mail.truncated, mail.parts) == ("", False, ())
    assert parse({}).subject == parse({}).text == ""


@pytest.mark.parametrize("data, charset", [
    ("M\u0103 g\u00e2ndesc la \u0219tiri \u0219i \u021bar\u0103".encode(), None),
    ("M\u0103 g\u00e2ndesc la \u0219tiri \u0219i \u021bar\u0103".encode(), "iso-8859-1"),  # converted by Gmail, header left as it was
    ("M\u0103 g\u00e2ndesc la \u0219tiri \u0219i \u021bar\u0103".encode("iso-8859-16"), '"ISO-8859-16"'),
    (b"\xef\xbb\xbf" + "M\u0103 g\u00e2ndesc la \u0219tiri \u0219i \u021bar\u0103".encode(), "utf-8")])
def test_romanian_in_any_charset(data, charset):
    headers = [("Content-Type", f"text/plain; charset={charset}; format=flowed")] if charset else []
    assert text_of(part("text/plain", data, headers=headers)) == "M\u0103 g\u00e2ndesc la \u0219tiri \u0219i \u021bar\u0103"


@pytest.mark.parametrize("charset", ["", "charset=", "charset=no-such-thing", "charset=rot13", "charset=undefined"])
def test_an_unknown_charset_still_gives_text(charset):
    payload = part("text/plain", b"caf\xe9 \x81", headers=[("Content-Type", f"text/plain; {charset}")])
    assert text_of(payload).startswith("caf\u00e9 ")


def test_broken_data_is_no_crash():
    assert text_of({"mimeType": "text/plain", "body": {"data": "a"}}) == ""


def test_control_characters_and_line_ends():
    assert plain("a\x00b\x1b[31m\r\nc \rd\u00a0e\n\n\n\nf\t\n") == "ab[31m\nc\nd e\n\nf"


def test_a_long_text_is_cut_and_says_so():
    mail = parse(message(part("text/plain", "x" * (MAX_TEXT_CHARS + 1))))
    assert mail.truncated and mail.text == "x" * MAX_TEXT_CHARS + "\n\n" + TRUNCATED_NOTE
    assert not parse(message(part("text/plain", "x" * MAX_TEXT_CHARS))).truncated
    kept_out = parse(message(part("text/plain", attachment_id="A1", size=9_000_000)))
    assert kept_out.truncated and kept_out.text == TRUNCATED_NOTE and kept_out.parts == ()


def test_an_attached_message_is_shown_apart():
    attached = part("message/rfc822", filename="old mail.eml", attachment_id="A9", size=99, parts=[
        part("multipart/mixed", headers=[("Subject", "Your order"), ("From", "shop@example.org")], parts=[
            part("text/plain", "It ships on Monday."), part("image/png", filename="x.png", attachment_id="A3")])])
    mail = parse(message(part("multipart/mixed", parts=[part("text/plain", "What is this?"), attached])))
    assert mail.text == ("What is this?\n\n[Attached message: Your order]\nIt ships on Monday.\n[End of the attached message]")
    assert [(found.filename, found.attachment_id) for found in mail.parts] == [("old mail.eml", "A9")]


def test_deep_nesting_ends():
    payload = part("text/plain", "deep")
    for _ in range(200):
        payload = part("multipart/mixed", parts=[payload])
    mail = parse(message(payload))
    assert mail.truncated and mail.text == TRUNCATED_NOTE


# -- File names ---------------------------------------------------------------


@pytest.mark.parametrize("name, safe", [
    ("photo.jpg", "photo.jpg"), ("../../etc/passwd", "passwd"), ("C:\\Users\\x\\a.png", "a.png"), ("/abs/a.png", "a.png"),
    ("..", "attachment.png"), ("a/", "attachment.png"), (".hidden", "hidden"), ("a\x00b\nc.png", "a b c.png"),
    ("x\u202egnp.exe", "x_gnp.exe"), ("a<b>:c|d?.png", "a_b__c_d_.png"), ("=?utf-8?b?Li4vxIMucG5n?=", "\u0103.png"),
    (" \u0219tiri 1.png ", "\u0219tiri 1.png"), ("\ud800.png", "_.png")])
def test_file_names(name, safe):
    mail = parse(message(part("multipart/mixed", parts=[part("image/png", filename=name, attachment_id="A")])))
    assert mail.parts[0].filename == safe


def test_a_long_file_name_keeps_its_ending():
    for name in ("\u0103" * 500 + ".jpeg", "a" * 500, "a." + "b" * 500):
        mail = parse(message(part("multipart/mixed", parts=[part("image/jpeg", filename=name, attachment_id="A")])))
        safe = mail.parts[0].filename
        assert 190 < len(safe.encode()) <= 200 and safe.endswith(name[-5:] if name.endswith(".jpeg") else name[-1])


def test_an_odd_type_is_just_bytes():
    mail = parse(message(part("multipart/mixed", parts=[part("image/png\r\nx", filename="a", attachment_id="A")])))
    assert mail.parts[0].mime_type == "application/octet-stream"


# -- HTML ---------------------------------------------------------------------


@pytest.mark.parametrize("html, text", [
    ("<p>a</p><p>b</p>", "a\n\nb"), ("a<br>b<br/>c", "a\nb\nc"), ("<div>a</div><div>b</div>", "a\nb"),
    ("<p>one\n  two&nbsp;&amp; \u0219i&#537;</p>", "one two\u00a0& \u0219i\u0219"), ("<p>a<p>b", "a\n\nb"),
    ("<ul><li>a<li>b</ul>c", "- a\n- b\n\nc"), ("<ul><li><p>a</p></li></ul>", "- a"),
    ("<table><tr><td>TV</td><td>$5</td></tr><tr><td>PC</td><td>$6</td></tr></table>", "TV  $5\nPC  $6"),
    ('<a href="https://example.com/x?a=1&amp;b=2">Shop</a>', "Shop (https://example.com/x?a=1&b=2)"),
    ('<a href="https://example.com/">example.com</a>', "https://example.com/"), ('<a href="mailto:a@example.com">A</a>', "A"),
    ('<a href="https://example.com/"><img src="x"></a>', ""), ('<a href="javascript:x">A</a>', "A"),
    ("<style>p{}</style><script>x</script><!-- c --><title>t</title>a", "a"), ("a &lt;b&gt; <unknown>c</unknown>", "a <b> c"),
    ('<div style="display:none">hidden<p>too</p></div>seen', "seen"), ('<span style="FONT-SIZE: 0px">x</span>y', "y"),
    ('<span style="font-size:0.9em">x</span>', "x"), ("<p hidden>x</p>y", "y"), ('<p style="display:none">x<p>y', "y"),
    ("a<blockquote>b<br><br>c<blockquote>d</blockquote></blockquote>e", "a\n\n> b\n>\n> c\n>\n> > d\n\ne"),
    ("</p></div>a</b>", "a"), ("<div><b>a", "a"), ("a < b", "a < b"), ("", "")])
def test_html(html, text):
    assert html_to_text(html) == text
    assert text_of(part("text/html", html)) == text.replace("\u00a0", " ")


# -- Quoted history -----------------------------------------------------------

GMAIL = """Thanks, and in black?

On Thu, Jan 1, 2026 at 10:00 AM Agent <agent@example.com> wrote:

> Here are three.
>
> On Thu, Jan 1, 2026 at 9:00 AM Alice <alice@example.com> wrote:
>> Find me headphones.
"""
OUTLOOK = """Thanks, and in black?

________________________________
From: Agent <agent@example.com>
Sent: Thursday, January 1, 2026 10:00 AM
To: Alice <alice@example.com>
Subject: Re: Headphones

Here are three.
"""


@pytest.mark.parametrize("text", [
    GMAIL, OUTLOOK, GMAIL.replace("Agent <agent@example.com> wrote", "Agent\n<agent@example.com> wrote"),
    GMAIL.replace("Agent <agent@example.com> wrote", "<\nagent@example.com> wrote"),
    GMAIL.replace("On Thu, Jan 1, 2026 at 10:00 AM Agent <agent@example.com> wrote:",
                  "\u00cen joi, 1 ian. 2026 la 10:00, Agent <agent@example.com> a scris:"),
    GMAIL.replace("On Thu, Jan 1, 2026 at 10:00 AM Agent <agent@example.com> wrote:",
                  "Am Do., 1. Jan. 2026 um 10:00 Uhr schrieb Agent <Agent@Example.com>:"),
    OUTLOOK.replace("________________________________\n", ""), OUTLOOK.replace("_" * 32, "-----Original Message-----"),
    OUTLOOK.replace("From:", "*From:*").replace("Sent:", "*Sent:*").replace("To:", "*To:*"),
    OUTLOOK.replace("From", "De la").replace("Sent", "Trimis").replace("To:", "C\u0103tre:").replace("Subject", "Subiect")])
def test_the_copy_of_our_own_mail_is_cut(text):
    assert plain(text, Subject="Re: Headphones") == "Thanks, and in black?"


def test_the_copy_stays_on_request():
    assert "Here are three." in parse(message(part("text/plain", GMAIL)), keep_history=True).text


def test_our_address_comes_from_the_message():
    assert plain(GMAIL, To="bob@example.org, agent@example.com", Delivered_To="agent@example.com") == "Thanks, and in black?"
    assert ">> Find me" in plain(GMAIL, To="bob@example.org, agent@example.com")
    assert ">> Find me" in plain(GMAIL, To="gent@example.com")


def test_html_history_is_cut_too():
    html = ('<div dir="ltr">Thanks, and in black?</div><br><div class="gmail_quote"><div class="gmail_attr">On Thu, Jan 1, 2026 at '
            '10:00 AM Agent &lt;<a href="mailto:agent@example.com">agent@example.com</a>&gt; wrote:<br></div>'
            '<blockquote class="gmail_quote"><p>Here are three.</p><ul><li>One</li></ul></blockquote></div>')
    assert text_of(part("text/html", html)) == "Thanks, and in black?"
    outlook = ('<p>Thanks, and in black?</p><div id="divRplyFwdMsg"><hr><b>From:</b> Agent &lt;agent@example.com&gt;<br><b>Sent:</b> '
               'Thursday<br><b>To:</b> Alice<br><b>Subject:</b> Re: x</div><div>Here are three.</div>')
    assert text_of(part("text/html", outlook)) == "Thanks, and in black?"


@pytest.mark.parametrize("text", [
    GMAIL.replace("agent@example.com", "bob@example.org"),  # what somebody else wrote is news to us
    OUTLOOK.replace("agent@example.com", "bob@example.org"),
    GMAIL + "\nIn black, please.",  # the answer is below the quote
    GMAIL.replace("> Here are three.", "> Here are three.\nThe second one!"),
    GMAIL.partition("\n\n")[2],  # nothing but the quote
    "Write to agent@example.com:\nplease", "To: agent@example.com\nis all it says",
    "Bob wrote this to you:\n\nFrom: Bob <bob@example.org>\nSent: Thursday\nTo: Agent <agent@example.com>\nSubject: x\n\nHi"])
def test_everything_else_is_kept(text):
    assert plain(text, Subject="Re: Headphones") == text.strip("\n")


def test_an_answer_right_above_the_quote_is_kept():
    text = GMAIL.replace("black?\n\nOn Thu", "black?\nOn Thu")
    assert plain(text) == "Thanks, and in black?"
    text = GMAIL.replace("On Thu, Jan 1, 2026 at 10:00 AM Agent <", "Agent <").replace("black?\n\n", "black?\n")
    assert plain(text) == "Thanks, and in black?"


@pytest.mark.parametrize("subject", ["Fwd: Headphones", "FW: x", "Fw:x", "WG: x", "TR : x"])
def test_a_forwarded_mail_is_kept_whole(subject):
    for text in (GMAIL, OUTLOOK):
        assert plain(text, Subject=subject) == text.strip("\n")


def test_a_forward_is_known_by_its_text_too():
    for line in ("---------- Forwarded message ---------", "---------- Mesaj redirec\u021bionat ----------", "Begin forwarded message:"):
        text = f"See below\n\n{line}\n{OUTLOOK.partition('_' * 32)[2].strip()}"
        assert plain(text, Subject="Re: Headphones") == text


def test_long_input_takes_no_time():
    start = time.monotonic()
    for text in (" " * 300_000 + "x", "\u00a0" * 300_000 + "x", "-" * 300_000, "<" * 100_000, "agent@example.com:\n" * 5_000,
                 "From: agent@example.com\n" * 5_000, "a " * 300_000, "\n" * 300_000 + "x"):
        plain(text)
    for html in ("<b>" * 100_000, "<p>x" * 100_000, "<blockquote>" * 2_000 + "x", "<b> </b>" * 100_000, "&nbsp;" * 200_000 + "x"):
        text_of(part("text/html", html))
    assert time.monotonic() - start < 20


@pytest.mark.parametrize("text", [
    "On Monday, agent@example.com wrote:\n" * 40_000, "On Monday, agent@example.com wrote:\n>" * 20_000,
    "On 1 May agent@example.com wrote:\n" + "> x\n" * 100_000, "-------- x" * 20_000, "From: agent@example.com\n" * 40_000,
    "Hi\n\nOn agent@example.com\n" + "a" * 400_000 + ":\n> old\n"])
def test_hostile_text_takes_no_time(text):
    start = time.monotonic()
    parse(message(part("text/plain", text)))
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("name", ["To", "Delivered-To"])
def test_a_hostile_address_takes_no_time(name):
    start = time.monotonic()
    parse(message(part("text/plain", "Hi"), **{name: "a" * 200_000}))
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("html", ["<div>" * 60_000, "<blockquote>x" * 40_000, "<b>x" * 50_000 + "</i>" * 50_000,
                                  "<div>" * 50_000 + "</div>" * 50_000])
def test_hostile_html_takes_no_time(html):
    start = time.monotonic()
    html_to_text(html)
    assert time.monotonic() - start < 2


def test_deep_html_keeps_its_text():
    assert html_to_text("<div>" * 500 + "deep" + "</div>" * 500 + "<p>after</p>") == "deep\n\nafter"
