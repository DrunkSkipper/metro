"""bash tool: zsh -c in the working directory, own process group; timeout/cancel kill the group.

Each call is independent (no persistent cwd or state) — the system prompt tells the model to chain
with `cd x && ...`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from typing import Any

from metro.tools import ToolContext, ToolOutput, schema, summary_of, truncate

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
MAX_CAPTURE = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 30_000
GRACE = 2.0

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


async def kill_and_drain(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    """Kill the group and collect whatever output there is, within a bounded time."""
    kill_group(proc, force=True)
    try:
        return await asyncio.wait_for(proc.communicate(), GRACE + 1)
    except TimeoutError:
        kill_group(proc, force=True, grace=0, kill_signal=signal.SIGKILL)
        try:
            return await asyncio.wait_for(proc.communicate(), 2)
        except TimeoutError:
            return b"", b"[output unavailable: the process group did not exit]"


class Bash:
    name = "bash"
    is_read_only = False
    description = (
        "Run a shell command with zsh in the working directory and return stdout, stderr and the "
        "exit code. Each call is independent (no persistent cwd or state): chain with && or "
        "`cd x && ...`. `timeout` is in seconds (max 600); the whole process group is killed on "
        "timeout or cancellation. For searching use the `grep` tool, or `rg` (ripgrep) in the "
        "shell when it is installed — not `grep`."
    )
    input_schema = schema(
        {
            "command": {"type": "string", "description": "the shell command to run"},
            "timeout": {
                "type": "integer",
                "description": (
                    f"seconds before the process group is killed (default {DEFAULT_TIMEOUT})"
                ),
            },
        },
        ["command"],
    )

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
        timed_out = False
        try:
            proc = await asyncio.create_subprocess_exec(
                shell,
                "-c",
                command,
                cwd=ctx.root,
                env={**os.environ, "METRO": "1"},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=MAX_CAPTURE,
            )
        except OSError as e:
            return ToolOutput(f"cannot start {shell}: {e}", True)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            timed_out = True
            stdout, stderr = await kill_and_drain(proc)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(kill_and_drain(proc))
            raise
        out = stdout.decode("utf-8", errors="replace")
        err = stderr.decode("utf-8", errors="replace")
        text = out
        if err.strip():
            text += ("\n" if text and not text.endswith("\n") else "") + "[stderr]\n" + err
        text = text.rstrip("\n")
        summary = summary_of(text)  # the frontends' line, before the timing the model gets
        elapsed = time.monotonic() - start
        if timed_out:
            text += f"\n[timeout after {timeout}s — process group killed]"
        elif proc.returncode:
            text += f"\n[exit {proc.returncode}]"
        text += f"\n[{elapsed:.1f}s]"
        content, truncated = truncate(text.rstrip("\n"), MAX_OUTPUT_CHARS)
        # a non-zero exit is a failed call: an error tool_result for the model, a red bullet
        return ToolOutput(
            content,
            is_error=bool(timed_out or proc.returncode),
            truncated=truncated,
            summary=summary,
        )


def bash_tool() -> Bash:
    return Bash()
