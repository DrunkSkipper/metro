# Background tasks — an architecture pass before the code (2026-12-11)

**Target:** `Bash(background: true)` answering with a task id at once while the command runs on, and a
`Task` tool to list, read and stop them (G3 of `notes/reviews/harness-gaps-2026-12-10.md`).
**Why now:** the pt-ngfw field test — 12 Bash calls past 110 s in three turns, the C++ tree's rule; the
global METRO.md works around it on sbx by hand ("build detached and poll").
**Agreed with the user before this document (a `Question`):** *A — a task lives inside its session's
process.* It is a child of the metro process and dies with it (`/exit`, a crash); the auto-restart hands
running tasks over where it can. Not a daemon, nothing on disk, no process that outlives the permission
that started it. B (tasks that outlive metro) is named below as the later addition, not built.
**Read:** `tools/bash.py` (`run`, `_read_capped`, `kill_and_drain`, `_settle`), `sandbox.py` (`plan`, the
argv, the docker gate), `loop.py` (`inject`, `_run_tools`, `_steps`), `app.py` (`Runtime`, `aclose`),
`repl.py` (`_restart`, `_side_event`, the status row), the pty scenarios' shapes.
**Confidence:** high for what the code does (each claim names its `file:line`); the sizes are estimates.

## The system as it stands

```
model ─ ToolUse(Bash, {command}) ─ permissions ─ hooks ─ AgentLoop._run_tools
      one call at a time (Bash is not read-only: sequential, in model order)
        └ Bash.run(args, ctx)
            ├ host_command(command)                 `!host` prefix → the host
            ├ sandbox.plan(command, root, …)        the `docker run --rm …` argv, or a fallback's reason
            ├ asyncio.create_subprocess_exec(*argv, start_new_session=True)   one process group
            ├ readers: _read_capped(stdout), (stderr)   head + tail, MAX_CAPTURE
            └ await _settle([proc.wait(), *readers], timeout)  120 s default, 600 at most
                ├ done: the text, `[exit N]`, `[N s]`, the check kind → ToolOutput
                └ timeout: kill_and_drain(proc) — the group killed, its output drained
Runtime.aclose(reason)   session_end → MCP → provider → the session file. No process is known to it.
AgentLoop.inject(text)   a typed prompt mid-turn: kept in `_injected`, delivered after the next tool results
```

Three properties the design must keep:

1. **The permission is decided once, before the run** (`_run_tools`: rules → hooks → user), from the
   command as written. A background task is the same decision on the same command: nothing new to ask.
2. **A call's process group is cancelled whole.** Ctrl-C reaches `run` as `CancelledError`, which shields
   `kill_and_drain`: nothing is left running. A background task must be as tidy when *it* is stopped.
3. **A `tool_use` has exactly one result.** A background call answers at once with its task id: that is
   its result. The task's end is *not* a tool result; it is a notice, delivered the way an injected prompt
   is — after the next tool results, or before the next prompt when the turn is over.

## Load-bearing decisions

1. **A — the session's process owns its tasks.** A task is a record in a `TaskRegistry` on the runtime
   (`rt.tasks`), holding the process (host) or the container name (sandbox), its readers, its state.
   `Runtime.aclose` stops them: a runtime that ends never leaves a child behind. The auto-restart is the
   one way a session continues: the successor can re-attach to a *sandboxed* task by its container name
   (the container is the daemon's, not the process's) — a host task cannot cross an `execve` and is
   stopped before it, said in a row. *(Phase 2; phase 1 stops tasks on a restart too, and says so.)*
