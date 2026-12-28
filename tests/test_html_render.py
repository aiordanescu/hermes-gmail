import re
import time
from html.parser import HTMLParser

import pytest

from gmail.html_render import to_html, to_text

TABLE = r"""Here is what I found:
| Product | Price | Rating | Shipping | Where |
|:--------|------:|:------:|----------|-------|
| [Example Audio QuietBuds Pro 2 Wireless Noise Cancelling Earbuds, Black](https://shop.example.com/p/quietbuds_pro_2?color=black&ref=a_b) | $249.99 | 4.6/5 | free | [Example Shop](https://shop.example.com/) |
| [Sample Sound S-5000 Over-Ear Headphones (2nd Gen)](https://www.example.org/dp/S5000_(2nd_gen)?th=1&psc=1) | **$1,299.00** | 4.8/5 | $5.99, 2-3 days | Sample Store |
| Placeholder P7 \| Special Edition | 199,00 € | 4.1/5 |
| [**Demo** D1](https://example.net/d1) | ~~$99~~ $79 | – | free | Demo & Co | sold out soon |
| `X-100` | $45 | n/a | | <b>Shop</b><br>second floor |
| Unbranded_long_model_name_without_any_space_ABCDEFGHIJKLMNOPQRSTUVWXYZ | $12 | 3.9/5 | $3 | https://example.com/a_b?x=1&y=(2) |
Prices were checked today."""


class Tree(HTMLParser):
    """Checks that every tag is closed in order, and collects tags, links and the cells of tables."""

    def __init__(self, html):
        super().__init__()
        self.open, self.tags, self.links, self.rows, self.styles = [], [], [], [], []
        self.feed(html)
        self.close()
        assert self.open == []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, tuple(name for name, _ in attrs)))
        self.styles.append((tag, dict(attrs).get("style") or ""))
        if tag not in ("br", "hr", "meta"):
            self.open.append(tag)
        if tag == "a":
            self.links.append([dict(attrs)["href"], ""])
        if tag == "tr":
            self.rows.append([])
        if tag in ("td", "th"):
            self.rows[-1].append("")

    def handle_endtag(self, tag):
        assert self.open.pop() == tag

    def handle_data(self, data):
        if "a" in self.open:
            self.links[-1][1] += data
        if "td" in self.open or "th" in self.open:
            self.rows[-1][-1] += data


def body(markdown):
    """What stands inside the outer <div>, without the styles."""
    html = to_html(markdown)
    Tree(html)
    inner = re.fullmatch(r"<!DOCTYPE html>.*?<body>\n<div [^>]*>\n(.*)\n</div>\n</body>\n</html>\n", html, re.DOTALL)[1]
    return re.sub(r' style="[^"]*"', "", inner)


# -- Tables -------------------------------------------------------------------


def test_a_price_comparison_in_html():
    tree = Tree(to_html(TABLE))
    assert [len(row) for row in tree.rows] == [6] * 7  # the extra cell got a column, the missing ones are empty
    assert tree.rows[0] == ["Product", "Price", "Rating", "Shipping", "Where", ""]
    assert tree.rows[3] == ["Placeholder P7 | Special Edition", "199,00 €", "4.1/5", "", "", ""]
    assert tree.rows[4] == ["Demo D1", "$99 $79", "–", "free", "Demo & Co", "sold out soon"]
    assert tree.rows[5][4] == "<b>Shop</b>second floor"
    assert tree.links == [
        ["https://shop.example.com/p/quietbuds_pro_2?color=black&ref=a_b",
         "Example Audio QuietBuds Pro 2 Wireless Noise Cancelling Earbuds, Black"],
        ["https://shop.example.com/", "Example Shop"],
        ["https://www.example.org/dp/S5000_(2nd_gen)?th=1&psc=1", "Sample Sound S-5000 Over-Ear Headphones (2nd Gen)"],
        ["https://example.net/d1", "Demo D1"],
        ["https://example.com/a_b?x=1&y=(2)", "https://example.com/a_b?x=1&y=(2)"]]
    html = body(TABLE)
    assert html.startswith("<p>Here is what I found:</p>") and html.endswith("<p>Prices were checked today.</p>")
    assert "<strong>$1,299.00</strong>" in html and "<strong>Demo</strong> D1</a>" in html and "<del>$99</del> $79" in html


