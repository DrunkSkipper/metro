"""The sandbox's docker gate (`docker/sandbox/relay.py`) without Docker: a fake daemon on a unix socket, the
gate in front of it, and what a hostile client could send. The daemon's side — the wrapper's root, the drop
to the user, the socket behind the gate — is `test_sandbox.py`'s, against the real one.

The list is the docker CLI's own word: the real CLI (whichever is on PATH — the image's in the sandbox, Docker
Desktop's on a Mac) runs each read-only command against a fake daemon below, and every request it sends must
pass the gate's rule (`test_the_real_cli_s_read_only_commands_pass`; 2026-12-10 — the first list, written
from one probe, refused six read-only commands the probe had never run, and the gate's first real use found
the first of them). Nothing else is on the list by design.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import importlib.util
import json
import os
import re
import select
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, ClassVar

import pytest

RELAY = Path(__file__).parents[1] / "docker" / "sandbox" / "relay.py"


def ask_for(path: str, method: str = "GET") -> bytes:
    """A request head as the CLI sends one: a keep-alive the gate takes away."""
    return f"{method} {path} HTTP/1.1\r\nHost: docker\r\nConnection: Keep-Alive\r\n\r\n".encode()


C64 = "ef656ac5e325a00af06db8001fe4f2779f85fb73bc2e95490d67dba3c789656f"
SAMPLE = [  # what the real CLI asks for the read-only commands (`test_the_real_cli_s_read_only_commands_pass`, 2026-12-10)
    "/_ping",
    "/version",
    "/info",
    "/system/df",
    "/events",
    "/containers/json",
    "/containers/metro-telegram/json",
    f"/containers/{C64}/logs",
    "/containers/metro-telegram/top",
    f"/containers/{C64}/stats",
    "/containers/metro-telegram/changes",
    "/images/json",
    "/images/nosuchimage/json",
    "/images/metro-sandbox:latest/json",
    f"/images/sha256:{C64}/json",
    "/images/registry.example.com:5000/team/x:1.0/json",
    "/images/metro-sandbox:latest/history",
    "/networks",
    "/networks/nosuchname",
    "/volumes",
    "/volumes/nosuchname",
]
NOT_READS = [  # reads in Docker's own terms, each one a way out or a way to data: none of them is on the list
    "/containers/metro-telegram/archive?path=/etc/passwd",  # a file out of a container (`cp`)
    "/containers/metro-telegram/export",  # a container's whole filesystem (`save`'s sibling)
    "/containers/metro-telegram/attach/ws",
    "/images/metro-telegram/get",  # an image, with whatever its layers hold
    "/images/get?names=alpine",
    "/containers/json/../_ping",  # a reference may not climb: no `..`,
    "/images/a/../../containers/json",  # nor through a longer one,
    "/images/%2e%2e/x/json",  # nor percent-escaped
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
        self.idle = False  # a test's: hold `events` silent, as the daemon does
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
        if b"/events" in data and self.idle:
            # an idle stream, as the daemon holds `events`: nothing is ever written, so a client that leaves
            # can be noticed only by watching the client itself
            writer.write(head + b"Transfer-Encoding: chunked\r\n\r\n")
            await writer.drain()
            try:
                if await asyncio.wait_for(reader.read(), 5) == b"":
                    self.gone.set()  # the gate closed its side: it saw the client go
            except TimeoutError:
                pass  # nobody closed it: the test reads `gone` as unset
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


async def test_a_client_leaving_an_idle_stream_is_noticed_at_once(relay: Any) -> None:
    """`docker events` and `stats` hold a stream the daemon may leave silent. Until 2026-12-10 the gate noticed a
    departed client only when its next byte failed to write — which an idle stream never brings: one upstream
    connection and one task stayed for each. The gate watches the client's socket on its own now."""
    async with Wire(relay) as w:
        w.idle = True
        reader, writer = await asyncio.open_unix_connection(str(w.proxy))
        writer.write(ask_for("/v1.56/events?filters=%7B%7D"))
        await writer.drain()
        assert b"200 OK" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        await asyncio.sleep(0.05)  # the gate is in its copy loop, waiting on a daemon that says nothing
        writer.close()
        await asyncio.wait_for(w.gone.wait(), 2)  # and still closes the upstream the moment the client goes