2. **A sandboxed task is a named container; a host task is a process group.** In the sandbox the
   difference from a foreground call is two argv words: `--name metro-task-<id>` instead of `--rm`, and
   `docker run -d` (its stdout is the container's id). The image, mounts, network and the gate stay as
   `plan` builds them: the task runs under the same containment as any call. Metro reads its output
   through `docker logs` and stops it through `docker rm -f`, as itself (the daemon's socket on the host),
   never through the model's `docker`: the read-only gate lets a *model's* `docker` list and read, and a
   `rm` through the gate is refused — metro's own stop does not go through the gate.
   *(Checked against the gate: `docker/sandbox/relay.py`'s rule is GET/HEAD on the read-only paths; the
   registry's `docker logs`/`rm` are metro's own host calls, outside any sandbox.)*
3. **The task's end is an event, not a tool result.** `TaskFinished(id, exit, seconds)` → the loop's
   `inject` (a `[task finished]` note after the next tool results) while a turn runs; between prompts it
   is a kept row and, in the chat, a message. A `TaskCompleted` hook fires with it (the hooks' table has
   the event names already: `SubagentStart`, `PostToolUseFailure` — this is one more, G4's last piece).
4. **One buffer, two views.** The task keeps `_read_capped`'s head-and-tail buffer (MAX_CAPTURE), so
   `Task(output)` returns what a foreground call would have returned — and the on-disk log is the
   user's, not metro's: a task writes `stdout`/`stderr` to `.metro/tasks/<id>.log` (append, the
   project's own ground) so a build's whole output survives the buffer and can be `Read` with `offset`.
   *(The buffer is what the model reads; the file is what a human reads. Neither replaces the other.)*
5. **The task's row.** Under the status block, as the sub-agents' row: `⏳ 2 running · build 3m12s ·
   tests 0m40s` (a name is the command's first words), Ctrl-A's menu gaining a page, or its own `/tasks`.
   *(Decision: its own row and `/tasks`; the agents' menu stays the agents'.)*

## Components — where each change goes

| Where | What | Size |
|---|---|---|
| `tools/tasks.py` (new) | `TaskRegistry` (`start`, `stop`, `list`, `output`, `wait`, `aclose`), `Task` (the record: id, command, started, state, buffer, process/container, log path), the `Task` tool itself (`list`, `output`, `stop`), `is_read_only_call` per sub-command | M |
| `tools/bash.py` | `run(background=True)`: the same permission, the same plan; `-d`/`--name` for the sandbox, no await of the end — hand the process to the registry and answer `started task N: <command head>` | S |
| `sandbox.py` | `plan(..., name=…)`: `--name` for `--rm`, and `docker start -a`-free detach: `run -d` returns at once | S |
| `loop.py` | the registry's `on_finish` → `inject`; `TaskFinished` in the wire view is a note, never a tool_use (the pairing holds) | S |
| `app.py` | `rt.tasks`, `aclose` stops them all (bounded, `DEAD_CLOSE_S`-like), `TaskCompleted` hook | S |
| `repl.py` / `telegram_ui.py` | the running-tasks row; `/tasks`; a finished task as a kept row; the chat's message | S–M |
| `prompts.py` | the Bash description says what `background` is for and what it costs (a tool's description beats a prompt rule) | S |
| tests | unit: start/list/output/stop/aclose on a fake; pty: a long `sleep` in the background, the row, the notice; sandbox: the argv (`-d`, `--name`) as a suite test over the real argv, no container started | M |

**Not changed:** the permission path (decided before, as now); the wire's shape (a task's id is a text
result; its end is a note); the session record (a `task_start`/`task_end` record pair, additive).

## Scenarios walked

- **A 5-minute build under a 2-minute cap (the field test's case).** `Bash(command="ninja -C build",
  background=true)` → the plan, `docker run -d --name metro-task-1 …` → answers `started task 1` in
  0.4 s. The turn goes on; `Task(list)` says `1 running · 3m12s`; the model polls or does other work.
  At the end: `[task 1 finished: exit 0 · 5m01s]` after the next tool results, the full log in
  `.metro/tasks/1.log`. **Holds.**
- **The model never looks again.** The task ends between turns: a kept row, a chat message, and the next
  prompt's context says it (a note under the prompt, as `HOOK_CONTEXT_NOTE` is). Nothing is lost. **Holds.**
- **Ctrl-C while tasks run.** The turn is cancelled; tasks are *not* (they were started on purpose, the
  user's `a`/yolo covers them); the row stays until they end or `/tasks stop` / `Task(stop)`. **Holds**
  *(a decision: cancelling a turn cancels its calls, not its tasks — the user asked for them to outlive
  the step; the row is where they are seen.)*
- **`/exit` with a task running.** `aclose("exit")` stops them, bounded; the exit waits no longer than
  the stop's timeout (a few seconds), and the row says `stopped task 1`. **Holds.**
- **A restart with a sandboxed task running.** Phase 1: stopped like `/exit`, said. Phase 2: the
  container's name is carried (`RESTART_TASKS_ENV`), the successor's registry re-attaches (`docker
  logs -f`, `docker inspect` for the end), the row returns. A host task: stopped, said (an `execve` is
  the one boundary a child cannot cross). **Holds in both phases; phase 2 is additive.**
- **The task outlives the buffer.** A build printing 50 MB: the buffer holds head and tail, the file all
  of it; `Task(output)` says `… N bytes not captured; the whole log: .metro/tasks/1.log`. **Holds.**
- **A hostile command.** The permission saw the same command as a foreground call would; the sandbox is
  the same container policy; the gate keeps the daemon read-only for the model. `Task(stop)` is metro's
  own `docker rm -f` of a name it minted (`metro-task-<n>`): never a model-given name. **Holds.**
- **A task that never ends.** No timeout applies by design (that is the point); `Task(list)` shows its
  age; a cap on concurrent tasks (4, as `max_agents`) refuses a fifth with a row naming the running ones.
  `/exit` stops it. **Holds.**
- **The daemon dies under a sandboxed task.** `docker logs` fails: the task is marked `lost` (its exit
  unknown), said; never spun on. **Holds.**
- **Two sessions of one repo.** Task ids are per session (`metro-task-<session id's random half>-<n>`),
  so two containers never share a name; each registry stops its own. **Holds.**

## What is preserved

- The permission decided once, before the run, from the command as written.
- One `tool_use`, one result; a task's end is a note, never a second result.
- A runtime that ends leaves no child behind (`aclose`), as a cancelled call leaves none.
- The sandbox's containment is the same for a task as for a call; the model's `docker` stays read-only.
- The record is additive (`task_start`, `task_end`); the wire's shape does not change.

## Phases

1. **The core (a day):** `TaskRegistry`, `Bash(background)`, the `Task` tool, the end as an injected
   notice, `aclose` stopping tasks, the unit tests and the sandbox argv test. Host tasks first — the
   field test's case is the sandbox's, so the sandbox argv lands in the same phase.
2. **The surfaces (half a day):** the row, `/tasks`, the chat's message, the `TaskCompleted` hook, the
   task record pair, a pty scenario.
3. **The restart's hand-over (half a day):** `RESTART_TASKS_ENV`, the successor re-attaching to a
   sandboxed task. Only if phase 1's first use shows tasks dying with the auto-restart.
4. **B, later, on a record:** tasks that outlive metro — a table on disk under the project's `.metro/`,
   a trust question at the start (a process that outlives its session's permission), reaping at the
   next start. Not designed here.

## Coverage and limits

Read, not run: no line of this was prototyped; the docker detach (`-d` with the gate's root wrapper) and
`docker logs -f`'s end-detection are the two places a probe comes before the code (an hour each). The
sizes are estimates. Not read: `telegram_ui.py`'s status text in detail (the row's chat twin is phase 2).
