"""Background tasks: a shell command started by `Bash(background: true)` that runs on past its call, and
the `Task` tool that lists, reads and stops them (the design: `notes/reviews/background-tasks-2026-12-11.md`).

**A task lives inside its session's process** (the user's choice, 2026-12-11): it is a child of the metro
process — a process group on the host, a named container in the sandbox — and `TaskRegistry.aclose`
stops every one of it when the runtime ends (`Runtime.aclose`): a session that ends leaves no child
behind. Nothing is kept on disk but the task's own log. The permission was decided once, before the start,
on the command as written: the same decision a foreground call gets, nothing new is asked.

The call answers at once (`started task 1 · <the command's head>`); **the task's end is not a tool
result** (a `tool_use` has exactly one) — it is a notice: `on_finish` hands it to the loop's `inject`
while a turn runs, and the frontends keep it as a row. A task is not cancelled with its turn: it was
started to outlive the step (the registry's row is where it is seen). Up to `MAX_TASKS` run at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from metro.restart import CarriedTask
from metro.tools import ToolContext, ToolOutput, local_call, read_only_call, schema
from metro.tools.bash import kill_group

MAX_TASKS = 4  # running at once, as `Config.max_agents`: a fifth is refused, the running ones named
STOP_GRACE = 3.0  # seconds a stop waits for the exit before the group is killed / the container removed
MAX_CAPTURE = 2 * 1024 * 1024  # the buffer's cap a stream, as a foreground call's
LOG_DIR = Path(".metro") / "tasks"  # under the project's root: the whole output, the model's buffer is head and tail


@dataclass(slots=True)
class Task:
    """One running or finished task: what was started, its buffer (head and tail, a foreground call's
    shape), its log, and how it ends."""

    id: int
    command: str
    started: float
    state: str  # running | finished | stopped | lost
    where: str  # host | sandbox
    proc: asyncio.subprocess.Process | None = None  # the host: the process, its group
    container: str | None = None  # the sandbox: the container's name
    exit_code: int | None = None
    seconds: float = 0.0
    out: bytearray = field(default_factory=bytearray)
    err: bytearray = field(default_factory=bytearray)
    dropped: int = 0
    log: Path | None = None
    carried: bool = False  # re-attached after a restart (`reattach`): started by the predecessor, running on
    _tasks: list[asyncio.Task] = field(default_factory=list)  # the readers and the waiter

    @property
    def head(self) -> str:
        return " ".join(self.command.split())[:60]

    @property
    def age(self) -> float:
        return (self.started + self.seconds if self.state != "running" else time.monotonic()) - self.started

    def text(self) -> str:
        out = self.out.decode("utf-8", errors="replace")
        err = self.err.decode("utf-8", errors="replace")
        text = out.rstrip("\n")
        if err.strip():
            text += ("\n" if text else "") + "[stderr]\n" + err.rstrip("\n")
        if self.dropped:
            text += f"\n[{self.dropped:,} bytes not captured — the whole log: {self.log}]"
        return text

    def row(self) -> str:
        mark = {"running": "⏳", "finished": "✓", "stopped": "✗", "lost": "?"}[self.state]
        tail = f"exit {self.exit_code}" if self.exit_code is not None else self.state
        back = " · carried over a restart" if self.carried and self.state == "running" else ""
        return f"{mark} task {self.id} · {tail} · {self.age:.0f}s · {self.head}{back}"


class TaskRegistry:
    """The session's tasks: started by `Bash.run`, ended by their waiter, stopped by `Task(stop)` and by
    `aclose`. `on_finish` is the loop's hook (a finished task is injected into a running turn); the
    frontends read `tasks` for their row."""

    def __init__(self, *, log_root: Path, on_finish: Callable[[Task], None] | None = None, max_tasks: int = MAX_TASKS) -> None:
        self.log_root = log_root
        self.on_finish = on_finish
        self.max_tasks = max_tasks
        self.tasks: list[Task] = []
        self._next = 1

    @property
    def running(self) -> list[Task]:
        return [t for t in self.tasks if t.state == "running"]

    def _task(self, ref: str | int) -> Task | None:
        try:
            n = int(ref)
        except (TypeError, ValueError):
            return None
        return next((t for t in self.tasks if t.id == n), None)

    def rows(self) -> list[str]:
        if not self.tasks:
            return ["no tasks"]
        return [t.row() for t in self.tasks if t.state == "running"] + [t.row() for t in self.tasks if t.state != "running"]

    async def start_host(self, argv: list[str], command: str, *, cwd: Path | None, env: dict[str, str] | None) -> Task:
        """A host task: one process group, its pipes read into the buffer, its end awaited in a task of
        its own. Raises `OSError` when the process cannot start (the caller's error result)."""
        if len(self.running) >= self.max_tasks:
            raise RuntimeError(_refused(self))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        return self._adopt(proc, command, where="host", readers=[proc.stdout, proc.stderr])

    async def start_container(self, argv: list[str], command: str) -> Task:
        """A sandboxed task: `docker run -d --name …` answers with the container's id at once; the waiter
        reads `docker wait` for the exit and `docker logs` for the output. Raises `RuntimeError` with
        docker's words when the container does not start."""
        if len(self.running) >= self.max_tasks:
            raise RuntimeError(_refused(self))
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await asyncio.wait_for(proc.communicate(), 30)
        if proc.returncode != 0:
            raise RuntimeError(f"docker run -d failed: {err.decode('utf-8', errors='replace').strip()[:300]}")
        container = out.decode("utf-8", errors="replace").strip()
        return self._adopt(None, command, where="sandbox", container=container)

    def _adopt(
        self,
        proc: asyncio.subprocess.Process | None,
        command: str,
        *,
        where: str,
        container: str | None = None,
        readers: list[asyncio.StreamReader | None] | None = None,
    ) -> Task:
        task = Task(self._next, command, time.monotonic(), "running", where, proc=proc, container=container)
        self._next += 1
        self.tasks.append(task)
        try:
            self.log_root.mkdir(parents=True, exist_ok=True)
            task.log = self.log_root / f"{task.id}.log"
        except OSError:
            task.log = None  # the buffer alone: said by `text()`, which names no file then
        if proc is not None:
            streams = [s for s in (readers or []) if s is not None]
            task._tasks = [asyncio.create_task(self._read(task, s), name=f"metro-task-{task.id}-read") for s in streams]
        task._tasks.append(asyncio.create_task(self._wait(task), name=f"metro-task-{task.id}-wait"))
        return task

    async def _read(self, task: Task, stream: asyncio.StreamReader) -> None:
        """Into the buffer (head and tail as a foreground call keeps it) and into the log file, line by
        line; stdout and stderr share the buffer's `out`/`err` by which stream this is."""
        is_err = task.proc is not None and stream is task.proc.stderr
        buf = task.err if is_err else task.out
        tail: deque[bytes] = deque()
        tail_size = 0
        file = None
        if task.log is not None:
            with contextlib.suppress(OSError):
                file = open(task.log, "ab")  # noqa: ASYNC230 — a log line a write, on a local file: shorter than a thread's round trip
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                if file is not None:
                    with contextlib.suppress(OSError):
                        file.write(line)
                room = MAX_CAPTURE - len(buf)
                if len(line) <= room:
                    buf += line
                else:  # past the cap: the head is whole, the tail is kept by halves (a foreground call's rule)
                    if not tail:
                        del buf[MAX_CAPTURE // 2 :]
                    tail.append(line)
                    tail_size += len(line)
                    while tail_size > MAX_CAPTURE // 2 and len(tail) > 1:
                        tail_size -= len(tail.popleft())
                    task.dropped += len(line)
            if tail:
                buf += b"".join(tail)[-MAX_CAPTURE // 2 :]
        finally:
            if file is not None:
                file.close()

    async def _wait(self, task: Task) -> None:
        """The task's end: the exit code and its seconds, then `on_finish`. A host task waits on its
        process then its readers; a container's on `docker wait`, its output read after by `docker logs`."""
        try:
            if task.proc is not None:
                await task.proc.wait()
                await asyncio.gather(*task._tasks[:-1])
                task.exit_code = task.proc.returncode
            else:
                code = await _docker("wait", task.container or "")
                with contextlib.suppress(ValueError, TypeError):
                    task.exit_code = int(code.strip())
                out, err = await asyncio.get_running_loop().run_in_executor(None, _docker_logs, task.container or "")
                task.out += out[-MAX_CAPTURE:]
                task.err += err[-MAX_CAPTURE:]
                await _docker("rm", "-f", task.container or "")  # metro's own: never the model's gated `docker`
            if task.state == "running":
                task.state = "finished"
        except asyncio.CancelledError:
            raise
        except Exception:
            task.state = "lost"
        finally:
            task.seconds = time.monotonic() - task.started
            if self.on_finish is not None and task.state == "finished":
                with contextlib.suppress(Exception):
                    self.on_finish(task)

    async def stop(self, ref: str | int) -> str:
        """Stop a task: SIGTERM to its group, SIGKILL past the grace (the host); `docker rm -f` (the
        sandbox). Its state is `stopped`, whatever the waiter then sees."""
        task = self._task(ref)
        if task is None:
            return f"no task {ref}"
        if task.state != "running":
            return f"task {task.id} is not running ({task.state})"
        task.state = "stopped"
        if task.proc is not None:
            # the whole group, as a cancelled foreground call is killed (`bash.kill_group`): the shell alone
            # would leave `sleep` holding the pipes, and the stop ran out its grace on a plain `sleep`
            # (2026-12-11, the self-test)
            kill_group(task.proc, force=True)
            try:
                await asyncio.wait_for(task.proc.wait(), STOP_GRACE)
            except TimeoutError:
                kill_group(task.proc, force=True, grace=0, kill_signal=signal.SIGKILL)
                await asyncio.wait_for(task.proc.wait(), STOP_GRACE)
            # the readers end by themselves once the group is dead: the pipes hit EOF. Awaited, never
            # cancelled here — a cancelled one leaves its pipe's transport to the GC, which finds the loop
            # closed ("Event loop is closed" at exit, the self-test; `ResourceWarning: subprocess is still
            # running", 2026-12-12).
            readers = [t for t in task._tasks if t.get_name().endswith("-read")]
            _, still_open = await asyncio.wait(readers, timeout=STOP_GRACE)
            for t in still_open:
                t.cancel()
            if still_open:
                await asyncio.wait(still_open, timeout=STOP_GRACE)
            # and the transport is closed here, on the loop it belongs to: a process with pipes that never saw
            # `communicate()` to its end is not closed by `wait()` alone, and its `__del__` would complain at
            # the next GC — with the loop gone (2026-12-12)
            transport = task.proc._transport
            if transport is not None and not transport.is_closing():
                transport.close()
            task.seconds = time.monotonic() - task.started
            task.exit_code = task.proc.returncode
        elif task.container:
            await _docker("rm", "-f", task.container)
            for t in task._tasks:
                if not t.done():
                    t.cancel()
            task.seconds = time.monotonic() - task.started
        return f"stopped task {task.id}"

    def output(self, ref: str | int, *, tail: int = 60) -> str:
        task = self._task(ref)
        if task is None:
            return f"no task {ref}"
        lines = task.text().splitlines()
        shown = lines[-tail:] if len(lines) > tail else lines
        exit_note = f" · exit {task.exit_code}" if task.exit_code is not None else ""
        head = f"task {task.id} · {task.state}{exit_note} · {task.age:.0f}s\n"
        return head + ("\n".join(shown) if shown else "(no output yet)")

    async def aclose(self) -> list[str]:
        """Every running task stopped, in parallel, each bounded by its grace: what `Runtime.aclose` calls.
        Returns the rows said at the end (`stopped task 1 · …`)."""
        running = list(self.running)
        if not running:
            return []
        said = await asyncio.gather(*(self.stop(t.id) for t in running))
        for t in self.tasks:
            for sub in t._tasks:
                if not sub.done():
                    sub.cancel()
        return list(said)

    async def hand_over(self) -> tuple[list[CarriedTask], list[str]]:
        """A restart's way out (phase 3, 2026-12-12): the host tasks stopped — a process group cannot cross an
        `execve` — and the sandboxed ones handed to the successor as carried records: their containers are
        the daemon's and run on. Their waiters are let go here (the process leaves: nothing of it awaits).
        Returns what to carry and the rows to say."""
        host = [t for t in self.running if t.where == "host"]
        said = list(await asyncio.gather(*(self.stop(t.id) for t in host))) if host else []
        carried = [
            CarriedTask(t.container or "", t.command, time.monotonic() - t.started)
            for t in self.running
            if t.where == "sandbox" and t.container
        ]
        pending = [sub for t in self.running for sub in t._tasks if not sub.done()]
        for sub in pending:
            sub.cancel()
        if pending:
            await asyncio.wait(pending, timeout=STOP_GRACE)  # let go, and seen to the end: nothing of this process outlives the exec
        for t in self.running:
            t.state = "lost"  # this process's view of it ends here: the successor's is the one that counts
        return carried, said

    async def reattach(self, carried: list[CarriedTask]) -> list[str]:
        """A successor's start: the tasks the predecessor carried, each asked of the daemon — a container still
        running is adopted again, its age the time since it really started; one that ended while no process
        watched it, or whose name the daemon does not know, is said and not adopted. A row a re-attached one."""
        if not carried:
            return []
        said = []
        for c in carried:
            try:
                state = await _docker("inspect", "--format", "{{.State.Status}}", c.container)
            except RuntimeError as e:
                said.append(f"task {c.command[:40]!r} is gone: {e}")
                continue
            if state.strip() != "running":
                said.append(f"background task ended during the restart: {c.command[:60]} ({state.strip() or 'removed'})")
                continue
            task = Task(self._next, c.command, time.monotonic() - c.seconds, "running", "sandbox", container=c.container, carried=True)
            self._next += 1
            self.tasks.append(task)
            try:
                self.log_root.mkdir(parents=True, exist_ok=True)
                task.log = self.log_root / f"{task.id}.log"
            except OSError:
                task.log = None
            task._tasks.append(asyncio.create_task(self._wait(task), name=f"metro-task-{task.id}-wait"))
            said.append(f"re-attached task {task.id} · {task.age:.0f}s · {task.head}")
        return said


def _refused(registry: TaskRegistry) -> str:
    return "too many tasks running ({}): stop one first — {}".format(len(registry.running), "; ".join(t.row() for t in registry.running))


async def _docker(*args: str) -> str:
    """A docker CLI call of metro's own, on the host: the registry's `wait`/`logs`/`rm` of a container it
    named. Never through the sandbox's gate — that is the model's, and read-only."""
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:2])} failed: {err.decode('utf-8', errors='replace').strip()[:200]}")
    return out.decode("utf-8", errors="replace")


