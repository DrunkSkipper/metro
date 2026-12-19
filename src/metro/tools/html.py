"""HTML → markdown, metro's own reader (2026-12-19, N15): the page's text with its structure kept —
headings, paragraphs, lists, code, links by their text, tables as rows — and the chrome dropped. The
stdlib's `html.parser` alone: no dependency, no network, no I/O here.

What is kept and why: a page fetched for an answer is read for its article. `nav`, `header`,
`footer`, `aside`, `script`, `style`, `form`, `noscript`, `svg`, the `hidden` attribute and the
`display:none`/`visibility:hidden` styles are dropped whole; `<main>` or `<article>` is preferred
when one carries enough of the page (a share of its text — a page whose main is a shell keeps
its body); `<pre>`/`<code>` keep their whitespace; a link keeps its text and its `href` in
brackets once (the same href again is text alone); a table is a row a line, cells joined by
` · `; `<br>`/`<p>`/block elements break the line; entities are decoded; the charset is read
from the `<meta>` or the `Content-Type` (utf-8 as the last resort, errors replaced).

The output is cut by the caller (`tools/fetch.MAX_RESULT`), not here: the reader is a pure
function of its input, and the test of it is a test of text.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

DROP = frozenset({"nav", "header", "footer", "aside", "script", "style", "form", "noscript", "svg", "iframe", "canvas"})
VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})
BLOCK = frozenset(
    {
        "address",
        "article",
        "blockquote",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "tfoot",
        "thead",
        "tr",
        "ul",
    }
)
HEADING = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####", "h6": "######"}
HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
MAIN_SHARE = 0.25  # `<main>`/`<article>` is the page when it holds this share of its text


class _Reader(HTMLParser):
    """One pass, two trees: the whole body and, separately, the first `<main>`/`<article>` — the
    page's text either way, so the caller can prefer the article when it is the page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []  # the whole document
        self.main: list[str] | None = None  # the first <main>/<article> as it is met
        self._stack: list[str] = []  # open tags, for the two trees' boundaries
        self._dropping = 0  # depth inside a dropped subtree: nothing is kept until it closes
        self._main_depth = 0  # inside the first <main>/<article>: its text is kept apart until it closes
        self._pre = 0  # depth inside <pre>/<code>: whitespace is kept whole
        self._li = 0  # list depth: a bullet a line
        self._cell = False  # inside <td>/<th>: the text joins the row, ` · ` between cells
        self._href: str | None = None  # the open <a>'s href
        self._link_text: list[str] = []
        self._seen_hrefs: set[str] = set()
        self._skip_ws = True  # leading whitespace of a block line is dropped; set by a newline, not by an inline tag

    # -- the two trees
    def _emit(self, text: str) -> None:
        self.out.append(text)
        if self._main_depth:
            self.main.append(text)

    def _newline(self) -> None:
        if self.out and not self.out[-1].endswith("\n"):
            self._emit("\n")

    # -- the parser's hooks
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag in DROP or "hidden" in a or HIDDEN_STYLE.search(a.get("style") or ""):
            self._dropping += 1
            return
        if self._dropping:
            return
        if tag in ("main", "article") and self.main is None:
            self.main = []
            self._main_depth = 1
        elif tag in ("main", "article") and self._main_depth:
            self._main_depth += 1
        if tag in VOID:
            if tag == "br":
                self._emit("\n")
            elif tag == "hr":
                self._newline()
                self._emit("---\n")
            elif tag == "img" and a.get("alt"):
                self._emit(f"[image: {a['alt']}]")
            return
        self._stack.append(tag)
        if tag in HEADING:
            self._newline()
            self._emit(HEADING[tag] + " ")
            self._skip_ws = True
        elif tag == "pre" or tag == "code":
            self._pre += 1
            if tag == "pre":
                self._newline()
                self._emit("```\n")
        elif tag == "li":
            self._newline()
            self._emit("  " * max(0, self._li - 1) + "- ")
        elif tag in ("ul", "ol"):
            self._newline()
            if self._li == 0:
                self._emit("\n")  # a list opens a block, a blank line before it as a heading's
            self._li += 1
        elif tag == "tr":
            self._newline()
        elif tag in ("td", "th"):
            self._cell = True
        elif tag == "a":
            self._href = a.get("href")
            self._link_text = []
        elif tag in BLOCK:
            self._newline()
            self._skip_ws = True

    def handle_endtag(self, tag: str) -> None:
        if self._dropping:
            if tag in DROP:
                self._dropping -= 1
            return
        if tag in VOID:
            return
        while self._stack and self._stack.pop() != tag:
            pass  # an unclosed inner tag closes here
        if tag == "a" and self._href is not None:
            href = self._href
            if href and href not in self._seen_hrefs and not href.startswith(("#", "javascript:", "mailto:")):
                self._seen_hrefs.add(href)
                self._emit(f" [{href}]")
            self._href = None
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)
            self._newline()
            self._emit("```")
            self._newline()
        elif tag == "code":
            self._pre = max(0, self._pre - 1)
        elif tag in ("ul", "ol"):
            self._li = max(0, self._li - 1)
            self._newline()
        elif tag in ("td", "th"):
            self._cell = False
            self._emit(" · ")
        elif tag in BLOCK or tag in HEADING:
            self._newline()
        if tag in ("main", "article") and self._main_depth:
            self._main_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._dropping or not data:
            return
        if self._href is not None:
            self._link_text.append(data)
        if self._pre:
            self._emit(data)
            return
        text = re.sub(r"\s+", " ", data)
        if self._skip_ws:
            text = text.lstrip()
        if text:
            self._emit(text)
            self._skip_ws = False  # a word was written: the next one keeps its leading space


def _squash(text: str) -> str:
    """The kept text as lines: no blank run longer than one, no trailing spaces, a final newline."""
    lines = [ln.rstrip() for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if not ln and out and not out[-1]:
            continue
        out.append(ln)
    return "\n".join(out).strip("\n") + "\n"


def html_to_markdown(html: str) -> str:
    """A page's text with its structure kept; `<main>`/`<article>` preferred when it is the page
    (`MAIN_SHARE` of the text) — the reader `Fetch` returns."""
    r = _Reader()
    r.feed(html)
    r.close()
    whole = _squash("".join(r.out))
    if r.main is not None:
        article = _squash("".join(r.main))
        if len(article) >= MAIN_SHARE * len(whole) and article.strip():
            return article
    return whole


def decode_html(body: bytes, content_type: str = "") -> str:
    """The body as text: the charset from `Content-Type`, then the `<meta charset>`, then utf-8 —
    errors replaced, never raised (a page is read, not parsed for its life)."""
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    encodings = [m.group(1)] if m else []
    head = body[:4096].decode("ascii", errors="replace")
    m2 = re.search(r'<meta[^>]+charset=["\']?([\w-]+)', head, re.I)
    if m2:
        encodings.append(m2.group(1))
    encodings.append("utf-8")
    for enc in encodings:
        try:
            return body.decode(enc, errors="replace")
        except LookupError:
            continue
    return body.decode("utf-8", errors="replace")