# --- the real CLI against a fake daemon --------------------------------------------------------
# The oracle for the list: the docker CLI on PATH, `DOCKER_HOST` on a daemon that answers enough for each
# command to run to its last request. No daemon is needed — it is the CLI's requests that are under test,
# checked against the gate's own rule (`relay.allowed`).

C = "abc123def456abc123def456abc123def456abc123def456abc123def456abc12345"
CONTAINERS = [
    {
        "Id": C,
        "Names": ["/metro-telegram"],
        "Image": "metro-telegram:latest",
        "ImageID": "sha256:" + C,
        "Command": "x",
        "Created": 1,
        "Ports": [],
        "Labels": {"com.docker.compose.project": "proj", "com.docker.compose.service": "x"},
        "State": "running",
        "Status": "Up",
        "HostConfig": {"NetworkMode": "bridge"},
        "NetworkSettings": {"Networks": {"bridge": {}}},
        "Mounts": [],
    }
]
IMAGES = [
    {
        "Containers": 1,
        "Created": 1,
        "Id": "sha256:" + C,
        "Labels": {},
        "ParentId": "",
        "RepoDigests": [],
        "RepoTags": ["metro-sandbox:latest", "metro-telegram:latest"],
        "SharedSize": -1,
        "Size": 1,
        "VirtualSize": 1,
    }
]
INSPECT = {
    "Id": C,
    "Created": "2026-01-01T00:00:00Z",
    "Path": "x",
    "Args": [],
    "State": {
        "Status": "running",
        "Running": True,
        "Paused": False,
        "Restarting": False,
        "OOMKilled": False,
        "Dead": False,
        "Pid": 1,
        "ExitCode": 0,
        "Error": "",
        "StartedAt": "2026-01-01T00:00:00Z",
        "FinishedAt": "2026-01-01T00:00:00Z",
    },
    "Image": "sha256:" + C,
    "Name": "/metro-telegram",
    "RestartCount": 0,
    "Driver": "overlay2",
    "Platform": "linux",
    "Config": {"Image": "metro-telegram:latest", "Tty": False},
    "NetworkSettings": {"Ports": {}, "Networks": {"bridge": {}}},
    "Mounts": [],
    "HostConfig": {"LogConfig": {"Type": "json-file"}},
}
STATS = {
    "read": "2026-01-01T00:00:01Z",
    "preread": "2026-01-01T00:00:00Z",
    "pids_stats": {},
    "blkio_stats": {},
    "num_procs": 0,
    "storage_stats": {},
    "cpu_stats": {
        "cpu_usage": {"total_usage": 1, "usage_in_kernelmode": 0, "usage_in_usermode": 0},
        "system_cpu_usage": 2,
        "online_cpus": 1,
        "throttling_data": {},
    },
    "precpu_stats": {"cpu_usage": {"total_usage": 0}, "system_cpu_usage": 1, "online_cpus": 1, "throttling_data": {}},
    "memory_stats": {},
    "name": "/metro-telegram",
    "id": C,
    "networks": {},
}
VERSION = {
    "Version": "29.0.0",
    "ApiVersion": "1.52",
    "MinAPIVersion": "1.44",
    "Os": "linux",
    "Arch": "amd64",
    "GoVersion": "x",
    "GitCommit": "x",
    "KernelVersion": "x",
    "BuildTime": "x",
}

