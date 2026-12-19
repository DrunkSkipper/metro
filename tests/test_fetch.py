"""`Fetch` (N15, 2026-12-19): a web page as text, metro's own tool — the rule before the request,
every redirect hop judged, the bounds, the cut; the HTML → markdown reader (`tools/html.py`). No network:
the transport is a mock, the DNS is the test's — the suite never reaches the web (`tests/conftest.py`)."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx2

from metro.tools import ToolContext
from metro.tools.fetch import Fetch, address_class, is_public
from metro.tools.html import decode_html, html_to_markdown

PAGE = b"""<!doctype html><html><head><title>A page</title></head><body>
<nav><a href="/">Home</a></nav>
<main><h1>The&nbsp;Title</h1><p>First <b>bold</b> para &amp; a <a href="/doc">link</a>.</p>
<pre><code>def f(x):\n    return x &lt; 2</code></pre><ul><li>one</li><li>two</li></ul></main>
<footer>(c) 2026</footer></body></html>"""
PUBLIC: dict[str, list[str]] = {"example.com": ["93.184.216.34"], "www.example.com": ["93.184.216.35"]}


async def dns(host: str) -> list[str]:
    return PUBLIC.get(host, [])


def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(root=tmp_path, write_roots=[tmp_path])


def transport(responses: dict[str, httpx2.Response] | list[httpx2.Response]) -> tuple[httpx2.MockTransport, list[httpx2.Request]]:
    """A mock transport answering by path (`{"/a": response}`), or by order (a list); every request recorded."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if isinstance(responses, list):
            return responses[len(seen) - 1]
        return responses[request.url.path]

    return httpx2.MockTransport(handler), seen


async def go(url: str, responses: dict | list, **args) -> tuple[object, list[httpx2.Request]]:
    t, seen = transport(responses)
    out = await Fetch().fetch({"url": url, **args}, transport=t, resolve=dns)
    return out, seen


# -- the reader


def test_the_reader_keeps_the_article_and_drops_the_chrome() -> None:
    """The page's text with its structure: the article preferred to the whole body when it is the page;
    navigation, the footer, style and script dropped; headings, code, lists and links kept — a link's
    href once, in brackets; entities decoded."""
    text = html_to_markdown(PAGE.decode())
    assert text == ("# The Title\nFirst bold para & a link [/doc].\n\n```\ndef f(x):\n    return x < 2\n```\n\n- one\n- two\n")
    assert "Home" not in text and "(c) 2026" not in text


def test_the_reader_s_spaces_survive_inline_tags_and_a_shell_main_is_not_preferred() -> None:
    """The whitespace rule: dropped at the start of a block line, kept between words across an inline
    tag (`bold</b> para`); `<main>` is the page only when it holds `MAIN_SHARE` of the text."""
    assert (
        html_to_markdown("<p>word<br>next · a <a href='x'>link</a>, comma · <i>it</i>'s</p>") == "word\nnext · a link [x], comma · it's\n"
    )
    body = "<main>menu</main>" + "<p>the real body</p>" * 30
    assert html_to_markdown(body).count("the real body") == 30
    hidden = html_to_markdown('<p>kept</p><p style="display:none">no</p><div hidden>no</div><script>no()</script>')
    assert hidden == "kept\n"


def test_decode_reads_the_charset_from_the_header_then_the_meta_then_utf8() -> None:
    body = "<html><head><meta charset='windows-1251'></head><body>привет</body></html>".encode("windows-1251")
    assert "привет" in decode_html(body) and "привет" in decode_html(body, "text/html; charset=windows-1251")
    assert decode_html(b"\xff\xfe bad", "text/plain; charset=utf-8") == "\ufffd\ufffd bad"  # replaced, never raised


# -- the rule


