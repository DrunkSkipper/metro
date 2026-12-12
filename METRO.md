# METRO.md

This file is metro's own instructions file (`src/metro/instructions.py`: `METRO.md` at the user level `~/.metro/`, in a project's root, in `.metro/`; Claude Code's `CLAUDE.md` beside it is the fallback, loaded where metro's is not — a repo keeps working through either; where both sit in one directory, metro's wins). All edits go here; `CLAUDE.md` is a frozen copy for Claude Code — refreshed by hand when wanted, never mirrored (the user, 2026-12-05).

## What this is

metro is a from-scratch LLM agent harness: a Claude-Code-style terminal coding agent (`metro`
one-shot / REPL) that can also be driven headlessly from Telegram. It has its own home, `~/.metro`
(`METRO_DIR`), in Claude Code's layout — the same file names and formats, metro's own copies — and
in a project it reads `<cwd>/.metro/` (`@path` imports are inlined one level deep), so **this file
is metro's.** Another tool's `CLAUDE.md` and `.claude/` are not read: a repo works under metro through
its own `METRO.md` (the user, 2026-12-05).
Keep it useful for both, and keep it short: every step re-sends it. Invariants, contracts and traps
belong here; a rule's measurements and the story of the day it broke belong in the README's decisions
log (2026-12-03: 49k chars, cut to 30k; 2026-12-05: grown back to 52.9k with the days' stories, cut
to ~44k the same way — state the rule, not the incident).

## Commands

Python 3.12 + uv. The code uses PEP 695 generics (`def f[T]`), which macOS system `python3`
(3.9) cannot parse — always go through `uv run` or `.venv/bin/python`.

```
make bootstrap                                  # uv sync; first the bundled skills → ~/.metro/skills (`make skills`)
metro stats [--since YYYYMMDD] [--verbose]      # turn economy over the recorded sessions (`metro.stats`, over `metro.records`)
metro --worktree[=NAME]                         # the session in a git worktree of its own; /exit asks keep / merge / drop
make test                                       # uv run python -m pytest -q  (~18 s under xdist, no network)
make fast                                       # lint + the non-slow suite (~7 s on a Mac, 13 s in the sandbox) — the edit loop's check
uv run pytest tests/test_loop.py -k pairing     # one file / one test by keyword (`-n 0` to debug: addopts runs workers)
uv run pytest -m "not slow"                     # skip tests that spawn real subprocesses/servers
make lint                                       # ruff check + ruff format --check
make format                                     # ruff format + ruff check --fix
make check                                      # lint + test (~20 s on a Mac: the pty scenarios in parallel; in the sandbox, 50 s) — once before done
metro sandbox build|warm|status                 # the Bash sandbox's image, this project's venv in it, the rows
make build                                      # pyinstaller (metro.spec) → dist/metro, one file per OS/arch — only when asked for a binary; metro itself runs from the sources via uv
make install [PREFIX=~/.local]                  # build + install -m755 into $(PREFIX)/bin (sudo … PREFIX=/usr/local)
make run P="prompt" | make repl | make doctor | make telegram
```

`metro doctor` is a live probe of the configured provider (SSE shapes, thinking, caching, limits,
error shapes, the pruned wire). Run it after any SDK, provider-endpoint or wire-format change; its
findings are what the `[providers.*]` flags in `config.py` are based on.

Tests need no keys or network — on a Mac, in the sandbox, on a Linux host: `tests/conftest.py` (autouse)
points `METRO_DIR` — the sessions and the whole user-level setup — at a tmp dir, strips the real key env
vars (and sets one that opens no door: a runtime resumed without a provider builds the real one, which wants
a key and sends nothing), and makes the player a no-op (`silent_cues`; the pty child too): no test's turn
end reaches a speaker. **The suite's world is off the machine** (2026-12-10, each rule born where it failed
first — the sandbox): pytest's tmp goes to `/dev/shm` where the system tmp is the policy's scratch ground
(Linux's `/tmp`: an `rm` under a `tmp_path` there never asks); the default cues get files of their own (a
Mac's `/System/Library/Sounds` is nowhere else, and `play` rings the bell without naming them); the shell is
`config.SHELL` (zsh on a Mac, bash on the image).

## Test harness (`tests/conftest.py`)

- `FakeProvider(script)` — scripted provider, each `stream()` call consumes one step:
  `Say(text)`, `Call(name, input, text=…)`, `Calls(...)`, `Stop(reason, tool=…)`, `Fail(err)`,
  `FailAfter(text, err, think=…)` (fails after the deltas), `Hold(text, think=…)` (holds the stream
  open until the turn is cancelled); `Burst(n, distinct=1)` (starts `n` tool calls and never ends its
  response: the burst cap must cut it, and `closed` says it did); `Say`/`Call`/`Calls` take `think="…"`
  (streamed as `ThinkingDelta` before the text). Every request lands in `.requests`.
- `make_loop(provider, tmp_path, tools=…, permissions=…)` builds a loop on a tmp session;
  `collect(loop, prompt)` runs a turn and auto-answers permission asks (`answer=False` denies).
- `build_runtime(Config(), tmp_path, provider=fake)` wires the *real* runtime around a fake
  provider (used by the REPL tests via `ScriptedRepl`, which overrides `_prompt()` and writes
  to `io.StringIO()`; it and `FakeMCP` are conftest's since 2026-12-11 — three modules imported them from
  `test_repl.py`); a test that must drive `Repl` internals goes through `ReplDriver`
  (`driver(repl)` in conftest: start_turn, cancel, wait_idle, submit_during_turn, enqueue, run_input,
  answer, rebuild) — the one place that knows their names. `test_repl.py` still starts its turns and waits
  for idle by the REPL's own names, and moves to the driver as a change touches those tests — never in one
  rewrite of the file (the user, 2026-12-03). `FakeTool` (`is_read_only`, `delay`, `block`, `error`), `AllowAll`,
  `retryable()`.
- `fast_sleep` fixture makes `asyncio.sleep` instant and records the requested delays —
  `retry_call` resolves `sleep` per call for exactly this reason; never bind it as a default arg.
- **A test may not hang** (`conftest.TEST_TIMEOUT_S`: 120 s a phase, `METRO_TEST_TIMEOUT_S` shortens it for a
  probe — past it the phase fails with every thread's stack). A test that starts an MCP manager closes it in a
  fixture's teardown (`test_mcp.py`'s `echo_manager`) or in `finally: aclose()` — unclosed, pytest-asyncio's
  teardown waits for good on the SDK's stdio reader, and a red test shows as a run that never ends. **The world
  is closed to the daemon too**: `isolated_dirs` strips `TELEGRAM_MCP_URL` (2026-12-11: with it exported, a
  test's REPL registered a session on the real daemon).
- **A wait is an event or a bounded condition, never a bare sleep** (`test_tasks._until`, `test_tools_bash.gone`):
  what a process has written by a fixed moment is the machine's load. A test whose subject is a real bound on
  the clock carries `slow` — a retry's backoff, a heartbeat's bound, the daemon's one-second floor on an idle poll.
- `fresh_rich_styles` (autouse) clears rich's style caches (`Style.parse`, `Style._add`,
  `text.rich_theme`) around every test: rich memoises a style's ANSI codes at its first render
  and shares `Style` objects by value, so one test's colour system would fix the next test's.
  The pty fixture runs its child with `COLORTERM=truecolor`: the theme's hexes come out whole. Linux answers
  `EIO`, not EOF, on the master once the child is gone (`_pump`: the same "closed"); and where a row wraps is
  the path's length (the sandbox's `/tmp` is 43 chars shorter than a Mac's tmp and split a word), so a
  scenario waits on a path-free row and `_text` undoes a soft wrap (`test_pty`). Under a
  turn the block redraws every 0.25 s (`Repl._ticker`): a scenario's wait there needs `_Pty.settle = 0.1`,
  never the default 0.2 s of silence (measured 2026-12-07 over the suite's 147 waits: the screen's last
  change comes within 38 ms of the waited-for text — 0.4 s was ten times the need). **One scenario a
  test**: an 18-second test was three scenarios in one function, and so `make check`'s floor (20–22 s
  now, from 30). **The suite's world is smaller than the machine's** (the viewer's sweep, 2026-12-07):
  the child runs in `yolo` and, unless a scenario says `_Pty(stop_hook="sleep 0.4")`, with no hooks
  at all; the fake fast model answers at once; most transcripts fit the screen. A path that depends on
  timing, hooks or a long session is a reading until a scenario carries that timing, that hook, that
  length. **A fake's signature is `**kw`**: a keyword the caller grows (`leave=`) reached three fakes
  pinned to the old one — and a boundary that catches `Exception` turned each into a silent note where
  a `TypeError` would have named the fake.
- Provider wire tests replay recorded SSE through `httpx2.MockTransport`; MCP tests spawn
  `tests/fixtures/servers/echo_mcp_server.py` (the two servers live there; the rest of `fixtures/` is data).
- `asyncio_mode = auto`: async test functions need no marker.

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

- **Module sizes say what goes where.** `repl.py` is the `Repl` (state, dispatch, the command
  handlers `_cmd_*` behind `_HANDLERS`); `layout.py` is the prompt_toolkit prompt block
  (`BottomPromptSession`, `ConversationControl`, `painted`, `SHOWMODE`) and nothing else; `commands.py`
  is the slash table (`COMMANDS`, `ARG_HINTS`, `COMMAND_HELP`, `help_text`) and the parsers
  (`parse_slash`, `parse_shell`, `shell_body`); `text.py` is pure text geometry with no terminal
  writes; `render.py` is the `Printer` alone; `mouse.py` is the wheel (`wheel`, `dispatch`) the
  viewer — and under `scroll = metro` the REPL's window — reads before prompt_toolkit's mouse
  handling; `scroll.py` is where a scrolled surface is — `Scroll`: `following` / `first`, and the
  questions `cursor()`, `scroll_by()`, `follow()` / `preset()`, `at_end()`, `keep_top()` over a `Reader`
  (the last render, each quantity named: `height` in rows, `first`, `shown`, `rows_of`, `offset`).
  **`WindowReader` is the one adapter over a `Window`**, and `end_in_view` the one answer to "is the
  surface at its end?" — asked by the window's scroll *and* the viewer's refresh (until 2026-12-07 two
  adapters read the same `rows` as lines in one and screen rows in the other, and the viewer read "at
  the end" off the Window's offset: false on any transcript taller than the screen, so Ctrl-O never
  followed a turn on a real session); `transcript.py` renders a message list to fragment lines (the one renderer the window,
  the viewer and the replay share) and nothing else; `viewer.py` is the Ctrl-O viewer over them —
  `ViewerCache`, `_Pager`, `show_transcript` (split out 2026-12-06: one file held the style, the
  rows, the cache and the app); `status.py` the toolbar fragments and the Telegram status text.
- **`types.py` is the only shared vocabulary.** Loop, session, compaction and UI never import a
  client library; the wire format lives in `provider/` alone (`block_to_dict` / `block_from_dict`,
  `RawBlock` carries unknown blocks through untouched). **No SDK since 2026-12-09**: `provider/` is
  metro's own client over `httpx2` — `transport.py` (the request: bearer or `x-api-key`,
  `anthropic-version` from `ProviderConfig.api_version`, no telemetry; a failure classified by status and
  error type into `ProviderError`, `httpx2.HTTPError` — a dropped transport, a read timeout, `SSEError` —
  retryable) and `anthropic_provider.py`'s `_Assembler` over `httpx2.EventSource` frames. What the
  assembler carries that the frames only imply: a thinking block's `signature_delta` (kept, or a resent
  block is refused), the usage split between `message_start` and `message_delta` (merged), a tool call's
  input pieces joined (a cut one as `_raw`), a stream without `message_stop` a failure. The frames z.ai
  really sent are fixtures (`tests/fixtures/wire/`); `test_anthropic_provider.py` — the SDK's own suite,
  the client class swapped — is the regression oracle. `metro doctor` asks the wire directly (`Wire`).
  A second adapter (OpenAI-compatible) is a sibling assembler over the same transport — keep it that way.
