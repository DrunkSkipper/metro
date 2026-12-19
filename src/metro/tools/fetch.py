"""`Fetch` — a web page as text, a tool of metro's own (N15, 2026-12-19: the user, "add homebrew web fetch
to it"). Before it the web was three foreigners: an MCP server, and the endpoint's own `web_fetch` /
`web_search` — whose step's usage carries the tool's own reads (1.76M tokens billed under a 346k prompt)
and whose result nothing in metro bounds.

The contract:

- **A read, on the host.** `is_read_only`, so it runs beside its siblings and asks nothing — as a
  `Read` or a provider's own request. The sandbox has no network (`--network none`), so the request
  is the process's own over `httpx2`, never the model's shell; `plan` and read-only modes allow it as
  any read.
- **The rule, before the request** (`is_public`): `http`/`https` alone; a host that resolves to a
  loopback, private, link-local, reserved or unspecified address is refused — the answer names the
  address class, never the resolved IP (a DNS-rebinding answer is one resolution, judged once per
  hop). Every redirect hop is judged before it is followed (`MAX_REDIRECTS`); a `Location` to a
  refused host ends the fetch with the rule's word. Credentials in the URL are refused (a secret in a
  tool call is a secret on the wire).
- **Bounded**: `MAX_BODY` bytes read streamed and cut (a `Content-Length` over it is refused before a
  byte), `MAX_RESULT` chars of the result with a hint toward `offset`, `TIMEOUT_S` on the whole call.
  A picture comes back as an `ImageBlock` as `Read` of one does; anything else not text is described
  by its type, not shown.
- **Declared secrets are named** as every result is (`AgentLoop._redacted`): the page's own words are
  the model's to read, a declared value in them is not.

The HTML → markdown reader is `tools/html.py` (the stdlib's `html.parser`, the article preferred).
`raw: true` returns the body as it came, cut — for a feed, a JSON endpoint, a plain-text file.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx2

from metro.tools import ToolContext, ToolOutput, schema
from metro.tools.html import decode_html, html_to_markdown
from metro.types import ImageBlock

TIMEOUT_S = 20.0
MAX_BODY = 2 * 1024 * 1024  # bytes read of a body, streamed and cut
MAX_RESULT = 10_000  # the result's chars, as Bash's
MAX_REDIRECTS = 5
USER_AGENT = "metro/FETCH (+https://github.com/DrunkSkipper/metro)"
ACCEPT = "text/html, text/plain, text/markdown, application/json, application/xml, text/xml;q=0.9, */*;q=0.5"
PICTURES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
REFUSED_NOTE = (
    " — the rule: a fetch is a read of the public web; a host that resolves to a private, loopback or link-local address is refused"
)


@dataclass(slots=True)
class _Hop:
    status: int
    location: str | None
    content_type: str
    body: bytes


Resolve = Callable[[str], Awaitable[list[str]]]  # a host's addresses: the DNS, or a test's own


async def _resolve(host: str) -> list[str]:
    """The host's addresses, in the executor (a DNS query is blocking)."""
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return [str(ipaddress.ip_address(i[4][0])) for i in infos if i[4]]


def address_class(ip: str) -> str | None:
    """Why this address is refused, or None when it is the public web's."""
    a = ipaddress.ip_address(ip)
    if a.is_loopback:
        return "loopback"
    if a.is_private or a.is_link_local:
        return "private"
    if a.is_reserved or a.is_unspecified or a.is_multicast:
        return "reserved"
    if isinstance(a, ipaddress.IPv6Address) and (a.ipv4_mapped or a.sixtofour or a.teredo):
        return "private"  # a v4 address under a v6 spelling: judged by the v4 rule it hides
    return None


def _host_of(url: httpx2.URL) -> str:
    return (url.host or "").strip("[]").rstrip(".").lower()


async def is_public(url: httpx2.URL, resolve: Resolve | None = None) -> tuple[bool, str]:
    """The rule on one hop: the scheme and the resolved addresses. `False` carries the word.
    `resolve` is the DNS (the real one unless a test hands in its own — the suite has no network)."""
    if url.scheme not in ("http", "https"):
        return False, f"{url.scheme or 'no scheme'} is not http(s)"
    host = _host_of(url)
    if not host:
        return False, "no host"
    if host.endswith((".localhost", ".local", ".internal", ".home.arpa")):
        return False, "private"
    if url.username or url.password:
        return False, "credentials in the URL (a secret in a tool call is a secret on the wire)"
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    addresses = [str(literal)] if literal is not None else await (resolve or _resolve)(host)
    if not addresses:
        return False, "the host does not resolve"
    for ip in addresses:
        why = address_class(ip)
        if why:
            return False, f"{why} address"
    return True, ""


