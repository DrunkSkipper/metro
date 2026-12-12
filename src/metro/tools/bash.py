"""bash tool: `<shell> -c` in the working directory (zsh on a Mac — `config.SHELL`), own process group;
 timeout/cancel kill the group.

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
from typing import TYPE_CHECKING, Any

from metro import sandbox as sandbox_mod
from metro.config import SHELL
from metro.tools import ToolContext, ToolOutput, schema, summary_of, truncate

if TYPE_CHECKING:  # not at runtime: `tools.tasks` imports this module's `kill_group`
    from metro.tools.tasks import TaskRegistry

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
MAX_CAPTURE = 2 * 1024 * 1024  # per stream, kept: the head whole, the tail at half — the middle is dropped
MAX_OUTPUT_CHARS = 10_000  # the p90 Bash result was 3.4k chars; the 30k cap only ever met file dumps (2026-11-28..12-03)
GRACE = 2.0

# what a check looks like where a project declares none: a test or lint runner, at the head of a shell segment
CHECK_RE = re.compile(r"^(?:make\s+(?:check|test|lint|fast)|(?:uv run )?(?:python\s+-m\s+)?(?:pytest|ruff|py\.test))(?:\s|$)")
HOST_PREFIX = re.compile(r"^!host\s+")  # the way out for one command: on the host, as before the sandbox
SHELL_NAME = SHELL.rsplit("/", 1)[-1]  # the description's word for the shell: `zsh` on a Mac, `bash` on the sandbox image
_said: set[str] = set()  # the sandbox's fallback reasons, said once a session each


def tasks_session_tag() -> str:
    """The container name's random half (`metro-task-<8 hex>-<n>`): two sessions of one repository never
    share a task's container name, and a name is never the model's to choose."""
    import secrets

    return secrets.token_hex(4)


ON_HOST = "Runs on the host, outside the sandbox: the home directory, the credentials and the network are in reach"


def host_command(command: str) -> tuple[str, bool]:
    """`!host command` → (the command without the prefix, True); anything else → (itself, False)."""
    stripped = command.lstrip()
    m = HOST_PREFIX.match(stripped)
    return (stripped[m.end() :].lstrip(), True) if m else (command, False)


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
        f"Run a shell command with {SHELL_NAME} in the working directory — a command starts there, so no "
        "`cd` into it is needed — and return stdout, stderr and the exit code. Each call is "
        "independent (no persistent cwd or state): chain with && or `cd x && ...`. `timeout` is "
        "in seconds (max 600); the whole process group is killed on timeout or cancellation. For "
        "searching use the `Grep` tool, or `rg` (ripgrep) in the shell when it is installed — not "
        "`grep`. A plain `rm` or `mv` of files you have read or written this session, inside the "
        "project's allowed paths, runs unasked; anything else about a deletion asks. The command runs in a "
        "sandbox container by default — the working directory mounted, the network off, nothing of the home "
        "directory but a read-only `~/.metro`: a write outside the repo is refused. Docker is in there "
        "read-only: `docker ps`, `logs`, `inspect`, `images` pass through a gate, and `run`, `exec`, `build`, "
        "`compose up` are refused — those are `!host docker …`. `host: true` (or a `!host ` prefix) runs any "
        "command on the host instead, for what only the host has (a system tool, a change to the daemon); it "
        "asks the user every time."
    )
    input_schema = schema(
        {
            "command": {"type": "string", "description": "the shell command to run"},
            "timeout": {
                "type": "integer",
                "description": (f"seconds before the process group is killed (default {DEFAULT_TIMEOUT})"),
            },
            "host": {
                "type": "boolean",
                "description": "run on the host, outside the sandbox — for what only the host has; asks the user every time",
            },
            "background": {
                "type": "boolean",
                "description": (
                    "start the command in the background and answer at once with a task id: for a build, a test "
                    "run, a server — anything past the timeout (max 600 s). No timeout applies to it. Follow it "
                    "with the Task tool (list, output, stop); it is announced when it ends. The whole output is "
                    "kept under .metro/tasks/<id>.log; it is stopped when the session ends"
                ),
            },
        },
        ["command"],
    )

    async def _start_background(self, argv: list[str], command: str, where: str, note: str) -> ToolOutput:
        """`background: true`: the registry starts the task and this call answers at once — its result is the
        task's id (`tools.tasks`). The permission was decided before `run`, on this command, as for a
        foreground call; nothing new is asked. The host task runs with the session's own environment (no
        `METRO=1`): it is not in a container."""
        assert self.tasks is not None
        try:
            if where == "sandbox":
                task = await self.tasks.start_container(argv, command)
            else:
                task = await self.tasks.start_host(argv, command, cwd=None, env=None)
        except RuntimeError as e:  # the cap, or docker's own words
            return ToolOutput(str(e), True)
        except OSError as e:
            return ToolOutput(f"cannot start the task: {e}", True)
        where_note = f"[{note}] " if note else ""
        return ToolOutput(
            f"{where_note}started task {task.id} · {task.head} — Task(list) to follow it, Task(output) to read "
            f"it, Task(stop) to end it; it is announced when it ends",
            summary=f"started task {task.id} · {task.head}",
        )

    def always_asks(self, args: dict[str, Any]) -> bool:
        """A command that leaves the sandbox asks the user in every mode and under any session grant, as
        `Git`'s `push` does (2026-12-09, the user: "Why is !host necessary?" — then "go with 1"): `!host
        command` and `host: true` run on the host, with the home directory, the credentials and the
        daemon in reach, and until now went through the classifier on the line alone, under any `a`
        grant. Leaving the container is the user's call every time."""
        return bool(args.get("host")) or host_command(str(args.get("command") or ""))[1]

    def runs_where(self, args: dict[str, Any], ctx: ToolContext) -> str:
        """The line the auto-mode classifier's prompt gets on where this command runs (`tools.runs_where`).
        Read per call from what `run` will do, never assumed: a command told to be contained is allowed
        more freely than one on the host — and a plan that falls back (no image, no warmed venv) does run
        on the host. The recorded verdicts of 2026-12-09 allowed `!host` lines as "read-only inspection":
        the classifier judged the line alone (the user: "Auto check does not understand commands with
        !host prefix. Its prompt should accommodate it")."""
        command = str(args.get("command") or "")
        if self.sandbox is None:
            return ON_HOST
        if args.get("host") or host_command(command)[1]:
            return f"{ON_HOST} (`!host` / `host: true`: the user is asked first, every time)"
        plan = sandbox_mod.plan(command, ctx.root, self.sandbox, image_ready=self._image_ready, image_gate=self._image_gate)
        if plan.why is not None:
            return f"{ON_HOST} ({plan.why})"
        self._image_ready = True
        self._image_gate = plan.image_gate if plan.image_gate is not None else self._image_gate
        reaches = "the working directory and `/tmp` to write, `~/.metro` read-only"
        if plan.docker:
            reaches += ", and the docker daemon's read-only side (ps, logs, inspect, images)"
        if self.sandbox.extra_volumes:
            reaches += " and the extra volumes its settings declare"
        network = "the network on (this project's setting)" if self.sandbox.network else "the network off"
        return f"Runs in the sandbox: a container reaching {reaches}, {network} — a write anywhere else is refused"

    def __init__(
        self,
        check: str | None = None,
        sandbox: sandbox_mod.SandboxSettings | None = None,
        tasks: TaskRegistry | None = None,
    ) -> None:
        self.check = check  # the project's check command (`config.project_check`): a run of it is recorded as one
        self.sandbox = sandbox  # None: no sandbox configured (the tests', `--no-sandbox`); else the settings in force
        self.tasks = tasks  # the background tasks (`background: true`): None in a test's bare tool — then none can start
        self._image_ready: bool | None = None  # asked of the daemon once a process: a missing image does not cost a call
        self._image_gate: bool | None = None  # …and whether that image carries the docker gate (its label)

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        command = str(args["command"])
        if not command.strip():
            return ToolOutput("empty command", True)
        timeout = args.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            return ToolOutput(f"timeout must be a positive integer (max {MAX_TIMEOUT})", True)
        timeout = min(timeout, MAX_TIMEOUT)
        shell = str(ctx.env.get("shell") or SHELL)
        command, on_host = host_command(command)
        background = args.get("background") is True
        if background and self.tasks is None:
            return ToolOutput("background tasks are not available in this session", True)
        argv, cwd, note = [shell, "-c", command], ctx.root, ""
        if self.sandbox is not None and not on_host and not args.get("host"):
            # the sandbox: one throwaway container a call (`metro.sandbox`). A plan that falls back to the
            # host says why — once a session: the user's to act on (`metro sandbox build` / `warm`), never the model's.
            name = f"metro-task-{tasks_session_tag()}-{len(self.tasks.tasks) + 1}" if background else None
            plan = sandbox_mod.plan(
                command, ctx.root, self.sandbox, image_ready=self._image_ready, image_gate=self._image_gate, name=name, detach=background
            )
            if plan.why is None:
                argv, cwd = plan.argv, None
                self._image_ready = True
                self._image_gate = plan.image_gate if plan.image_gate is not None else self._image_gate
                note = "sandboxed"
                if background:
                    return await self._start_background(argv, command, "sandbox", note)
            elif plan.why not in _said:
                _said.add(plan.why)
                note = f"metro: {plan.why}; this command ran on the host"
        if background:
            return await self._start_background(argv, command, "host", note)
        start = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=None if cwd is None else {**os.environ, "METRO": "1"},
                stdin=asyncio.subprocess.DEVNULL,  # never the terminal: a reader gets EOF, not the user's keys
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            return ToolOutput(f"cannot start {argv[0]}: {e}", True)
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
        if note:
            text = f"[{note}]\n{text}"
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
            summary=("sandbox · " if argv[0] == "docker" else "") + summary,
            kind="check" if is_check(command, self.check) else "",
        )