def test_address_class_names_why_an_address_is_refused() -> None:
    assert address_class("127.0.0.1") == "loopback" and address_class("10.0.0.1") == "private"
    assert address_class("169.254.169.254") == "private" and address_class("::1") == "loopback"
    assert address_class("::ffff:10.0.0.1") == "private" and address_class("0.0.0.0") == "private"  # unspecified: refused, by Python's word
    assert address_class("93.184.216.34") is None and address_class("2606:2800:220:1:248:1893:25c8:1946") is None


async def test_the_rule_refuses_schemes_credentials_and_private_hosts() -> None:
    """`http(s)` alone; credentials in the URL; a private, loopback or link-local resolution — by the
    address class, the resolved IP never named; a host that does not resolve; a `.localhost`/`.local` name."""
    assert await is_public(httpx2.URL("https://example.com/doc"), dns) == (True, "")
    assert (await is_public(httpx2.URL("ftp://example.com/x"), dns))[1] == "ftp is not http(s)"
    assert "credentials" in (await is_public(httpx2.URL("https://user:pw@example.com/"), dns))[1]
    assert (await is_public(httpx2.URL("http://127.0.0.1:8765/mcp"), dns))[1] == "loopback address"
    assert (await is_public(httpx2.URL("http://10.0.0.5/"), dns))[1] == "private address"
    assert (await is_public(httpx2.URL("http://169.254.169.254/latest/meta-data/"), dns))[1] == "private address"
    assert (await is_public(httpx2.URL("http://nosuch.example/"), dns))[1] == "the host does not resolve"
    assert (await is_public(httpx2.URL("http://printer.local/"), dns))[1] == "private"

    # a public name that resolves to a private address: the answer is the rule's, by the resolution
    async def rebinding(host: str) -> list[str]:
        return ["192.168.1.2"]

    assert (await is_public(httpx2.URL("http://example.com/"), rebinding))[1] == "private address"


# -- the tool


async def test_a_page_comes_back_as_markdown_bounded_and_cut(tmp_path: Path) -> None:
    out, seen = await go(
        "https://example.com/a", {"/a": httpx2.Response(200, content=PAGE, headers={"content-type": "text/html; charset=utf-8"})}
    )
    assert not out.is_error and not out.truncated
    assert out.content.startswith("[markdown · text/html · 0 KB · https://example.com/a]\n# The Title\n")
    assert "```" in out.content and "- one" in out.content and "Home" not in out.content
    assert seen[0].headers["user-agent"].startswith("metro/") and "text/html" in seen[0].headers["accept"]
    assert out.summary == "fetched https://example.com/a · text/html · 0 KB"


async def test_the_result_is_cut_with_a_way_on(tmp_path: Path) -> None:
    """The cut is on the page's text, the header line outside the count: `offset: 10000` lands where the
    first call stopped (a word's start, never mid-word), `[from char N]` says where the page resumed."""
    html = {"content-type": "text/html"}
    long = b"<main>" + b"<p>" + b"word " * 2200 + b"</p></main>"  # 11k on the page: two calls, no more
    out, _ = await go("https://example.com/long", {"/long": httpx2.Response(200, content=long, headers=html)})
    assert out.truncated and out.content.endswith("chars — `offset: 10000` for the rest") and len(out.content) < 10_200
    tail, _ = await go("https://example.com/long", {"/long": httpx2.Response(200, content=long, headers=html)}, offset=10000)
    assert not tail.truncated and "[from char 10000]\nword word" in tail.content
    again, _ = await go("https://example.com/long", {"/long": httpx2.Response(200, content=long, headers=html)}, offset=9999)
    assert again.content.endswith("d word word word word\n") and "[from char 9999]" in again.content  # the page's own offset, to the char


async def test_raw_and_other_types_come_as_they_came(tmp_path: Path) -> None:
    doc = json.dumps({"a": [1, 2]}).encode()
    out, _ = await go("https://example.com/api", {"/api": httpx2.Response(200, content=doc, headers={"content-type": "application/json"})})
    assert out.content == "[application/json · application/json · 0 KB · https://example.com/api]\n" + doc.decode()
    out, _ = await go("https://example.com/a", {"/a": httpx2.Response(200, content=PAGE, headers={"content-type": "text/html"})}, raw=True)
    assert out.content.startswith("[raw · text/html") and "<!doctype html>" in out.content


