from pathlib import Path

import pytest

from gmail.config import load
from gmail.sender_auth import check

ALICE = "alice@example.com"
RECEIVED = ("from mail-sor-f41.google.com (mail-sor-f41.google.com. [209.85.220.41]) by mx.google.com with SMTPS id "
            "a1sor1.0.2026.01.01 for <agent@example.com> (Google Transport Security); Thu, 01 Jan 2026 10:00:00 -0800 (PST)")
SPF = ("spf=pass (google.com: domain of alice@example.com designates 209.85.220.41 as permitted sender) "
       "smtp.mailfrom=alice@example.com")
RESULTS = ('mx.google.com;       dkim=pass header.i=@example.com header.s=google header.b="aB1/x+=="; '
           f"arc=pass (i=1);       {SPF};       dara=neutral header.i=@example.com")


def verdict(results=RESULTS, *, sender=ALICE, drop=(), more=(), settings=None, **replaced):
    """The verdict on a good mail of alice after these changes. Header names are written with _ for -."""
    headers = {"Delivered-To": "agent@example.com", "Received": RECEIVED, "Return-Path": f"<{ALICE}>",
               "Authentication-Results": results, "MIME-Version": "1.0", "From": f"Alice Example <{sender}>",
               "Date": "Thu, 1 Jan 2026 10:00:00 -0800", "Message-ID": "<1@mail.example.com>", "Subject": "Hello",
               "To": "agent@example.com", "Content-Type": 'multipart/alternative; boundary="b"'}
    headers.update({name.replace("_", "-"): value for name, value in replaced.items()})
    pairs = [(name, value) for name, value in headers.items() if name not in drop and value is not None]
    extra = {"address": "agent@example.com", "allow_from": [ALICE], **(settings or {})}
    found = check([*pairs, *more], load(extra, Path("/srv/hermes")))
    assert bool(found.sender) != bool(found.reason)
    return found.sender or found.reason


def dkim(clause, **changes):
    return verdict(f"mx.google.com; {clause}; {SPF}", **changes)


def test_a_real_workspace_mail_passes():
    assert verdict() == ALICE


def test_a_domain_entry_admits_exactly_that_domain():
    domains = {"allow_from": ["bob@example.org"], "allowed_domains": ["example.com"]}
    assert verdict(settings=domains) == ALICE

    def other(domain):
        address = f"alice@{domain}"
        return verdict(RESULTS.replace("example.com", domain), sender=address, Return_Path=f"<{address}>", settings=domains)

    assert other("example.com") == ALICE
    for domain in ("mail.example.com", "notexample.com", "example.com.evil.org", "example.co", "xn--exmple-4nf.com",
                   "example.org"):
        assert other(domain) == "not_listed", domain


# -- From ---------------------------------------------------------------------


@pytest.mark.parametrize("value", [
    ALICE, f"<{ALICE}>", "ALICE@Example.COM", f"  Alice   <{ALICE}> ", f'"Example, Alice" <{ALICE}>', f'"A \\"x\\" <b>" <{ALICE}>',
    f"=?UTF-8?Q?Ana_=C8=98tefan?= <{ALICE}>", f"\u0218tefan <{ALICE}>", f"J. O'Neil <{ALICE}>",
    f'"mallory@evil.org" <{ALICE}>', f'"" <{ALICE}>'])
def test_ways_to_write_a_good_from(value):
    assert verdict(From=value) == ALICE


@pytest.mark.parametrize("value", [
    "", " ", "Alice", f"{ALICE}, mallory@evil.org", f"mallory@evil.org, {ALICE}", f"<{ALICE}> <mallory@evil.org>",
    f"<{ALICE}>, <{ALICE}>", f"Friends: {ALICE};", f"Friends:{ALICE};", "undisclosed-recipients:;",
    f"Alice (work) <{ALICE}>", f"{ALICE} (Alice)", f"Alice <{ALICE}> (x)", f"Alice <{ALICE}", f"Alice {ALICE}>",
    f"<@evil.org:{ALICE}>", f"<<{ALICE}>>", f'"Alice <{ALICE}>', f"Alice <{ALICE}>\r\n", f"Alice\r\n <{ALICE}>",
    f"Alice <{ALICE}\n>", f"Alice <{ALICE}>\nX: y", f"Alice\x00 <{ALICE}>", "Alice <alice@example.com\x00>",
    "=?utf-8?q?alice=40example=2Ecom?=", "<=?utf-8?q?alice?=@example.com>", "<alice@=?utf-8?q?example=2Ecom?=>",
    '<"alice"@example.com>', "<alice @example.com>", "<alice@ example.com>", "<alice@example.com.>", "<alice@example.com >",
    "<alice@ex\u0430mple.com>", "<al\u0131ce@example.com>", "<alice\u200b@example.com>", "<alice@example\u3002com>",
    "<alice@@example.com>", "<mailto:alice@example.com>", "<alice@[192.0.2.1]>", "[alice@example.com]"])