READ_COMMANDS = [
    "docker version",
    "docker info",
    "docker system df",
    "docker ps",
    "docker ps -a",
    "docker images",
    "docker image ls --digests",
    "docker inspect metro-telegram",
    "docker container inspect metro-telegram",
    "docker inspect metro-telegram:latest",  # a container first, then an image: the CLI's own fallback
    "docker image inspect metro-telegram:latest",
    "docker image inspect sha256:" + C,
    "docker history metro-telegram:latest",
    "docker logs --tail 1 metro-telegram",
    "docker top metro-telegram",
    "docker diff metro-telegram",
    "docker port metro-telegram",
    "docker stats --no-stream",
    "docker network ls",
    "docker network inspect bridge",
    "docker volume ls",
]
COMPOSE_READS = [  # `compose version` and `compose config` ask the daemon nothing: client-side, and no proof
    "docker compose ps",
    "docker compose ps -a",
    "docker compose logs --tail 1",
    "docker compose images",
]
WRITE_COMMANDS = [  # harmless against the fake: the point is the request each one leads with
    "docker run --rm alpine true",
    "docker exec metro-telegram true",
    "docker rm metro-telegram",
    "docker pull alpine",
    "docker tag a:1 b:2",
    "docker kill metro-telegram",
    "docker commit metro-telegram x:1",
    "docker save alpine",  # a GET: an image with its layers
    "docker export metro-telegram",  # a GET: a container's whole filesystem
    "docker cp metro-telegram:/x /tmp/y",  # a GET: a file out of a container
    "docker build .",
]
COMPOSE_WRITES = [
    "docker compose pull",  # `up`, `down` and `restart` stop at the fake's thin answers before their first
]  # write: `test_sandbox.py` refuses a `compose up` against the real daemon, nothing created


