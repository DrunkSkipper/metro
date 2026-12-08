"""bash tool: zsh -c in the working directory, own process group; timeout/cancel kill the group.

Each call is independent (no persistent cwd or state) — the system prompt tells the model to chain
with `cd x && ...`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import time
from collections import deque
from typing import Any

from metro.tools import ToolContext, ToolOutput, schema, summary_of, truncate

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
MAX_CAPTURE = 2 * 1024 * 1024  # per stream, kept: the head whole, the tail at half — the middle is dropped
MAX_OUTPUT_CHARS = 10_000  # the p90 Bash result was 3.4k chars; the 30k cap only ever met file dumps (2026-11-28..12-03)
GRACE = 2.0

# what a check looks like where a project declares none: a test or lint runner, at the head of a shell segment
CHECK_RE = re.compile(r"^(?:make\s+(?:check|test|lint|fast)|(?:uv run )?(?:python\s+-m\s+)?(?:pytest|ruff|py\.test))(?:\s|$)")


def is_check(command: str, check: str | None = None) -> bool:
    """Is this command a check — the project's own (`check`, with or without arguments; `Bash(check=…)` gets it
    from the project's settings), or where none is declared, a test or lint runner? Judged on the first shell
    segment, its redirections off; a segment with a substitution in it is not one — what runs is not on the
    line. The tool says so through `ToolOutput.kind`, never by its name (the loop records a `check`)."""
    first = re.split(r"&&|\|\||[;|\n]", command, maxsplit=1)[0]
    if "$" in first or "`" in first:
        return False
    first = re.sub(r"\d?>>?\s*\S+", "", first).strip()
    return bool(check and (first == check or first.startswith(check + " "))) or bool(CHECK_RE.search(first))


_ESCALATIONS: set[asyncio.Task] = set()  # keep SIGTERM->SIGKILL timers alive


def kill_group(
    proc: asyncio.subprocess.Process,
    *,
    grace: float = GRACE,
    force: bool = False,
    kill_signal: int = signal.SIGTERM,
) -> None:
    """Signal the whole process group (the child is a session leader), SIGKILL after a grace period.

    `force` signals even when the leader already exited: an orphan in the group is exactly what
    keeps the pipes open and `communicate()` from returning.
    """
    if proc.returncode is not None and not force:
        return

    def sig(kill_signal: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, kill_signal)

    sig(kill_signal)
    if grace <= 0:
        return

    async def escalate() -> None:
        await asyncio.sleep(grace)
        sig(signal.SIGKILL)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        sig(signal.SIGKILL)
        return
    task = loop.create_task(escalate())
    _ESCALATIONS.add(task)
    task.add_done_callback(_ESCALATIONS.discard)


async def _read_capped(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, int]:
    """Read a stream to its end keeping at most `cap` bytes — the head and the tail of it, the
    middle dropped — so a firehose neither fills the memory nor blocks the child on a full pipe
    (the stream is drained all the way); returns what was kept and the size of what was not."""
    head = bytearray()
    tail: deque[bytes] = deque()
    tail_size = 0
    total = 0
    while chunk := await stream.read(65536):
        total += len(chunk)
        room = cap - len(head)
        if room > 0:
            head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            tail.append(chunk)
            tail_size += len(chunk)
            while tail_size > cap // 2 and len(tail) > 1:
                tail_size -= len(tail.popleft())
    end = b"".join(tail)
    end = end[len(end) - cap // 2 :] if len(end) > cap // 2 else end
    return bytes(head) + end, total - len(head) - len(end)


async def _settle(watchers: list[asyncio.Task], seconds: float) -> bool:
    """True when the exit and both pipes closed within `seconds`. Nothing is cancelled: the
    readers keep what they read for after the kill."""
    done, _ = await asyncio.wait(watchers, timeout=seconds)
    return len(done) == len(watchers)


async def kill_and_drain(proc: asyncio.subprocess.Process, watchers: list[asyncio.Task]) -> bool:
    """Kill the group and wait for the exit and the pipes within a bounded time: SIGTERM, then
    SIGKILL past the grace. False for a group that will not die at all: the watchers are
    cancelled then and their capture lost."""
    kill_group(proc, force=True)
    if await _settle(watchers, GRACE + 1):
        return True
    kill_group(proc, force=True, grace=0, kill_signal=signal.SIGKILL)
    if await _settle(watchers, 2):
        return True
    for w in watchers:
        w.cancel()
    return False


def _outcome(reader: asyncio.Task) -> tuple[bytes, int]:
    """A reader's capture — none for a group that would not die."""
    if reader.done() and not reader.cancelled():
        return reader.result()
    return b"[output unavailable: the process group did not exit]", 0