def test_the_columns_of_a_table():
    cells = [style for tag, style in Tree(to_html(TABLE)).styles if tag == "td"][:6]
    assert ["nowrap" in style for style in cells] == [False, True, True, False, False, False]
    assert [re.search(r"text-align:(\w+)", style)[1] for style in cells[:4]] == ["left", "right", "center", "left"]
    assert "overflow-wrap:anywhere" in cells[0] and "min-width" in cells[0]
    unaligned = [style for tag, style in Tree(to_html("| a | b |\n|---|---|\n| x | $5 |")).styles if tag == "td"]
    assert ["text-align:right" in style for style in unaligned] == [False, True]


def test_a_price_comparison_in_text():
    assert to_text(TABLE) == """\
Here is what I found:

Example Audio QuietBuds Pro 2 Wireless Noise Cancelling Earbuds, Black (https://shop.example.com/p/quietbuds_pro_2?color=black&ref=a_b)
  Price: $249.99
  Rating: 4.6/5
  Shipping: free
  Where: Example Shop (https://shop.example.com/)

Sample Sound S-5000 Over-Ear Headphones (2nd Gen) (https://www.example.org/dp/S5000_(2nd_gen)?th=1&psc=1)
  Price: $1,299.00
  Rating: 4.8/5
  Shipping: $5.99, 2-3 days
  Where: Sample Store

Placeholder P7 | Special Edition
  Price: 199,00 €
  Rating: 4.1/5

Demo D1 (https://example.net/d1)
  Price: ~~$99~~ $79
  Rating: –
  Shipping: free
  Where: Demo & Co
  sold out soon

X-100
  Price: $45
  Rating: n/a
  Where: <b>Shop</b>, second floor

Unbranded_long_model_name_without_any_space_ABCDEFGHIJKLMNOPQRSTUVWXYZ
  Price: $12
  Rating: 3.9/5
  Shipping: $3
  Where: https://example.com/a_b?x=1&y=(2)

Prices were checked today.
"""


@pytest.mark.parametrize("markdown", ["a | b\n--|--\n1 | 2", "|a|b|\n|-|-|\n|1|2|", "  | a | b |\n  | :-: | --- |\n  | 1 | 2 |  "])
def test_ways_to_write_a_table(markdown):
    assert Tree(to_html(markdown)).rows == [["a", "b"], ["1", "2"]]


@pytest.mark.parametrize("markdown", ["a | b", "a | b\nc | d", "a | b\n---", "text\n--|--x", "| a |\n\n|---|"])
def test_what_is_no_table(markdown):
    assert "<table" not in to_html(markdown)


def test_a_table_without_rows():
    assert Tree(to_html("| a | b |\n|---|---|")).rows == [["a", "b"]]
    assert to_text("| a | b |\n|---|---|") == "a / b\n"


def test_a_header_with_fewer_columns_than_the_line_below():
    assert Tree(to_html("| a |\n|---|---|\n| 1 | 2 |")).rows == [["a", ""], ["1", "2"]]


# -- Links --------------------------------------------------------------------


@pytest.mark.parametrize("markdown, url, name", [
    ("[A & B](https://example.com/x?a=1&b=2)", "https://example.com/x?a=1&b=2", "A & B"),
    ("[Wiki](https://example.org/Foo_(bar)_baz)", "https://example.org/Foo_(bar)_baz", "Wiki"),
    ('[T](<https://example.com/x> "a title")', "https://example.com/x", "T"),
    ("[a [b] c](http://example.com)", "http://example.com", "a [b] c"),
    ("**[Bold](https://example.com/_a_)**", "https://example.com/_a_", "Bold"),
    ("![a picture](https://example.com/p.png)", "https://example.com/p.png", "a picture"),
    ("[](https://www.example.com/p)", "https://www.example.com/p", "example.com"),
    ("see https://example.com/page.", "https://example.com/page", "https://example.com/page"),
    ("(see https://example.com/x)", "https://example.com/x", "https://example.com/x"),
    ("<https://example.com/a_b_c>", "https://example.com/a_b_c", "https://example.com/a_b_c"),
    ("**https://example.com/a**", "https://example.com/a", "https://example.com/a"),
    ("[HTTPS](HTTPS://EXAMPLE.com/A)", "HTTPS://EXAMPLE.com/A", "HTTPS")])