class _Daemon(http.server.BaseHTTPRequestHandler):
    """Enough of the Docker API for each command to run to its last request; every request line is kept."""

    protocol_version = "HTTP/1.1"
    seen: ClassVar[list[str]] = []

    def log_message(self, *_: object) -> None:
        pass

    def _answer(self, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:  # the CLI's ping: the API version it negotiates from
        self.seen.append(f"{self.command} {self.path}")
        self.send_response(200)
        for name, value in (("Api-Version", "1.52"), ("Ostype", "linux"), ("Builder-Version", "2"), ("Swarm", "inactive")):
            self.send_header(name, value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _mutation(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        if size:
            self.rfile.read(size)
        self.seen.append(f"{self.command} {self.path}")
        self._answer(b'{"Id": "new"}')

    do_POST = do_PUT = do_PATCH = do_DELETE = _mutation

    def do_GET(self) -> None:
        self.seen.append(f"{self.command} {self.path}")
        path = re.sub(r"^/v\d+\.\d+/", "/", self.path.split("?")[0])
        body: bytes = b"[]"
        if path == "/_ping":
            body = b"OK"
        elif path == "/version":
            body = json.dumps(VERSION).encode()
        elif path == "/containers/json":
            body = json.dumps(CONTAINERS).encode()
        elif path == "/images/json":
            body = json.dumps(IMAGES).encode()
        elif path.endswith(("/json", "/stats")):
            body = json.dumps(INSPECT | STATS).encode()
        elif path.endswith("/logs"):
            line = b"a log line\n"
            self._answer(
                bytes([1, 0, 0, 0, 0, 0, 0, len(line)]) + line, "application/vnd.docker.multiplexed-stream"
            )  # the daemon's frames: an 8-byte head each
            return
        elif path == "/events":
            self.send_response(200)  # held open, as the daemon holds it, until the client goes
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                ready, _, _ = select.select([self.connection], [], [], 0.2)
                if ready and not self.connection.recv(1, socket.MSG_PEEK):
                    break
            return
        self._answer(body)


class _Server(http.server.ThreadingHTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True

    def server_bind(self) -> None:  # HTTPServer's own names a host and a port; a unix socket has neither
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "fake", 0


@pytest.mark.slow
def test_the_real_cli_s_read_only_commands_pass_the_gate(relay: Any) -> None:
    """The list against the CLI itself (2026-12-10): the gate's first real use refused `docker image inspect
    metro-sandbox:latest` — a tagged reference has a colon the image id's class lacked — and the CLI, asked
    here, showed five more read-only commands refused (`history`, `top`, `diff`, `stats`, `events`, and
    `compose images`, which inspects images by reference). Every request of every read-only command passes
    the rule, and each of them gets past the ping (a command the fake cannot carry is no proof); every
    mutating command leads, past its reads, with a request the rule refuses."""
    if shutil.which("docker") is None:
        pytest.skip("no docker CLI on PATH")
    root = Path(tempfile.mkdtemp(prefix="metro-cli-", dir="/tmp"))  # a unix socket's path is capped at 104 bytes
    (root / "cfg").mkdir()
    proj = root / "proj"
    proj.mkdir()
    (proj / "compose.yaml").write_text("services:\n  x:\n    image: alpine\n")
    (proj / "Dockerfile").write_text("FROM alpine\n")
    server = _Server(str(root / "docker.sock"), _Daemon)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {**os.environ, "DOCKER_HOST": f"unix://{root}/docker.sock", "DOCKER_CONFIG": str(root / "cfg")}
    # the oracle that matters is the image's CLI — the one the gate serves (`make check` in the sandbox runs
    # it). On a Mac the compose plugin hides behind the config `DOCKER_CONFIG` sets aside: no compose there
    has_compose = subprocess.run(["docker", "compose", "version"], cwd=proj, env=env, capture_output=True).returncode == 0
    reads = READ_COMMANDS + (COMPOSE_READS if has_compose else [])
    writes = WRITE_COMMANDS + (COMPOSE_WRITES if has_compose else [])

    def asked(command: str) -> list[str]:
        _Daemon.seen.clear()
        try:
            subprocess.run(command, shell=True, cwd=proj, env=env, capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            pass
        return list(_Daemon.seen)

    def passes(line: str) -> bool:
        return relay.allowed(*relay.parse((line + " HTTP/1.1\r\nHost: docker\r\n\r\n").encode()))

    try:
        requests = {command: asked(command) for command in reads + writes}
        cli = subprocess.run(["docker", "--version"], capture_output=True, text=True, env=env).stdout.strip()
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(root, ignore_errors=True)
    for command in reads:
        beyond = [line for line in requests[command] if not line.endswith(" /_ping")]
        assert beyond, f"{cli}: `{command}` got no further than the ping — the fake daemon answers too little to be an oracle"
        assert all(passes(line) for line in beyond), (cli, command, [line for line in beyond if not passes(line)])
    for command in writes:
        beyond = [line for line in requests[command] if not line.endswith(" /_ping")]
        if not beyond:
            continue  # this CLI never reached the daemon (a plugin `DOCKER_CONFIG` hides, a context it cannot prepare): no proof either way
        assert any(not passes(line) for line in beyond), (cli, command, beyond)


@pytest.mark.skipif(sys.platform != "linux", reason="PR_SET_CHILD_SUBREAPER is Linux's — the sandbox image's")
def test_the_gate_reaps_the_orphans_that_come_to_it() -> None:
    """PID 1's job, learned from the suite itself (2026-12-10): as PID 1 of the call's container the gate
    inherits every orphan the command's tree leaves (a `cmd &` whose shell died). bash reaped them when it
    was PID 1; a Python wrapper waiting for its one child alone left each a zombie — `kill -0` answering
    for a process that is gone, and two of the suite's own group-kill tests red under the gated image. Here
    the gate is a subreaper in an ordinary process, so the same path runs without a container."""
    root = Path(tempfile.mkdtemp(prefix="metro-reap-", dir="/tmp"))  # a unix socket's path is capped at 104 bytes
    pidfile = root / "pid"
    script = (
        f"( sleep 30 & echo $! > {pidfile} ); sleep 0.2; kill -9 $(cat {pidfile}); sleep 0.5; "
        f"if kill -0 $(cat {pidfile}) 2>/dev/null; then echo zombie; else echo reaped; fi"
    )
    try:
        p = subprocess.run(
            [
                sys.executable,
                str(RELAY),
                "filter",
                str(root / "none.sock"),  # no request is made: the daemon's socket need not exist
                str(root / "gate"),
                str(root / "p" / "proxy.sock"),
                "-1",
                "-1",
                "--",
                "bash",
                "-c",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
    assert p.returncode == 0 and p.stdout.strip().endswith("reaped"), (p.stdout, p.stderr)
