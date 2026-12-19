# METRO.brief.md

This is `METRO.md`'s distillate: what the context carries of it (2026-12-19). `METRO.md` — beside this
file — is the reference: the contracts, the traps and each rule's story are in it, and a rule named here
without its detail is read there with `Read` before the change that touches it.

## What this is

metro is a from-scratch LLM agent harness: a Claude-Code-style terminal coding agent (`metro`
one-shot / REPL) that can also be driven headlessly from Telegram. Home `~/.metro` (`METRO_DIR`),
Claude Code's layout, metro's own files only — never another tool's `CLAUDE.md` or `.claude/`. In a
project it reads `<cwd>/.metro/`; this file pair is metro's own instructions for its own checkout.

## Commands

Python 3.12 + uv (PEP 695 generics: never the macOS system `python3`): `uv run`, `.venv/bin/python`.
`make fast` while iterating (ruff + the non-slow suite); `make check` once before done (lint + all,
pty scenarios). `make format`. One test: `uv run pytest tests/test_x.py -k word -n0`. `metro --debug`
logs every provider request to `~/.metro/logs/wire.log`. `metro doctor` after a provider/wire change.

## Test harness (`tests/conftest.py`)

- `FakeProvider(script)`: each `stream()` takes one step — `Say`, `Call(name, input)`, `Calls`,
  `Stop`, `Fail`, `FailAfter`, `Hold`, `Burst`; `think=` streams thinking first; requests in `.requests`.
- `make_loop(provider, tmp_path, tools=, permissions=)` + `collect(loop, prompt)`; the real runtime
  around a fake: `build_runtime(Config(), tmp_path, provider=fake)`; the REPL through `ScriptedRepl`,
  its internals through `ReplDriver` (`driver(repl)`); `FakeTool`, `AllowAll`, `retryable()`.
- `fast_sleep` makes `asyncio.sleep` instant (never bind `sleep` as a default arg).
- No test may hang (`TEST_TIMEOUT_S`; `METRO_TEST_TIMEOUT_S` shortens it). A started MCP manager is
  closed in a fixture's teardown. `isolated_dirs` strips `TELEGRAM_MCP_URL` — the daemon is off-limits.
- A wait is an event or a bounded condition, never a bare sleep; a real clock bound carries `slow`.
- pty (`tests/pty_harness.py` + `test_pty.py`): the real prompt path; one scenario a test; the child
  runs `yolo`, no hooks; a wait under a turn needs `_Pty.settle = 0.1`. A fake's signature is `**kw`.

## Architecture

```
cli.py ─┬─ one-shot (run_oneshot)                telegram_ui.py ──┐
        ├─ Repl (repl.py + layout.py + commands.py                │  UIEvents
        │            + render.py + status.py)                     │
        └─ verbs: doctor / sessions / mcp                         │
                 │                                                │
                 ▼                                                ▼
        app.build_runtime() ──► AgentLoop.run_turn() ──► frontend renders / resolves asks
```

**Map.** `repl.py` the `Repl` (state, dispatch, `_cmd_*` behind `_HANDLERS`); `layout.py` the
prompt_toolkit prompt block only; `commands.py` the slash table and parsers; `text.py` pure text
geometry; `render.py` the `Printer` alone; `mouse.py` the wheel; `scroll.py` a scrolled surface
(`Scroll` over a `Reader`); `WindowReader` the one adapter over a `Window`, `end_in_view` the one
answer to "at its end?"; `transcript.py` the one renderer of a message list (window, viewer, replay);
`viewer.py` Ctrl-O; `status.py` the toolbar and the chat's status text. **`types.py` is the only shared
vocabulary** — no client library past `provider/`; `RawBlock` carries unknown blocks through untouched.
A step that ran the endpoint's own tools (`server_tool_use`) reports *their* reads in its usage —
`Message.context_count` is None there, `loop.context_used` keeps the last clean step's (one search billed
1.76M tokens under a 346k prompt, 2026-12-19).