async def test_a_picture_comes_back_as_an_image(tmp_path: Path) -> None:
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
    out, _ = await go("https://example.com/p.png", {"/p.png": httpx2.Response(200, content=png, headers={"content-type": "image/png"})})
    assert out.images and out.images[0].media_type == "image/png" and base64.b64decode(out.images[0].data) == png
    assert out.content == "[image image/png, 0 KB — https://example.com/p.png]"


async def test_every_redirect_hop_is_judged_and_a_private_one_ends_the_fetch(tmp_path: Path) -> None:
    """The redirect is followed by the tool, each hop's host through the rule before it is requested: a
    `Location` to the public host goes on; one to a loopback address is refused, the hop never sent."""
    out, seen = await go(
        "http://example.com/old",
        {
            "/old": httpx2.Response(301, headers={"location": "https://www.example.com/new"}),
            "/new": httpx2.Response(200, content=PAGE, headers={"content-type": "text/html"}),
        },
    )
    assert not out.is_error and [str(r.url) for r in seen] == ["http://example.com/old", "https://www.example.com/new"]
    out, seen = await go(
        "http://example.com/old",
        {
            "/old": httpx2.Response(302, headers={"location": "http://127.0.0.1:8765/admin"}),
        },
    )
    assert out.is_error and "loopback address" in out.content and len(seen) == 1  # the second hop never sent


async def test_too_many_redirects_a_large_body_and_an_http_status(tmp_path: Path) -> None:
    loop = {"/r": httpx2.Response(302, headers={"location": "/r"})}
    out, seen = await go("http://example.com/r", loop)
    assert out.is_error and "more than 5 redirects" in out.content and len(seen) == 6
    out, seen = await go(
        "https://example.com/big", {"/big": httpx2.Response(200, content=b"x", headers={"content-length": str(3 * 1024 * 1024)})}
    )
    assert out.is_error and "3 MB, over the 2 MB" in out.content and len(seen) == 1
    out, _ = await go(
        "https://example.com/gone", {"/gone": httpx2.Response(404, content=b"not here", headers={"content-type": "text/plain"})}
    )
    assert out.is_error and out.content.startswith("Fetch: 404 — https://example.com/gone\nnot here")


async def test_a_private_url_is_refused_before_any_request_and_a_bad_url_named(tmp_path: Path) -> None:
    out, seen = await go("http://192.168.1.1/router", {})
    assert out.is_error and "private address" in out.content and seen == []
    out = await Fetch().run({"url": "::not a url"}, ctx(tmp_path))
    assert out.is_error and out.content.startswith("Fetch: not a URL")


async def test_the_tool_is_a_read_the_policy_allows_and_the_registry_offers(tmp_path: Path) -> None:
    """`Fetch` runs beside its siblings and asks nothing in every mode but `read-only`-with-plan: the
    class default of an `is_read_only` tool (`permissions.decide`), never a rule of its own."""
    from metro.config import DEFAULT_PERMISSIONS
    from metro.permissions import PermissionPolicy
    from metro.types import ToolCall

    assert Fetch.is_read_only and "public" in Fetch.description.lower()
    for mode in ("auto", "ask", "yolo", "plan", "read-only"):
        policy = PermissionPolicy(mode=mode, **DEFAULT_PERMISSIONS)  # type: ignore[arg-type]
        d = policy.decide(
            ToolCall("t", "Fetch", {"url": "https://example.com/"}),
            Fetch(),
            policy.ctx(tmp_path) if hasattr(policy, "ctx") else ToolContext(root=tmp_path),
        )
        assert type(d).__name__ == "Allow", (mode, d)
