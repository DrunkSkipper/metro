"""bash tool: output format, exit codes, timeout/cancel kill the whole process group."""

from __future__ import annotations

import asyncio
import os
import re
import signal
import time
from pathlib import Path

import pytest

from metro.tools import ToolContext
from metro.tools.bash import Bash


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def gone(pid: int, seconds: float = 5.0) -> bool:
    """Dead and reaped by now — waited for, never slept for: a zombie answers `alive` until init collects it, and
    under load that is not done inside a fixed 0.3 s (2026-12-11)."""
    deadline = time.monotonic() + seconds
    while alive(pid) and time.monotonic() < deadline:  # noqa: ASYNC110 — a poll on a process, not an event
        await asyncio.sleep(0.02)
    return not alive(pid)


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(root=tmp_path, write_roots=[tmp_path])


def test_what_a_check_is() -> None:
    """A check is the project's own command (`Bash(check=…)`, from its settings), with or without arguments,
    or — where none is declared — a test or lint runner at the head of the first shell segment, its
    redirections off; never another target, an argument, or a segment with a substitution in it."""
    from metro.tools.bash import is_check

    assert is_check("make fast", "make fast") and is_check("make fast 2>&1 | tail -5", "make fast")
    assert is_check("ninja -C build test", "ninja -C build test") and is_check("ninja -C build test && echo ok", "ninja -C build test")
    assert is_check("uv run python -m pytest tests/test_git.py -q -n 0") and is_check("ruff check src") and is_check("make test")
    assert not is_check("make fast-check", "make fast") and not is_check("echo make fast")
    assert not is_check("cat pytest.txt") and not is_check("$(make fast)", "make fast") and not is_check("ls")


async def test_output_format_and_exit_code(ctx: ToolContext) -> None:
    out = await Bash().run({"command": "echo out; echo err >&2; exit 3"}, ctx)
    assert out.content.startswith("out\n[stderr]\nerr\n[exit 3]\n[")
    assert out.is_error  # a non-zero exit is a failed call (the bullet turns red, the model is told)
    assert out.summary == "out\n[stderr]"  # the frontends' two lines, without the timing
    out = await Bash().run({"command": "pwd"}, ctx)
    assert str(ctx.root) in out.content and not out.is_error
    out = await Bash().run({"command": "echo $METRO"}, ctx)
    assert out.content.startswith("1\n")
    assert (await Bash().run({"command": "   "}, ctx)).is_error
    assert (await Bash().run({"command": "echo x", "timeout": 0}, ctx)).is_error


async def test_independent_calls_have_no_shared_state(ctx: ToolContext) -> None:
    await Bash().run({"command": "export FOO=bar"}, ctx)
    out = await Bash().run({"command": 'echo "${FOO:-unset}"'}, ctx)
    assert out.content.startswith("unset")


async def test_truncation(ctx: ToolContext) -> None:
    out = await Bash().run({"command": "python3 -c \"print('x' * 100000)\""}, ctx)
    assert out.truncated and "chars truncated" in out.content and len(out.content) < 11_000
    assert out.content.endswith(
        "[Bash: output truncated at 10k chars — narrow the command, or read a file with Read (offset, limit)]"
    )  # the cut names its tool and says the way out
    small = await Bash().run({"command": "echo ok"}, ctx)
    assert "narrow" not in small.content


async def test_read_capped_keeps_the_head_and_the_tail() -> None:
    """A firehose is drained to the end but only its head and tail stay in memory: the memory
    and the post-processing on the event loop stay bounded whatever the script prints."""
    from metro.tools.bash import MAX_CAPTURE, _read_capped

    stream = asyncio.StreamReader()
    data = bytes(range(256)) * (4 * MAX_CAPTURE // 256)  # 4 MiB, every byte known
    stream.feed_data(data)
    stream.feed_eof()
    kept, dropped = await _read_capped(stream, MAX_CAPTURE)
    assert dropped == len(data) - len(kept) and len(kept) == MAX_CAPTURE + MAX_CAPTURE // 2
    assert kept.startswith(data[:1024]) and kept.endswith(data[-1024:])
    stream = asyncio.StreamReader()
    stream.feed_data(data[:1000])
    stream.feed_eof()
    assert await _read_capped(stream, MAX_CAPTURE) == (data[:1000], 0)  # under the cap: everything


async def test_a_firehose_is_capped(ctx: ToolContext) -> None:
    out = await Bash().run({"command": "seq 1 600000"}, ctx)  # ~4 MiB: past the head and the tail
    assert out.truncated and "bytes of output not captured" in out.content
    assert not out.is_error and len(out.content) < 11_000  # the model's copy is cut like any other
    assert out.summary == "1\n2"  # the first two lines, as before the cap
    assert out.content.startswith("1\n2\n3\n") and "599999\n600000\n[" in out.content  # head and tail


async def test_stdin_is_closed(ctx: ToolContext) -> None:
    """A script that reads stdin gets EOF, not the terminal: it cannot hang until the timeout
    nor take the user's keys."""
    out = await asyncio.wait_for(Bash().run({"command": "cat; echo done"}, ctx), 10)
    assert re.fullmatch(r"done\n\[\d+\.\ds\]", out.content) and not out.is_error  # any elapsed


async def test_timeout_kills_the_process_group(tmp_path: Path) -> None:
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    pidfile = tmp_path / "pids"
    # a background child in the same process group must die with the shell
    cmd = f"sleep 30 & echo $! > {pidfile}; sleep 30"
    t0 = time.monotonic()
    out = await Bash().run({"command": cmd, "timeout": 1}, ctx)
    assert time.monotonic() - t0 < 10
    assert "timeout after 1s" in out.content
    child = int(pidfile.read_text().strip())
    assert await gone(child), "background child survived the group kill"


async def test_cancellation_kills_the_group(tmp_path: Path) -> None:
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    pidfile = tmp_path / "pid"
    task = asyncio.create_task(Bash().run({"command": f"echo $$ > {pidfile}; sleep 30"}, ctx))
    for _ in range(200):  # wait for the shell to write its pid
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.05)
    pid = int(pidfile.read_text().strip())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await gone(pid), "shell survived cancellation"


async def test_env_inherits_path(ctx: ToolContext) -> None:
    """PATH is the process's own: the shell is found through it — `/bin/zsh` on a Mac, `/usr/bin/bash` on
    the sandbox image, whichever `config.SHELL` picked for this machine."""
    from metro.config import SHELL

    name = SHELL.rsplit("/", 1)[-1]
    out = await Bash().run({"command": f"which {name}"}, ctx)
    assert out.content.splitlines()[0].startswith("/") and out.content.splitlines()[0].endswith(f"/{name}"), out.content


def test_kill_group_ignores_dead_processes() -> None:
    class P:
        pid = 999_999
        returncode = 0

    from metro.tools.bash import kill_group

    kill_group(P())  # type: ignore[arg-type]
    _ = signal.SIGTERM


async def test_timeout_with_orphaned_background_child_does_not_hang(tmp_path: Path) -> None:
    """`sleep & ` with no wait: the shell exits, the orphan keeps the pipes open — must not hang."""
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    marker = tmp_path / "pid"
    t0 = time.monotonic()
    out = await asyncio.wait_for(
        Bash().run({"command": f"sleep 30 & echo $! > {marker}; echo started", "timeout": 1}, ctx),
        10,
    )
    assert time.monotonic() - t0 < 6
    assert "timeout after 1s" in out.content
    assert "started" in out.content  # what was read before the timeout outlives the kill
    assert await gone(int(marker.read_text().strip())), "orphan survived the group kill"