def _docker_logs(container: str) -> tuple[bytes, bytes]:
    import subprocess

    proc = subprocess.run(["docker", "logs", container], capture_output=True, check=False, timeout=30)
    return proc.stdout, proc.stderr


class TaskTool:
    """`Task`: what runs in the background — `list` (the running and the recent), `output` (a task's,
    its tail), `stop`. List and output are read-only; stop is local (the task was started under a
    permission the user already granted)."""

    name = "Task"
    is_read_only = False
    session_only = True  # the session's main loop alone offers it (`tools.session_only`): it stops the parent's tasks

    description = (
        "The background tasks of this session — commands started with `Bash(background: true)`. `list`: "
        "what runs and what has ended, with its age; `output`: a task's output so far or at its end (its "
        f"last lines, the whole log under {LOG_DIR}/); `stop`: end one. A finished task is announced by "
        "itself: a note with the next tool results, or a row between prompts."
    )
    input_schema = schema(
        {
            "action": {"type": "string", "description": "list | output | stop", "enum": ["list", "output", "stop"]},
            "id": {"type": "integer", "description": "the task's id, for output and stop"},
            "tail": {"type": "integer", "description": "how many lines of the output to show (default 60)"},
        },
        ["action"],
    )

    def __init__(self, registry: TaskRegistry) -> None:
        self.registry = registry

    def is_read_only_call(self, args: dict[str, Any]) -> bool:
        return str(args.get("action")) in ("list", "output")

    def local_call(self, args: dict[str, Any]) -> bool:
        return str(args.get("action")) == "stop"

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        action = str(args.get("action") or "list")
        if action == "list":
            return ToolOutput("\n".join(self.registry.rows()))
        if action == "output":
            ref = args.get("id")
            if ref is None:
                return ToolOutput("which task? give its id", True)
            return ToolOutput(self.registry.output(ref, tail=int(args.get("tail") or 60)))
        if action == "stop":
            ref = args.get("id")
            if ref is None:
                return ToolOutput("which task? give its id", True)
            return ToolOutput(await self.registry.stop(ref))
        return ToolOutput(f"unknown action {action!r}: list, output or stop", True)


__all__ = ["LOG_DIR", "MAX_TASKS", "STOP_GRACE", "Task", "TaskRegistry", "TaskTool", "local_call", "read_only_call"]
