"""The sandbox's docker gate (`docker/sandbox/relay.py`) without Docker: a fake daemon on a unix socket, the
gate in front of it, and what a hostile client could send. The daemon's side — the wrapper's root, the drop
to the user, the socket behind the gate — is `test_sandbox.py`'s, against the real one.

What the read-only commands send is a recorded sample (2026-12-10, `notes/tools/docker_gate_probe.py --record`):
the list here is that sample, and nothing else is on it by design.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

RELAY = Path(__file__).parents[1] / "docker" / "sandbox" / "relay.py"


def ask_for(path: str, method: str = "GET") -> bytes:
    """A request head as the CLI sends one: a keep-alive the gate takes away."""
    return f"{method} {path} HTTP/1.1\r\nHost: docker\r\nConnection: Keep-Alive\r\n\r\n".encode()


SAMPLE = [  # what `version`, `ps`, `images`, `inspect`, `logs`, `info`, `system df`, `network ls`, `volume ls` sent
    "/_ping",
    "/version",
    "/info",
    "/system/df",
    "/containers/json",
    "/containers/metro-telegram/json",
    "/containers/ef656ac5e325a00af06db8001fe4f2779f85fb73bc2e95490d67dba3c789656f/logs",
    "/images/json",
    "/images/nosuchimage/json",
    "/networks",
    "/networks/nosuchname",
    "/volumes",
    "/volumes/nosuchname",
]
NOT_READS = [  # reads in Docker's own terms, each one a way out or a way to data: none of them is on the list
    "/events",  # a stream the CLI holds open (`stats`)
    "/containers/metro-telegram/archive?path=/etc/passwd",  # a file out of a container
    "/containers/metro-telegram/attach/ws",
    "/images/metro-telegram/get",  # an image, with whatever its layers hold
    "/build",
    "/exec/id/json",
]


@pytest.fixture(scope="module")
def relay() -> Any:
    spec = importlib.util.spec_from_file_location("metro_docker_relay", RELAY)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class Wire:
    """A fake daemon behind the gate, both on unix sockets in a short-lived directory of their own — a unix
    socket's path is capped at 104 bytes, and pytest's tmp on a Mac is longer. `seen` is every request head the
    daemon was handed (and anything the gate let through behind it); `gone` is set when a streaming client left."""

    def __init__(self, relay: Any, mode: str = "filter") -> None:
        self.relay, self.mode = relay, mode
        self.dir = Path(tempfile.mkdtemp(prefix="metro-relay-", dir="/tmp"))
        self.real, self.proxy = self.dir / "real.sock", self.dir / "proxy.sock"
        self.seen: list[str] = []
        self.log: list[str] = []
        self.gone = asyncio.Event()
        self.servers: list[asyncio.AbstractServer] = []

    async def __aenter__(self) -> Wire:
        self.servers.append(await asyncio.start_unix_server(self.daemon, path=str(self.real)))
        self.servers.append(
            await asyncio.start_unix_server(self.relay.Gate(str(self.real), self.mode, log=self.log.append).serve, path=str(self.proxy))
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        for s in self.servers:
            s.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def daemon(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            with contextlib.suppress(TimeoutError, asyncio.IncompleteReadError, OSError):
                data += await asyncio.wait_for(reader.read(4096), 0.05)  # anything the gate let through behind the head
        except (TimeoutError, asyncio.IncompleteReadError, OSError):
            return
        self.seen.append(data.decode("latin-1"))
        first = data.split(b"\r\n", 1)[0].decode("latin-1")
        body = json.dumps({"daemon saw": first}).encode()
        head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
        if b"/logs" in data:
            # a streamed log: chunked, a pause between the chunks; with `follow=1` it never ends on its own — the
            # gate closes it once the client is gone
            writer.write(head + b"Transfer-Encoding: chunked\r\n\r\n" + f"{len(body[:9]):x}\r\n".encode() + body[:9] + b"\r\n")
            await writer.drain()
            n = 0
            while b"follow=1" in data or n == 0:
                await asyncio.sleep(0.05)
                piece = body[9:] if n == 0 else f'{{"n": {n}}}'.encode()
                try:
                    writer.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                    if n == 0 and b"follow=1" not in data:
                        writer.write(b"0\r\n\r\n")  # the stream's end: the daemon's own close follows
                    await asyncio.wait_for(writer.drain(), 5)
                except (OSError, TimeoutError):
                    self.gone.set()  # the client left mid-stream: the gate closed the upstream
                    break
                n += 1
            writer.close()
            return
        writer.write(head + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()

    async def request(self, raw: bytes, *, whole: bool = True) -> bytes:
        reader, writer = await asyncio.open_unix_connection(str(self.proxy))
        writer.write(raw)
        await writer.drain()
        out = b""
        try:
            while True:
                chunk = await asyncio.wait_for(reader.read(65536), 5)
                out += chunk
                if not chunk or not whole:
                    break
        except (TimeoutError, OSError):
            pass
        writer.close()
        return out


def ok(out: bytes) -> bool:
    return b"200 OK" in out


def refused(out: bytes) -> bool:
    return b"403 Forbidden" in out and b"!host docker" in out


async def test_a_read_passes_and_the_daemon_is_asked_to_close(relay: Any) -> None:
    """Through the gate the daemon sees `Connection: close` and nothing of the client's keep-alive: that is
    how it learns the response is over, and how the CLI learns to open a new connection for its next request
    (Docker Desktop answered 500 to a half-close, and never closed on a keep-alive — measured)."""
    async with Wire(relay) as w:
        out = await w.request(ask_for("/_ping"))
        assert ok(out) and b'"daemon saw": "GET /_ping HTTP/1.1"' in out
        head = w.seen[0]
        assert "connection: close" in head.lower() and "keep-alive" not in head.lower()
        assert head.startswith("GET /_ping HTTP/1.1\r\nHost: docker\r\n")  # the rest as it came


@pytest.mark.parametrize("path", SAMPLE)
@pytest.mark.parametrize("prefix", ["", "/v1.56"])
async def test_the_recorded_reads_pass_as_they_came(relay: Any, path: str, prefix: str) -> None:
    async with Wire(relay) as w:
        out = await w.request(ask_for(prefix + path + "?all=1&verbose=0"))
        assert ok(out), out[:200]
        out = await w.request(ask_for(prefix + path, "HEAD"))
        assert ok(out), out[:200]  # the CLI's ping is a HEAD


@pytest.mark.parametrize("path", NOT_READS)
async def test_what_docker_calls_reads_but_are_not_on_the_list_is_refused(relay: Any, path: str) -> None:
    async with Wire(relay) as w:
        out = await w.request(ask_for("/v1.56" + path))
        assert refused(out), out[:200]
        assert w.seen == []


async def test_every_change_is_refused_with_the_way_out_named(relay: Any) -> None:
    """`run` is POST /containers/create, `exec` POST …/exec, `rm` DELETE, `pull` POST /images/create, `tag`
    POST …/tag, `compose up` a POST among them: each is stopped at its first request, before anything runs."""
    async with Wire(relay) as w:
        posts = [
            b"POST /v1.56/containers/create HTTP/1.1\r\nHost: docker\r\nContent-Length: 2\r\n\r\n{}",
            b"POST /v1.56/containers/metro-telegram/exec HTTP/1.1\r\nHost: docker\r\nContent-Length: 2\r\n\r\n{}",
            b"DELETE /v1.56/containers/x HTTP/1.1\r\nHost: docker\r\n\r\n",
            b"POST /v1.56/images/create?fromImage=alpine HTTP/1.1\r\nHost: docker\r\n\r\n",
            b"POST /v1.56/images/a:latest/tag HTTP/1.1\r\nHost: docker\r\n\r\n",
            b"PUT /v1.56/containers/x/archive HTTP/1.1\r\nHost: docker\r\n\r\n",
        ]
        for raw in posts:
            out = await w.request(raw)
            assert refused(out), raw[:40]
        assert w.seen == []


async def test_a_get_that_carries_a_body_or_an_upgrade_is_refused(relay: Any) -> None:
    async with Wire(relay) as w:
        for raw in (
            b"GET /v1.56/containers/json HTTP/1.1\r\nHost: docker\r\nContent-Length: 4\r\n\r\n{}{}",
            b"GET /v1.56/containers/json HTTP/1.1\r\nHost: docker\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            b"GET /v1.56/_ping HTTP/1.1\r\nHost: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n",
        ):
            assert refused(await w.request(raw)), raw[:50]
        assert w.seen == []


async def test_a_change_queued_behind_a_read_never_reaches_the_daemon(relay: Any) -> None:
    """The smuggling shape: one write, a GET and then a POST. The first is served, the connection is closed
    with its response, and the daemon is handed the head alone."""
    async with Wire(relay) as w:
        out = await w.request(
            ask_for("/_ping") + b"POST /v1.56/containers/create HTTP/1.1\r\nHost: docker\r\nContent-Length: 2\r\n\r\n{}",
            whole=False,
        )
        assert ok(out)
        assert len(w.seen) == 1 and w.seen[0].count("HTTP/1.1") == 1 and "POST" not in w.seen[0]
        # the connection is over: nothing more comes of it
        out = await w.request(ask_for("/_ping"))
        assert ok(out) and len(w.seen) == 2


async def test_a_streamed_log_runs_to_its_end_and_a_client_leaving_ends_it(relay: Any) -> None:
    async with Wire(relay) as w:
        out = await w.request(ask_for("/v1.56/containers/x/logs?stdout=1"))
        assert out.endswith(b"0\r\n\r\n") and b'stdout=1 HTTP/1.1"}' in out  # both chunks, then the daemon's close
        out = await w.request(ask_for("/v1.56/containers/x/logs?follow=1"), whole=False)
        assert b"Transfer-Encoding: chunked" in out  # the client takes one chunk and leaves
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(w.gone.wait(), 5)
        assert w.gone.is_set()  # the gate closed the upstream the moment the client was gone


async def test_record_passes_everything_and_names_what_came(relay: Any) -> None:
    """The mode an allowlist is rebuilt from when the CLI changes: run the read-only commands through it."""
    async with Wire(relay, "record") as w:
        out = await w.request(b"POST /v1.56/containers/create HTTP/1.1\r\nHost: docker\r\nContent-Length: 2\r\n\r\n{}")
        assert ok(out) and len(w.seen) == 1
        assert w.log == ["POST /v1.56/containers/create (body) -> refused"]


def test_the_rule_in_one_place(relay: Any) -> None:
    allowed = relay.allowed
    assert allowed("GET", "/v1.56/containers/json", ["host: docker", "content-length: 0"])
    assert not allowed("POST", "/v1.56/containers/json", [])
    assert not allowed("GET", "/v1.56/containers/json", ["content-length: 2"])
    assert not allowed("GET", "/v1.56/containers/json", ["transfer-encoding: chunked"])
    assert not allowed("GET", "/_ping", ["connection: upgrade", "upgrade: tcp"])
    assert not allowed("GET", "/v1.56/containers/../../_ping", []) and not allowed("GET", "/_ping/", [])
    assert relay.parse(b"GET /v1.56/_ping?x=1 HTTP/1.1\r\nHost: docker\r\nContent-Length: 0\r\n\r\n") == (
        "GET",
        "/v1.56/_ping",
        ["host: docker", "content-length: 0"],
    )
    closing = relay.closing(b"GET /_ping HTTP/1.1\r\nHost: docker\r\nConnection: Keep-Alive\r\n\r\n")
    assert closing == b"GET /_ping HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n"