**Providers.** No SDK: `provider/` is metro's own client over `httpx2`. `BaseProvider` is the loop, the
failures, `complete`, the models' paging, the wire log; a wire is a specialization with five hooks
(paths, version header, `_params`, assembler, models page): `AnthropicProvider`, `OpenAIProvider`
(`ProviderConfig.wire = "openai"`: ollama, vLLM). `Provider` stays a Protocol (the tests' fakes).
Recorded frames are the oracle (`tests/fixtures/wire/`, `test_anthropic_provider.py`,
`test_openai_recorded.py`). ollama ignores `max_completion_tokens`, honours `max_tokens`
(`ProviderConfig.max_tokens_name`); its reasoning is `delta.reasoning`, vLLM's `reasoning_content`.
A thinking model is not made fast by thinking less: fast is one that answers directly, or a forced
JSON answer (`response_format: json_schema`) — a local model is the shadow classifier's, never the
decision's.

**Wiring** (`app.py`): config → provider → skills → instructions → *frozen* system prompt → tools →
`PermissionPolicy` (+ `AutoModeClassifier` as `.auto`) → `MCPManager` → `Compactor` → `AgentLoop` →
`Runtime`. Every way a runtime ends is `Runtime.aclose(reason=…)` — never a by-hand record, never
twice; each close runs whatever the one before did (a raising hook is a row, not the end of the others),
and the shadow classifier's provider is the runtime's to close too. A resume comes back on a *repaired* transcript (`session.repair_pairing`: an unanswered tail, a
pairing broken mid-list) and seeds the read-before-write guard from it (`tools.files.seed_read_files`).
A project's executable config (`.mcp.json`, hooks) loads only where `config.cwd_trusted` is
true. A frontend resolves permission asks its own way — and only resolves them: an ask that reaches
one is the user's question in every mode, yolo included. A run's closing facts are read once
(`types.TurnFacts`).

**The loop owns transcript validity, one turn at a time.** `run_turn` on a running loop is refused.
Every `tool_use` gets exactly one `tool_result` in the next user message — success, error, denial or
Ctrl-C. A cut stream keeps its text (stop reason `interrupted`), never its thinking or a half-written
call. The degenerate guard (on by default) ends a repeating or thin stream as `degenerate output`;
more tool calls than `max_tool_calls` (32) ends the turn, none run, cut while it streams. **Every
degenerate ending writes an artifact** beside the transcript (`<id>.degenerate/NNN-<kind>.txt`, its
path on the `turn_error` line). A tool call cut at `max_tokens` — or by the guard, on an input that runs
away into whitespace — is answered with errors and never run; the model re-issues, and twice in a row
ends the turn. A `Question` step carries nothing else. On a tool step permissions
are decided first in model order, then read-only tools run concurrently, the rest sequentially.

**The wire is a view of the transcript** (`prune.py`, `AgentLoop.wire()`): the last turn's thinking
and the last two turns' results and inputs in full; older ones trimmed (`keep_thinking_turns`,
`keep_results_turns`, `keep_input_turns`). `loop.messages`
and the record keep everything. It changes only where a prompt starts, so the cache prefix holds. A
step cut at `max_tokens` or by the guard is one stand-in pair on the wire, whatever the keeps
(`_collapse_cut_steps`); a result's pictures leave the wire with its third-old turn.

**Retries are metro's** (`max_retries=0` at the client): retryable `ProviderError`s, up to 6 attempts;
a failure after visible *text* is `StreamInterrupted`, never retried (text already shown is never
duplicated); thinking alone on screen does not count — the Printer drops the failed attempt's thought
on `RetryScheduled`. The assembler keeps what the frames only imply: a thinking block's
`signature_delta` (or a resent block is refused), the usage split across two frames merged, a cut
tool call's input kept under `_raw` (`types.cut_input`), a stream without its end mark a failure.