def test_an_unusual_from_is_refused(value):
    assert verdict(From=value) == "from"


@pytest.mark.parametrize("value", [
    "alice+x@example.com", "a.lice@example.com", "alice@mail.example.com", "alice@example.com.evil.org",
    "alice@notexample.com", "alice@xn--exmple-4nf.com", f'"{ALICE}" <mallory@evil.org>', "Alice <mallory@example.com>",
    "'alice'@example.com"])
def test_another_address_is_not_listed(value):
    assert verdict(From=value) == "not_listed"


def test_the_kelvin_sign_is_not_a_k():
    kate = {"allow_from": ["kate@example.com"]}
    assert verdict(From="<\u212aate@example.com>", settings=kate) == "from"


@pytest.mark.parametrize("name", ["From", "from", "FROM", "From ", " From"])
def test_a_second_from_is_refused(name):
    assert verdict(more=[(name, "mallory@evil.org")]) == "from"
    assert verdict(more=[(name, ALICE)]) == "from"


def test_no_from_or_our_own():
    assert verdict(drop=["From"]) == "from"
    assert verdict(From="agent@example.com") == "own_address"
    assert verdict(From="agent@example.com", settings={"allowed_domains": ["example.com"]}) == "own_address"


# -- The envelope -------------------------------------------------------------


@pytest.mark.parametrize("value, reason", [
    ("<>", "bounce"), (" <> ", "bounce"), ("", "return_path"), (None, "return_path"),
    ("<mallory@evil.org>", "return_path"), ("<alice+x@example.com>", "return_path"),
    ("<alice@mail.example.com>", "return_path"), (f"<{ALICE}> <mallory@evil.org>", "return_path"),
    (f"<{ALICE}>\r\n", "return_path"), (f"Alice <{ALICE}>", "return_path"), (f"<{ALICE}.>", "return_path"),
    ("<bounce+alice=example.com@example.com>", "return_path")])
def test_return_path(value, reason):
    assert verdict(Return_Path=value) == reason


def test_return_path_once_and_in_any_case():
    assert verdict(more=[("Return-Path", f"<{ALICE}>")]) == "return_path"
    assert verdict(Return_Path="<Alice@EXAMPLE.com>") == ALICE == verdict(Return_Path=ALICE)


def test_sender_header():
    assert verdict(Sender=f"Alice <{ALICE}>") == ALICE
    for value in ("bob@example.com", "", f"{ALICE}, bob@example.com", f"{ALICE}\n"):
        assert verdict(Sender=value) == "sender_header", value
    assert verdict(more=[("Sender", ALICE), ("Sender", ALICE)]) == "sender_header"


@pytest.mark.parametrize("value", [
    None, "from mx.google.com by mail.evil.org with SMTP; Thu, 01 Jan 2026 10:00:00 -0800",
    "from x (by mx.google.com with SMTP) by mail.evil.org; Thu, 01 Jan 2026 10:00:00 -0800",
    "from x by mx.google.com.evil.org with SMTP; Thu", "from x by evil.mx.google.com with SMTP; Thu",
    "from x by evil.org with SMTP; by mx.google.com ", 'from " by mx.google.com with SMTP; Thu'])
def test_the_mail_came_in_through_the_receiving_server(value):
    assert verdict(Received=value) == "received"


def test_other_received_headers_do_not_matter():
    assert verdict(more=[("Received", "by 2002:a05:6000:1 with SMTP id x; Thu"), ("Received", 'from "odd\\')]) == ALICE


# -- Automated mail -----------------------------------------------------------


@pytest.mark.parametrize("name, value, reason", [
    ("List-Id", "<news.example.com>", "list_mail"), ("List-Unsubscribe", "", "list_mail"), ("LIST-POST", "x", "list_mail"),
    ("Auto-Submitted", "auto-replied (vacation)", "automated"), ("Auto-Submitted", "auto-generated", "automated"),
    ("Auto-Submitted", "", "automated"), ("Auto-Submitted", "nope", "automated"), ("Precedence", "Bulk", "automated"),
    ("Precedence", "junk", "automated"), ("Precedence", " list ", "automated"), ("X-Autoreply", "yes", "automated"),
    ("X-Autorespond", "", "automated"), ("X-Auto-Response-Suppress", "All", "automated"), ("X-Loop", "x", "automated"),
    ("Resent-From", "bob@example.com", "automated"), ("Feedback-ID", "1:2:3", "automated"),
    ("X-Hermes-Gmail-Gateway", "1", "own_reply"), ("x-hermes-reply-id", "abc", "own_reply")])