def test_links(markdown, url, name):
    assert Tree(to_html(markdown)).links == [[url, name]]


@pytest.mark.parametrize("markdown", [
    "[x](javascript:alert(1))", "[x](data:text/html,x)", "[x](file:///etc/passwd)", "[x](//example.com)", "[x](/a)",
    "[x](mailto:alice@example.com)", "javascript:alert(1)", "ftp://example.com",
    "http://. and https://", "[x](https://)", "`https://example.com`", "```\nhttps://example.com\n```", "https://[::"])
def test_what_is_no_link(markdown):
    assert Tree(to_html(markdown)).links == []


def test_a_name_that_looks_like_another_address_shows_the_real_host():
    assert Tree(to_html("[https://bank.example.com/login](https://evil.example.net/)")).links == [
        ["https://evil.example.net/", "https://bank.example.com/login (evil.example.net)"]]
    assert Tree(to_html("[example.com](https://www.example.com/a)")).links == [["https://www.example.com/a", "example.com"]]


def test_a_link_cannot_leave_its_attribute():
    for markdown in ('https://example.com/"onclick="x', '[x](https://example.com/"onclick="x)', "[\"><script>](https://example.com)"):
        html = to_html(markdown)
        assert "<script" not in html and 'onclick="' not in html
        assert all(names in ((), ("href",), ("style",), ("charset",), ("name", "content")) for _, names in Tree(html).tags)


def test_links_in_text():
    assert to_text("[Shop](https://example.com/a_(b)?c=1&d=2), **[B](http://example.org)** and <https://example.net>") == (
        "Shop (https://example.com/a_(b)?c=1&d=2), B (http://example.org) and https://example.net\n")
    assert to_text("[https://example.com](https://example.com)") == "https://example.com\n"


# -- Lists and other blocks ---------------------------------------------------


def test_lists():
    assert body("- one\n* two") == "<ul><li>one</li><li>two</li></ul>"
    assert body("3. three\n4) four") == '<ol start="3"><li>three</li><li>four</li></ol>'
    assert body("1. a\n\n2. b") == '<ol start="1"><li>a</li></ol>\n<ol start="2"><li>b</li></ol>'
    assert body("1. **A**\n   - x\n   - y\n     more\n2. B") == (
        '<ol start="1"><li><strong>A</strong><ul><li>x</li><li>y<br>more</li></ul></li><li>B</li></ol>')
    assert body("1. a\n- b") == '<ol start="1"><li>a</li></ol><ul><li>b</li></ul>'
    assert body("Shops:\n- a") == "<p>Shops:</p>\n<ul><li>a</li></ul>"
    assert body("-5 degrees\n3.5 stars") == "<p>-5 degrees<br>3.5 stars</p>"


def test_lists_in_text():
    assert to_text("Two:\n1. **A**\n   - x [n](https://example.com)\n2. B\n   more") == (
        "Two:\n\n1. A\n   - x n (https://example.com)\n2. B\n   more\n")


def test_other_blocks():
    assert body("# A & B #\n## C#\n##### C\ntext") == "<h1>A &amp; B</h1>\n<h2>C#</h2>\n<h3>C</h3>\n<p>text</p>"
    assert body("a\nb\n\nc") == "<p>a<br>b</p>\n<p>c</p>"
    assert body("> a\n> **b**") == "<blockquote>a<br><strong>b</strong></blockquote>"
    assert body("a\n\n---\n\nb") == "<p>a</p>\n<hr>\n<p>b</p>"
    assert body("```python\n<x> & **y**\n\n| a |\n```\nz") == (
        "<pre><code>&lt;x&gt; &amp; **y**\n\n| a |</code></pre>\n<p>z</p>")
    assert body("```\nnever closed") == "<pre><code>never closed</code></pre>"
    assert body("") == ""