**Permissions are pure rules** (`permissions.py`): deny rules > allow rules > session grants > MCP
trust > class default (`is_read_only` → allow, else ask — per call: `read_only_call`, `local_call`,
`always_asks`; `tools.read_only_call` and its two are the one answer the policy, the loop and a
sub-agent share). An `always_asks` call (`Git`'s `fetch`/`pull`/`push`, `Bash` leaving the sandbox)
asks in every mode but read-only, over any grant, and offers no `a`. Bash prefixes: an allow-prefix
must cover every shell segment, a deny prefix any one (inside `$(...)` too); substitution, backticks,
redirection, a background job or a newline is never auto-allowed by a prefix; a rule may be a regex
(`allow_bash_re`, whole against a segment, the same guards; a broken one refused at load); the deny lists
sit after the mode — yolo allows a shell command before them. `a` grants the command
and its
`always_prefix`; only single quotes suppress `$(...)` — double-quoted text is scanned as well. In `auto` mode only the "ask" bucket goes to the classifier (`auto_mode.py`,
the `fast_model` unless `auto_mode_model`), and **its verdict passes as it is** — the `decision`
field of its JSON answer, unparsable → `ask`, never re-read from its prose. Static rules always
win; an `always_asks` call is never the classifier's. **A shadow classifier never decides**
(`auto_mode_shadow`): every classified call is also sent to it, after the verdict, in a task of its
own; each landed verdict is a `shadow_verdict` record and a line in `~/.metro/shadow/<session>.jsonl`.
`auto_mode_shadow_json` forces its answer (`VERDICT_SCHEMA`, no thinking). Write roots confine the
write tools; `allow_paths` lets a write through unasked; a plain `rm`/`mv` of a file read this session
inside them runs unasked — no recursion, no glob, not compound with anything else (`plain_write_targets`);
a scratch tree is unasked ground for `rm`/`mv` whose every path resolves inside it (`..`, a symlink
leading out, `$VAR`, a brace or one path outside asks). **Plan mode** is read-only
with a way out (`ExitPlanMode`). **Kept paths** (`[permissions] deny_paths`) are refused before the
mode, by a path or by a word of a shell command, and left out of sweeps; the list ships empty.
**Declared secrets are named in a result, never shown** (`redact.py`, `AgentLoop._redacted`; a
sub-agent's redactor is its parent's).

**Cache-prefix stability is a design constraint.** The system prompt is composed once per session,
tools are sorted by name; no per-request variation in anything that precedes the message list, and
none between prompts inside it. A block removed from a message already sent breaks the prefix there.

**Sessions** are append-only JSONL under `$METRO_DIR/sessions/` — the audit log. **Records are
additive: a new `type` is fine, an existing record's shape never changes.** `replay()` rebuilds the
message list. **`/rewind` puts the last turn's file edits back**, touching only the paths the turn
changed, refusing while the user changed one of those since; the transcript is not rewound. With paths,
those alone go back (a `rewind` record each; the pair spent when the tree holds nothing of the turn); bare
over several, a picker — x one, a all, esc keeps all.
`find_session` takes an id by the random half of it. A session's file is created by its first record
(`SessionStore.create` keeps the header in memory; a staged `tool_weight` rides with it): one that ran
no turn and saved no context is never saved. A result block's `summary`, `diff`, `duration_ms`,
`truncated` and `markdown` are the record's and the frontends', never on the wire.

**Compaction** (`compact.py`) is client-side: trigger at `context_limit × compact_at`, split at the
k-th-from-last real user turn so a pair is never cut; the summary is the fast model's, the first user
message after. **The running turn's start is `loop.turn_first`**, moved by the cut — a front-end never
holds an index of its own (a compaction at a turn's first step took three turns' recaps, 2026-12-19).
The soft ceiling (`compact_turn_end`) compacts after a turn that ends above the floor —
never after a cancelled or failed turn. `CompactionProgress` carries the summary's chars against
`expected_summary_chars` — a power law measured on the real compactions, never a fixed ratio.

**MCP** (`mcp_client.py`): the servers are owned by **one task** (`MCPManager._owned`) — never
`gather()` the handshakes, never close the exit stack from another task; a dead owner is replaced, a
stack whose owner is gone is dropped, never closed twice. A dead transport is marked, not fatal
(`connect_all()` reconnects). Tools become `mcp__<server>__<tool>`; resources and prompts are listed
at connect (an unanswerable list is an absent capability) — resources are the model's through two
read-only tools, `ListMcpResources` + `ReadMcpResource`, never from the SDK's cache; prompts are
`/server:prompt args`
(`app.expand_slash` is the one resolver). `[mcp] defer_tools`: a heavy tool rides as name and
description, `LoadArguments` returns its schema as a message. Server specs: `[mcp.servers.*]` over
`~/.metro/mcp.json` over `<cwd>/.mcp.json` (the project's only where trusted); the trust table is the
specs' (`app.trust_of`), seeded at build and re-seeded by `/mcp reload`. `/trust`, `/untrust`,
`/mcp reload` work in place — the transcript, the context and the session id stay; a resume comes
back on the prompt the session composed last. `tools/list_changed` applies between two steps.
`mcp.disabled` (a project's settings, trusted) switches servers off — metro's own checkout switches off
the servers its work never calls.

**Hooks** (`hooks.py`) are Claude Code's format from metro's own settings files (the project's only
where trusted). **The rules, then the hooks, then the user**: a PreToolUse hook's `deny` is final, its
`ask` is the user's question whatever the rules said (no `always`), its `allow` bypasses the rules'
question, its `updatedInput` is the call as it will run. A Stop hook's `block` sends the model on —
at most `STOP_HOOK_CONTINUATIONS` (5) times a turn; a SubagentStart hook's exit 2 vetoes the spawn.
Sub-loops have `hooks=None`.

**Sub-agents** (`tools/agent.py`, `agents.py`): the `Agent` tool spawns a fresh `AgentLoop` (the
session prompt + `SUBAGENT_PROMPT`, read-only tools, `NullSession`, the parent's provider and policy,
`max_turns` clamped to `max_agent_turns`); read-only itself, capped at `max_agents` (4). Defined agents
are `~/.metro/agents/<name>.md` and the project's. A sub-agent cannot ask; each call leaves a
`subagent` record in the parent's session; its findings are written the moment they are confirmed.

**Prompts** (`prompts.py`): a plain search goes to the `Grep` tool, a pipeline to the shell; **a range
is `Read`'s, a match is not a read, a check is a step**. **A fact in a tool's description beats a rule
in the prompt.** `Date:` is the session's first day; a session on a later day gets `DATE_NOTE`.

**The tools** are `Read`, `Write`, `Update`, `List_dir`, `Glob`, `Grep`, `Bash`, `Task`, `Git`,
`Skill`, `Agent`, `Question`, `Progress`, `ExitPlanMode`, `Fetch`, and `Diagnostics` where the project declares
one (`diagnostics` in its settings: a one-shot command through `Bash`, the check's twin — not an LSP session, measured). `Git` is a fixed operation list (a vetted
argv, never a flag string from the model): its reads are free, its local changes run unasked, its
`fetch`/`pull`/`push` always ask. `Write`/`Update`: all anchors located first, so one miss writes
nothing; a file changed since its Read is refused with what changed. **A tool declares its one line,
and the loop and the frontends read it** — no result is parsed by tool name.

**A fork the user's taste decides is `Question`**: one at a time, in model order, by the capability
the tool declares (`tools.asks_question`); the answer is the call's result; a sub-agent is never
offered it; no timeout anywhere.

**Background tasks** (`tools/tasks.py`): `Bash(background: true)` answers at once; **a task's end is a
notice, never a second tool result**; Ctrl-C does not stop a task, `Runtime.aclose` stops them all; a
sandboxed task survives the auto-restart.

**`Bash` runs in a sandbox container by default** (`sandbox.py`): one throwaway container a call, the
network off, the repo mounted, `HOME` of its own (the safe parts of `~/.metro` read-only — never
`settings.json`, `mcp.json`, `mcp/`). `permissions.py` decides *whether* a command runs, the sandbox
*where*. The venv rule: the project's `.venv` binds the host's interpreter — the sandbox's own is
mounted over it; `uv sync` is a host operation. Docker is in there read-only behind a gate; the way
out is `!host command` / `Bash(host=True)` / `--no-sandbox`, and **leaving the sandbox asks the user
every time**, in every mode but read-only. No test starts a container (`METRO_NO_SANDBOX=1`).

**Themes** (`theme.py`): **no colour literal outside `theme.py` — and none in the tests** (a built-in
theme's is read off the theme). The model's markdown wears the theme in both renderers.

**Config** (`config.py`): defaults → `~/.metro/config.toml` → `--config FILE` → CLI flags; `${VAR}`
expanded, so no keys live in files. Default provider `zai` (GLM through Z.ai's Anthropic-compatible
endpoint, its own server-side tools as `RawBlock`s). `[providers.<name>] effort` per streamed request,
`complete()` pinned to `utility_effort=low`. The classifier's model: `auto_mode_model`, then the
provider's, then its `fast_model`, then the main model. `/model <id>` sets it and appends a `model`
record — what a resume comes back on.

**Telegram is MCP end to end — one dockerised daemon for every client** (`docker/telegram/`): the one
long-poller; routing by reply-to, else the chat's default session — a message for one in a turn waits there, and the chat is told (a `/sessions` row marks it); a whitelist of Telegram users; the
first line of every message is the instance's name. Every tool takes Markdown; **the URL carries the
token, so no log may quote it**. `/help` is the daemon's (`BOT_COMMANDS`); `/status` is the instance's —
the session's own answer, **out-of-band** (a busy session's poll takes it with its taps); the
harness's one line is `/metro_status`. **The inline keyboard is a list of rows.** The front-end's
`_worker` re-raises a cancel meant for it; the test harness stops every started harness on teardown.

**The REPL receives too** (`TelegramInbox`): an inbox over the REPL's own MCP client, an idle poll
while the prompt waits and a long-poll heartbeat under a turn (raced against the turn's end); both
bounded, the daemon marked dead past the bound and reopened. A Telegram-originated turn's answer goes
back to the chat; the text shown before an ask goes to the chat before the ask; with the mirror on
(`/tg`) a typed turn's goes there too (`Repl._reply_goes_to_chat` is the one question). A plain
message taken under a turn joins the turn (`AgentLoop.inject`, never a second turn on the loop); a
`/command` or `! shell` under a turn waits — `/status` aside. The prompt is marked for the model
(`TELEGRAM_MARK`), on the wire and in the record, never in the echo. Asks follow "report to tg"; a
reply to a question's message is the answer. A photo rides its record as a picture.

**REPL** (`repl.py`, `layout.py`): one live prompt_toolkit prompt with `patch_stdout(raw=True)`;
the bottom toolbar is the status line; the prompt `message` is layout rows, never printed; thinking is
buffered and never shown in the block. **What hangs off the runtime is bound in one place**
(`Repl._bind_runtime`). A kept row stands where it happened, never a tail note under every later
turn. Keys: Ctrl-C cancels a turn / clears a non-empty buffer / arms the quit guard on an empty
prompt; Esc never denies an ask; Shift+Tab cycles `auto → ask → yolo` (plan mode returns to the mode
it came from); `read-only` is never on the cycle.

**`scroll = metro`** (the default): the conversation is a window over the message list, whole answers
only; **each call with its own result directly under it** — the pairing is the position. Traps: a
Window with line wrapping scrolls only to its cursor (`conversation_cursor`, `_keep_top`); mouse
reporting only in this mode; **Enter must not move the screen**.

**The recap** (`recap.py`): dim `↳` rows under the usage line — asked, the count of calls, the fast
model's one line; it sits on the turn's answer. A finished turn's tool rows fold
(`collapse_tools`); a turn whose last edit went unchecked ends with one warning row — prose is no edit. **A cancelled
turn never auto-restarts** — if it wrote the sources, the next turn brings them in, and says so.

**Ctrl-O** is the viewer on the alternate screen (`viewer.py`), rows from `viewer.ViewerCache` warmed
in one worker thread. **The viewer and the `/btw` box are side views, never liabilities**: a fault in
one is a note; a waiting ask closes them. Vim keys by default: no binding may start with Escape.

**`/btw`** is `AgentLoop.ask` — the session prompt plus `SIDE_QUESTION_PROMPT`, no tools, nothing
recorded; **`AgentLoop.collect_ask` is the one collector** of a side question. **`/status [focus]`** is
the same path with the session as its context (`ask(transcript=True)`: the conversation as a turn
would next send it, the harness's facts and "current status" as its last message, the system prompt
untouched), usable beside a running turn.

**Inputs during a turn**: a prompt or skill *joins* the turn; a slash command queues (`_drain` in
order; `_run_input` is the single dispatcher); `/queue` is a picker over every waiting prompt — injected, queued,
a chat message taken under the turn — and a chat message edited in the chat is replaced where it waits (N10). An MCP
`/server:prompt` and a `/skill` resolve **inside the turn task** (`Repl._resolved`).

**`/restart`** replaces the process by `metro --resume <id>` between prompts only — `metro.restart`
is the one place that knows the carry's names; **the exit holds the terminal** (cooked mode turns an
Enter into a newline). The same happens by itself (`[repl] auto_restart`) at the end of a turn that
changed the package's `.py` files — against the turn's start, never the last look. **A restart's
successor is handed its predecessor's last take again.**

**Commands.** `/help` is generated from `COMMANDS` in `commands.py`: a name (with its `ARG_HINTS`
entry), its `COMMAND_HELP` line and `Repl._cmd_<name>` in `_HANDLERS` — the import-time check and
`test_help_lists_every_command` fail on a name missing. `/context` says what one request is made of.
`/init [local]` writes this project's `METRO.md` from the repository, never over an existing one.
**The work is the turn task** (`_like_a_turn`): a handler that awaits the model inside itself holds
the only loop that redraws and reads keys — proven only by a pty scenario. **A folder new to metro is
offered, once, at start** (`_offer_startup`).

## Things that have bitten

- JSON-Schema `"type"` may be a list — never use it as a dict key. `null` on an optional argument
  means "use the default"; a number or boolean written as text is coerced before the check.
- Model ids carry no `[1m]` suffix — Z.ai rejects it. Resent thinking is billed as input — hence
  `prune.py`; an assistant message may not arrive empty, so the wire view never strips a message to
  nothing.
- ripgrep `-g` globs are last-match-wins: exclusion globs go after the include glob.
- asyncio subprocess readers cap lines at 64 KiB unless `limit=` is raised.
- Never `sys.stdin.read()` for piped input: `_piped_stdin` drains with `select` and a 200 ms idle
  timeout (an idle open pipe blocks forever in background runs).
- `Message.from_dict` keeps `stop_reason`/`usage` as `None` when absent, or a replayed transcript is
  not equal to the live one.
- `str.replace("", x)` inserts `x` between every character (a reversed slice is `""`).
- `patch_stdout()` defaults to `raw=False`, whose output turns every ESC into `?`. The REPL uses
  `raw=True` and strips control sequences from untrusted text in `text.safe_text` — keep both halves.
- Under `patch_stdout`, **never write a partial line**: every `Printer` write ends in a newline.
- `ruff format` between a Read and an Update trips the read-before-write guard: format before reading.
- The machine asleep under a turn: the request in flight dies at the first dark wake — a retryable
  `ProviderError`, retried while no text was shown; otherwise `turn_error`.
- A daemon rebuilt under a **running** REPL: live at once on a restart, in minutes otherwise — a
  rebuild from a terminal turn, never a Telegram one. A poll is bounded; past it the daemon is marked
  dead (`MCPManager.mark_dead`).
- Ctrl-O's `suspend()` and its first `lines()` sit inside the `try` (`Repl._show_transcript`): a
  renderer fault there must still resume the Printer.

## Conventions

- Ruff: line length 140, rules `E,F,I,B,UP,ASYNC,RUF`. Dataclasses (`slots=True` in `types.py`).
  Every module opens with a docstring stating its contract; inline comments give the *why* with its
  evidence ("doctor, 2026-11-29").
- `notes/00-learning-log.md` gets one entry per work session (`did / learned / broke / next`);
  design decisions go to `CHANGELOG.md`'s decisions table (a row at its bottom), progress to the
  README's "Phases" list.
- `notes/tools/` is the kept scripts; `notes/reviews/` keeps a sweep's report whole.
- Secrets policy: keys only via `${VAR}` / key files; `~/.metro/config.toml` is user-local and never
  committed.
- `tests/test_source.py` guards what the interpreter accepts silently: no class defines one method
  twice. Before a method is added to `Repl`, its name is searched for.