def test_automated_mail_is_refused(name, value, reason):
    assert verdict(more=[(name, value)]) == reason


def test_a_bounce_or_read_receipt_is_automated():
    assert verdict(Content_Type="Multipart/Report; report-type=disposition-notification") == "automated"


@pytest.mark.parametrize("name, value", [
    ("Auto-Submitted", "no"), ("Auto-Submitted", "No (a person wrote this)"), ("Precedence", "first-class"),
    ("Reply-To", "mallory@evil.org"), ("X-Priority", "1")])
def test_ordinary_headers_are_fine(name, value):
    assert verdict(more=[(name, value)]) == ALICE


# -- Authentication-Results ---------------------------------------------------


@pytest.mark.parametrize("clause", [
    "dkim=pass header.i=@example.com", "dkim=pass header.i=alice@example.com", "dkim=pass header.d=example.com",
    "dkim=pass header.i=@EXAMPLE.com header.d=Example.com", "DKIM=PASS Header.I=@example.com", "dkim/1=pass header.i=@example.com",
    "dkim=pass (2048-bit key (rsa)) header.i=@example.com", "dkim=pass reason=\"ok; dkim=fail\" header.i=@example.com",
    "dkim=fail header.i=@evil.org; dkim=pass header.i=@example.com",
    "dkim=pass header.i=@evil.org; dkim=pass header.i=@example.com; dkim=neutral (no key) header.i=@example.net",
    "dkim=pass header.i=@example.com; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=example.com",
    "dkim=pass header.i=@example.com; dmarc=none"])
def test_a_signature_of_the_domain_passes(clause):
    assert dkim(clause) == ALICE


@pytest.mark.parametrize("clause", [
    "dkim=none", "dkim=fail header.i=@example.com", "dkim=neutral (dkim=pass) header.i=@example.com",
    "dkim=policy header.i=@example.com", "dkim=passed header.i=@example.com", "dkim=pass",
    "dkim=pass header.from=example.com", "dkim=pass header.i=@evil.org", "dkim=pass header.d=evil.org",
    "dkim=pass header.i=@evil.org header.from=example.com", "dkim=pass header.i=@mail.example.com",
    "dkim=pass header.i=@mail.example.com header.d=example.com", "dkim=pass header.i=@example.com header.d=evil.org",
    "dkim=pass header.i=@evil.org header.d=example.com", "dkim=pass header.i=@notexample.com",
    "dkim=pass header.i=@example.com.evil.org", "dkim=pass header.i=@example.com.", "dkim=pass header.i=@xn--exmple-4nf.com",
    "dkim=pass header.i=@evil.org@example.com", "dkim=pass header.i=alice@example.com@evil.org",
    'dkim=pass header.i="@example.com"', "dkim=pass header.b=@example.com", "dkim=pass header.s=example.com",
    "arc=pass (i=1 dkim=pass header.i=@example.com)", "arc=pass header.i=@example.com",
    "dkim-atps=pass header.i=@example.com", "x-dkim=pass header.i=@example.com", "(dkim=pass header.i=@example.com) arc=none",
    'arc=none reason="; dkim=pass header.i=@example.com;"', "dkim=fail reason=pass header.i=@example.com",
    "dara=pass header.i=@example.com"])
def test_anything_else_is_no_proof(clause):
    assert dkim(clause) == "dkim"


@pytest.mark.parametrize("result", ["fail", "FAIL", "temperror", "permerror", "quarantine", "bestguesspass"])
def test_dmarc_must_not_fail(result):
    assert dkim(f"dkim=pass header.i=@example.com; dmarc={result} (p=NONE) header.from=example.com") == "dmarc"


@pytest.mark.parametrize("results", [
    None, "", ";", "mx.google.com", "mx.google.com;", "mx.google.com; none", RESULTS.replace("mx.google.com", "mx.evil.org"),
    RESULTS.replace("mx.google.com", "mx.google.com.evil.org"), RESULTS.replace("mx.google.com", "evil.mx.google.com"),
    RESULTS.replace("mx.google.com", "mx.google.com."), RESULTS.replace("mx.google.com", "(mx.google.com) mx.evil.org"),
    RESULTS.replace("mx.google.com", "mx.evil.org mx.google.com"), RESULTS.replace("mx.google.com", "mx.google.com 2"),
    RESULTS.replace("mx.google.com;", "mx.google.com"), RESULTS.replace("mx.google.com", '"mx.google.com"'),
    RESULTS.replace(";       arc", ";\r\n arc") + "\n", RESULTS + "\x00", RESULTS + " \u0430=pass",
    RESULTS.replace("header.s=google", "header.s=goo\\gle"),
    # two verdicts where there should be one
    "mx.google.com; dkim=fail header.i=@example.com header.i=@example.com", f"{RESULTS}; {SPF}",
    f"{RESULTS}; dmarc=pass; dmarc=fail", "mx.google.com; dkim=fail dkim=pass header.i=@example.com",
    "mx.google.com; spf=pass dkim=pass header.i=@example.com", "mx.google.com; dkim=fail result=pass header.i=@example.com",
    "mx.google.com;; dkim=pass header.i=@example.com", "mx.google.com; dkim=pass garbage header.i=@example.com",
    # comments and quotes that do not end where they should
    f"{RESULTS} (", f"{RESULTS} )", f'{RESULTS} "', 'mx.google.com; dkim=pass header.b="x header.i=@example.com',
    'mx.google.com; dkim=pass header.b="x"y header.i=@example.com', "mx.google.com; dkim=pass (a (b) header.i=@example.com"])