- **metro's home is `~/.metro`** (`config.metro_dir`, `METRO_DIR`), in Claude Code's layout: the
  sessions and logs, and the user-level setup — `METRO.md`, `settings.json` (the `hooks` tables,
  `enabledPlugins`, `env` as the API key's last resort), `mcp.json`, `skills/`, `plugins/`,
  `memory/` (the global memory), `projects/<slug>/trusted` (the trust markers), `telegram_chat_id`. Nothing
  of another tool's is read: not
  `~/.claude`, not `CLAUDE.md`, not its session registry (2026-12-05, the user). In a project
  `config.project_dirs` is `[<cwd>/.metro]`: its `METRO.md` after the plain one per ancestor, its
  `rules/`, its skills, its settings. **What is the project's lives in the project** (2026-12-11, the user:
  ".metro dir inside project should be used for all notes, scratch scripts & memos regarding particular
  project"; "global memory & stuff still goes to ~/.metro"): a project's memory is
  `<repository>/.metro/memory` (`instructions.memory_dir`, the repository's top directory —
  `config.repo_root`: a session in a subdirectory finds the repository's), its scratch `.metro/scratch`
  (a write in either never asks, per session in `app.build_permissions`; the scratch is kept out of commits —
  `/.metro/scratch/` in this checkout's `.git/info/exclude`, `tools.files.keep_scratch_untracked` — where
  the memory is the project's to commit); the global memory is
  `~/.metro/memory`, read in every project (`global_memory_dir`; both indexes under one heading each).
  `migrate_memory` moves what lived at `projects/<slug>/memory` into the project once, said at the start
  (a subdirectory session's too: a slug is no path — a sibling and a subdirectory slug alike — so a
  candidate prefix is claimed only where a directory's slug matches it, `MIGRATE_DEPTH` deep at most). A
  prompt composed before the move names the old place: a resume on it is told so at the start
  (`instructions.prompt_memory_dir`) — the prompt stays as composed, `/reload` makes a new one.
  metro's own `config.toml` and its `themes/` live in `~/.metro/` too (2026-12-03; the
  XDG directory was the one thing metro kept elsewhere).
- **`app.py` is the wiring** every frontend goes through: config → provider → skills →
  instructions/memory → *frozen* system prompt → tools → `PermissionPolicy` (with
  `AutoModeClassifier` attached as `.auto`) → `MCPManager` → `Compactor` → `AgentLoop` →
  `Runtime`. `resume_runtime` reuses the frozen prompt, repairs the transcript (`session.repair_pairing`:
  an unanswered tail, and a pairing broken mid-list — the results back under their calls) and seeds the
  read-before-write guard from the transcript (`tools.files.seed_read_files`). Every way a runtime
  ends is `Runtime.aclose(reason=…)` — the `session_end` record, the SessionEnd hooks, then the
  closes; never a by-hand record or a second close (it is idempotent); a project's executable
  config (`.mcp.json` servers, settings hooks) loads only where `config.cwd_trusted(cwd)` is true —
  or `build_runtime(trusted=True)`: the Telegram front-end's `allowed_dirs` are trusted (`_default_factory`).
  A frontend built around an existing loop gets its activity through `AgentLoop.on_activity`.
  Permission asks reach the frontend as `PermissionRequest.future`; each frontend resolves it its
  own way (terminal `y/n/a`, Telegram buttons, one-shot = deny without a TTY). **A run's closing facts are read
  once, for every front-end** (`types.TurnFacts`, 2026-12-12: five loops kept them by hand and drifted): `see(ev)`
  over the events gives `failure` (the ✗ line — the loop's error, or `cancelled`), `exit_code` (0, 1 on a `LoopError`,
  `CANCELLED_EXIT` = 130 on a cancelled turn) and `cue` (an error's over a turn's, a cancelled turn none). The loop's
  own order — a `LoopError` before the `TurnFinished`, a cancelled turn with no error — so the two never compete;
  what each front-end does with the facts stays its own.
- **The loop owns transcript validity, one turn at a time** (`run_turn` on a running loop is refused:
  a second turn's prompt lands between a `tool_use` message and its results). `assert_pairing` runs
  before every API call; every
  `tool_use` gets exactly one `tool_result` in the immediately following user message — success,
  error, denial or Ctrl-C (`_close_open_tool_uses` in `finally`); a stream cut by Ctrl-C leaves its
  text as a message whose stop reason is `interrupted` — never its thinking, never a half-written call
  (`_keep_cut_text`); a `max_tokens` tool call is answered with errors and never executed. The
  degenerate guard (`degenerate_guard`, **on by default**: `off` | `text` | `both`) ends a stream still
  repeating a line or phrase — or whose text's last 200 lines draw on fewer than 40 distinct ones
  (`thin_vocabulary`, the 2026-12-07 runaway) — at its next look as `degenerate output`, the sound text
  before the loop kept (`StopReason.DEGENERATE`). A response with more tool calls than `max_tool_calls`
  (32; of 10,162 recorded responses the largest holds 12) ends the turn the same way, none run (`ToolBurst`).
  **Cut while it streams** — at the start of its (cap + 1)-th call, the stream closed at once (its
  connection is what keeps the endpoint generating): until 2026-12-10 the count was compared on the
  finished response, and a 1,134-call one streamed for 8 minutes, ~65k tokens, first; a response that
  arrives whole is still counted after the fact. A `tool_burst` record keeps the count, `distinct` (how
  many different calls — 1 is the same one over and over) and a sample: the calls themselves are never
  kept. **A call's input that runs away into whitespace is cut, and the turn goes on** (2026-12-11: one
  `Update` turned into spaces at char 168 of its JSON and streamed 64k output tokens, 16.8 minutes — the
  guard read the text and the thinking alone): `INPUT_WHITESPACE_RUN` (1,000; the longest run in 25,941
  whole recorded calls is 68) under every level but `off`; the stream is closed, the step is answered as
  a `max_tokens` cut is (stop reason `degenerate`, the partial input kept under `_raw`, bounded to its
  head and tail — `types.cut_input`), the model re-issues; twice in a row ends the turn. No turn cap
  by default (`max_turns=None`; `--max-turns` opts in). A step that asks a question (`Question`,
  `ExitPlanMode`) carries nothing else. Tool step: permissions decided first in
  model order (so asks appear in order), then `is_read_only` tools run concurrently, everything
  else sequentially in model order.
- **The wire is a view of the transcript** (`prune.py`, `AgentLoop.wire()`): every request sends
  the last turn's thinking and the last two turns' tool results in full; older thinking blocks are
  left out and older results over 500 chars keep their first lines and a note. `loop.messages` and
  the session record keep everything. Why: every step re-sends the transcript, and two thirds of
  the 1.1B tokens carried over the 44 sessions of 2026-11-28..12-03 were earlier turns' history,
  half of it old thinking — which Z.ai bills as input when resent (measured). The pruned set
  changes only where a prompt starts (a user message without tool results), so the cached prefix
  holds between prompts. `keep_thinking_turns` / `keep_results_turns` (0 = everything); `doctor`'s
  "pruned wire" row is the check that the endpoint takes the shape. A step cut at `max_tokens` — or by the
  guard, on a runaway tool input — is one stand-in pair on the wire, whatever the keeps
  (`_collapse_cut_steps`); a result's pictures (`ImageBlock`)
  leave the wire with its third-old turn.
- **metro owns retries** (`max_retries=0` on the SDK client): `ProviderError.retryable` +
  `backoff_delay`, up to 6 attempts, `RetryScheduled` is a UI event. `wrap_stream_error` turns a
  failure *after* visible deltas into non-retryable `StreamInterrupted` — text already on screen
  is never duplicated. Visible is text only (2026-12-05): thinking is buffered and a call's input is
  not drawn until it is whole, so a failure after thinking alone is retried — the Printer drops the
  failed attempt's thought on `RetryScheduled` — and a turn stalled by the machine's sleep no longer
  ends with nothing on screen.
- **Permissions are pure rules** (`permissions.py`): deny rules > allow rules > session grants
  > MCP trust > class default (`is_read_only` → allow, else ask — **per call** for a tool with mixed
  operations, `read_only_call`; a tool's local changes — `Git`'s `commit`, `checkout`, a remote-tracking ref
  deleted (`branch` + `args.action: delete`) — run unasked,
  `local_call`; and a tool's `always_asks` — `Git`'s `fetch`/`pull`/`push` — asks before any mode
  but read-only and over any session grant, an explicit `allow_tools` entry aside — and such a question
  offers no `a`: `PermissionRequest.always` is False, a grant would cover nothing; the row, the key, both
  keyboards and a one-shot's prompt read it, 2026-12-10). The trust table is the specs'
  (`app.trust_of`: metro's `[mcp.servers.*]` and `mcp.json`'s `trust` alike — it read metro's table
  alone, so a `trust` in `mcp.json` was ignored; the user, 2026-12-04), seeded into the policy at
  build and re-seeded by `/mcp reload`. Bash: an allow-prefix must
  cover *every* shell segment, a deny prefix any one (including inside `$(...)`/backticks), and
  a command with substitution, backticks, redirection, a background job or a newline is never
  auto-allowed by a prefix — a session prefix included; double quotes do not suppress `$(...)`,
  only single quotes do. `a` (always) on a Bash command grants the exact command and its
  `always_prefix` (the first plain command's word — `rm`, or two for a wrapper: `git push`,
  `uv add`) as a session prefix; any other tool is granted by name. In `auto` mode only the
  "ask" bucket goes to the classifier (`auto_mode.py`, the provider's `fast_model` unless
  `auto_mode_model` names one); its own "ask" carries its reason to the question (`Ask.reason`,
  a dim `auto-check: …` line); **its verdict passes as it is — a deny is a deny, whatever its reason
  says** (2026-12-07: the fast model picked `deny` and wrote the question — "Push publishes to remote
  network; always requires explicit user confirmation" — and two pushes in one day ended `Permission
  denied` with no question raised; a first cut re-read such a reason as an ask, and live the same model
  kept writing deny with "user's call" for a force-push, which would have turned a refusal into a
  question). **An `always_asks` call is never the classifier's** (2026-12-08: it denied, with a reason
  worded as the question, the push the user had just asked for): the static rule's question goes to the
  user as it is, with no reason (`auto-check:` is the classifier's line) — a `Git` `push` is never
  denied by the classifier and never allowed by it. The label is fixed in the model's prompt, not
  re-read from its prose: `CLASSIFIER_PROMPT`
  says deny means "must not run", never "the user should decide", and `git push` with or without
  `--force` is ask (live, glm-5.3-flash, 2026-12-07: the push asks two of two; a force-push and a key
  are deny, four of four; every verdict is an `auto_verdict` record with the model's reply as it came;
  the `Git` tool's own `push` is never shown to it). Static
  rules always win. Write roots (`app.project_roots`: cwd,
  both memory dirs (the project's and the global), `/tmp`, `[tools] write_roots`, metro's config entries under its home
  (`config.METRO_CONFIG`) and its checkout) confine the write tools; `allow_paths`
  (`config.default_permissions`: the global memory dir, those entries, the checkout's `OWN_SOURCE` —
  `src/`, `tests/`, `notes/`, `docker/` (the Telegram daemon's source, 2026-12-04), `METRO.md`, the
  build files — and `allow_bash`'s `docker compose` for the daemon's rebuild, a grant the user made,
  with docker's read-only queries `ps` / `logs` / `images` / `inspect` beside it, 2026-12-05),
  `/tmp/*`) lets a write through without the ask — a static allow the classifier never sees; a
  pattern's literal prefix is resolved (`/tmp/*` is `/private/tmp/*` on macOS). A plain `rm`/`mv` of a
  file read this session, inside `allow_paths`, runs unasked (`plain_write_targets`: no recursion, no glob,
no compound with anything else); any other deletion asks — under `~/.metro` too. **A scratch tree is unasked
  ground** (`scratch_paths`; the default names metro's own `notes/scratch`): an `rm`/`mv` whose every path
  resolves inside one runs without a question — a directory, `-rf`, a glob included (`scratch_write_targets`);
  resolved first, so `..`, a symlink leading out, `$VAR`, a brace or one path outside asks. **Plan mode** (`-p plan`,
  `/plan`, `/mode plan`) is read-only with a way out: reads run, every change is refused with the way out
  named (`PLAN_NOTE`), and `ExitPlanMode` — asked as `Question` is — ends it on `Go ahead`, back in the
  mode it was entered from (`PermissionPolicy.mode`'s setter remembers it; `ModeChanged` to the
  frontends); a sub-agent is never offered it. The loop takes a `PermissionPolicy` as it is
  (`decide_async`, `.auto`); the classifier's spend rides the turn's `extra_usage`. **Kept paths**
  (`[permissions] deny_paths`, a trusted project's `permissions.deny_paths` beside them — it can only add):
  a pattern names a file or a directory, a directory its whole tree, the path resolved first so a symlink is
  followed; a call naming one is refused **before the mode** — yolo and read-only included — by the file
  tools' `path` or by a word of a shell command (`~`, `$VAR` expanded, a `cd` followed, a glob by its literal
  head), and a sweep — Grep, Glob, List_dir — leaves what a kept path holds out of its answer
  (`tools.denied_path`, `permissions.denied_in_command`); an MCP server's `path` is its own to judge. The list
  ships **empty** — a guard is built on a recorded sample, and of 4,650 recorded reads none named a key file
  (2026-12-10); `~/.ssh`, `~/.aws/credentials`, a configured key file are the user's to name. **Declared
  secrets are named in a result, never shown** (`redact.py`): the values metro itself resolves — a provider's
  key, a secret-named value of the environment or of settings.json's `env`, an MCP server's auth headers and
  secret-named env, the daemon's URL — are replaced by their names in every tool result before it is
  recorded, sent or shown (`AgentLoop._redacted`, the one place a result is formed; a sub-agent's redactor is
  the parent's). An exact match, twelve characters or more: nothing nobody declared is seen — the sandbox,
  `deny_paths` and the modes are the other layers.
- **Cache-prefix stability is a design constraint.** The system prompt is composed once per
  session (no timestamps) and tools are sorted by name everywhere (`ToolRegistry.specs`,
  `to_sdk_tools`) because tools render before the system prompt. Don't introduce per-request
  variation into anything that precedes the message list — and none between prompts inside it
  (the wire view changes where a prompt starts only).
- **Sessions** are append-only JSONL under `$METRO_DIR/sessions/`: records `session_start`,
  `turn_start`, `message`, `tool_result`, `model` (`/model <id>`: what the session ended on and a resume comes back on), `turn_end`, `turn_error` (every `LoopError`: the audit
  log says why a turn ended), `hook_error`, `compaction`, `checkpoint`/`restore`, `session_resume`,
  `session_end`; since 2026-12-08 `check` (a run of the project's check), `progress` (a published plan),
  `turn_kind` (what the turn was asked to be) and `auto_verdict`; since 2026-12-09 `prompt` (a recomposed
  system prompt and its check: `/trust`, `/reload` — additive, as `model`); since 2026-12-10 `tool_burst`
  (a burst: the count, how many different calls, a sample of them) and `tool_weight` (what the tool list
  weighed at a start: tools, chars, deferred — **staged**, `SessionStore.stage`: it rides with the first record
  written, so a session that never starts still saves nothing); since 2026-12-12 `subagent` (a sub-agent's whole
  transcript under the parent's: `agents.py`). A picture's bytes are a file beside the
  transcript (`<id>.images/`), the record naming it. `metro.records` reads a transcript into its turns
  (`sessions`, `turns`, `read_turns`); `metro stats` is the turn-economy report over them.
  `replay()` rebuilds the message list (compaction and restore records applied);
  the transcript is the audit log (`metro sessions <id> --dump`). A result block records
  `duration_ms`, `truncated`, `summary` and `diff` with the message — the frontends' rows, never
  on the wire. Records are additive: a new `type` is fine, an existing record's shape never
  changes. **`/rewind` puts the last turn's file edits back** (`rewind.py`, 2026-12-12): a snapshot at each
  `turn_start` and each turn's end — a tree hash through a temporary index (`GIT_INDEX_FILE`), no trace in
  `git status`, metro's own files (`.metro/tasks`, `.metro/scratch`, a session's home) left out; the restore
  touches **only the paths the turn changed** and **refuses, naming them, while the user changed one of those
  since** (two trees against a third: `git diff <tree>` alone compares to the index, where an untracked file reads
  as deleted — the trap). The transcript is not rewound. Outside a git tree: silent until asked. A new session's file is created by its first record (`SessionStore.create` keeps the
  header in memory): one that ran no turn and saved no context is never saved. An id is
  `YYYYMMDDTHHMMSS-<8 hex>`; `find_session` (every resume path) takes it by a prefix of the whole
  id or of its random half (`ea475601`, `ea475`) — the date half is every session of that day's, so
  that is the half a transcript names a session by (the user, 2026-12-06: "resume session names are
  invalid").
- **Compaction** (`compact.py`) is client-side: `loop.context_used` is the last response's
  usage, trigger at `context_limit × compact_at`, split at the k-th-from-last *real* user turn so
  a tool_use/tool_result pair is never cut; the fast model's `<summary>` becomes the first user
  message and is billed on the fast model. The summary streams (`provider.complete(on_text=…)`,
  the same request at `utility_effort`): `CompactionProgress` carries its chars against
  `expected_summary_chars` — a power law measured on the real compactions, never a fixed ratio —
  and the row reads `… compacting 37% · 12s` (`StatusModel.progress`: never back, 99 until done).
  **The soft ceiling** (`compact_turn_end`, 250k tokens, `0` = off; 2026-12-12): a turn that *ends* above the
  floor is compacted after its `TurnFinished` (`should_compact_turn_end`), so the next prompt starts on a summary
  instead of the turn after it compacting at the cliff mid-flight — measured: 74 % of turn-ends were over 200k
  and 4 compactions fired in 8 sessions. Never after a cancelled or failed turn: that context is what the user
  needs to see what went wrong.
- **MCP** (`mcp_client.py`): `mcp` is imported lazily; the servers are owned by **one task**
  (`MCPManager._owned`): an anyio cancel scope must be exited by the task that entered it, while
  connect and close are requested from different tasks — never `gather()` the handshakes or close
  the exit stack from another task. Tools become `mcp__<server>__<tool>` with `$ref`-stripped
  schemas; server stderr → `~/.metro/logs/mcp-<name>.log`. **Resources and prompts are listed at
  connect too** (`manager.resources` / `prompts`, metro's `McpResource` / `McpPrompt` — never the SDK's
  objects past this module): a list the server cannot answer is an absent capability, not its failure
  (`Method not found` said nowhere, another error kept for `/mcp`; youtrack's `resources/list` fails the
  SDK's own validation, 2026-12-09). Resources are the model's through two read-only tools,
  `ListMcpResources` + `ReadMcpResource` (`tools/mcp_resources.py`), registered only while some server
  has them (`Runtime._register_mcp`); a read never comes from the SDK's response cache. Prompts are the
  user's as `/server:prompt args` — the one resolver for an unknown `/name` is `app.expand_slash` (a
  skill first, then the prompt): the rest of the line fills the prompt's declared arguments
  (`commands.fill_arguments`: a bare word the next free one, `name=value` by name), what the server
  returns is the turn's prompt, and anything unresolved is a row, no turn. **In Telegram the spelling is
  `/server_prompt`** (`McpPrompt.flat`, `MCPManager.by_command` — both spellings through the one resolver;
  a flat name that composes more than one prompt is refused with the candidates; the terminal's completion
  offers the colon form alone): its bot commands are lowercase letters, digits and underscores, 32 at most.
  The chat's `/` menu cannot carry the colon form, and listing the flat ones there is the daemon's to learn
  — open (2026-12-09). **Where the work is says what rides**: the tool list is the largest part of a request
  (measured 2026-12-10: 162 tools, 150k chars, 75 % of it schema — `notes/tools/tool_chars.py`). A project
  switches servers off: `mcp.disabled` in its settings files (trusted, the last file's word —
  `config.project_mcp_disabled`), and so does the session: `/mcp off|on <server>` (`Runtime.mcp_switch`): the
  wrappers leave the list or are listed again from the live client, the connection kept; the session's, carried
  through a restart (`RESTART_MCP_ENV`) and re-applied by a reload and by a dead manager's recovery
  (`Runtime.reconnect_mcp`: until 2026-12-10 the bare `connect_all()` re-registered nothing). **`[mcp]
  defer_tools`** (default off; `defer_floor`, `full = [servers]`): a heavy MCP tool rides the wire as its name
  and description over an empty schema, marked on the wrapper (`MCPTool.deferred`), so a sub-agent inherits the
  view; `LoadArguments` — offered only while something is deferred — returns the whole schema as its result, a
  message, so the wire's list never changes; a call with arguments runs against the whole schema, and the
  refusal of an empty one carries it. Probes the same day (glm-5.4): with the loader the model loads, then
  calls, right; without one it sends `{}` again and again; a changed tools list still read from z.ai's cache on
  2 of 5 first sights. Server specs: metro's
  `[mcp.servers.*]` wins by name over `~/.metro/mcp.json` and `<cwd>/.mcp.json` — the project file
  only in a trusted directory (`config.cwd_trusted`; `/trust` writes the marker
  `projects/<slug>/trusted` under `~/.metro`, outside `allow_paths`; untrusted: read, skipped, a
  note at start). **`/trust` loads it in place** (`Runtime.load_project_config`: with a `.mcp.json` every
  server reconnected as `/mcp reload` does, the hooks loaded again with the project's files, the prompt
  composed again to name the declared `check` — `Runtime.recompose_prompt`, `/reload`'s too, so the cache
  prefix breaks once): the transcript, the context and the session id stay; **a resume comes back on the
  prompt the session composed last** (a `prompt` record, `session.latest_prompt` — until 2026-12-09 on the
  header's, without the check). **`/mcp reload`** (`Runtime.reload_mcp`): the specs re-read from the files as they
  are now — every server reconnected with its new spec (the stack is one anyio scope: a single
  server cannot be closed alone; unchanged ones reconnect silently), the old `mcp__*` wrappers
  discarded, the tools re-registered, the trust re-seeded; what changed is said by name. Between
  prompts only (a turn holds the old wrappers). **A dead transport is marked, not fatal** (2026-12-05):
  `call` sets `dead` on `CONNECTION_CLOSED` — the SDK's client has no reconnect; a daemon restart
  *under a call in flight* (the inbox's 40 s poll, its normal idle state) makes every later call answer
  `Connection closed` in 0 ms — and `connect_all()` drops the dead stack first (the close in the owner
  task under `DEAD_CLOSE_S`) and reconnects; `aclose()` on a dead manager is bounded the same way; the
  REPL's `TelegramInbox` calls `connect_all()` when its manager is dead. **The owner can die on the
  way** (2026-12-06): a dead *HTTP* transport's generator, swept after the server went, raises anyio's
  `Attempted to exit cancel scope in a different task` *inside the owner* — and `connect_all` then
  queued onto the corpse for good (the inbox hung: "no metro instance took a button press" for good).
  `_owned` replaces an owner that died; `_drop_dead` drops a stack whose owner is gone and never closes
  it twice. The turn's own client has no loop to heal it: `Repl._answer_to_chat` reopens it when it is
  dead before the answer is sent. Two transports: stdio (`command`, `args`, `env`, `cwd`) and streamable-HTTP
  (`type: "http"`, `url`, `headers` — a URL without a `type` is one too; Claude Code's shape), the
  same `Client` over the SDK's `streamable_http_client`, the headers on its httpx client,
  `terminate_on_close`; any other `type` is a note and skipped. `metro doctor` connects every
  server and lists its tools — the live probe of both transports.
- **Hooks** (`hooks.py`) are Claude Code's format, from metro's own settings files
  (`~/.metro/settings.json`, then `<cwd>/.metro/settings.json`, `.metro/settings.local.json`;
  `Hooks.load`, concatenated per
  event — the project's files only in a trusted directory; malformed entries → `problems`, said at
  startup). `Hooks.run(event, data, tool_name=)` fires the matching commands (`matcher`, `async`)
  with Claude Code's JSON + newline on stdin, bounded by `timeout`, in the hook's own process
  group, and returns a `HookOutcome`: all hooks run, the **first** block (exit 2) is kept,
  exits 0 give `context` and a JSON decision (`_decide`), the rest are `errors` → `HookNotice`
  events. **The rules, then the hooks, then the user** (2026-12-10 — until then the hooks ran after the
  asks and a hook's `ask` could only be a deny): a call the rules deny never reaches a hook; a PreToolUse
  hook's `deny` is final (an error output with permission `"hook"` in the record, so the pairing holds);
  its `ask` is the user's question whatever the rules said, offering no `always`; its `allow` a bypass of
  the rules' question; its `updatedInput` the call as it will run, validated again first — a rewrite that
  breaks the schema is refused before anything runs. PostToolUse answers too: `decision: block` (its
  `reason`, or an exit 2's stderr) and `additionalContext` are appended as `[PostToolUse hook]`; and
  `PostToolUseFailure` (metro's own) sees a failed call's error. The loop's moments: UserPromptSubmit at
  the top of `run_turn` (a block → `LoopError`,
  nothing appended; context → `HOOK_CONTEXT_NOTE` under the prompt), PreToolUse after the
  rules' decisions and before the asks — one run per call, in parallel, the answers in model order,
  PostToolUse in
  `one(i)`, PermissionRequest + Notification before a
  `PermissionRequest` is yielded, Stop after `_steps` ended with END_TURN (`block` →
  `STOP_HOOK_NOTE` as the next user message, `STOP_HOOK_CONTINUATIONS` = 5 per turn), PreCompact
  in `_compact`; the Agent tool fires SubagentStart and SubagentStop with the parent's hooks
  (sub-loops have
  `hooks=None`) — an exit 2 on the start vetoes the spawn: no loop is built, no request made;
  `CwdChanged` (metro's own) when a session changes its tree (`Repl._move_session`, the chat's `/cd`),
  fired from the runtime about to close; the frontends call `rt.session_start()` (stdout → `loop.hook_context`, the first
  turn only) and `rt.session_end()` — the chat front-end's too, since 2026-12-12 (before that it ran SessionEnd alone). `--no-hooks` → `Runtime.hooks is None`.
- **Sub-agents** (`tools/agent.py`): the `Agent` tool spawns a fresh `AgentLoop` (session prompt +
  `SUBAGENT_PROMPT`, read-only tools only, `NullSession`, the parent's provider/prices/policy,
  `max_turns` = the model's ask clamped to `1..max_turns_cap`, the cap `Config.max_agent_turns`
  — `--max-agent-turns`, default 60); the tool is `is_read_only`, so it runs beside its siblings,
  capped by `Config.max_agents` (4). **Defined agents** (`agents.py`, 2026-12-12): `~/.metro/agents/<name>.md`
  and `<project>/.metro/agents/<name>.md` (the project's wins) — front-matter `description`, `model: fast|main`,
  `max-turns`; the body is the prompt, which comes *before* the call's brief (`agent: "<name>"`, an `enum` in the
  tool's schema). And each call leaves a `subagent` record in the **parent's** session — the sub-loop's messages,
  its model, its spend, its end: what it read stays in the audit log. A sub-agent cannot ask (an `Ask` is answered `False`); at its
  cap with text in hand its result is the findings and a note, not an error — one last step without
  tools (`AgentLoop.wrap_up`) writes them down; ended early any other way (a provider failure, a
  cancel) the call still carries the text it wrote between its calls (`_notes`; a result when the
  endpoint failed, an error with the notes on it otherwise — `LoopError.kind` tells the two apart).
  Its task arrives with its step budget before it (`BUDGET_NOTE`) and `SUBAGENT_PROMPT` asks it to
  write each finding down the moment it is confirmed — a model that keeps them in its head leaves
  nothing to hand back. Its usage rides
  `ToolOutput.usage` into `st.extra_usage`. `app.attach_agent` binds tool and loop after both
  exist. Every sub-agent in flight is a `SubAgent` in `AgentRegistry` (`Runtime.agents`): the
  sub-loop runs in a task of its *own* with a `resume_gate` awaited before each step — `pause`
  shuts the gate, `resume` opens it, `cancel` cancels that task and the call answers
  `[sub-agent cancelled by the user]` with its findings so far; Ctrl-C the tool re-raises.
  `rec.loop.messages` is its history.
- **Prompts** (`prompts.py`): the environment block says which search the shell has, and names the
  project's check when its settings declare one (`config.project_check`); the Harness
  sends a plain search to the `Grep` tool over shell `rg` (read-only: no permission decision, runs
  beside its siblings) and says a pipeline is the shell's; **a range is `Read`'s** (`offset`, `limit`:
  its line numbers are the next edit's anchors), **a match is not a read** (before the first `Update`
  to a file, `Read` the range), **a check is a step** (lint and the narrow test in one command, when a
  group of edits is in). **A fact in a tool's description beats a rule in the prompt** (the `cd`
  prefix ended when the Bash description said a command starts in the working directory): the tools
  carry their own contracts — `Read`'s says what a range is, `Grep` takes `context`, a failed
  anchor's error shows whole lines. The own-source block says a throwaway script is a file under
  `notes/scratch/`. The Working rules turn a mental trace past a few dozen lines into an experiment,
  and a long turn says where it stands, one line between calls when evidence changes the plan. The
  architecture map is a script, `notes/archmap.py` (inventory, fan-in/out, cycles, hotspots,
  co-change), kept by the orchestrator; sub-agents get one finite question each with a step budget
  (`~/.metro/skills/architecture-review`). Every rule's number is `metro stats`' (`notes/turn-stats.py`
  wraps it) and lives in the README's log, not here. The tools are `Read`, `Write`, `Update`, `List_dir`,
  `Glob`, `Grep`, `Bash`, `Task`, `Git`, `Skill`, `Agent`, `Question`, `Progress`, `ExitPlanMode` (Claude Code's casing, so its hook matchers apply; the
  permission lists use the same names). **A tool's risk is per call** (`is_read_only_call(args)`,
  `is_local_call(args)`, `always_asks(args)`; `tools.read_only_call` / `local_call` / `always_asks` are
  the one answer the policy, the
  loop's grouping and a sub-agent's `ReadOnlyView` share — never three readings of `is_read_only`
  drifting apart, 2026-12-06): `Git` (`tools/git.py`) is a fixed operation list, each a vetted argv
  (no flag string, no option, no shell from the model; `commit`'s message a parameter) — its reads are
  free and parallel-safe, its local changes (`add`, `commit`, `checkout`, `stash`, a branch made) run
  unasked (`is_local_call`, `Allow("local")`: the worktree is the agent's to change — the user,
  2026-12-09; not a read: read-only and plan modes deny them, a sub-agent's view refuses them), and
  `fetch`, `pull` and `push` ask in every mode but read-only and under any session grant (the user:
  "Only git actions that can affect branch or upstream should be asked"). `checkout` is `git switch`:
  its argument is a revision, a branch *or a path*, and `git checkout a.txt` restores a file — unasked
  since 2026-12-09, it may not be a pathspec. **A fork the user's taste decides is `Question`** (`tools/question.py`, 2026-12-07): a
  read-only tool whose call the loop answers before anything else of the step runs — one at a time, in
  model order, by the capability the tool declares (`tools.asks_question`, as `is_read_only_call`; never
  by name) — and the answer is the call's result: an option's label or the typed text, an error when the
  user dismissed it or nobody could be asked. Every consumer of `run_turn` resolves a `QuestionRequest`
  as it does a `PermissionRequest` (`Printer.question`, the REPL's `Repl._ask_question`; a sub-agent is
  never offered the tool; a one-shot's is stdin (`render.make_terminal_question`: a digit or the typed
  text, `""` on a pipe — the default taken, and said). **In the REPL both menus open at
  once** when the inbox is on — the terminal's box and the chat's keyboard — a Telegram-origin turn's
  included, whoever answers first wins (`_post_telegram_question`, `_telegram_tap_question`,
  `_telegram_reply`, `_close_telegram_question`). **In the chat** (`metro telegram`:
  `TelegramFrontend._question`; the text is `question_post`, shared with the REPL): the sentence, the options (`●` the recommended one), and a button an option
  (`ask(one_a_row=True)`), then `⌨ Type something` and `✕ Skip`; a tap's data is `<row>:<call id>` — the
  permission ask's table. **A typed reply is the answer, by `reply_to`** (`ChatState.typing`): `Type
  something` posts a message that awaits one (`ask(force_reply=True)`), the keyboard stays meanwhile
  (an option or Skip tapped instead answers too), and a `/command` is a command even as that reply. No
  timeout, as the terminal's menu. In the REPL the menu is a box of the block's rows right above the input and **the line under
  it is the answer field** — each option a label on a line of its own and its explanation under it, both
  wrapped over as many rows as they take, the page counted in rows (`widgets.option_rows`, `question_first`;
  the user, 2026-12-08): nothing typed — ↑/↓ or a digit picks (`0` is `Type something`), Enter takes
  it, Esc skips; text typed is the answer and Enter sends it, leaving the line; a `/command` or `!
  shell` on the line is never an answer. **`context` travels in the question's own message, above the
  sentence** (`QuestionSpec.context`, the tool's argument: the findings, the trade-offs, the numbers — in
  the chat's message, the terminal's box, a one-shot's rows; 2026-12-09, the user: "first comes the
  question, after it is answered comes an explanation of the question" — the context had been a separate
  message sent before the menu, and at the phone the menu sat on top, answerable first). **The line's text is the user's draft only while the prompt is
  live** (`Repl._prompt_live`): after Enter the accepted prompt stays in the buffer an instant, and a
  question opening in it took it for a draft and put it back — five prompts concatenated into one (the
  pty scenario). Bash and `rg` are subprocesses (own process group,
  cancellable); file tools do their I/O through `asyncio.to_thread` so the status line never
  stalls. **Background tasks** (`tools/tasks.py`; 2026-12-11, G3; the design:
  `notes/reviews/background-tasks-2026-12-11.md`; the user's choice: **a task lives inside its session's
  process**): `Bash(background: true)` answers at once with `started task N` — the permission decided
  before, on the command as written, nothing new asked — and the `Task` tool (`list`, `output`, `stop`;
  `session_only`: the main loop's alone — a sub-agent's `stop` would end the parent's task) follows it. A
  host task is a process group, a sandboxed one a named detached container (`plan(name=, detach=)`:
  `-d` and `--name` for `--rm`, probed on the real daemon with the gate's wrapper as PID 1). **A task's end
  is a notice, never a second tool result** (`AgentLoop.notify`, `NOTICE_NOTE` — not the user's word): with
  the next tool results while a turn runs, else a kept row (`⏹`) at the idle prompt, woken by
  `loop.notice_event` — an event, never a poll (a poll is a hot loop under `fast_sleep`: a test hung); the watcher
  reads the loop per look and a swap wakes it (`Repl._swap` sets the old loop's event). Ctrl-C does not stop a task;
  `Runtime.aclose` stops them all (a session that ends leaves no child behind) and the front-ends say their rows
  (`last_task_rows`: a `/clear`, the exit). Up to `MAX_TASKS` (4); the whole output under `<repo>/.metro/tasks/<id>.log`. **A
  sandboxed task survives the auto-restart** (phase 3, 2026-12-12): `aclose(reason="restart")` hands the running
  containers to the successor (`Runtime.carried_tasks`, the carry's `RESTART_TASKS_ENV`), a host task is stopped
  before the exec with its row said (a process group cannot cross it), and the successor re-attaches by container
  name (`TaskRegistry.reattach`: `docker inspect` per record, the age whole, one that ended meanwhile said). Not
  built: tasks that outlive metro (B). **`Bash` runs in a sandbox container by default** (`sandbox.py`, `docker/sandbox/Dockerfile`;
  2026-12-09, on a census of 11,078 real calls — seven binaries did 99 % of the work): one throwaway
  `docker run --rm --network none --read-only --user uid:gid` a call, the repo mounted at its own path,
  `HOME` of its own (`/home/metro`: the user's path is never named inside), **the safe parts of `~/.metro`
  mounted read-only** (`sandbox.HOME_MOUNTS`: `config.toml`, `METRO.md`, `skills`, `sessions`… — never
  `settings.json`, `mcp.json`, `mcp/`: three live tokens were a plain `cat` inside until 2026-12-10), 0.15–0.5 s
  a call — **one container a call, by measurement** (2026-12-09: a persistent one's `exec` is 0.06 s, so
  0.09 s is saved a call, under 1 % of a turn; and call 2 read the file call 1 left in `/tmp` — the calls
  stop being independent, the mounts and network freeze at `docker run`). The expensive parts persist
  already: the image, the warmed venv, the uv cache. `permissions.py` still decides *whether* a command runs; the sandbox decides *where*. **The
  venv rule**: the project's `.venv` binds the host's interpreter, which the container cannot see — a plain
  `uv run` inside *deleted it* in the first proof — so the sandbox's own venv is mounted over `.venv`
  read-only (`metro sandbox warm`; the host's is byte-identical after). The cost is honest: `uv sync` is a
  host operation — and the plan's env says so to `uv` (`UV_NO_SYNC=1`) and puts a `src/` on the path
  (`PYTHONPATH`; the project is not installed in the sandbox venv), so a project's check runs inside: this
  suite does, 41 s with its pty scenarios, its six Docker tests skipped (no daemon in there). **Docker is in
  there read-only, behind a gate** (`docker/sandbox/relay.py`, 2026-12-10, two probes; the user: "On by
  default"): the sandbox is `--network none`, so the gate lives in the call's own container — it starts as root
  for one act (`--cap-drop ALL`, `SETUID`/`SETGID`/`KILL`, `no-new-privileges`), the daemon's socket mounted
  at `/run/gate` in a directory root makes its own, the gate on `/run/metro-docker/proxy.sock`; it drops to
  the user's uid, no groups, for the command, with `DOCKER_HOST` on the gate. **It reaps**: as PID 1 (a
  subreaper, wherever it runs) every orphan of the command's tree is waited for — a wrapper that waits for
  its one child alone leaves each a zombie, and `kill -0` answers for the gone (2026-12-10: the suite's own
  group-kill tests, red under the gated image). `GET`/`HEAD` on the paths the
  read-only commands send — **the CLI's own word**: `test_docker_relay.py` runs the real CLI against a fake
  daemon, and every request of each read-only command must pass (`ps`, `logs`, `inspect` of a container or
  of an image by tag or digest, `images`, `history`, `top`, `diff`, `stats`, `port`, `info`, `version`,
  `network ls`, `volume ls`, `system df`, `compose ps`/`logs`/`images`; the first list, written from one
  probe, refused six of them — 2026-12-10); every change is a 403 naming `!host docker …`. The gate watches
  the client's socket while a stream runs: an idle one (`events`) ends with the client, not at its next byte.
  One request a connection, and nothing of the client's but the request head reaches the daemon — rewritten
  to `Connection: close`: Docker Desktop's socket answers 500 to a half-close and never closes a keep-alive.
  +5 ms a call. `[sandbox] docker = "off"`; an image built before the gate (no `metro.sandbox.gate` label)
  leaves the daemon out and says so at the session's start. The way out:
  `!host command`, `Bash(host=True)`, `--no-sandbox`, `[sandbox] enabled = false`; a missing image or
  venv falls back to the host and says why once a session (never the model's to act on). **The
  classifier's prompt says where each command runs** (`Bash.runs_where`, read by `tools.runs_where`):
  in the sandbox and what it reaches, or on the host and why — a plan that falls back is told so, never
  assumed contained; `!host` is named in `CLASSIFIER_PROMPT` and never shown to it (2026-12-10: 48
  recorded verdicts on `!host` lines in one session, 41 allowed as "read-only inspection" — it judged
  the line alone; the user: "Auto check does not understand commands with !host prefix"). **Leaving the
  sandbox asks the user every time** (`Bash.always_asks`, as `Git`'s `fetch`/`pull`/`push`): in every
  mode but
  read-only, under any grant — not an `a` (a `!host` line is no plain command for the prefix rules), not
  `allow_bash`, not even `allow_tools` (`Bash`'s decisions are its command's). No test starts
  a container: `METRO_NO_SANDBOX=1` (conftest's autouse fixture, inherited by the pty child), lifted in
  `test_sandbox.py` alone. The gate's HTTP rule is tested without Docker (`test_docker_relay.py`: a fake
  daemon, and the shapes a hostile client could send — a POST queued behind a GET, an upgrade, a body on a
  GET, a follow cut by the client). `Write`/`Update` answer with a summary line (`Created …` / `Updated path (+N -M)`) and
  the hunks' line ranges — the model wrote the text; the hunks (`_changed`, cut at
  `MAX_DIFF_LINES`) ride `ToolOutput.summary`/`.diff` to the frontends and the record, never the
  wire. `Update` takes one pair or `edits: [{old_string, new_string}, …]` — every change to a file
  in one call, all anchors located first so one miss writes nothing — a missed anchor still refuses
  the whole call, so a re-sent batch gets its file's diff read once before the first check (a
  hand-retyped list is where an edit went missing, 2026-12-09); a pair whose two strings are
  identical is skipped and named in the answer (`edits[1] skipped`), never a refusal; a failed anchor's error
  carries the nearest lines (`_nearest`) so the retry needs no Read; a file changed since its Read
  is refused with *what* changed (`_since_read` over `ToolContext.read_texts`: whitespace only — a
  formatter? — or the first differing line, or `+N lines`). A tool declares its one line,
  the loop and the frontends read it — no result is parsed by tool name. Bash output is cut at
  10k chars with a hint toward Read. The call line is `● name (args)` in both renderers — an MCP tool's
  `name` is its display one (`text.display_tool_name`: `Telegram::send_telegram`; the wire name stays
  `mcp__telegram__send_telegram`); a blank row stands after prose that leads into a call; the REPL
  prints the summary and the diff as a box (`text.diff_box`), the Ctrl-O viewer the same rows by
  class; a line of an answer ending in `?` is bold (`text.model_markdown`).
- **Themes** (`theme.py`): a `Theme` is hex colours by role (`fg`, `bg` the ground under
  everything, `dim`, `accent`, `tool`, `ok`, `code` — inline code in the model's markdown, a
  function or a variable named in prose, blue in `monokai` (the user's call, 2026-12-03; "" = `ok`)
  — `error`, `warn`, `user`, `shell`, `prompt_bg`,
  `diff_frame`, `diff_*_bg`, `diff_remove`, `diff_add`) plus `code_theme`; built in `monokai` (the
  default) and `terminal`. The `Printer` takes SGR codes from it — 24-bit when `COLORTERM` says so
  (`truecolor()`, read once at import; prompt_toolkit's apps get the matching depth), else the
  nearest xterm-256 entry — and with `ground=True` puts `base_code` under every row (`_ground`,
  re-applied after every reset inside the row, the row padded to the width, closed with a reset).
  The model's markdown wears the theme in both renderers (`Theme.markdown_styles()` as rich's
  `markdown.*` rules, cached). The viewer and the prompt block are styled prompt_toolkit windows
  (`transcript.viewer_style`, `toolbar_style`, `Repl._ui_style`; `painted`, `BLOCK`; the input
  Window's style is `BottomPromptSession.input_style`, read per render — `SHELL` while the buffer
  starts with `!`). `[ui] theme`, `[themes.<name>]` with `extends`, or a theme file `<name>.toml`
  in `themes/` next to each config file (`themes_from_dir`; `Config.theme_files` keeps its path
  for `/theme`); `/theme [name]` switches for the session. **No colour literal outside
  `theme.py` — and none in the tests: a colour a test sets is plumbing, a built-in theme's is read
  off the theme (`MONOKAI.ok[1:]` for a pyte cell, `[1:]` for prompt_toolkit's attrs — both name
  the hex without its `#`), or the renderer is its own oracle (`test_transcript._style_of`); the one
  exception is `theme.fg()`'s own test, where a hex is the input.** Enforced by experience
  (2026-12-05): a one-line theme edit broke four scenarios that had pinned the old hexes. The model's
  markdown: inline code is `code` (blue in Monokai, a function or a variable named in prose), a
  tool named in prose (`` `Bash` ``, `` `get_issue` ``: `text.model_markdown` with the registry's
  names, a `Markdown` subclass with the inline tag `tool`) is `markdown.tool` — the tool colour,
  bold, as the call line; a diff's code is tokenised in its file's language (`text.highlight_diff`,
  Pygments' lexer for the call's path, the code theme's colours on the row's ground — the viewer
  and the window; the printed REPL's box stays plain). **A call's `●` carries its outcome** in the
  window and the viewer as in the printed REPL: `transcript.ok` green when it succeeded,
  `transcript.error` red when it failed, the tool colour while it runs; the name stays `tool`
  (`tool_outcomes`, passed whole-list to a per-message render; a viewer entry whose call is not
  answered yet is shown as running and not cached — the user, 2026-12-05: "tool bullet should be
  green for successful calls, red otherwise", and "change tool color to blue": monokai's `tool`
  was the function names' green, the same as `ok`, so a success could not be told from the name).
- **Config** (`config.py`): defaults → `~/.metro/config.toml` → `--config FILE` → CLI
  flags; `${VAR}` expanded from the environment, so no keys live in files. Provider key
  resolution: `key_env` → `key_file` → `ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY` →
  `~/.metro/settings.json`'s `env`. Default provider `zai` = GLM via Z.ai's Anthropic-compatible
  endpoint (bearer auth, `thinking={"type": "adaptive", …}` — without it reasoning leaks into the
  text channel; `cache_control=False` — the endpoint caches automatically and reports the reads, the
  marker changes nothing: `doctor`'s `cache` row counts repeats, since a small probe misses z.ai's
  cache by nature while a live session is served from it) and **its own
  server-side tools** (`ProviderConfig.server_tools`, zai's default `web_fetch` + `web_search`: the
  endpoint runs them, and their blocks come back as a `mcp_tool_use`/`mcp_tool_result` pair in the
  same message — `RawBlock`s to metro, never answered by it, since `tool_uses()` sees no
  `ToolUseBlock`; a fetch and a search with no key but the provider's, nothing run on this side; the
  user: "z.ai has built in fetch tool - try that", 2026-12-05). `[status]` is the
  toolbar `StatusTheme`; `[markdown] code_theme` drives rich code blocks. `[providers.<name>]
  effort` (`EFFORT_LEVELS`, default `medium` — thinking was 64 % of output tokens at `high`) is
  sent as `output_config.effort` per streamed request, read per request so the REPL can change it
  live (Ctrl-T), while `complete()` (classifier, compaction summaries) is pinned to
  `utility_effort=low`. `keep_thinking_turns` / `keep_results_turns` are the wire view's (above);
  `compact_at` / `keep_turns` the compactor's; `degenerate_guard` (`both`) the degenerate guard's level and
  `max_tool_calls` (32) the burst cap (above); `check` a project's check command where its
  `.metro/settings.json` (trusted) names none. The classifier's model is `auto_mode_model` —
  top-level (also `--auto-mode-model`), then the provider's, then its `fast_model`, then the main
  model (`Config.active_provider` resolves it; `/model` and `/permissions` show it).
  **`/model`** lists the endpoint's models and sets one: `Provider.list_models` — the Models API,
  `GET {base_url}/v1/models`, which Z.ai serves on its Anthropic-compatible base (pages followed by
  hand: its pagination is camelCase, invisible to the SDK) — behind `catalog.ModelCatalog` (five
  minutes, one fetch at a time, the last good list kept through a failure, `refresh` asks again).
  `/model <id>` sets `loop.model` from the next request on and appends a `model` record — what a
  resume, a restart's successor too, comes back on; `/model ` completes the list in the popup, the
  configured names until the fetch lands behind it.
- **Telegram is MCP end to end — one dockerised daemon for every client.** `docker/telegram/`
  (`server.py`, `Dockerfile`, `compose.yaml`): the SDK's `MCPServer` over streamable HTTP on
  `127.0.0.1:8765`, its tools over a `Daemon` (`TelegramState` subclass, `telegram_mcp.py` — the
  tool bodies are the state's methods, so the stdio server `metro mcp telegram` shares them), and
  **the one long-poller** in the lifespan (`getUpdates`; Telegram answers a second poller with 409).
  Routing by reply-to (`sent: {message_id → session}`), else the chat's default session
  (`/sessions`, an inline keyboard; a tap sets it; the first live session of a chat, and the next live
  one when that default's instance is gone — `Router.register`, with the chat's unrouted messages
  waiting in the queue: a `setdefault` kept yesterday's REPL as today's default, 2026-12-06),
  a button tap to the session whose ask posted
  that message (`sent` again — the button data is the caller's `<decision>:<call id>`, never a
  session); a whitelist of Telegram *users* (`whitelist.json` on the volume; `/allow`, `/revoke` the
  admin's); the first line of every message is the instance's name (`config.session_label`, plain
  text — `split_parts` bolds it). **Every tool takes Markdown** and `markdown_to_html` is the one
  conversion (`parse_mode` is HTML, so a `<tag>` typed into a text shows literally; `Daemon.say` for
  the daemon's own words, `code_span` for a preview with backticks). Secrets:
  `~/.metro/mcp/telegram.env` (`load_env_file`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_HTTP_PROXY`,
  `ALLOWED_TELEGRAM_USER_IDS`), mounted read-only; **the URL carries the token, so no log may quote
  it** (`TelegramError` names the method and the error type only; `redact`; httpx2 at WARNING; a 409
  is said, not hidden). Clients: metro (`[telegram] url` / `TELEGRAM_MCP_URL` → `MCPBus(url=…)`;
  `run_telegram` then starts no poller and needs no token) and Claude Code (the same http URL).
  Without a url, the private stdio child is the server and `metro telegram` polls through it;
  `run_telegram` finds the daemon in `mcp.json` (an `http` server named telegram) when neither
  `[telegram] url` nor the env var names it — never a stdio poller beside the daemon.
  Around the tools: a taken message gets a 🫡 reaction (`Daemon.react`); a busy session — its
  front-end's `pulse` during a turn, `poll_telegram` with `busy`, which takes only the session's own
  taps and the replies to its messages that await one (`Router.awaiting` — a question's `Type something`;
  an ask and a question wait on them) and none of its other messages — a reply to any other message of
  the session's stays queued, the next prompt — gets `typing` in its chat every 4 s (its
  own `_typer` task: the poller sits in a 25 s long poll) and outlives the TTL; a message nobody
  takes is answered, not lost (`Router.orphaned`: its session left the TTL; `expired`: unclaimed for
  120 s — a sweep between polls). **A busy session outlives the idle TTL** (`Sessions.live`: a row
  that said `busy` is kept `BUSY_TTL_S`, an hour; an idle one goes at `SESSION_TTL_S`) — until
  2026-12-05 a turn whose beats had stopped for ten minutes aged out mid-turn, its chat's default no
  longer counted, a message sent mid-turn was "routed to nobody" and the sweep answered it two minutes
  later. **A taken record is acknowledged by the next poll**
  (`Router.take(session, client)`: the inbox sends a client id of its own, one per process; what it
  took is `pending` until the same client asks again, and a *new* client for the session — the
  successor of a restart — is handed the pending first; a session gone past the TTL gets its pending
  back on the queue, unrouted; a client that names no id takes and is done). TTY-only commands
  (`/permissions /agents /mcp /hooks /doctor /export /queue`, a bare `/effort /theme /keys /sound`)
  are refused before routing (`_refuse` — with an argument they set directly and pass); a bare
  `/model` goes through: the instance answers with the chat's picker (`_post_telegram_models`, the
  list with a button a model, a tap `model:<id>` routed back to it through `_telegram_callback` — the
  daemon has no provider key, so the list is the session's own fetch, 2026-12-06). `/help` is
  the daemon's (`help_text`, and `setMyCommands` at its start — both from the one `BOT_COMMANDS`
  table, the instance's commands listed too, per chat: `scope: chat` + each known `chat_id`, a newly
  remembered chat's at once, `Daemon.note_user`). **The chat's `/` menu lists its default session's MCP
  prompts** (2026-12-09): the REPL's inbox says the session's commands with every poll (`commands=`,
  `Repl._tg_commands`: the prompts as `server_prompt`, read per poll — a `/mcp reload` or `/trust` kicks
  the inbox, so the next beat carries them), and the daemon sets the chat's own list — `scope: chat`, the
  narrowest, what a private chat reads before every other — to the bot's commands and the default
  session's (`Daemon.refresh_chat_menu`, once and again only when it changes; `menu_command` drops a name
  Telegram would refuse, never the list). A `/sessions` tap moves the menu; a default with no prompts
  gets its list dropped. `/oneshot <q>` is the front-end's: `loop.ask`, on
  `turn_task` so `/stop` cancels it — a stopped one posts its partial answer `⏹ cancelled` — nothing kept; a
  REPL session takes `/oneshot` as `/btw`. A bare `/mode` is an inline keyboard over the
  four modes (the tap a `mode:<name>` callback, `_set_mode` applies it mid-turn too). Every way a
  chat leaves a runtime is `aclose(reason=…)` (`/new`, `/cd`, `/resume`, shutdown — the cancelled
  turns awaited first); the front-end's `pulse` sleeps through `_real_sleep` (bound before a test's
  `fast_sleep` can make it a hot loop); `⟳ retry` / `⚠ hook` notices go to the chat as messages.
  **The inline keyboard is a list of rows** (`[[button, button]]` — the `[label, data]` pairs are
  one row's columns; a flat list is Telegram's 400) — or, with `one_a_row`, a menu, each pair its own
  row (`reply_keyboard`, the one layout for both servers); `force_reply` sends no keyboard and awaits a
  typed reply, whose record carries `reply_to` in both servers — a decided ask's edit passes `clear_keyboard`,
  and the chat is `chats.json` on the volume. The daemon logs every update it sees and every drop
  with its reason (`INFO`). The front-end's `_worker` re-raises a cancel meant for *it*
  (`cancelling()`) — swallowing it leaves a zombie the shutdown's `gather` waits on forever;
  `run()`'s shutdown is shielded in a task of its own. **The test harness**
  (`tests/test_telegram_ui.py`) stops every started harness on teardown (an autouse async fixture,
  `_LIVE`) — a failed assert before `h.stop()` hung the loop close with no failure text. A receiver
  polls with an empty session until its first message gives it a runtime, and **a default whose
  session is not live holds nothing** (`Router(live=…)`): its chat's messages go unclaimed for a
  fresh receiver.
  **The REPL receives too** (`TelegramInbox`): with a daemon configured (`telegram_daemon_url`:
  `[telegram] url`, the env var, or `mcp.json`'s `http` server) and no `--no-telegram`, `Repl.run`
  starts an inbox over the REPL's own MCP client (`rt.mcp`) — **routed by the key the inbox polls under, the
  process's and not the runtime's** (`Repl._tg_session`; a `/clear` swaps the session under the inbox, and a
  keyboard posted under the new id sent its taps to a session nothing polled, 2026-12-08) — `poll_telegram(session, 40)` while the
  prompt is idle, the `busy` heartbeat while a turn runs (its messages stay queued: the turn is not
  reading; a tap on the turn's own ask comes back with it and resolves the ask). The heartbeat is a
  **long poll**: the daemon's `wait_callbacks` holds it up to `poll_seconds` (a pulse, 30) for a
  tap, and the inbox races it against `kick`, called from the turn task's done callback
  (`Repl._turn_over`, by then `busy` is false): the loop polls as idle at once, the call in flight
  hands its taps over when it returns (`_deliver_later`). **The heartbeat is bounded too** (as the idle
  poll: the ask and the daemon's cap, plus a grace; 2026-12-09 23:50:26 — a heartbeat whose transport
  died silently never returned, no beat went out again, the daemon aged the session past its TTL and
  answered a message sent under the turn "its session is no longer live" in 3 ms): past the deadline
  the daemon is marked dead and the stack reopened *inside* the heartbeat, before the next beat. After
  an empty idle poll the inbox waits
  for a kick, **never past one pulse** — unbounded (and `kick` without a caller) it parked for the
  rest of the process, no heartbeat went out, the daemon forgot the session after its TTL and swept
  its tap. **The first handshake retries until it holds** (`_connect_inbox`: a backoff to 15 s, said once
  and said back): a daemon restarting under it — a rebuild from a terminal turn — failed it once, and
  until 2026-12-09 that ended with "the inbox retries in the background" and no loop started: the
  successor of a restart sat ten minutes deaf, its chat's messages answered "no longer live".
  **A Telegram-originated turn's answer goes back to the chat** (`Repl._answer_to_chat`:
  the text the model showed during the turn, then `✗ …` on an error or a cancel). **The text shown before
  an ask goes to the chat before the ask** (`Repl._lead_to_chat`, from the post of a question or a permission
  ask; `TelegramFrontend._lead` in the headless front-end): what is sent is taken — the answer at the turn's
  end holds what came after, and the mirror's note rides the turn's first message — until 2026-12-10 a
  lead-in landed after the question it led into (the user, from the phone). **With the mirror on**
  (`/tg [on|off]`, Ctrl-G — the session's switch, named in the footer, kept across a restart by
  `RESTART_TG_ENV`) a typed turn's answer goes there too, and a `/btw` answer and a command's report:
  `Repl._reply_goes_to_chat` is the one question — where a reply goes, and its first line in the chat
  (`*↖ from the terminal*`, in the text: the header is the session's name in the chat's `/sessions`
  picker). **A `/compact`
  asked from the chat reports back there** (`Repl._report`, `_compact`: the row the terminal keeps —
  `status.compacted_row`; `✗ …` on a failure or a cancel; `nothing to compact yet` too — the chat saw
  `typing`, then nothing; the user, 2026-12-07). `turn_origin`
  lasts the turn it names: reset at `_turn`'s end, and in the prompt loop after a Telegram
  `/command` that ran no turn. A taken record waits in `_telegram_taken`; its first ends the idle prompt
  with `_InputSignal` (`app.exit`) and runs as the next turn with a `↘ from telegram` row and
  `turn_origin = "telegram"` — **a plain message taken under a turn joins the turn** (since 2026-12-09:
  the loop's `inject`, marked `INJECTED_NOTE`, delivered with the next tool results as a typed prompt's
  is — never a second turn on the loop, and not the turn after it either; until then it waited in
  `_telegram_taken` *and* was queued, so the user watched a 36-minute turn end before the clarification
  reached the model, then read it twice. A `/command` or `! shell` under a turn still waits there: nothing
  of them can be injected; a photo waits with its caption — the injection carries words); a callback
  resolves the pending ask. **The prompt is marked for the
  model** (`prompts.TELEGRAM_MARK`, `[from telegram]` on its first line — the user is at a phone:
  short answers, the answer goes back to the chat; the user, 2026-12-06): on the wire and in the
  record, never in the echo — the window shows the typed words (`commands.telegram_echo`); a
  `/command` or `! shell` is not marked. **Asks follow "report to tg"**:
  with the inbox on, *every* permission ask is posted to the chat (Allow / Deny / Always;
  `_post_telegram_ask`) **and is the terminal's question too** — whichever resolves the future first
  wins; a tap's answer is a kept row in the terminal (`→ Write: allow via Telegram`), a terminal
  answer edits the chat's message to the decision (`_close_telegram_ask`, its buttons cleared).
  **Questions follow it both ways** (2026-12-07): a tap's answer is a kept row (`→ Bounded via
  Telegram`); a reply to the `Type something` message is the answer (`_telegram_reply`: the inbox's busy
  heartbeat brings it home through `TelegramInbox.on_message` — what that leaves is the next input,
  never a dropped record); the chat's message, the reply bar's with it, is edited to the choice. A reply
  to a question already closed is said once and never routed (`Router.close` on the edit that clears its
  buttons, `CLOSED_NOTE`). A photo sent to the chat is fetched by the daemon (`_photo`: the Bot API's file
  server) and rides its record — the prompt carries it as a picture, its caption as the words. The turn's
  plan (`Progress`) is one status line in the chat, edited in place (`_telegram_progress`).
- **REPL** (`repl.py`, `layout.py`): one live prompt_toolkit prompt with `patch_stdout(raw=True)`;
  the bottom toolbar *is* the status line (`StatusModel`: turn progress, the context %, the cost,
  the mode, the effort — Ctrl-T's slider or `/effort [level]` — and a 🔇 when sound is muted); the
  prompt block's first row is what
  the turn is doing plus `↓ in · ↑ out`, the *current step's* uncached counts (`StatusModel.step_counts`, seeded by `resume_from` from `loop.last_cached_input`;
  Z.ai reports zeros at `message_start`, so a stand-in holds until `message_done`). Thinking is
  buffered in `Printer` and never shown in the block — completed text only; the thought is Ctrl-O's.
  The prompt `message` is a callable (the turn's row, the bold permission question while
  `Repl.pending`): layout rows, never printed. On exit under `metro` the window's rows go into the
  scrollback (`Printer.to_scrollback`, after a hard clear — the block's frame must not stay as a
  duplicate), then the `resume:` line. **What hangs off the runtime is bound in one place** (`Repl._bind_runtime`,
  2026-12-12): the callbacks stored on the runtime's own objects (`catalog.on_update`, `agents.on_change`,
  `loop.on_activity`, the loop's `notice_event`) — called for the first runtime and for each one `_swap` brings
  (a `/clear`, `/new`, `/resume`, `/worktree`); until then `__init__` wired them alone and a `/clear` unwired them.
  The exit cancels the tasks nobody owns (`_stop_tasks`, `_gather_tasks`): the inbox's handshake, the notice
  watcher, a toast. **The Telegram presence stays in `Repl`, measured** (2026-12-12): its 24 methods touch 22
  attributes, none theirs alone, call 12 host methods, and 23 host methods reach into 17 of theirs from 51 places —
  a separate object would relocate them with every dependency intact and rewrite the phone-turn tests. The restart
  carry was the separable part (`metro.restart`).
  Dispatched inputs are echoed as `> ` rows — a `! command` as the typed `> ! command`, never the
  model's `SHELL_NOTE` wording (`commands.shell_echo`); a prompt injected mid-turn as the typed words
  alone (`commands.injected_echo`: `INJECTED_NOTE` is the API call's, never the echo's); one with a newline in it as rows, `> ` then the indented lines
  (`transcript._typed_prompt` — a newline inside a row is drawn `^J` by prompt_toolkit). A kept row
  (`Printer.lines`: `(text, dim, at)`) stands where it happened: `at = len(loop.messages)` at the
  time, `-1` when idle — filed at the message count like a mid-turn one (`Printer.at`), never a tail
  note under every later turn. **A `!` run's output is under its own prompt** (`_shell_at` names the
  prompt's index; `_message_lines(under=…)` splices the rows right under the `> !` row, the prompt's
  closing blank after the pair — above it until 2026-12-07, filed at the index its message took before
  it existed; the user's choice). **A compaction moves them** (`Repl._compacted` on `CompactionFinished`,
  which carries `summarized`; `Printer.refile`): the list is cut to `[summary, *kept]`, a row filed among
  the summarised messages goes with them, the rest move up by `cut - 1`, the `!` marks (`_shell_at`) with
  them — an index into the old list was clamped after the newest message, and later `cut - 1` messages
  late (2026-12-07). No ANSI cursor save/restore of our own. Ctrl-C cancels a running turn,
  clears a non-empty buffer, and on an empty prompt arms the quit guard (`_quit`, `_QUIT_AGAIN_S`).
  Esc never denies a permission ask; y/n/a answer (`a` only where `PermissionRequest.always`: never on a
  call that asks whatever the grants say); Shift+Tab cycles `auto → ask → yolo` — `read-only`
  (`-p`, the Telegram `/mode read-only`: only read-only tools run, the rest is denied without an
  ask) is never on the cycle. `/plan` is plan mode (above); from it Shift+Tab goes back to the mode it
  was entered from. `/worktree [name]` puts the rest of the session in a git worktree of its own
  (`metro.worktree`: on `metro/<name>` under metro's home, from HEAD; trust and memory follow the
  repository, `config.repo_home`), `/worktree end keep|merge|drop` finishes it, and `/exit` in one asks
  first (`_worktree_menu`).
  The run opens with a *soft* clear into the scrollback (`Printer.clear_screen`, `--no-clear`) — never
  the alternate screen — and its last line names the way back (`metro --resume [id]`, `metro sessions`;
  `--sessions [all]` lists before the config is read; the parser is `allow_abbrev=False`).
  **`scroll = metro`** (the default; `[repl] scroll`, `--scroll`): the conversation is a window over
  the message list, not the scrollback — `Printer(silent=True)`, `layout.BottomPromptSession` over
  `ConversationControl`, the rows from `Repl._conversation` (per message through
  `render_transcript_lines([m], thinking=False)`, finished messages' lines kept across rebuilds, the
  startup notes as head notes). **Whole answers only**: the live message renders with `live=""` and
  lands in the window once, when done; the block's row says what the turn does meanwhile; Ctrl-O keeps
  the live text. **The window opens at its end, once**: `_follow_conversation` (on `G`, on resume,
  when a scroll reaches the end) presets the offset once (`Scroll.preset`, through the reader: past
  the end) and never per frame — a preset on every invalidation fought the cursor rule as the wrapped
  heights settled. A notch is counted in lines over the last render's row heights, and a batch of them
  moves from the state (`end_first`: the end's first line as the last render that showed the end). The window is
  gated on the height being known (`layout`: the painted ground until then); the pty resume scenario
  keeps every whole frame and none may show the head without the end.
  **The recap** (`recap.py`): dim `  ↳ ` rows under the usage line — the question asked (the turn's
  prompt, its first line verbatim, `asked: …`; the user, 2026-12-05: "what was the question being
  answered should be included"), the count of its tool calls (`12 tool calls · 1 failed`; no tool
  names, no commands, no checks — "cut all the verbose data"), then the summary: **the fast model's
  one line** since 2026-12-06 (`recap.summarise`, `RECAP_PROMPT` — the user's "2"; measured:
  ~1.4 s, ~1,140 tokens in, ~35 out on `glm-5.3-flash`), fetched after the answer is on screen — under
  `metro` in a task of its own, the prompt never held, under `terminal` awaited in the turn's `finally`
  — kept on the answer (`Message.recap`, a `recap` record keyed by its id, replayed back onto it) and
  drained on the way out (`_drain_recap`: a `/exit` right after a turn must not lose it). A `-`, a
  provider down or a hang past `RECAP_TIMEOUT_S` leaves no line and no record: the row falls back to
  the answer's own opening, as it was before (`summary_lines`, up to three lines of the first
  paragraph). A Telegram prompt's mark never reaches the `asked:` row. **A finished turn's tool rows fold** (`[repl]
  collapse_tools`, the default; the user, 2026-12-11: "after the answer is complete, collapse all tool outputs
  … single line with files read, tools used"): under `metro` a turn that ended with an answer shows no call
  row in the window, and its recap's count row says what they were (`recap.breakdown_line`:
  `14 tool calls · 1 failed · Read 5 (a.py, b.py) · Bash 4`) — the rows are live while the turn runs, a turn
  that ended without an answer keeps them, and Ctrl-O has every row (`transcript.answered_turns`,
  `render_transcript_lines(fold=)`). The old opening was the recap
  until 2026-12-06 — measured on the day's 21 turns (a scan of the session records), it was the status opener, not the result.
  It **sits on the turn's *answer***
  (the assistant message without a tool use), so an open turn shows none; a turn with no tool calls
  has none — unless its only tools were the endpoint's own (a server-side `web_search`: `RawBlock`s),
  which gets the question and the summary. `turn_recaps` keys it like `turn_usage_lines`; under
  `terminal` `_turn` prints it at the end; Telegram's closing status carries the count alone — the
  answer is its own message above it. **The usage line follows the viewer's step**: a turn
  ending on a tool step (cancelled, `max_tokens`) has its results after its last assistant message,
  and the line goes under *them* (`turn_usage_lines` keys it to the results message).
  **A cancelled turn never auto-restarts**: Ctrl-C is a stop, not a continuation (`turn_cancelled`,
  set in `_cancel` — the task's `CancelledError` never reaches `_turn`'s loop — and on a cancelled `TurnFinished`); if it wrote the
  sources, the next turn that ends on its own brings them in (`_sources_dirty`) — and it is **said**
  (`_say_now`, a kept row), never silent.
  Traps: a Window with line wrapping scrolls only to its cursor — `conversation_cursor` drives it
  (the last line while following, `_convo_first` after a scroll up, re-anchored to the top row's text
  on every rebuild while scrolled: `_keep_top` — rows landing *above* the viewport moved the
  transcript under the reader); mouse reporting only in this mode; **Enter must not move the screen**
  (`Printer.home()` before each prompt, the done-state redraw skipped, the renderer's last screen
  kept across its reset); a restart's successor hard-clears; the resumed/restarted line comes after
  the transcript (the last row before the block, where the eye lands). The pty suite runs under the
  default and reads the window's rows (`_Pty(scroll=…)`; the four scenarios *about* the scrollback —
  fresh page, resume, restart, the wheel contrast — say `terminal`); the scripted unit tests read
  `_conversation_lines()`. The window is the viewer's rendering: **each call with its own result
  directly under it** (`● Update`, its `⎿` and diff box, a blank, `● Bash`, its `⎿` — the pairing is
  the position, never a label and never all the calls then all the results: a four-row diff box under
  the next `●` read as that call's, the user, 2026-12-05), the error its `✗` row, results unindented,
  a list that shrinks gives its rows back. The renderer is given one message at a time and a result
  lives in the next one, so `tool_results(messages)` rides in whole-list beside `tool_outcomes`, and
  a result whose call is not in the list (a slice's) is drawn on its own. **Ctrl-O** shows `viewer.show_transcript` on the alternate screen
  (vim normal-mode keys, the wheel `mouse.WHEEL_ROWS` a notch, a notch down at the end closes, `/`
  searches — prompt_toolkit's incremental search on the viewer's buffer: the match previewed as the
  pattern is typed, Enter paints every match, `n`/`N` round the ends, Esc back where `/` was typed, the
  motions off while a pattern is typed (`DynamicKeyBindings`: the `q` of `/query` is a letter); rows
  from `viewer.ViewerCache` — rendered per message in `done` (the thinking through rich), warmed
  newest first; **the warm-up is one worker thread** (`_render_ready`: nothing between messages goes
  through the event loop — a stalled main thread does not stall it — and a message whose call is not
  answered is passed over, never spun on: Ctrl-O under a running tool call sat at "… N earlier messages
  are still rendering" until the call returned; the user, 2026-12-06); the last `VIEWER_TAIL` while
  closed, `lines()` joining them under the live turn and memoised on a key (the identity pass runs on
  every call: a message replaced in place re-renders — 2026-12-06); the live thinking it adds is
  `Printer.uncommitted_thinking`, never `thinking_all`). **The viewer is a side view, never a
  liability** (the sweep of 2026-12-07): a fault in it is a note and the prompt returns (the live
  refresh says its fault in the footer and keeps polling); and `leave=` — a permission ask or a
  `Question` waiting closes the viewer (asked on the refresh's beat; as the filter of every motion, so
  no key lands blind on it) and the prompt block draws the question (the user's choice). The window's
  memo key carries what changes rows in place — `loop.running` (the closing usage line is withheld
  while the turn runs, and a Stop hook slower than the 0.25 s ticker gets a frame drawn there: this
  machine's is 0.28 s) and the recap lines — and `_convo_done` keeps a message's rows only while they
  were drawn with the usage line and the recap it has now. **The endpoint's own tool calls are rows**
  (`transcript.server_tool_rows`): a `mcp_tool_use` and its `mcp_tool_result` — `RawBlock`s, the use
  and its result in one message — as `● name (args)` with the result under it, drawn by the renderer
  over the list (the window, the viewer, a replay); the printed REPL's live path emits no event for
  them (open, 2026-12-07). **The viewer carries a turn's closing rows too** (the user's choice,
  2026-12-07): `ViewerCache(closing=…)` — the window's own builders over the *whole* list (a slice has
  its own first turn) — splices the usage line and the `↳` recap under each answer; the key says the
  recap lines, and a cached message is drawn again when its closing rows change; the kept rows and the
  resumed line stay the window's. **Vim keys by default** (`editing_mode`, `/keys vi|emacs`; Ctrl-S is the sound's mute — `sound.py`: the cues on a turn's end, an ask and an error, `/sound [on|off]`, the mute a file under metro's home so a restart keeps it; **a cue is awaited on the way out** (`Repl._drain_cues`, bounded by `PLAY_TIMEOUT_S`, beside the recap's drain — on the exit's `finally` and on a restart's: `afplay` needs a second, and an auto-restart's `execve` came first, 2026-12-07); the lower rule carries `-- INSERT --`, `Repl._showmode`, the footer the permission mode):
  no binding may start with Escape under vim (prompt_toolkit holds a key back while it could prefix
  a longer one); both timers are Vim's and low (`layout.KEY_FLUSH_TIMEOUT`, `KEY_PREFIX_TIMEOUT`).
  Sub-agents in flight get a row under the footer and a menu over the input block (Ctrl-A,
  `/agents`, ↓ on an empty prompt: `j`/`k`, `p` pause, `x` cancel, Enter the history). The `/btw`
  answer is the third float over the block (`widgets.answer_box`, half the screen tall — `Repl._btw_rows`,
  `ANSWER_ROWS` 12 only where no terminal says its size; the user, 2026-12-10 — `⏹ btw` when
  Ctrl-C cut it; **and the block reserves the rows** — `popup_height`, `layout._reserve`: a float cannot
  leave the block, and until 2026-12-11 every box was cut to the block's own five rows in a real terminal,
  whatever it asked for — measured 5 on a 40-row screen asking 17); both `/btw` paths buffer the answer and end in `Repl._show_btw`, so a side answer
  never moves the conversation window. `/btw` is `AgentLoop.ask` — the session prompt plus
  `SIDE_QUESTION_PROMPT`, no tools, nothing recorded; its answer goes to the chat when the question
  came from there or the mirror is on (`_reply_goes_to_chat("btw")`).
  **The box is a side view too, never a liability** (`_btw_yield`, `_show_btw`): an ask or a Question
  about to wait closes it — its swallow-all is the last of a key's matches, and over a waiting ask it ate
  the `y`/`n`/`a` — and an answer that ends under a waiting ask is held (a row says so) and shown when
  the ask is answered. **`AgentLoop.collect_ask` is the one collector** (`AskResult`: the text as
  streamed, the error, the `TurnFinished`, the seconds; `failure` is the error or `cancelled`): the
  REPL's two paths and the headless client's `/oneshot` go through it, and no frontend writes its own
  loop over `ask`. The spend is the side questions' own (`loop.side_usage`, `side_questions` — `/usage`
  shows it apart from the turns'; no record). `/oneshot <question>` is `/btw` in a REPL session.
  `Popups` is one state (`current`, `index`): `effort`, `agents`, `btw` are views over it.
  Inputs during a turn: a prompt or skill *joins* the turn (`_inject` → `AgentLoop.inject`); a slash
  command queues (`_enqueue`, silent: the toolbar's `N queued`) and `_drain` runs it in order — `_run_input(drain=…)` is the single dispatcher.
  An MCP `/server:prompt` — `/server_prompt` from the chat — is a command there: under a turn it queues (it
  asks a server), and from the
  chat it is not marked — what it fetches is the prompt, and carries the mark (`Repl._prompt_command`);
  **a `/skill` from the chat goes as typed too** (until 2026-12-09 every `/name` outside the table was
  marked and sent as the prompt itself). Both resolve **inside the turn task** (`Repl._resolved`, from
  `_run_input`): the prompt stays live for a slow fetch, Ctrl-C cancels it, and the resolved text goes to
  `_turn` directly — handed back through the dispatch, a fetched text starting with `!` ran in the shell.
  **A restart's successor is handed its predecessor's last take again, run or not** (2026-12-09: one
  instruction ran three times): the daemon acknowledges a take only when the same client polls idle again
  (`Router.take`), a message waiting under the turn keeps the inbox on its heartbeat, and a process that
  execs never polls. The REPL keeps the last message it ran per chat (`_tg_run`, marked when the turn or
  inline command a Telegram message started is done — `_tg_ran`; the inbox hands records whole,
  `on_record`, their ids beside `_telegram_taken`), carries it through the exec (`RESTART_TG_RUN_ENV`,
  `tg_carry`), and a re-handed record at or below it is dropped with a row; one that had not run runs.
  Typing `/` completes (`completion.py`: the list is `COMPLETION_ROWS` painted rows of the input
  block, prompt_toolkit's own menu dropped, `reserve_space_for_menu=0`).
  `/restart` replaces the process by `metro --resume <id>` (`restart_argv`) between prompts only: the
  sources import-checked first (`startable`), the runtime closed as an exit closes it, `os.execve`
  with the carry — **`metro.restart` is the one place that knows its names** (`RestartCarry.to_env()` at a
  restart's end, `RestartCarry.from_env()` at the successor's start, popped: nothing is carried twice; until
  2026-12-12 two hand-kept lists sat 2,300 lines apart in `repl.py`, which re-exports the names): `RESTART_ENV`;
  the successor clears nothing, prints no banner, carries the draft over
  (`RESTART_DRAFT_ENV`), the live effort (`RESTART_EFFORT_ENV`, when it differs from the provider's
  default) and the live permission mode (`RESTART_MODE_ENV`, when it differs from the startup one — until
  2026-12-11 a restart put yolo back and the classifier asked again: the user's "yolo mode still asks"), the
  mirror (`RESTART_TG_ENV`), `/mcp off` (`RESTART_MCP_ENV`) and what ran from the chat (`RESTART_TG_RUN_ENV`),
  and **the exit holds the terminal** (`_hold_terminal`: no canonical lines, no
  echo, Enter kept until the exec — cooked mode turns an Enter into a newline, and a prompt typed in
  that second reached the successor as an unsubmitted draft, 2026-12-07; an exit under the hold
  releases it). A Telegram message taken under the turn is the daemon's to hand the successor: its
  pending, to the successor's new client (the inbox never polls idle while one waits). The same happens by itself (`[repl] auto_restart`) at the end of a turn that
  changed the package's `.py` files (`source_fingerprint`, `_restart_if_due`) — *during that turn*:
  the end against the turn's start (`_turn_sources`), never the last look, or two REPLs on one tree
  restart each other on every turn. A refused restart (the tree does not import) is a kept row.
  `/help` is generated from `COMMANDS` in `commands.py`: add a command there — the name (with its
  `ARG_HINTS` entry), its `COMMAND_HELP` line and `Repl._cmd_<name>` in `_HANDLERS`; the import-time
  check and `test_help_lists_every_command` fail on a name missing. **`/context`** (`metro.context`, 2026-12-11;
  B1): what one request is made of — the system prompt's parts (`prompts.system_prompt_parts`, named; their
  join is the prompt, byte for byte), the instructions by file, the tools by owner, the conversation as the
  wire sends it — in estimated tokens (chars ÷ 3.8, ±10 %), the model's own count beside them; and at the
  start one note when a fresh request is over `PROMPT_BUDGET` (50k), naming its largest part. A session
  resumed on an older prompt is told the parts were composed since. **`/init [local]`** (`init.py`,
  2026-12-10): this project's `METRO.md` written by the model from the repository — **a bounded turn of its
  own with the read-only tools** (`Repl._init_reader`, a sub-agent's construction: no shell, no writes, no
  classifier, `init.MAX_STEPS` API steps; nothing of the project is built or run), started from what a script
  reads
  (`inventory`: the build's own usage block, the Make targets, the formatter's settings, the recent commit
  subjects, the README by structure). One request with no tools wrote an honest thin file — a listing cannot
  see a thread model or a rule somebody wrote down (`notes/reviews/init-prompt-2026-12-10.md`). **The file
  is written as soon as the reading ends** (the user, 2026-12-11: no confirmation — confirmed before writing
  until that day), the draft shown in the `/btw` box, `/reload` right after. **The
  work is the turn task** (`_like_a_turn`, as `/btw`'s is): a command handler runs while the prompt is not
  live, and one that awaits the model inside itself holds the only loop that redraws and reads keys — the
  first `/init` froze the REPL, and its menu then waited on a future nobody could answer (the user,
  2026-12-10; `run_init` is the pty scenario, a scripted test that calls the handler directly cannot see
  it). **A loop whose messages are not the session's keeps its rows** (`Printer.side_call`: `● name (args)`
  from the started event, the result under it — the finished event carries the result's preview alone, and a
  row built from it read `●● Read (1  <the file's first line>` in pt-ngfw, 2026-12-11): the window draws the
  transcript from the session's messages, so the reader's calls printed their `●` and never
  their result. An existing file is never written over; `local` writes `.metro/METRO.md`. **A folder new
  to metro is offered, once, at start** (`_offer_startup`, `[repl] startup_offer`; the user, 2026-12-10): no
  `METRO.md` found for it — another tool's file is not read, so a folder with only that one is new too.
  The Question menu on the first prompt, a task of its own as `/exit`'s worktree menu (nothing waits on a
  future with no prompt up): `Init + trust` (the default) runs `/trust`, then `/init`; `Trust only`, `Init
  only`, `Not now`. Never for a restart's successor, a resumed session or a terminal nobody can ask on. The one in-place rewrite of a
  printed row is `Printer._recolor`. `tests/pty_harness.py` (imported; until 2026-12-11 `fixtures/_pty.py`, loaded by
  path) + `test_pty.py` run the real
  prompt_toolkit path in a pty — use them for anything `ScriptedRepl` cannot see.
## Things that have bitten

Full list with dates in `notes/00-learning-log.md`; the ones most likely to recur:

- JSON-Schema `"type"` may be a list (`["string", "null"]`) — never use it as a dict key.
  `null` on an optional argument means "use the default", not an error.
- Model ids carry no `[1m]` suffix — that is Claude Code's client-side alias; Z.ai rejects it.
- SDK parsed stream events use the plain SSE names (`message_start`, `content_block_delta`);
  the `raw_*` names are the wire union's discriminators.
- Resent thinking is billed as input by Z.ai (2026-12-03) — hence `prune.py`; and an assistant
  message may not arrive empty, so the wire view never strips a message to nothing.
- ripgrep `-g` globs are last-match-wins: exclusion globs go *after* the include glob.
- asyncio subprocess readers cap lines at 64 KiB unless `limit=` is raised.
- Never `sys.stdin.read()` for piped input: `_piped_stdin` drains with `select` and a 200 ms
  idle timeout because an idle open pipe blocks forever in background runs.
- `Message.from_dict` must keep `stop_reason`/`usage` as `None` when absent, or a replayed
  transcript is not equal to the live one.
- `str.replace("", x)` inserts `x` between every character (a reversed slice is `""`).
- `patch_stdout()` defaults to `raw=False`, whose `Vt100_Output.write` turns every ESC into `?`.
  The REPL uses `raw=True` and strips control sequences from untrusted text in
  `text.safe_text` — keep both halves. `Printer.message()` takes pre-styled text, so it is not
  a sanitising sink (`Printer.note()` is a dim `message()`: the same).
- Under `patch_stdout`, **never write a partial line**: the renderer redraws the prompt at the
  cursor but moves rows with `\r\n` (absolute column 0), so the next erase wipes the row the
  partial text landed on. Every `Printer` write ends in a newline; thinking is buffered.
- `ruff format` between a Read and an Update trips the read-before-write guard (27 of 46 such
  refusals in 44 sessions): format before reading, or expect one re-read.
- The machine asleep under a turn (the lid closed on battery, 2026-12-05): the request in flight is
  frozen, dies at the first dark wake — a raw `httpx2.ReadTimeout` until `map_sdk_error` mapped it,
  now a retryable `ProviderError`, retried while no text was shown (above) — and otherwise the turn
  ends in `turn_error`. The sleep hook was there the whole time and running (`~/.metro/settings.json`:
  `SessionStart → ~/.metro/hooks/claude-caffeinate.sh`, Claude Code's twin, `caffeinate -w <pid>`;
  `pmset -g`: *sleep prevented by caffeinate*): a closed lid on battery is *Clamshell Sleep*, which no
  user-level assertion prevents — `sudo pmset -a disablesleep 1` would, and is the user's to set.
  `pmset -g log` and the session's `ts` fields reconstruct the night; nothing else will say what
  happened.
- A daemon rebuilt under a **running** REPL takes effect for it in two steps: the new daemon is live
  at once, the REPL's connections only when its sources reload (a restart) — a rebuild from a terminal
  turn, never a Telegram one, whose answer would be lost with the old connection. **The rebuild can leave
  the old REPL deaf for good** (2026-12-09, sixteen minutes and no socket): under an idle poll the dead
  transport says nothing, the SDK's read waits out the manager's call timeout (minutes), and the inbox
  reconnected only on a *failed* poll. A poll is bounded now (`TelegramInbox._poll_call`: what it asks
  for, the daemon's cap, a grace), past it the daemon is marked dead (`MCPManager.mark_dead`) and the
  stack reopened. A clean `docker stop` closes the socket and the old recovery fires at once — it is the
  rebuild's replaced process that never says a word.
- Ctrl-O's `suspend()` and its first `lines()` sit inside the `try` (`Repl._show_transcript`): a renderer
  fault there must still resume the Printer — else every later row is held for the rest of the session.

## Conventions

- Ruff: line length 140, rules `E,F,I,B,UP,ASYNC,RUF`. Dataclasses (`slots=True` in
  `types.py`). Every module opens with a docstring stating its contract; inline comments give
  the *why* with its evidence ("doctor, 2026-11-29").
- `notes/00-learning-log.md` gets one entry per work session (`did / learned / broke / next`);
  design decisions go to the README's "Decisions log" table, progress to its "Phases" list.
  `notes/turn-stats.py` measures turn economy over `~/.metro/sessions` (steps, calls by tool,
  re-reads, edits per file, check time) — the numbers behind README "Product phase 2 → Turn
  economy", re-run after a cut lands; read-only, not linted by `make lint`.
- `notes/tools/` is the kept scripts — a probe that earned a second use moves there from `notes/scratch/`
  (`verify_index.sh` checks the staged tree before a commit; `stage.py` / `revert_hunks.py` split a shared
  file between two); `notes/reviews/` keeps a sweep's report whole, with its JSON block.
- Secrets policy: keys only via `${VAR}` / key files; `~/.metro/config.toml` is
  user-local and never committed.
- `tests/test_source.py` guards what the interpreter accepts silently: no class defines one method twice
  (`Repl._reader` was shadowed for an afternoon, 2026-12-11). Before a method is added to `Repl`, its name
  is searched for.