def test_other_blocks_in_text():
    assert to_text("# A **b**\n> q\n> r\n\n---\n```\n| x |\n```") == "A b\n\n> q\n> r\n\n--------------------\n\n| x |\n"
    assert to_text("") == "\n"


@pytest.mark.parametrize("markdown, html", [
    ("a **b** *c* _d_ ~~e~~ `f`", "a <strong>b</strong> <em>c</em> <em>d</em> <del>e</del> <code>f</code>"),
    ("***x***", "<strong><em>x</em></strong>"), ("2 * 3 * 4", "2 * 3 * 4"), ("a_b_c __init__ x*y*z", "a_b_c __init__ x*y*z"),
    (r"\*a\* \$5 1\. \\", r"*a* $5 1. \ ".strip()), ("`**a** <b>`", "<code>**a** &lt;b&gt;</code>"), ("a<br/>b", "a<br>b"),
    ("Fish & \"chips\" 'x'", "Fish &amp; &quot;chips&quot; &#x27;x&#x27;"), ("Mul\u021bumesc \u2713", "Mul\u021bumesc \u2713"),
    ("a\x00b\x08c\x7f\ud800d\te", "abcd\te"), ("a\r\nb\rc", "a<br>b<br>c")])
def test_inline(markdown, html):
    assert body(markdown) == f"<p>{html}</p>"


# -- The page -----------------------------------------------------------------


def test_html_in_the_answer_is_text():
    html = to_html("<script>x</script> <img src=x onerror=alert(1)>\n<style>a</style>\n<a href='javascript:x'>y</a>\n"
                   "| <iframe src=//example.com> |\n|---|\n| <form> |\n\n- <svg onload=x>\n\n# <object>\n\n```\n</code><script>\n```")
    assert {tag for tag, _ in Tree(html).tags} <= {
        "html", "head", "meta", "body", "div", "p", "br", "table", "thead", "tbody", "tr", "th", "td", "ul", "li", "h1", "pre", "code"}


def test_the_page_loads_nothing_and_sets_no_colors_of_its_own():
    styles = " ".join(style for _, style in Tree(to_html(f"# T\n\n{TABLE}\n\n> q\n\n---\n\n`c`")).styles)
    assert not re.search(r"url\(|background|(?<![-\w])color|position|expression", styles)
    assert 'name="viewport"' in to_html("x") and 'content="light dark"' in to_html("x")


def test_long_input_takes_no_time():
    start = time.monotonic()
    for text in ("`a`" * 60_000, "**a" * 60_000, "[" * 60_000, "[a](" * 40_000, "[a](https://(" * 15_000, "|" * 100_000 + "\n|-|",
                 " " * 100_000 + "x", "a|" * 20_000 + "\n" + "-|" * 20_000, "\\" * 100_000, "- " * 60_000, "> " * 60_000,
                 "https://example.com/" + ")" * 60_000, "<" * 60_000, "- a\n" * 20_000, "_a " * 60_000, "**a " * 30_000,
                 "~~a " * 30_000, "*" * 100_000, "[" + "a." * 50_000 + "](https://example.com)"):
        to_html(text)
        to_text(text)
    assert time.monotonic() - start < 20


def test_a_very_long_link_text_shows_the_host():
    assert "(example.com)</a>" in to_html(f"[{'word ' * 100}](https://example.com/x)")


def test_a_few_characters_make_no_endless_page():
    wide = "| a |\n|---|\n" + "| x |\n" * 80 + "|" + " y |" * 160
    page = to_html(wide)
    assert len(page) < 400_000 and page.count("y") >= 160 and to_text(wide).count("y") == 160
    long = "| a | b |\n|---|---|\n" + "|\n" * 20_000
    assert len(to_html(long)) < 100_000 and "<table" not in to_html(long)