def test_a_header_that_is_odd_in_any_way_counts_for_nothing(results):
    assert verdict(results) in ("auth_results", "dkim")
    if results not in ("mx.google.com", "mx.google.com;"):
        assert verdict(results) == "auth_results"


@pytest.mark.parametrize("local", [
    '"dmarc=pass header.from=example.com x"', '"x; dkim=pass header.i=@example.com; y"',
    '"x) dkim=pass header.i=@example.com (y"', '"x); dkim=pass header.i=@example.com; a=b (y"',
    '"x\\"); dkim=pass header.i=@example.com; a=b (\\"y"'])
def test_an_envelope_sender_that_imitates_a_verdict(local):
    results = (f"mx.google.com; dkim=pass header.i=@evil.org; spf=pass (google.com: domain of {local}@evil.org designates "
               f"192.0.2.1 as permitted sender) smtp.mailfrom={local}@evil.org")
    for spf_only in (False, True):
        assert verdict(results, settings={"accept_spf_only": spf_only}) == "auth_results"


def test_there_is_exactly_one_authentication_results():
    forged = ("Authentication-Results", RESULTS)
    assert verdict(drop=["Authentication-Results"]) == "auth_results"
    assert verdict(more=[forged]) == "auth_results"
    assert verdict("mx.google.com; dkim=fail header.i=@example.com", more=[forged]) == "auth_results"
    assert verdict("mx.evil.org; dkim=pass header.i=@example.com", more=[forged]) == "auth_results"
    assert verdict(more=[("authentication-results ", "mx.evil.org; none")]) == "auth_results"


def test_other_headers_are_never_evidence():
    assert verdict(drop=["Authentication-Results"], more=[
        ("ARC-Authentication-Results", f"i=1; {RESULTS}"), ("ARC-Seal", "i=1; cv=pass"), ("Received-SPF", f"pass {SPF}"),
        ("X-Google-DKIM-Signature", "v=1; d=example.com"), ("DKIM-Signature", "v=1; d=example.com"),
        ("X-Authentication-Results", RESULTS)]) == "auth_results"


def test_spf_counts_only_when_it_is_switched_on():
    for clause in ("dkim=none", "dkim=pass header.i=@evil.org"):
        assert dkim(clause) == "dkim"
        assert dkim(clause, settings={"accept_spf_only": True}) == ALICE


@pytest.mark.parametrize("clause, reason", [
    ("spf=softfail smtp.mailfrom=alice@example.com", "dkim"), ("spf=pass smtp.mailfrom=bob@example.com", "dkim"),
    ("spf=pass smtp.mailfrom=example.com", "dkim"), ("spf=pass smtp.helo=example.com", "dkim"), ("spf=pass", "dkim"),
    ("spf=pass (smtp.mailfrom=alice@example.com) smtp.mailfrom=x@evil.org", "dkim"),
    ("spf=pass smtp.mailfrom=alice@example.com; spf=pass smtp.mailfrom=x@evil.org", "auth_results"),
    ("spf=pass smtp.mailfrom=alice@example.com; dmarc=fail header.from=example.com", "dmarc")])
def test_spf_must_name_the_sender(clause, reason):
    assert verdict(f"mx.google.com; {clause}", settings={"accept_spf_only": True}) == reason


def test_another_receiving_server():
    server = {"authserv_id": "mx.example.net"}
    assert verdict(settings=server) == "received"
    assert verdict(RESULTS.replace("mx.google.com", "mx.example.net 1"), settings=server,
                   Received="from x by mx.example.net with ESMTPS; Thu") == ALICE


def test_a_huge_header_takes_no_time():
    for value in (" " * 200_000 + "x", '"' * 200_000, "(" * 200_000, "a=" * 100_000, "a=b " * 50_000 + '"'):
        assert verdict(From=value) == "from"
        assert verdict(f"mx.google.com; {value}") == "auth_results"