class Fetch:
    name = "Fetch"
    is_read_only = True
    description = (
        "Fetch a web page over http(s) and return its text: an HTML page as markdown (the article, "
        "its code blocks and links kept; navigation dropped), anything else as it came — plain text, "
        "JSON, a feed — or the raw body with `raw: true`. A picture comes back as an image. Bounded: "
        f"{MAX_BODY // (1024 * 1024)} MB of the body, {MAX_RESULT} chars of the result with `offset` "
        "to read further. Public hosts only: one that resolves to a private, loopback or link-local "
        "address is refused, credentials in the URL too; each redirect hop is judged. Read-only, so it "
        "runs beside its siblings and asks nothing — a shell `curl` does neither and has no network "
        "in the sandbox. Use it for a page, a document, a release note, a JSON endpoint; a search is "
        "not this tool's."
    )
    input_schema = schema(
        {
            "url": {"type": "string", "description": "the http(s) URL"},
            "raw": {"type": "boolean", "description": "the body as it came, not markdown (default false)"},
            "offset": {
                "type": "integer",
                "description": f"the char to start from when a result was cut (default 0; a page is at most {MAX_RESULT} a call)",
            },
            "max_chars": {
                "type": "integer",
                "description": f"cut the result at this many chars (default {MAX_RESULT})",
            },
        },
        ["url"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        return await self.fetch(args, transport=None, resolve=None)

    async def fetch(self, args: dict[str, Any], *, transport: Any = None, resolve: Resolve | None = None) -> ToolOutput:
        """The call, with the two seams a test replaces: the transport and the DNS."""
        try:
            url = httpx2.URL(str(args.get("url") or "").strip())
        except Exception as e:
            return ToolOutput(f"Fetch: not a URL — {e}", is_error=True)
        raw = bool(args.get("raw"))
        offset = max(0, int(args.get("offset") or 0))
        limit = max(200, min(int(args.get("max_chars") or MAX_RESULT), MAX_RESULT))
        hops = 0
        try:
            async with httpx2.AsyncClient(
                timeout=TIMEOUT_S,
                follow_redirects=False,
                headers={"user-agent": USER_AGENT, "accept": ACCEPT},
                transport=transport,
            ) as client:
                while True:
                    ok, why = await is_public(url, resolve)
                    if not ok:
                        return ToolOutput(f"Fetch: {why} — {url}{REFUSED_NOTE}", is_error=True)
                    async with client.stream("GET", url) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308) and (loc := resp.headers.get("location")):
                            hops += 1
                            if hops > MAX_REDIRECTS:
                                return ToolOutput(f"Fetch: more than {MAX_REDIRECTS} redirects — {url}", is_error=True)
                            url = url.join(loc)
                            continue
                        content_type = resp.headers.get("content-type", "")
                        length = resp.headers.get("content-length")
                        if length and length.isdigit() and int(length) > MAX_BODY:
                            cap, size = MAX_BODY // (1024 * 1024), int(length) // (1024 * 1024)
                            return ToolOutput(
                                f"Fetch: {resp.status_code} — the body is {size} MB, over the {cap} MB a fetch reads — {url}", is_error=True
                            )
                        body = bytearray()
                        async for chunk in resp.aiter_bytes():
                            body.extend(chunk)
                            if len(body) >= MAX_BODY:
                                break
                        hop = _Hop(resp.status_code, None, content_type, bytes(body))
                        break
        except httpx2.HTTPError as e:
            return ToolOutput(f"Fetch: {type(e).__name__} — {url}: {e}", is_error=True)
        except (TimeoutError, OSError) as e:
            return ToolOutput(f"Fetch: {type(e).__name__} — {url}: {e}", is_error=True)

        if hop.status >= 400:
            return ToolOutput(f"Fetch: {hop.status} — {url}\n{decode_html(hop.body[:2000], hop.content_type)}", is_error=True)

        mime = hop.content_type.split(";")[0].strip().lower()
        if mime in PICTURES and not raw:
            return ToolOutput(
                f"[image {mime}, {len(hop.body) // 1024} KB — {url}]",
                images=[ImageBlock(mime, _b64(hop.body), bytes=len(hop.body))],
            )
        if raw or (not mime.startswith("text/html") and mime not in ("application/xhtml+xml", "")):
            text = decode_html(hop.body, hop.content_type)
            kind = "raw" if raw else mime or "as it came"
        else:
            text = html_to_markdown(decode_html(hop.body, hop.content_type))
            kind = "markdown"
        # the offset is the page's own: the header line rides on every call, outside the count
        cut = text[offset : offset + limit]
        truncated = offset + limit < len(text)
        head = f"[{kind} · {mime or 'no type'} · {len(hop.body) // 1024} KB · {url}]\n"
        if offset:
            head += f"[from char {offset}]\n"
        note = f"\n… cut at {offset + limit} of {len(text)} chars — `offset: {offset + limit}` for the rest" if truncated else ""
        return ToolOutput(head + cut + note, truncated=truncated, summary=f"fetched {url} · {mime or '?'} · {len(hop.body) // 1024} KB")


def _b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")
