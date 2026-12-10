#!/usr/bin/env python3
"""The Bash sandbox's docker gate: read-only queries reach the daemon, nothing else does.

The sandbox runs `--network none`, so a proxy on the host is unreachable: the gate lives in the call's own
container (`metro.sandbox.plan`). The container starts as root for one act — the daemon's socket is mounted
at GATE, root makes that directory its own alone, opens the gate on PROXY and drops to the user's uid for the
command, with `DOCKER_HOST` on PROXY and no groups left. The command never holds root (three capabilities,
`no-new-privileges`) and cannot reach the socket behind the gate.

As PID 1 the gate has the rest of init's one job that matters here: every orphan of the command's tree (a
`cmd &` whose shell died) comes to it, and it waits for each — bash did the same when it was PID 1. A
wrapper that waits for its one child alone leaves every orphan a zombie, and `kill -0` answers for a
process that is gone (2026-12-10: the suite's own group-kill tests, red under the gated image).
`PR_SET_CHILD_SUBREAPER` makes it so wherever the gate runs, not only at PID 1.

What passes: `GET`/`HEAD`, with no body and no upgrade, on the paths the read-only commands send. The
list is the docker CLI's own word for it: `tests/test_docker_relay.py` runs the real CLI against a fake
daemon, and every request of each read-only command must pass `allowed()` (2026-12-10: the first list,
written from one probe, refused `image inspect` by tag, `history`, `top`, `diff`, `stats`, `events` and
`compose images` — commands the probe had never run; the gate's first real use found the first of them).
A reference (`images/<repo:tag>/json`, a digest, a registry with a port) may carry `:`, `/` and `@`, never
`..` and never a percent-escape. Everything else is a 403 whose message names the way out (`!host docker
…`).

How a request meets the daemon — each way measured against Docker Desktop 29.9:
- the head, then a half-close: the daemon answers 500 to everything (Desktop's own socket proxy reads the
  FIN as a client gone) — and the CLI, told no API version by the failed pings, asks for its own;
- the head as it came, keep-alive: the daemon never closes, so the gate cannot know the response is over;
- the head rewritten to `Connection: close`: the daemon closes when the response ends, and the CLI opens a
  fresh connection for its next request. So one request a connection holds on both sides, and nothing of
  the client's but the request head ever reaches the daemon: a POST queued behind a GET is dropped.

    relay.py <filter|record> <real socket> <gate dir> <proxy socket> <uid> <gid> [--] <command…]

`record` passes everything and logs each request line: the mode an allowlist is rebuilt from when the CLI
changes (run the read-only commands through it). No command: the gate serves until killed (a test's).
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import re
import signal
import sys

REF = r"[A-Za-z0-9](?:[A-Za-z0-9_\-/:@]|\.(?!\.))*"  # a container's name or id, or an image reference: no `..`, no `%`
READ = re.compile(
    "^/(?:v\\d+\\.\\d+/)?(?:"
    "_ping|version|info|system/df|events"
    f"|containers/json|containers/{REF}/json|containers/{REF}/logs|containers/{REF}/top"
    f"|containers/{REF}/stats|containers/{REF}/changes"
    f"|images/json|images/{REF}/json|images/{REF}/history"
    f"|networks|networks/{REF}|volumes|volumes/{REF}"
    ")$"
)
HEAD_ROOM = 64 * 1024
HEAD_WAIT_S = 300.0


def refused() -> bytes:
    return _json(
        "403 Forbidden",
        "metro's docker proxy passes read-only queries (ps, logs, inspect, images, info); `run`, `exec`, "
        "`build`, `compose up` and the rest are the host's: !host docker …",
    )


def _json(status: str, message: str) -> bytes:
    body = json.dumps({"message": message}).encode()
    return (
        f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
    )


def has_body(headers: list[str]) -> bool:
    """The request declares a body: a transfer-encoding, or a content-length that is not zero."""
    return any(
        h.startswith("transfer-encoding:") or (h.startswith("content-length:") and h.partition(":")[2].strip() not in ("", "0"))
        for h in headers
    )


def _note(method: str, path: str, headers: list[str], ok: bool) -> str:
    """The record mode's line, as the probes printed them."""
    return f"{method} {path}{' (body)' if has_body(headers) else ''} -> {'pass' if ok else 'refused'}"


def allowed(method: str, path: str, headers: list[str]) -> bool:
    """The rule in one place: a read, with no body and no upgrade, on the list. Headers arrive lower-cased."""
    if method not in ("GET", "HEAD") or not READ.match(path):
        return False
    if any(h.startswith("upgrade:") or h == "connection: upgrade" for h in headers):
        return False
    return not has_body(headers)


def closing(head: bytes) -> bytes:
    """The head with `Connection: close` in the client's name (the daemon ends its response by closing)."""
    lines = head.decode("latin-1").split("\r\n")
    kept = [ln for ln in lines[1:] if ln.strip() and not ln.strip().lower().startswith("connection:")]
    return "\r\n".join([lines[0], *kept, "Connection: close", "", ""]).encode("latin-1")