class Bash:
    name = "Bash"
    is_read_only = False
    description = (
        "Run a shell command with zsh in the working directory — a command starts there, so no "
        "`cd` into it is needed — and return stdout, stderr and the exit code. Each call is "
        "independent (no persistent cwd or state): chain with && or `cd x && ...`. `timeout` is "
        "in seconds (max 600); the whole process group is killed on timeout or cancellation. For "
        "searching use the `Grep` tool, or `rg` (ripgrep) in the shell when it is installed — not "
        "`grep`. A plain `rm` or `mv` of files you have read or written this session, inside the "
        "project's allowed paths, runs unasked; anything else about a deletion asks."
    )
    input_schema = schema(
        {
            "command": {"type": "string", "description": "the shell command to run"},
            "timeout": {
                "type": "integer",
                "description": (f"seconds before the process group is killed (default {DEFAULT_TIMEOUT})"),
            },
        },
        ["command"],
    )

    def __init__(self, check: str | None = None) -> None:
        self.check = check  # the project's check command (`config.project_check`): a run of it is recorded as one

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        command = str(args["command"])
        if not command.strip():
            return ToolOutput("empty command", True)
        timeout = args.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            return ToolOutput(f"timeout must be a positive integer (max {MAX_TIMEOUT})", True)
        timeout = min(timeout, MAX_TIMEOUT)
        shell = str(ctx.env.get("shell") or "/bin/zsh")
        start = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                shell,
                "-c",
                command,
                cwd=ctx.root,
                env={**os.environ, "METRO": "1"},
                stdin=asyncio.subprocess.DEVNULL,  # never the terminal: a reader gets EOF, not the user's keys
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            return ToolOutput(f"cannot start {shell}: {e}", True)
        readers = [asyncio.create_task(_read_capped(s, MAX_CAPTURE)) for s in (proc.stdout, proc.stderr)]
        watchers = [asyncio.create_task(proc.wait()), *readers]
        timed_out, died = False, True  # `died`: the killed group is gone, its output whole
        try:
            if not await _settle(watchers, timeout):
                timed_out = True
                died = await kill_and_drain(proc, watchers)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(kill_and_drain(proc, watchers))
            raise
        (out, dropped_out), (err, dropped_err) = [_outcome(t) for t in readers]
        out = out.decode("utf-8", errors="replace")
        err = err.decode("utf-8", errors="replace")
        text = out
        if err.strip():
            text += ("\n" if text and not text.endswith("\n") else "") + "[stderr]\n" + err
        text = text.rstrip("\n")
        summary = summary_of(text)  # the frontends' two lines, before the timing the model gets
        elapsed = time.monotonic() - start
        dropped = dropped_out + dropped_err
        if dropped:
            text += f"\n[{dropped:,} bytes of output not captured]"
        if timed_out:
            text += f"\n[timeout after {timeout}s — process group {'killed' if died else 'did not exit, its output lost'}]"
        elif proc.returncode:
            text += f"\n[exit {proc.returncode}]"
        text += f"\n[{elapsed:.1f}s]"
        content, truncated = truncate(text.rstrip("\n"), MAX_OUTPUT_CHARS)
        if truncated:
            content += "\n[Bash: output truncated at 10k chars — narrow the command, or read a file with Read (offset, limit)]"
        # a non-zero exit is a failed call: an error tool_result for the model, a red bullet
        return ToolOutput(
            content,
            is_error=bool(timed_out or proc.returncode),
            truncated=truncated or dropped > 0 or not died,
            summary=summary,
            kind="check" if is_check(command, self.check) else "",
        )