def parse(head: bytes) -> tuple[str, str, list[str]]:
    """(method, path without its query, lower-cased headers) of a request head."""
    words = head.decode("latin-1").split("\r\n", 1)[0].split()  # `GET /v1.56/_ping HTTP/1.1`
    return (
        (words[0] if words else ""),
        (words[1] if len(words) > 1 else "").partition("?")[0],
        [ln.strip().lower() for ln in head.decode("latin-1").split("\r\n")[1:] if ln.strip()],
    )


class Gate:
    def __init__(self, real: str, mode: str = "filter", *, log: object = None) -> None:
        self.real, self.mode, self.log = real, mode, log  # `log`: a callable for the record mode's lines

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._one(reader, writer)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                writer.close()

    async def _one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_WAIT_S)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
            return  # nothing whole came, or more than the connection has room for
        if len(head) > HEAD_ROOM:
            writer.write(_json("431 Request Header Fields Too Large", "metro's docker gate: the request head is too large"))
            await writer.drain()
            return
        method, path, headers = parse(head)
        ok = allowed(method, path, headers)
        if self.log is not None:
            self.log(_note(method, path, headers, ok))
        if not ok and self.mode != "record":
            writer.write(refused())
            await writer.drain()
            return
        try:
            up_reader, up_writer = await asyncio.open_unix_connection(self.real)
        except OSError as e:
            writer.write(_json("502 Bad Gateway", f"metro's docker gate: the daemon is not reachable ({e.strerror})"))
            await writer.drain()
            return
        # only the head goes on: a GET has no body, and whatever the client queued behind its first request
        # never reaches the daemon. The response streams back until the daemon closes (a log follow included)
        # or the client goes — watched on its own, because a stream can sit idle (`events`): unwatched, a
        # client that left was noticed only at the next byte, which an idle stream never brings
        up_writer.write(closing(head))
        await up_writer.drain()
        gone = asyncio.ensure_future(reader.read(1))
        data = asyncio.ensure_future(up_reader.read(65536))
        try:
            while True:
                await asyncio.wait({gone, data}, return_when=asyncio.FIRST_COMPLETED)
                if gone.done():
                    if gone.exception() is not None or not gone.result():
                        break  # the client went
                    gone = asyncio.ensure_future(reader.read(1))  # a byte of something queued behind: dropped, never forwarded
                    continue
                try:
                    chunk = data.result()
                except (OSError, asyncio.IncompleteReadError):
                    break  # the daemon went
                if not chunk:
                    break  # the daemon closed: the response is over
                writer.write(chunk)
                await writer.drain()
                data = asyncio.ensure_future(up_reader.read(65536))
        except OSError:
            pass  # the client went (a follow cut): the upstream closes with it
        finally:
            for pending in (gone, data):
                pending.cancel()
            await asyncio.gather(gone, data, return_exceptions=True)
            with contextlib.suppress(OSError):
                up_writer.close()


def _subreaper() -> None:
    """Orphans of the command's tree come to the gate, as they come to PID 1 in a container:
    `PR_SET_CHILD_SUBREAPER` (Linux; nowhere else does the gate run as something other than PID 1)."""
    with contextlib.suppress(AttributeError, OSError, ValueError):
        ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER = 36


async def main(argv: list[str]) -> int:
    if argv and argv[0] == "--":
        argv = argv[1:]
    mode, real, gate, proxy, uid, gid = argv[0], argv[1], argv[2], argv[3], int(argv[4]), int(argv[5])
    command = argv[6:] if argv[6:7] != ["--"] else argv[7:]
    with contextlib.suppress(OSError):
        os.chmod(gate, 0o700)  # the mounted socket's directory: root's alone from here on
    os.makedirs(os.path.dirname(proxy), exist_ok=True)
    os.chmod(os.path.dirname(proxy), 0o755)
    say = (lambda line: print(f"RELAY {line}", file=sys.stderr, flush=True)) if mode == "record" else None
    gate_ = Gate(real, mode, log=say)
    server = await asyncio.start_unix_server(
        gate_.serve, path=proxy, limit=HEAD_ROOM + 4096
    )  # a head over HEAD_ROOM gets its 431, not a reset
    os.chmod(proxy, 0o666)
    if not command:
        async with server:
            await server.serve_forever()
    _subreaper()  # before the fork: the flag is the gate's alone (a child does not inherit it)
    pid = os.fork()
    if pid == 0:  # the command: the user's own uid, no groups left, the gate as its only daemon
        try:
            if os.getuid() == 0:  # root drops; a test run as the user itself has nothing to drop
                os.setgroups([])
                os.setgid(gid)
                os.setuid(uid)
            os.environ["DOCKER_HOST"] = "unix://" + proxy
            os.execvp(command[0], command)  # by name: the command's PATH is the container's own
        except OSError as e:
            print(f"metro docker gate: cannot start {command[0]}: {e}", file=sys.stderr, flush=True)
        os._exit(127)

    def forward(*_: object) -> None:  # the container's stop is the command's: PID 1 has no default for these
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, forward)

    def reap() -> int:
        # any child, not the command alone: the orphans that came to the gate are waited for here too, as
        # they die — left unwaited each is a zombie, and `kill -0` answers for it forever
        while True:
            done, status = os.waitpid(-1, 0)
            if done == pid:
                return os.waitstatus_to_exitcode(status)

    return await asyncio.get_running_loop().run_in_executor(None, reap)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
