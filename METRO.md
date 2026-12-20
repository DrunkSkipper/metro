# METRO.md

This file is metro's own instructions file (`src/metro/instructions.py`: `METRO.md` at the user level `~/.metro/`, in a project's root, in `.metro/`; Claude Code's `CLAUDE.md` beside it is the fallback, loaded where metro's is not — a repo keeps working through either; where both sit in one directory, metro's wins). All edits go here; `CLAUDE.md` is a frozen copy for Claude Code — refreshed by hand when wanted, never mirrored. **A `METRO.brief.md` beside a `METRO.md` is what the context carries of it** (`instructions.BRIEF`, 2026-12-19): this file is the reference, read on demand; the brief states each rule once and names nothing twice — when a change touches what a rule holds, read the rule here.

## What this is

metro is a from-scratch LLM agent harness: a Claude-Code-style terminal coding agent (`metro`
one-shot / REPL) that can also be driven headlessly from Telegram. It has its own home, `~/.metro`
(`METRO_DIR`), in Claude Code's layout — the same file names and formats, metro's own copies — and
in a project it reads `<cwd>/.metro/` (`@path` imports are inlined one level deep), so **this file
is metro's.** Another tool's `CLAUDE.md` and `.claude/` are not read: a repo works under metro through
its own `METRO.md`.
Keep it useful for both metro and Claude Code — the reference is as long as its contracts, the brief as short as they allow. Invariants, contracts and
traps belong here, a rule at its rule; a rule's measurements, the story of the day it broke and the
tour of a finished feature belong in `CHANGELOG.md`'s decisions log — state the rule, not the incident.

## Commands

Python 3.12 + uv. The code uses PEP 695 generics (`def f[T]`), which macOS system `python3`
(3.9) cannot parse — always go through `uv run` or `.venv/bin/python`.

```
make bootstrap                                  # uv sync; first the bundled skills → ~/.metro/skills (`make skills`)
metro stats [--since YYYYMMDD] [--verbose]      # turn economy over the recorded sessions (`metro.stats`, over `metro.records`) — a name that is no tool is one row
metro --worktree[=NAME]                         # the session in a git worktree of its own; /exit asks keep / merge / drop
make test                                       # uv run python -m pytest -q  (~18 s under xdist, no network)
make fast                                       # lint + the non-slow suite (~7 s on a Mac, 13 s in the sandbox) — the edit loop's check
uv run pytest tests/test_loop.py -k pairing     # one file / one test by keyword (`-n 0` to debug: addopts runs workers)
uv run pytest -m "not slow"                     # skip tests that spawn real subprocesses/servers
make lint                                       # ruff check + ruff format --check
make format                                     # ruff format + ruff check --fix
make check                                      # lint + test (~20 s on a Mac: the pty scenarios in parallel; in the sandbox, 50 s) — once before done
metro sandbox build|warm|status                 # the Bash sandbox's image, this project's venv in it, the rows
metro mcp artifactory [--check]                 # a read-only MCP server over one JFrog Artifactory (url + token: its env, or [artifactory] in config.toml); artifacts land in .metro/artifacts/
metro --debug                                   # every provider request one line in ~/.metro/logs/wire.log: shape, time, usage
make build                                      # pyinstaller (metro.spec) → dist/metro, one file per OS/arch — only when asked for a binary; metro itself runs from the sources via uv
make install [PREFIX=~/.local]                  # build + install -m755 into $(PREFIX)/bin (sudo … PREFIX=/usr/local)
make run P="prompt" | make repl | make doctor | make telegram
```

`metro doctor` is a live probe of the configured provider (SSE shapes, thinking, caching, limits,
error shapes, the pruned wire). Run it after any provider-endpoint or wire-format change; its
findings are what the `[providers.*]` flags in `config.py` are based on.

Tests need no keys or network — on a Mac, in the sandbox, on a Linux host: `tests/conftest.py`
(autouse) points `METRO_DIR` at a tmp dir, strips the real key env vars (setting one that opens no
door) and makes the player a no-op (`silent_cues`; the pty child too). **The suite's world is off
the machine**: pytest's tmp goes to `/dev/shm` where the system tmp is the policy's scratch ground
(Linux's `/tmp`: an `rm` under a `tmp_path` there never asks); the cues get files of their own; the
shell is `config.SHELL` (zsh on a Mac, bash on the image). **Noexec**: a script under pytest's tmp cannot
be `exec`'d there — a test runs what the kernel would: its shebang's interpreter, then the script.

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
  provider — the REPL tests go through `ScriptedRepl` (conftest's, with `FakeMCP`: it overrides
  `_prompt()` and writes to `io.StringIO()`), and a test that must drive `Repl` internals through
  `ReplDriver` (`driver(repl)`: start_turn, cancel, wait_idle, submit_during_turn, enqueue, run_input,
  answer, rebuild) — the one place that knows their names; `test_repl.py` moves to it as a change
  touches its tests, never in one rewrite. `FakeTool` (`is_read_only`, `delay`, `block`, `error`),
  `AllowAll`, `retryable()`.
- `fast_sleep` fixture makes `asyncio.sleep` instant and records the requested delays —
  `retry_call` resolves `sleep` per call for exactly this reason; never bind it as a default arg.
- **A test may not hang** (`conftest.TEST_TIMEOUT_S`: 120 s a phase, `METRO_TEST_TIMEOUT_S` shortens it
  for a probe — past it the phase fails with every thread's stack). A test that starts an MCP manager
  closes it in a fixture's teardown (`test_mcp.py`'s `echo_manager`) or in `finally: aclose()` —
  unclosed, a red test shows as a run that never ends. **The world is closed to the daemon too**:
  `isolated_dirs` strips `TELEGRAM_MCP_URL`, or a test's REPL registers a session on the real daemon.
- **A wait is an event or a bounded condition, never a bare sleep** (`test_tasks._until`,
  `test_tools_bash.gone`): what a process has written by a fixed moment is the machine's load. A test
  whose subject is a real bound on the clock carries `slow` — a retry's backoff, a heartbeat's bound,
  the daemon's one-second floor on an idle poll.
- `fresh_rich_styles` (autouse) clears rich's style caches around every test: rich memoises a style's
  ANSI codes at first render, so one test's colour system would fix the next test's. The pty fixture
  runs its child with `COLORTERM=truecolor`; Linux answers `EIO`, not EOF, on the master once the child
  is gone (`_pump`: the same "closed"); where a row wraps is the path's length (the sandbox's `/tmp` is
  shorter than a Mac's), so a scenario waits on a path-free row and `_text` undoes a soft wrap
  (`test_pty`). Under a turn the block redraws every 0.25 s (`Repl._ticker`): a wait there needs
  `_Pty.settle = 0.1`, never the default 0.2 s of silence. **One scenario a test.** **The suite's world
  is smaller than the machine's**: the pty child runs in `yolo` and, unless a scenario says
  `_Pty(stop_hook=…)`, with no hooks; the fake fast model answers at once; most transcripts fit the
  screen — a path that depends on timing, hooks or a long session is a reading until a scenario
  carries it. **A fake's signature is `**kw`**: a keyword the caller grows must reach it, and a boundary
  that catches `Exception` hides the `TypeError` that would have named the fake.
- Provider wire tests replay recorded SSE through `httpx2.MockTransport`; MCP tests spawn
  `tests/fixtures/servers/echo_mcp_server.py` (the two servers live there; the rest of `fixtures/` is
  data). `tests/pty_harness.py` + `test_pty.py` run the real prompt_toolkit path in a pty — use them
  for anything `ScriptedRepl` cannot see.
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
  handlers `_cmd_*` behind `_HANDLERS`); `layout.py` the prompt_toolkit prompt block
  (`BottomPromptSession`, `ConversationControl`, `painted`, `SHOWMODE`) and nothing else;
  `commands.py` the slash table (`COMMANDS`, `ARG_HINTS`, `COMMAND_HELP`, `help_text`) and the parsers
  (`parse_slash`, `parse_shell`, `shell_body`); `text.py` pure text geometry, no terminal writes;
  `render.py` the `Printer` alone; `mouse.py` the wheel, read by the viewer — and under
  `scroll = metro` the REPL's window — before prompt_toolkit's mouse handling; `scroll.py` where a
  scrolled surface is (`Scroll` over a `Reader`: the last render, each quantity named). **`WindowReader`
  is the one adapter over a `Window`**, and `end_in_view` the one answer to "is the surface at its
  end?" — for the window's scroll and the viewer's refresh alike: two adapters read the same `rows` as
  lines in one and screen rows in the other. `transcript.py` renders a message list to fragment lines —
  the one renderer the window, the viewer and the replay share — and nothing else; `viewer.py` is the
  Ctrl-O viewer over them (`ViewerCache`, `_Pager`, `show_transcript`); `status.py` the toolbar
  fragments and the Telegram status text.
- **`types.py` is the only shared vocabulary.** Loop, session, compaction and UI never import a
  client library; the wire format lives in `provider/` alone (`block_to_dict` / `block_from_dict`;
  `RawBlock` carries unknown blocks through untouched). **No SDK**: `provider/` is metro's own client
  over `httpx2` — `transport.py` (the request: bearer or `x-api-key`, `anthropic-version` from
  `ProviderConfig.api_version`, no telemetry; a failure classified by status and error type into
  `ProviderError`, `httpx2.HTTPError` — a dropped transport, a read timeout, `SSEError` — retryable)
  and `anthropic_provider.py`'s `_Assembler` over `httpx2.EventSource` frames. What the assembler
  carries that the frames only imply: a thinking block's `signature_delta` (kept, or a resent block is
  refused), the usage split between `message_start` and `message_delta` (merged), a tool call's input
  pieces joined (a cut one as `_raw`), a stream without `message_stop` a failure. The frames z.ai
  really sent are fixtures (`tests/fixtures/wire/`); `test_anthropic_provider.py` — the SDK's own
  suite, the client class swapped — is the regression oracle. `metro doctor` asks the wire directly
  (`Wire`). **Two wires, one class**: `BaseProvider` (`provider/base_provider.py`) is the loop, the
  failures, `complete`, the models' paging and the wire log; a wire is a specialization with five hooks —
  paths, the version header, `_params`, the assembler, the models page. `AnthropicProvider` is one;
  `OpenAIProvider` (`openai_provider.py`, `ProviderConfig.wire = "openai"`: ollama, vLLM, LM Studio) the
  other — `/chat/completions`, the reasoning (`delta.reasoning` on ollama, `reasoning_content` on vLLM) as
  thinking (never resent: nothing signed to carry back), `tool_calls` by index, `finish_reason` → stop
  reason, usage in the last chunk, `[DONE]`; its `doctor` rows are `OpenAIWire`'s. `Provider` stays a Protocol —
  the tests' fakes stand in for it. **The recorded frames are the oracle**
  (`tests/fixtures/wire/openai/`, `notes/tools/record_openai_wire.py`, `test_openai_recorded.py`). **ollama
  ignores `max_completion_tokens`** (2,862 completion tokens under a cap of 300, `finish_reason: stop`: a cut
  answer arrives looking whole) and honours the older `max_tokens` (`length`): `ProviderConfig.max_tokens_name`
  names the one a server takes — `max_tokens` on metro's `ollama` entry. **A thinking model is not made fast by
  thinking less** (`notes/tools/ollama_speed_probe.py`, 2026-12-19): qwen3:4b switched to think less reaches no
  verdict (it rambles in the answer's place), whole it thinks for 100 s and more; fast is a model that answers
  directly — a JSON grammar (`response_format: json_schema`) forces one in about a second — and its agreement
  with the deciding classifier is what the shadow measures. A local model is the shadow's, not the decision's.
- **metro's home is `~/.metro`** (`config.metro_dir`, `METRO_DIR`), in Claude Code's layout: the
  sessions and logs, and the user-level setup — `METRO.md`, `settings.json` (the `hooks` tables,
  `enabledPlugins`, `env` as the API key's last resort), `mcp.json`, `skills/`, `plugins/`,
  `memory/` (the global memory), `config.toml`, `themes/`, `projects/<slug>/trusted` (the trust
  markers), `telegram_chat_id`. Nothing of another tool's is read: not `~/.claude`, not `CLAUDE.md`,
  not its session registry. In a project `config.project_dirs` is `[<cwd>/.metro]`: its `METRO.md`
  after the plain one per ancestor, its `rules/`, its skills, its settings. **What is the project's
  lives in the project**: a project's memory is `<repository>/.metro/memory` (`instructions.memory_dir`,
  the repository's top directory — `config.repo_root`: a session in a subdirectory finds the
  repository's), its scratch `.metro/scratch` (a write in either never asks, per session in
  `app.build_permissions`; the scratch is kept out of commits — `tools.files.keep_scratch_untracked` —
  where the memory is the project's to commit); the global memory is `~/.metro/memory`, read in every
  project (`global_memory_dir`; both indexes under one heading each). `migrate_memory` moves what lived
  at `projects/<slug>/memory` into the project once, said at the start — a slug is no path, so a
  candidate prefix is claimed only where a directory's slug matches it, `MIGRATE_DEPTH` deep at most.
  A prompt composed before the move names the old place: a resume on it is told so at the start — the
  prompt stays as composed, `/reload` makes a new one.
- **`app.py` is the wiring** every frontend goes through: config → provider → skills →
  instructions/memory → *frozen* system prompt → tools → `PermissionPolicy` (with
  `AutoModeClassifier` attached as `.auto`) → `MCPManager` → `Compactor` → `AgentLoop` →
  `Runtime`. `resume_runtime` reuses the frozen prompt, repairs the transcript (`session.repair_pairing`:
  an unanswered tail, and a pairing broken mid-list — the results back under their calls) and seeds the
  read-before-write guard from the transcript (`tools.files.seed_read_files`). Every way a runtime
  ends is `Runtime.aclose(reason=…)` — the `session_end` record, the SessionEnd hooks, then the
  closes; never a by-hand record or a second close (it is idempotent). **Each close runs whatever the one
  before did**: a raising SessionEnd hook or a dead transport's close never leaves the provider and the
  session file open — the failure is a row in `last_task_rows` — and the shadow classifier's provider
  (`Runtime.shadow`) is the runtime's to close as the main one is. A project's executable
  config (`.mcp.json` servers, settings hooks) loads only where `config.cwd_trusted(cwd)` is true —
  or `build_runtime(trusted=True)`: the Telegram front-end's `allowed_dirs` are trusted
  (`_default_factory`). A frontend built around an existing loop gets its activity through
  `AgentLoop.on_activity`. Permission asks reach the frontend as `PermissionRequest.future`; each
  frontend resolves it its own way (terminal `y/n/a`, Telegram buttons, one-shot = deny without a
  TTY) — **and only resolves it: an ask that reaches one is the user's question in every mode, yolo
  included** (what yolo covers, the policy has already allowed). **A no carries its reason** (N9):
  `PermissionRequest.denied_why`, set by the front-end before it resolves False, rides the result as
  `Permission denied: by the user: <words>` — the terminal's `n` opens the reason line (Enter denies with
  it, Esc without; the y/n/a keys dead meanwhile: a typed `y` once allowed the call), the one-shot's
  `n <words>`, the chat's typed reply to the ask (its buttons are the allow, its keyboard the no). **A run's closing facts are read once,
  for every front-end** (`types.TurnFacts`): `see(ev)`
  over the events gives `failure` (the ✗ line — the loop's error, or `cancelled`), `exit_code` (0, 1 on
  a `LoopError`, `CANCELLED_EXIT` = 130 on a cancelled turn) and `cue` (an error's over a turn's, a
  cancelled turn none — the loop's own order, a `LoopError` before the `TurnFinished` and a cancelled turn with no error, so they never compete); what each front-end does with them is its own.
- **The loop owns transcript validity, one turn at a time** (`run_turn` on a running loop is refused:
  a second turn's prompt lands between a `tool_use` message and its results). `assert_pairing` runs
  before every API call; every `tool_use` gets exactly one `tool_result` in the immediately following
  user message — success, error, denial or Ctrl-C (`_close_open_tool_uses` in `finally`); a stream cut
  by Ctrl-C leaves its text as a message whose stop reason is `interrupted` — never its thinking,
  never a half-written call (`_keep_cut_text`); a `max_tokens` tool call is answered with errors and
  never executed. The degenerate guard (`degenerate_guard`, **on by default**: `off` | `text` |
  `both`) ends a stream still repeating a line or phrase — or whose text's last 200 lines draw on
  fewer than 40 distinct ones (`thin_vocabulary`) — at its next look as `degenerate output`, the sound
  text before the loop kept (`StopReason.DEGENERATE`). A response with more tool calls than
  `max_tool_calls` (32) ends the turn the same way, none run (`ToolBurst`) — **cut while it streams**,
  at the start of its (cap + 1)-th call, the stream closed at once; a `tool_burst` record keeps the
  count, `distinct` and a sample, never the calls. **Every degenerate ending writes an artifact** (`_degenerate_artifact`,
  2026-12-18): the stream as the loop saw it — thinking's tail, the text, every call's whole input — in
  `<id>.degenerate/NNN-<kind>.txt` beside the transcript, its path on the `turn_error` line; a loop, a thin
  vocabulary, a burst (whole or cut), a runaway input; never a sub-agent's. **A call's input that runs away into whitespace is
  cut, and the turn goes on**: a run of `INPUT_WHITESPACE_RUN` (1,000) under every level but `off`
  closes the stream, the step is answered as a `max_tokens` cut is (stop reason `degenerate`, the
  partial input kept under `_raw`, bounded — `types.cut_input`), the model re-issues; twice in a row
  ends the turn. No turn cap by default (`max_turns=None`; `--max-turns` opts in). **A spend notice is a
  row, never an end, and off by default** (`spend_warn_tokens`, 0; H31, 2026-12-20 — the user: "I only have
  rate limits, no pricing can be applied"): context re-sent this turn (input + cache reads, a rate limit's
  unit) past the threshold and at each doubling is a `SpendNotice`, every front-end its own row
  (`status.spend_row`), the JSON one a `system`/`spend` line. A step that asks a
  question (`Question`, `ExitPlanMode`) carries nothing else. Tool step: permissions decided first in
  model order (so asks appear in order), then `is_read_only` tools run concurrently, everything else
  sequentially in model order.
- **The wire is a view of the transcript** (`prune.py`, `AgentLoop.wire()`): every request sends
  the last turn's thinking and the last two turns' tool results and call inputs in full; older
  thinking is left out, older results over 500 chars keep their first lines and a note, and an input
  over 2,000 chars from before the previous turn keeps the head of each of its strings — the inputs
  of past calls are the largest part of a long session's context. `loop.messages` and
  the session record keep everything. Why: every step re-sends the transcript, most of it earlier
  turns' history, and Z.ai bills resent thinking as input. The pruned set changes only where a prompt
  starts (a user message without tool results), so the cached prefix holds between prompts.
  `keep_thinking_turns` / `keep_results_turns` / `keep_input_turns` (0 = everything); `doctor`'s
  "pruned wire" rows are the check that the endpoint takes the shapes. A step cut at `max_tokens` — or by the guard, on a runaway
  tool input — is one stand-in pair on the wire, whatever the keeps (`_collapse_cut_steps`); a
  result's pictures (`ImageBlock`) leave the wire with its third-old turn.
- **metro owns retries** (`max_retries=0` at the client): `ProviderError.retryable` +
  `backoff_delay`, up to 6 attempts, `RetryScheduled` is a UI event. `wrap_stream_error` turns a
  failure *after* visible deltas into non-retryable `StreamInterrupted` — text already on screen
  is never duplicated. Visible is text only: thinking is buffered and a call's input is not drawn
  until it is whole, so a failure after thinking alone is retried (the Printer drops the failed
  attempt's thought on `RetryScheduled`).
- **Permissions are pure rules** (`permissions.py`): deny rules > allow rules > session grants
  > MCP trust > class default (`is_read_only` → allow, else ask — **per call** for a tool with mixed
  operations, `read_only_call`; a tool's local changes — `Git`'s `commit`, `checkout`, a
  remote-tracking ref deleted — run unasked, `local_call`; and a tool's `always_asks` — `Git`'s
  `fetch`/`pull`/`push`, `Bash`'s way out of the sandbox — asks before any mode but read-only and over
  any session grant, an explicit `allow_tools` entry aside, and such a question offers no `a`:
  `PermissionRequest.always` is False, a grant would cover nothing). The trust table is the specs'
  (`app.trust_of`: metro's `[mcp.servers.*]` and `mcp.json`'s `trust` alike), seeded into the policy at
  build and re-seeded by `/mcp reload`. Bash: an allow-prefix must cover *every* shell segment, a deny
  prefix any one (including inside `$(...)`/backticks), and a command with substitution, backticks,
  redirection, a background job or a newline is never auto-allowed by a prefix — a session prefix
  included; double quotes do not suppress `$(...)`, only single quotes do. **A rule may be a regex**
  (`allow_bash_re` / `deny_bash_re`, N16): matched whole against a segment, beside the prefixes under the
  same two guards — every segment covered, simple commands only; a broken one is a `ConfigError` at load.
  **The deny lists are not before the mode**: yolo allows a shell command before `_decide_bash` runs, so the
  static `sudo ` prefix refuses a local sudo in `ask` and `auto` only (2026-12-19, N16's finding). `a` (always) on a Bash
  command grants the exact command and its `always_prefix` (the first plain command's word — `rm`, or
  two for a wrapper: `git push`) as a session prefix; any other tool is granted by name. In `auto`
  mode only the "ask" bucket goes to the classifier (`auto_mode.py`, the provider's `fast_model` unless
  `auto_mode_model` names one); its own "ask" carries its reason to the question (`Ask.reason`);
  its prompt lets a read of metro's own `~/.metro` settings through, tokens included — a token of theirs
  used for its own service is the user's question, never a deny (2026-12-18);
  **its verdict passes as it is — a deny is a deny, whatever its reason says** (the label is fixed in
  the model's prompt, never re-read from its prose: `CLASSIFIER_PROMPT` says deny means "must not
  run", and labels a shell `git push`, with or without `--force`, ask, declares `ssh` a wrapper judged by the command it runs and `rsync` a file copy, and `sudo -n clab …` over it allow — containerlab through its
  passwordless sudoers rule, the user's own lab (2026-12-19; every other sudo stays deny, and the static `sudo ` deny prefix is for a local one); every verdict is an `auto_verdict` record). **A shadow classifier never
  decides** (`auto_mode_shadow`, `--auto-mode-shadow <provider>`; 2026-12-18: the user — "use auto classifier on
  remote point, duplicating the requests to local classifier, & use its results as learning data"): with one
  attached, every call the classifier judges is sent to it too, in a task of its own after the remote's verdict —
  the turn never waits on it — and each landed verdict is a `shadow_verdict` record beside the deciding
  `auto_verdict`, and a line in `~/.metro/shadow/<session>.jsonl` (the prompt both saw, the two verdicts: the
  learning sample). A sink is never a liability to the turn. **`auto_mode_shadow_json`**
  (`--auto-mode-shadow-json`, 2026-12-19) forces the shadow's answer: its own provider carries `VERDICT_SCHEMA`
  (`BaseProvider.json_schema` → `response_format: json_schema`, the openai wire alone — another wire is a note)
  and asks for no thinking (`utility_effort = "none"`): qwen3:4b answers in 1.3 s where it thinks for 70 s and
  reaches no verdict. **An `always_asks` call is never the
  classifier's**: the static rule's question goes to the user as it is — a `Git` `push` is never
  denied by the classifier and never allowed by it. Static rules always win. Write roots
  (`app.project_roots`: cwd, both memory dirs, `/tmp`, `[tools] write_roots`, metro's config entries
  under its home (`config.METRO_CONFIG`) and its checkout) confine the write tools; `allow_paths`
  (`config.default_permissions`: the global memory dir, those entries, the checkout's `OWN_SOURCE` —
  `src/`, `tests/`, `notes/`, `docker/`, `METRO.md`, the README and `CHANGELOG.md`, the build files — `/tmp/*`, and `allow_bash`'s
  `docker compose` with docker's read-only queries, for the daemon's rebuild) lets a write through
  without the ask — a static allow the classifier never sees; a pattern's literal prefix is resolved
  (`/tmp/*` is `/private/tmp/*` on macOS). A plain `rm`/`mv` of a file read this session, inside
  `allow_paths`, runs unasked (`plain_write_targets`: no recursion, no glob, no compound with anything
  else); any other deletion asks — under `~/.metro` too. **A scratch tree is unasked ground**
  (`scratch_paths`; the default names metro's own `notes/scratch`): an `rm`/`mv` whose every path
  resolves inside one runs without a question — a directory, `-rf`, a glob included; resolved first, so
  `..`, a symlink leading out, `$VAR`, a brace or one path outside asks. **Plan mode** (`-p plan`,
  `/plan`, `/mode plan`) is read-only with a way out: reads run, every change is refused with the way
  out named (`PLAN_NOTE`), and `ExitPlanMode` — asked as `Question` is — ends it on `Go ahead`, back
  in the mode it was entered from; a sub-agent is never offered it. **The plan is the question's `context`** —
  the one field every front-end renders as markdown; the sentence asks (2026-12-20: in the sentence, plain text
  by contract, its `**` was on show). A reply that is neither option keeps the mode. The loop takes a
  `PermissionPolicy` as it is (`decide_async`, `.auto`); the classifier's spend rides the turn's
  `extra_usage`. **Kept paths** (`[permissions] deny_paths`, a trusted project's
  `permissions.deny_paths` beside them — it can only add): a pattern names a file or a directory, a
  directory its whole tree, the path resolved first so a symlink is followed; a call naming one is
  refused **before the mode** — yolo and read-only included — by the file tools' `path` or by a word
  of a shell command (`~`, `$VAR` expanded, a `cd` followed, a glob by its literal head), and a sweep —
  Grep, Glob, List_dir — leaves what a kept path holds out of its answer (`tools.denied_path`,
  `permissions.denied_in_command`); an MCP server's `path` is its own to judge. The list ships
  **empty** — a guard is built on a recorded sample; `~/.ssh`, `~/.aws/credentials`, a configured key
  file are the user's to name. **Declared secrets are named in a result, never shown** (`redact.py`):
  the values metro itself resolves — a provider's key, a secret-named value of the environment or of
  settings.json's `env`, an MCP server's auth headers and secret-named env, the daemon's URL — are
  replaced by their names in every tool result before it is recorded, sent or shown
  (`AgentLoop._redacted`, the one place a result is formed; a sub-agent's redactor is the parent's).
  An exact match, twelve characters or more: nothing nobody declared is seen — the sandbox,
  `deny_paths` and the modes are the other layers.
- **Cache-prefix stability is a design constraint.** The system prompt is composed once per
  session (no timestamps) and tools are sorted by name everywhere (`ToolRegistry.specs`,
  `to_sdk_tools`) because tools render before the system prompt. Don't introduce per-request
  variation into anything that precedes the message list — and none between prompts inside it
  (the wire view changes where a prompt starts only). **A block removed from a message already sent
  breaks the prefix there**: `thinking_last_step` drops the turn's earlier thinking at each step, and
  every step then re-sends one message and its result uncached — 9 % fewer tokens for about 6 % more
  at Z.ai's prices, so it is off (the user's choice). A token saving is priced, not counted.
- **Sessions** are append-only JSONL under `$METRO_DIR/sessions/`: records `session_start`,
  `turn_start`, `message`, `tool_result`, `model` (`/model <id>`: what the session ended on and a resume
  comes back on), `turn_end`, `turn_error` (every `LoopError`: the audit log says why a turn ended), `retry`,
  `hook_error`, `compaction`, `checkpoint`/`restore`, `session_resume`, `session_end`, `check` (a run of
  the project's check), `progress` (a published plan), `turn_kind` (what the turn was asked to be),
  `auto_verdict`, `prompt` (a recomposed system prompt — additive, as `model`), `tool_burst`,
  `tool_weight` (what the tool list weighed at a start — **staged**, `SessionStore.stage`: it rides
  with the first record written, so a session that never starts still saves nothing) and `subagent`
  (a sub-agent's whole transcript under the parent's: `agents.py`). A picture's bytes are a file
  beside the transcript (`<id>.images/`), the record naming it. `metro.records` reads a transcript into
  its turns (`sessions`, `turns`, `read_turns`); `metro stats` is the turn-economy report over them.
  **The transcript carries two clocks**: a `message` record's `ts` is `Message.ts`, `time.time()` (UTC); every
  other record's is `datetime.now().isoformat()`, the writer's local time with no offset. Read as written, a
  span over the two is off by the writer's zone on any other machine — so `writer_zone(records)` measures the
  zone off the file (the median of ISO-as-UTC less the float beside it, to the quarter hour) and `epoch(ts, zone)`
  takes it off; `read_turns` does both, a caller with records in hand passes its own. Never a module-level zone.
  `metro sessions <id> --timeline [N]` (N7): the last turns' time as the model's, the tools' (the *union* of
  the calls' spans) and the rest, with the slowest calls; a `Bash`/`Task` call over ten minutes is `asleep?`.
  `replay()` rebuilds the message list (compaction and restore records applied); the transcript is the
  audit log (`metro sessions <id> --dump`). A result block records `duration_ms`, `truncated`,
  `summary` and `diff` with the message — the frontends' rows, never on the wire. **Records are
  additive: a new `type` is fine, an existing record's shape never changes.** **`/rewind` puts the
  last turn's file edits back** (`rewind.py`): a snapshot at each `turn_start` and each turn's end — a
  tree hash through a temporary index (`GIT_INDEX_FILE`), no trace in `git status`, metro's own files
  (`.metro/tasks`, `.metro/scratch`, a session's home) left out; the restore touches **only the paths
  the turn changed** and **refuses, naming them, while the user changed one of those since**
  (every question is two trees against a third — a tree against the index reads an untracked
  file as deleted). The transcript is not rewound. Outside a git tree: silent
  until asked. **A partial rewind** (`/rewind <path>…`, N5 2026-12-19): the named paths alone, the rest of the
  turn kept — the same guard on them alone, a `rewind` record per path (its turn named), the pair spent when
  the *tree* holds nothing of the turn (never by a call's own list: an earlier call's path is not "left");
  bare over several paths, a picker (a row a path, x one, a all, esc keeps all — the queue picker's shape). **`/diff` reads that pair** (`rewind.patch`, not spent): the terminal to `SHOW_MAX` chars, then a
  file under `.metro/scratch`; **the chat one document** (`send_file`, the one multipart request), never text —
  a diff in parts lands mid-hunk; a daemon without it gets the head as text.
  A new session's file is created by its first record (`SessionStore.create` keeps the
  header in memory): one that ran no turn and saved no context is never saved. An id is
  `YYYYMMDDTHHMMSS-<8 hex>`; `find_session` (every resume path) takes it by a prefix of the whole id
  or of its random half — the date half is every session of that day's, so the random half is the one
  a transcript names a session by. **A bare `/resume` is a picker** (H12, 2026-12-20): this directory's
  other sessions, newest first, `RESUME_PICK_ROWS` (12) — a row its first prompt, its age, its turns
  (`session.session_row`); j/k, Enter resumes through the same swap as `/resume <id>`, Esc keeps this one.
  One other session, straight there as the bare command always went; none, said. A fault in the picked
  resume is said on screen, never lost in the task. `/resume <id|name>` is as it was.
- **Compaction** (`compact.py`) is client-side: `loop.context_used` is the last response's
  usage, trigger at `context_limit × compact_at`, split at the k-th-from-last *real* user turn so
  a tool_use/tool_result pair is never cut; the fast model's `<summary>` becomes the first user
  message and is billed on the fast model. **The running turn's start is `loop.turn_first`**, moved by
  the cut with the messages — a front-end's slice is `messages[turn_first:]`, never an index of its own
  (a compaction at a turn's first step removed more than the turn held, and that turn lost its recap,
  2026-12-19). The summary streams (`provider.complete(on_text=…)`, the
  same request at `utility_effort`); `CompactionProgress` carries its chars against
  `expected_summary_chars` — a power law measured on the real compactions, never a fixed ratio — and
  `StatusModel.progress` never goes back and holds 99 until done. **The soft ceiling**
  (`compact_turn_end`, 250k tokens, `0` = off): a turn that *ends* above the floor is compacted after
  its `TurnFinished` (`should_compact_turn_end`), so the next prompt starts on a summary; never after
  a cancelled or failed turn — that context is what the user needs to see what went wrong.
- **MCP** (`mcp_client.py`): `mcp` is imported lazily; the servers are owned by **one task**
  (`MCPManager._owned`): an anyio cancel scope must be exited by the task that entered it, while
  connect and close are requested from different tasks — never `gather()` the handshakes or close
  the exit stack from another task; an owner that died is replaced, a stack whose owner is gone is
  dropped, never closed twice (`_drop_dead`). Tools become `mcp__<server>__<tool>` with
  `$ref`-stripped schemas; server stderr → `~/.metro/logs/mcp-<name>.log`. **Resources and prompts are
  listed at connect too** (`manager.resources` / `prompts`, metro's `McpResource` / `McpPrompt` — never
  the SDK's objects past this module): a list the server cannot answer is an absent capability, not
  its failure (`Method not found` said nowhere, another error kept for `/mcp`). Resources are the
  model's through two read-only tools, `ListMcpResources` + `ReadMcpResource`, registered only while
  some server has them; a read never comes from the SDK's response cache. Prompts are the user's as
  `/server:prompt args` — `/server_prompt` in Telegram (bot commands: lowercase letters, digits,
  underscores, 32 at most); the one resolver for an unknown `/name` is `app.expand_slash` (a skill
  first, then the prompt), both spellings through it (a flat name that composes more than one prompt is refused with the candidates): the rest of the line fills the prompt's declared
  arguments, what the server returns is the turn's prompt, anything unresolved is a row, no turn.
  **Where the work is says what rides** — the tool list is the largest part of a request, most of it
  schema. A project switches servers off: `mcp.disabled` in its settings files (trusted, the last
  file's word — `config.project_mcp_disabled`); metro's own checkout switches off `codegraph`,
  `gitlab`, `wiki` and `youtrack`, the servers its work never calls. The session too: `/mcp off|on
  <server>` (`Runtime.mcp_switch`), the connection kept, carried through a restart (`RESTART_MCP_ENV`)
  and re-applied by a reload and by a dead manager's recovery. **`[mcp] defer_tools`** (on by default;
  `defer_floor`, `full = [servers]`): a heavy MCP tool rides the wire as its name and description over
  an empty schema (`MCPTool.deferred`, inherited by a sub-agent); `LoadArguments` — offered only while
  something is deferred — returns the whole schema as its result, a message, so the wire's list never
  changes; a call with arguments runs against the whole schema, and the refusal of an empty one carries it. Server specs: metro's
  `[mcp.servers.*]` wins by name over `~/.metro/mcp.json` and `<cwd>/.mcp.json` — the project file
  only in a trusted directory (`config.cwd_trusted`; `/trust` writes the marker
  `projects/<slug>/trusted` under `~/.metro`, outside `allow_paths`; untrusted: read, skipped, a note
  at start). **`/trust` loads it in place** (`Runtime.load_project_config`: every server reconnected,
  the hooks loaded again, the prompt composed again — `Runtime.recompose_prompt`, `/reload`'s too, so
  the cache prefix breaks once): the transcript, the context and the session id stay, and **a resume
  comes back on the prompt the session composed last** (a `prompt` record). **`/untrust` is its opposite, in
  place too**: the marker removed and the project's servers, hooks and check out of the session
  (`load_project_config(trusted=False)`) — never a new session either. **`/mcp reload`**
  (`Runtime.reload_mcp`): the specs re-read from the files as they are now — every server reconnected
  with its new spec (the stack is one anyio scope: a single server cannot be closed alone), the old
  `mcp__*` wrappers discarded, the tools re-registered, the trust re-seeded, what changed said by
  name; between prompts only (a turn holds the old wrappers). **`tools/list_changed` applies between two
  steps** (`loop.before_step`), never inside one: the tool list heads the cache. **A dead transport is marked, not
  fatal**: `call` sets `dead` on `CONNECTION_CLOSED` — the client has no reconnect — and
  `connect_all()` drops the dead stack first (the close in the owner task, bounded by `DEAD_CLOSE_S`)
  and reconnects — **a close that outlives the bound is let go, its queue with it; a fresh owner
  reconnects**. `aclose()` on a dead manager is bounded so; the inbox calls `connect_all()` when its
  manager is dead **or has no client for the server** (`is_connected`: a reopen that failed leaves it
  neither — 2026-12-18, the reopen landed in the daemon's start-up window — and again at each backoff
  until one holds), `Repl._answer_to_chat` reopens its client before the answer is sent; **a failed poll is
  `on_error`'s row** (`Repl._say_now`), never a print to stderr — said at 1 s, 8 s and 60 s, then once in
  ten minutes, and `the inbox is back` once. From the second failure on the client is reopened whatever the
  error; a fault in handing a record out is a row and the loop goes on, and a loop that ends by itself is said
  (`_ended`) — until 2026-12-18 it could die with no row and the chat went deaf; `/tg` shows the inbox's line
  (`status`: its key, polling or stopped, its last poll). Two
  transports, stdio and streamable-HTTP (`type: "http"`, or a URL without a
  `type`); any other `type` is a note and skipped. `metro doctor` connects every server and lists its
  tools.
- **Hooks** (`hooks.py`) are Claude Code's format, from metro's own settings files
  (`~/.metro/settings.json`, then `<cwd>/.metro/settings.json`, `.metro/settings.local.json`;
  `Hooks.load`, concatenated per event — the project's files only in a trusted directory; malformed
  entries → `problems`, said at startup). `Hooks.run(event, data, tool_name=)` fires the matching
  commands (`matcher`, `async`) with Claude Code's JSON + newline on stdin, bounded by `timeout`, in
  the hook's own process group, and returns a `HookOutcome`: all hooks run, the **first** block (exit
  2) is kept, exits 0 give `context` and a JSON decision, the rest are `errors` → `HookNotice` events.
  **The rules, then the hooks, then the user**: a call the rules deny never reaches a hook; a
  PreToolUse hook's `deny` is final (an error output with permission `"hook"` in the record, so the
  pairing holds); its `ask` is the user's question whatever the rules said, offering no `always`; its
  `allow` a bypass of the rules' question; its `updatedInput` the call as it will run, validated again
  first. PostToolUse: `decision: block` and `additionalContext` are appended as `[PostToolUse hook]`;
  `PostToolUseFailure` (metro's own) sees a failed call's error. The loop's moments: UserPromptSubmit
  at the top of `run_turn` (a block → `LoopError`, nothing appended; context → `HOOK_CONTEXT_NOTE`
  under the prompt), PreToolUse after the rules' decisions and before the asks — one run per call, in
  parallel, the answers in model order, PostToolUse in `one(i)`, PermissionRequest + Notification
  before a `PermissionRequest` is yielded, Stop after `_steps` ended with END_TURN (`block` →
  `STOP_HOOK_NOTE` as the next user message, at most `STOP_HOOK_CONTINUATIONS` = 5 per turn),
  PreCompact in `_compact`; the Agent tool fires SubagentStart and SubagentStop with the parent's
  hooks (sub-loops have `hooks=None`; an exit 2 on the start vetoes the spawn); `CwdChanged` (metro's
  own) when a session changes its tree, fired from the runtime about to close; the frontends call
  `rt.session_start()` (stdout → `loop.hook_context`, the first turn only) and `rt.session_end()` —
  the chat front-end's too. `--no-hooks` → `Runtime.hooks is None`.
- **Sub-agents** (`tools/agent.py`): the `Agent` tool spawns a fresh `AgentLoop` (session prompt +
  `SUBAGENT_PROMPT`, read-only tools only, `NullSession`, the parent's provider/prices/policy,
  `max_turns` = the model's ask clamped to the cap `Config.max_agent_turns` — `--max-agent-turns`,
  default 60); the tool is `is_read_only`, so it runs beside its siblings, capped by `Config.max_agents`
  (4). **Defined agents** (`agents.py`): `~/.metro/agents/<name>.md` and `<project>/.metro/agents/<name>.md`
  (the project's wins) — front-matter `description`, `model: fast|main`, `max-turns`; the body is the
  prompt, which comes *before* the call's brief (`agent: "<name>"`, an `enum` in the tool's schema).
  Each call leaves a `subagent` record in the **parent's** session. A sub-agent cannot ask (an `Ask`
  is answered `False`); at its cap with text in hand its result is the findings and a note, not an
  error — one last step without tools (`AgentLoop.wrap_up`) writes them down; ended early any other
  way (a provider failure, a cancel) the call still carries the text it wrote between its calls
  (`_notes`; a result when the endpoint failed, an error with the notes on it otherwise —
  `LoopError.kind` tells the two apart). Its task arrives with its step budget before it
  (`BUDGET_NOTE`; `SUBAGENT_PROMPT` asks for each finding the moment it is confirmed — what stays in its head is lost); its usage rides `ToolOutput.usage` into `st.extra_usage`; `app.attach_agent` binds
  tool and loop after both exist. Every sub-agent in flight is a `SubAgent` in `AgentRegistry`
  (`Runtime.agents`): the sub-loop runs in a task of its *own* with a `resume_gate` awaited before each
  step — `pause` shuts the gate, `resume` opens it, `cancel` cancels that task and the call answers
  `[sub-agent cancelled by the user]` with its findings so far; Ctrl-C the tool re-raises. `rec.loop.messages` is its history.
- **Prompts** (`prompts.py`): the environment block says which search the shell has and names the
  project's check (`config.project_check`); its `Date:` is the session's first day — a session on a later day
  gets `DATE_NOTE` under each prompt (`date_note`), where a hook's context goes, never in the echo. The Harness
  sends a plain search to the `Grep` tool and a
  pipeline to the shell; **a range is `Read`'s**, **a match is not a read**, **a check is a step**.
  **A project's diagnostics are its check's twin** (N8, 2026-12-19): `diagnostics` in its settings files
  (`config.project_diagnostics`, trusted as the check is), `{file}` and `{root}` in it, offered as the
  `Diagnostics` tool alone — a one-shot command through the session's `Bash`, never an LSP session: measured on
  sbx, `clangd --check` is 0.13 s on a small header and 8.7 s on a file that pulls in half of pt-ngfw; a live
  session's `didChange` 12.8 s, its background index minutes to the first answer. Not read-only (the project's
  subprocess: yolo allows, read-only and plan deny, ask asks), a kept path refused before any run, the file
  shell-quoted; the result is the diagnostics' lines first (`path:line:col: severity:` leading with the file in
  any spelling), the tool's own noise last. Its description teaches it — no prompt line (the rule below).
  **A fact in a tool's description beats a rule in the prompt**: the tools carry their own contracts.
  Every rule's number is `metro stats`' (`notes/turn-stats.py` wraps it) and lives in the README's log,
  not here. The architecture map is a script, `notes/archmap.py`, kept by the orchestrator; sub-agents
  get one finite question each with a step budget (`~/.metro/skills/architecture-review`).
- **The tools** are `Read`, `Write`, `Update`, `List_dir`, `Glob`, `Grep`, `Bash`, `Task`, `Git`,
  `Skill`, `Agent`, `Question`, `Progress`, `ExitPlanMode`, `Fetch`, and `Diagnostics` where the project declares
  one (Claude Code's casing, so its hook matchers
  apply; the permission lists use the same names). **A tool's risk is per call** (`is_read_only_call(args)`,
  `is_local_call(args)`, `always_asks(args)`; `tools.read_only_call` / `local_call` / `always_asks` are
  the one answer the policy, the loop's grouping and a sub-agent's `ReadOnlyView` share — never three
  readings of `is_read_only`): `Git` (`tools/git.py`) is a fixed operation list, each a vetted argv (no
  flag string, no option, no shell from the model; `commit`'s message a parameter) — its reads are free
  and parallel-safe, its local changes (`add`, `commit`, `checkout`, `stash`, a branch made) run unasked
  (`Allow("local")`: the worktree is the agent's to change — not a read: read-only and plan modes deny
  them, a sub-agent's view refuses them), and `fetch`, `pull` and `push` ask in every mode but read-only
  and under any session grant; `checkout` is `git switch` and its argument may not be a pathspec
  (`git checkout a.txt` restores a file). Bash and `rg` are subprocesses (own process group,
  cancellable); file tools do their I/O through `asyncio.to_thread` so the status line never stalls.
- **A fork the user's taste decides is `Question`** (`tools/question.py`): a read-only tool whose call
  the loop answers before anything else of the step runs — one at a time, in model order, by the
  capability the tool declares (`tools.asks_question`; never by name) — and the answer is the call's
  result: an option's label or the typed text, an error when the user dismissed it or nobody could be
  asked. Every consumer of `run_turn` resolves a `QuestionRequest` as it does a `PermissionRequest`; a
  sub-agent is never offered the tool; a one-shot's is stdin (`render.make_terminal_question`: a digit or the typed text — on a pipe the default is taken, and said). `context` travels in the question's own message, above the
  sentence. In the REPL both menus open at once when the inbox is on — the terminal's box and the
  chat's keyboard — and whoever answers first wins; in the chat a typed reply is the answer, by
  `reply_to` — a `/command` is a command even as that reply, and the keyboard stays meanwhile; no timeout anywhere; a `/command` or `! shell` on the answer line is never an answer,
  and the line's text is the user's draft only while the prompt is live (`Repl._prompt_live`).
- **Background tasks** (`tools/tasks.py`; a task lives inside its session's process — the user's
  choice): `Bash(background: true)` answers at once with `started task N` — the permission decided
  before, on the command as written — and the `Task` tool (`list`, `output`, `stop`; `session_only`:
  the main loop's alone) follows it. A host task is a process group, a sandboxed one a named detached
  container. **A task's end is a notice, never a second tool result** (`AgentLoop.notify`,
  `NOTICE_NOTE` — not the user's word): with the next tool results while a turn runs, else a kept row,
  woken by `loop.notice_event` — an event, never a poll, and a swap wakes it (`Repl._swap` sets the old loop's event). Ctrl-C does not stop a task; `Runtime.aclose`
  stops them all and the front-ends say their rows. Up to `MAX_TASKS` (4); the whole output under
  `<repo>/.metro/tasks/<id>.log`. **A sandboxed task survives the auto-restart**:
  `aclose(reason="restart")` hands the running containers to the successor (`Runtime.carried_tasks`),
  a host task is stopped before the exec with its row said (a process group cannot cross it), and the
  successor re-attaches by container name (`TaskRegistry.reattach`).
- **`Bash` runs in a sandbox container by default** (`sandbox.py`, `docker/sandbox/Dockerfile`): one
  throwaway `docker run --rm --network none --read-only --user uid:gid` a call — **one container a
  call** (a persistent one's calls stop being independent: its mounts and network freeze at
  `docker run`), the repo mounted at its own path, `HOME` of its own (`/home/metro`: the user's path
  is never named inside), **the safe parts of `~/.metro` mounted read-only** (`sandbox.HOME_MOUNTS` —
  never `settings.json`, `mcp.json`, `mcp/`: live tokens). `permissions.py` decides *whether* a
  command runs; the sandbox decides *where*. **The venv rule**: the project's `.venv` binds the host's
  interpreter, which the container cannot see — so the sandbox's own venv is mounted over `.venv`
  read-only (`metro sandbox warm`), and `uv sync` is a host operation: the plan's env sets
  `UV_NO_SYNC=1` and puts `src/` on the path (`PYTHONPATH`). **The venv's scripts name where it is mounted**
  (`sandbox.rehome`: uv writes the warm container's path into every shebang), and the warm writes the
  project's console scripts (`entry_points`).
  **Docker is in there read-only, behind a
  gate** (`docker/sandbox/relay.py`): the gate lives in the call's own container, starts as root for one
  act and drops to the user's uid for the command; **it reaps** — as PID 1 every orphan of the
  command's tree is waited for; one request a connection, only the request head reaching the daemon, rewritten to `Connection: close`; `GET`/`HEAD` on the paths the read-only commands send pass and every
  change is a 403 naming `!host docker …` — the list is **the CLI's own word**:
  `test_docker_relay.py` runs the real CLI against a fake daemon, and every request of each read-only
  command must pass. `[sandbox] docker = "off"`. The way out: `!host command`, `Bash(host=True)`,
  `--no-sandbox`, `[sandbox] enabled = false`; an image built before the gate leaves the daemon out and says so at the start; a missing image or venv falls back to the host and says
  why once a session (never the model's to act on). **The classifier's prompt says where each command
  runs** (`Bash.runs_where`): `!host` is named in `CLASSIFIER_PROMPT` and never shown to it. **Leaving
  the sandbox asks the user every time** (`Bash.always_asks`): in every mode but read-only, under any
  grant — not an `a`, not `allow_bash`, not even `allow_tools`. No test starts a container:
  `METRO_NO_SANDBOX=1` (conftest's autouse fixture, inherited by the pty child), lifted in
  `test_sandbox.py` alone.
- `Write`/`Update` answer with a summary line and the hunks' line ranges — the hunks ride
  `ToolOutput.summary`/`.diff` to the frontends and the record, never the wire; **a result that says it is
  prose** (`ToolOutput.markdown`: a sub-agent's report) is drawn as the model's text, whole. `Update` takes one
  pair or `edits: [{old_string, new_string}, …]` — all anchors located first, so one miss writes
  nothing; an identical pair is skipped and named, never a refusal; a failed anchor's error shows where it
  stops matching the file (`_nearest`: the first line that differs, and the anchor's own); a file changed
  since its Read is refused with *what* changed
  (`_since_read`). **A tool declares its one line, and the loop and the frontends read it** — no result
  is parsed by tool name. Bash output is cut at 10k chars with a hint toward Read. The call line is
  `● name (args)` in both renderers — an MCP tool's `name` is its display one
  (`text.display_tool_name`); a blank row stands after prose that leads into a call.
- **Themes** (`theme.py`): a `Theme` is hex colours by role (`fg`, `bg`, `dim`, `accent`, `tool`, `ok`,
  `code`, `error`, `warn`, `user`, `shell`, the `prompt_bg` and `diff_*` grounds) plus `code_theme`;
  built in `monokai` (the default) and `terminal`. The `Printer` takes SGR codes from it — 24-bit when
  `COLORTERM` says so (`truecolor()`, read once at import; prompt_toolkit's apps get the matching
  depth), else the nearest xterm-256 entry — and with `ground=True` puts `base_code` under every row.
  The model's markdown wears the theme in both renderers (`Theme.markdown_styles()` as rich's
  `markdown.*` rules). The viewer and the prompt block are styled prompt_toolkit windows; the input
  Window's style is `BottomPromptSession.input_style`, read per render — `SHELL` while the buffer
  starts with `!`. `[ui] theme`, `[themes.<name>]` with `extends`, or a theme file `<name>.toml` in
  `themes/` next to each config file; `/theme [name]` switches for the session. **No colour literal
  outside `theme.py` — and none in the tests**: a colour a test sets is plumbing, a built-in theme's
  is read off the theme (`MONOKAI.ok[1:]` — the hex without its `#`), or the renderer is its own
  oracle; the one exception is `theme.fg()`'s own test. A tool call's result rows wear `result` — the model's
  text a few shades darker (the user, 2026-12-18), the `⎿` with them; an error's text stays plain under its
  red mark, and the notes stay dim; a theme with no `result` wears its text colour, one with neither no code.
  The model's markdown: inline code is `code`;
  a tool named in prose is `markdown.tool` — the tool colour, bold, as the call line
  (`text.model_markdown`); a diff's code is tokenised in its file's language (`text.highlight_diff`);
  **a table is a grid** (`text._GridTable` over rich's `SIMPLE`): the rounded frame of metro's boxes, a rule
  between rows, a divider between columns — the frame in `markdown.table.border`, the header bold.
  **A call's `●` carries its outcome** in the window and the viewer as in the printed REPL:
  `transcript.ok` when it succeeded, `transcript.error` when it failed, the tool colour while it runs;
  the name stays `tool` (`tool_outcomes`, passed whole-list to a per-message render; a viewer entry
  whose call is not answered yet is shown as running and not cached).
- **Config** (`config.py`): defaults → `~/.metro/config.toml` → `--config FILE` → CLI
  flags; `${VAR}` expanded from the environment, so no keys live in files. Provider key
  resolution: `key_env` → `key_file` → `ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY` →
  `~/.metro/settings.json`'s `env`. **Prices ship** (`config.DEFAULT_PRICES`, Z.ai's list as of
  2026-12-20; `[prices."<model>"]` in a file overrides an entry) and `prices_for` finds a model by its family
  stem (`glm-5.4[1m]`, `zai/glm-5.4`) — until then the table was empty and **every cost read $0.0000**, on the
  toolbar, in every `turn_end` record, in `metro stats`; a model nobody priced is a row on the turn's
  `TurnFinished.note`, once a session per id, never a silent zero. Default provider `zai` = GLM via Z.ai's Anthropic-compatible
  endpoint (bearer auth, `thinking={"type": "adaptive", …}` — without it reasoning leaks into the
  text channel; `cache_control=False` — the endpoint caches automatically and reports the reads, so
  `doctor`'s `cache` row counts repeats, a small probe missing the cache by nature) and **its own
  server-side tools** (`ProviderConfig.server_tools`, zai's default `web_fetch` + `web_search`: the
  endpoint runs them, their blocks come back as a `server_tool_use` + `web_search_tool_result` pair —
  `RawBlock`s to metro, never answered by it, since `tool_uses()` sees no `ToolUseBlock`). **Such a step's usage is not
  the prompt's**: the endpoint bills the tool's own reads on it — one `web_search`'s step reported 1.76M
  cache-read tokens under a 346k prompt (ngfw session, 2026-12-19) — so `Message.context_count` is None on a
  step that ran them (`ran_server_tools`), `loop.context_used` keeps the last clean step's, and a compaction
  is never triggered by one. `[status]` is the
  toolbar `StatusTheme` — its colours, and **the user's own bar** (H27, 2026-12-20): `segments = [names]`
  picks from the table and orders it (`status.SEGMENTS`: `cwd`, `git`, `model`, `effort`, `turn`, `queued`,
  `context`, `muted`, `mcp`, `session`, and `cost` — opt-in, not in the default bar since 2026-12-21: a flat plan has
  no bill; `/usage` and the turn's receipts keep the figure); no list is the default bar, a name not there is a
  `ConfigError` naming them, the separator is the bar's (a dropped part leaves no gap), and the permission
  mode is no segment (the footer's first words). `[markdown] code_theme` drives rich code blocks. `[providers.<name>] effort`
  (`EFFORT_LEVELS`, default `medium`) is sent as `output_config.effort` per streamed request, read per
  request so the REPL can change it live (Ctrl-T), while `complete()` (classifier, compaction
  summaries) is pinned to `utility_effort=low`. `debug` (`--debug`) is never a body — and covers
  the utility calls too, which no record holds. `keep_thinking_turns` / `keep_results_turns` are the
  wire view's; `compact_at` / `keep_turns` the compactor's; `degenerate_guard` the degenerate guard's
  level and `max_tool_calls` (32) the burst cap; `check` a project's check command where its
  `.metro/settings.json` (trusted) names none. The classifier's model is `auto_mode_model` —
  top-level (also `--auto-mode-model`), then the provider's, then its `fast_model`, then the main
  model (`Config.active_provider`; `/model` and `/permissions` show it). **`/model`** lists the
  endpoint's models and sets one: `Provider.list_models` — `GET {base_url}/v1/models`, its camelCase pages followed by hand — behind
  `catalog.ModelCatalog` (five minutes, one fetch at a time, the last good list kept through a
  failure). `/model <id>` sets `loop.model` from the next request on and appends a `model` record —
  what a resume, a restart's successor too, comes back on.
- **Telegram is MCP end to end — one dockerised daemon for every client.** `docker/telegram/`
  (`server.py`, `Dockerfile`, `compose.yaml`): the SDK's `MCPServer` over streamable HTTP on
  `127.0.0.1:8765`, its tools over a `Daemon` (`TelegramState` subclass, `telegram_mcp.py` — the tool
  bodies are the state's methods, so the stdio server `metro mcp telegram` shares them), and **the one
  long-poller** in the lifespan (`getUpdates`; Telegram answers a second poller with 409). Routing by
  reply-to (`sent: {message_id → session}`), else the chat's default session (`/sessions`; the first
  live session of a chat, the next live one when that default's instance is gone — `Router.register`;
  unrouted messages wait in the queue); a button tap goes to the session whose ask posted that
  message — the button data is the caller's `<decision>:<call id>`, never a session; a whitelist of
  Telegram *users* (`whitelist.json`; `/allow`, `/revoke`); the first line of every message is the
  instance's name (`config.session_label`) — a REPL-born session's too: its inbox bus takes the label and
  its MCP manager's `decorate` stamps the model's own `send_telegram` with it (`repl._tg_name`). **Every tool
  takes Markdown** and `markdown_to_html` is
  the one conversion (`parse_mode` is HTML, so a `<tag>` typed into a text shows literally; the structure
  is Telegram's own — list markers `•`/`◦`, `<blockquote>`, `||spoiler||`, a task box; a long answer's
  parts open on a heading; `Daemon.say`
  for the daemon's own words). Secrets: `~/.metro/mcp/telegram.env`, mounted read-only; **the URL
  carries the token, so no log may quote it** (`TelegramError` names the method and the error type
  only; `redact`; httpx2 at WARNING; a 409 is said, not hidden). Clients: metro (`[telegram] url` /
  `TELEGRAM_MCP_URL` → `MCPBus(url=…)`: no poller, no token) and Claude Code (the same http URL).
  Without a url the private stdio child is the server and `metro telegram` polls through it;
  `run_telegram` finds the daemon in `mcp.json` (an `http` server named telegram) — never a stdio
  poller beside the daemon. Around the tools: a taken message gets a 🫡 reaction; a busy session
  (`poll_telegram` with `busy`) takes the session's own taps, the replies to its messages that
  await one, its `/status` (**out-of-band**, 2026-12-19: `Router.take_callbacks`, `is_status` — answered
  beside the turn, never waiting for it) and its **plain messages** — `Router.under_a_turn` is the one
  definition — which the REPL then injects into the turn, as a typed prompt is (until 2026-12-19 the daemon
  held them for the turn's end, so the REPL's rule never ran: the user asked at a phone "why does this
  message not being added to running queue, like it does from repl?"). A `/command` or `! shell` waits for the
  turn's end and is **said in the chat to be waiting** (`TelegramDaemon._say_queued`: for whom, how long it has turned; a
  `/sessions` row marks the ones in a turn and counts what waits — 2026-12-19: four messages of an evening
  ran in another instance, the chat's default, when its eight-hour turn ended) — gets `typing` in its chat
  every 4 s, and **outlives the idle TTL** (`Sessions.live`: `BUSY_TTL_S` an hour, `SESSION_TTL_S` idle); a message nobody takes is
  answered, not lost (`Router.orphaned`, `expired`). **A taken record is acknowledged by the next
  poll** (`Router.take`): the inbox sends a client id of its own, one per process; what it took is
  `pending` until the same client asks again, and a *new* client for the session — a restart's
  successor — is handed the pending first. TTY-only commands are refused before routing (`_refuse` — with an argument they set it directly and pass);
  a bare `/model` goes through — the instance answers with the chat's picker (the daemon has no
  provider key, so the list is the session's own fetch). `/help` is the daemon's (`help_text` and
  `setMyCommands` from the one `BOT_COMMANDS` table, per chat); `/status` is the instance's — the session's own
  answer since 2026-12-19, in a headless chat as in a REPL — and the harness's one line that bore that name is
  `/metro_status` (`status.metro_status`, both front-ends). **The chat's `/` menu lists its
  default session's MCP prompts** (the REPL's inbox says the session's commands with every poll;
  `Daemon.refresh_chat_menu` sets the chat's own list, `scope: chat`, only when it changes). `/oneshot
  <q>` is the front-end's (`loop.ask`, on `turn_task` so `/stop` cancels it; nothing kept; a REPL
  session takes it as `/btw`). Every way a chat leaves a runtime is `aclose(reason=…)` (`/new`, `/cd`,
  `/resume`, shutdown — the cancelled turns awaited first). **The inline keyboard is a list of rows**
  (`[[button, button]]`; a flat list is Telegram's 400) — or, with `one_a_row`, a menu
  (`reply_keyboard`, the one layout for both servers); `force_reply` sends no keyboard and awaits a
  typed reply, whose record carries `reply_to` in both servers; a decided ask's edit passes
  `clear_keyboard`. The daemon logs every update it sees and every drop with its reason. The
  front-end's `_worker` re-raises a cancel meant for *it* (`cancelling()`) — swallowing it leaves a
  zombie the shutdown's `gather` waits on forever; `run()`'s shutdown is shielded in a task of its
  own; the front-end's `pulse` sleeps through `_real_sleep` (bound before a test's `fast_sleep` can
  make it a hot loop). The test harness (`tests/test_telegram_ui.py`) stops every started harness on
  teardown (an autouse async fixture, `_LIVE`), and **a default whose session is not live holds
  nothing** (`Router(live=…)`).
- **The REPL receives too** (`TelegramInbox`): with a daemon configured (`telegram_daemon_url`:
  `[telegram] url`, the env var, or `mcp.json`'s `http` server) and no `--no-telegram`, `Repl.run`
  starts an inbox over the REPL's own MCP client (`rt.mcp`), **routed by the key the inbox polls under,
  the process's and not the runtime's** (`Repl._tg_session`) — `poll_telegram(session, 40)` while the
  prompt is idle, the `busy` heartbeat while a turn runs (its messages stay queued; a tap on the turn's
  own ask comes back with it). The heartbeat is a **long poll** (the daemon's `wait_callbacks` holds it
  up to `poll_seconds`, 30) raced against `kick` from the turn task's done callback (`Repl._turn_over`),
  so the loop polls as idle at once; the call in flight hands its taps over when it returns
  (`_deliver_later`). **Both polls are bounded** — the ask and the daemon's cap, plus a grace: past it
  the daemon is marked dead and the stack reopened (the heartbeat's inside the heartbeat, before the
  next beat); after an empty idle poll the inbox waits for a kick, **never past one pulse**. **The
  first handshake retries until it holds** (`_connect_inbox`: a backoff to 15 s, said once and said
  back). **A Telegram-originated turn's answer goes back to the chat** (`Repl._answer_to_chat`: the
  text the model showed during the turn, then `✗ …` on an error or a cancel), and **the text shown
  before an ask goes to the chat before the ask** (`Repl._lead_to_chat`): what is sent is taken — the
  answer at the turn's end holds what came after. **With the mirror on** (`/tg [on|off]`, Ctrl-G; kept
  across a restart by `RESTART_TG_ENV`) a typed turn's answer goes there too, and a `/btw` answer and a
  command's report: `Repl._reply_goes_to_chat` is the one question — where a reply goes. **A `/compact`
  asked from the chat reports back there** (`Repl._report`). `turn_origin` lasts the turn it names. A
  taken record waits in `_telegram_taken`; its first ends the idle prompt and runs as the next turn
  with `turn_origin = "telegram"` — **a plain message taken under a turn joins the turn** (the loop's
  `inject`, marked `INJECTED_NOTE`: never a second turn on the loop, and not the turn after it
  either); a `/command` or `! shell` under a turn waits — `/status` aside: it goes out beside the turn,
  answered in the chat whatever the turn's origin (`_telegram_input`, `_start_btw(from_chat=True)`); a callback resolves the pending ask. **The
  prompt is marked for the model** (`prompts.TELEGRAM_MARK`, `[from telegram]` on its first line — the
  user is at a phone): on the wire and in the record, never in the echo (`commands.telegram_echo`); a
  `/command` or `! shell` is not marked. **Asks follow "report to tg"**: with the inbox on, *every*
  permission ask is posted to the chat **and is the terminal's question too** — whichever resolves the
  future first wins; a tap's answer is a kept row in the terminal, a terminal answer edits the chat's
  message (`_close_telegram_ask`). **Questions follow it both ways**: a reply to the `Type something`
  message is the answer (`_telegram_reply`: what `TelegramInbox.on_message` leaves is the next input, never a dropped record), the chat's message edited to the choice; a reply to a
  question already closed is said once and never routed (`Router.close`, `CLOSED_NOTE`). A photo sent
  to the chat is fetched by the daemon and rides its record — the prompt carries it as a picture, its
  caption as the words. The turn's plan (`Progress`) is one status line in the chat, edited in place.
- **REPL** (`repl.py`, `layout.py`): one live prompt_toolkit prompt with `patch_stdout(raw=True)`;
  the bottom toolbar *is* the status line (`StatusModel`: progress, the context %,
  the effort — Ctrl-T or `/effort [level]` — and a 🔇 when muted; the permission mode is the footer's row under it,
  never a segment — 2026-12-18); the block's first row is what the turn is doing plus the current step's uncached `↓ in · ↑ out` (Z.ai reports zeros at `message_start`, so a stand-in holds until `message_done`); the prompt `message` is a callable —
  layout rows, never printed; thinking is buffered in `Printer` and never shown in the block (the
  thought is Ctrl-O's); the run opens with a *soft* clear into the scrollback — never the alternate
  screen — and on exit the window's rows go into the scrollback (after a hard clear), then the
  `resume:` line, which names the way back (`metro --resume [id]`, `metro sessions`; `--sessions [all]` lists before the config is read — the parser is `allow_abbrev=False`). **What hangs off the runtime is bound in one place** (`Repl._bind_runtime`: the
  callbacks stored on the runtime's own objects — `catalog.on_update`, `agents.on_change`,
  `loop.on_activity`, the loop's `notice_event`), for the first runtime and for each one `_swap`
  brings; the exit cancels the tasks nobody owns. **The Telegram presence stays in `Repl`**: its methods
  share all their attributes with the class, so a separate object would move nothing; the restart
  carry was the separable part (`metro.restart`). Dispatched inputs are echoed as `> ` rows — a
  `! command` as typed, never the model's `SHELL_NOTE` wording; an injected prompt as the typed words
  alone (`INJECTED_NOTE` is the API call's). A kept row (`Printer.lines`: `(text, dim, at)`) stands
  where it happened (`at = len(loop.messages)`), never a tail note under every later turn; **a `!`
  run's output is under its own prompt**; **a compaction moves the rows** (`Printer.refile`). No ANSI
  cursor save/restore of our own. Keys: Ctrl-C cancels a running turn, clears a non-empty buffer, and
  on an empty prompt arms the quit guard; Esc never denies a permission ask — y/n/a, the `a` only where
  `PermissionRequest.always`; Shift+Tab cycles `auto → ask → yolo`, and from plan mode back to the mode
  it was entered from; `read-only` (`-p`: only read-only tools run, the rest is denied without an ask)
  is never on the cycle. `/worktree [name]` puts the rest of the session in a git worktree of its own
  (`metro.worktree`); `/worktree end keep|merge|drop` finishes it, and `/exit` in one asks first.
- **`scroll = metro`** (the default; `[repl] scroll`, `--scroll`): the conversation is a window over
  the message list, not the scrollback — per message through `render_transcript_lines`, finished
  messages' lines kept across rebuilds. **Whole answers only**: the live message lands in the window
  once, when done; the block's row says what the turn does meanwhile; Ctrl-O keeps the live text.
  **The window opens at its end, once** (on `G`, on resume, when a scroll reaches the end) — a preset
  on every invalidation fights the cursor rule; it is gated on the height being known. The window is
  the viewer's rendering: **each call with its own result directly under it** — the pairing is the
  position, never a label and never all the calls then all the results; the renderer is given one
  message at a time and a result lives in the next one, so `tool_results(messages)` and `tool_outcomes`
  ride in whole-list. Traps: a Window with line wrapping scrolls only to its cursor —
  `conversation_cursor` drives it, re-anchored to the top row's text on every rebuild while scrolled
  (`_keep_top`: rows landing *above* the viewport moved the transcript under the reader); mouse
  reporting only in this mode; **Enter must not move the screen** (`Printer.home()` before each
  prompt, the done-state redraw skipped, the renderer's last screen kept across its reset); a
  restart's successor hard-clears; the resumed line comes after the transcript. The pty suite runs
  under the default and reads the window's rows; the scenarios *about* the scrollback say `terminal`.
- **The recap** (`recap.py`): dim `  ↳ ` rows under the usage line — the question asked (the turn's
  prompt, its first line verbatim, `asked: …`), the count of its tool calls (no tool names, no
  commands, no checks), then the fast model's one line (`recap.summarise`, `RECAP_PROMPT`), fetched
  after the answer is on screen, kept on the answer (`Message.recap`, a `recap` record) and drained on
  the way out (`_drain_recap`); when the fast model gives nothing the row falls back to the answer's
  own opening; a Telegram prompt's mark never reaches the `asked:` row. It **sits on the turn's *answer*** (the assistant message without a tool use; a turn with no tool calls has none — unless its only tools were the endpoint's own). **A
  finished turn's tool rows fold** (`[repl] collapse_tools`, the default): under `metro` a turn that
  ended with an answer shows no call row in the window — its recap's count row says what they were
  (`recap.breakdown_line`); the rows are live while the turn runs, a turn that ended without an answer
  keeps them, and Ctrl-O has every row. **The usage line follows the viewer's step**: a turn ending on
  a tool step has its results after its last assistant message, and the line goes under *them*. **A turn
  whose last edit went unchecked ends with one warning row** (`⚠ last edit unchecked`, `recap.unchecked_edit`:
  a write tool's result that is not an error, no check that passed after it; only where the project declares
  a check, never a `✓` for a checked one; **prose is no edit** (`recap.DOCS`, by the path — 2026-12-19: every
  docs-only turn after a green check raised the row, and a warning that is usually false is read no more) —
  under the usage line with the ledger, or alone under the turn's
  last message when a cancel left no answer; `metro stats` counts it with the same fold. **A
  cancelled turn never auto-restarts** (Ctrl-C is a stop, not a continuation): if it wrote the sources,
  the next turn that ends on its own brings them in — and it is **said**, never silent.
- **Ctrl-O** is the viewer on the alternate screen (`viewer.py`: vim normal-mode keys, the wheel a
  notch, a notch down at the end closes, `/` prompt_toolkit's incremental search — the motions off
  while a pattern is typed; a match is the accent's ground with the theme's ground colour as ink, the current one
  bold and underlined, never `reverse` — that read as "only text is colored", 2026-12-19). Rows come from `viewer.ViewerCache`, rendered per message and warmed
  newest first in **one worker thread** — nothing between messages goes through the event loop, and a
  message whose call is not answered is passed over, never spun on; `lines()` is memoised, the identity
  pass on every call (a message replaced in place re-renders); the live thinking it adds is `Printer.uncommitted_thinking`, never `thinking_all`. **The viewer and the `/btw` box are side
  views, never liabilities**: a fault in one is a note and the prompt returns; a permission ask or a
  `Question` waiting closes them (`leave=`; `_btw_yield`), the prompt block draws the question, and an
  answer that ends under a waiting ask is held until the ask is answered. The window's memo key carries
  what changes rows in place (`loop.running`, the recap lines), and a message's rows are kept only
  while they were drawn with the usage line and the recap it has now. **The endpoint's own tool calls
  are rows** (`transcript.server_tool_rows`: a `mcp_tool_use` and its `mcp_tool_result`, `RawBlock`s in
  one message, as `● name (args)` with the result under it); **the viewer carries a turn's closing rows
  too** (`ViewerCache(closing=…)`: the usage line and the `↳` recap under each answer — the window's own
  builders over the *whole* list; the kept rows and the resumed line stay the window's). **Vim keys by
  default** (`editing_mode`, `/keys vi|emacs`): no binding may start with Escape under vim
  (prompt_toolkit holds a key back while it could prefix a longer one); both timers are Vim's and low
  (`layout.KEY_FLUSH_TIMEOUT`, `KEY_PREFIX_TIMEOUT`). Ctrl-S mutes the sound (`sound.py`; the mute a
  file under metro's home), and **a desktop notification is the cue's second sink under the same lever**
  (H28, 2026-12-20: `[sound] notify = true`, or `"asks"` for the ask's cue alone; off by default — `play`'s one decision, so the mute, Ctrl-S,
  `[sound] enabled = false` and the watched-turn rule silence both; `osascript` on a Mac, `notify-send`
  elsewhere, probed at run time; the text is the caller's, read at the cue — the answer's opening, the ✗
  line, a call's line — never the recap, which is a model's call fetched after), and **a cue is awaited on the way out** (`Repl._drain_cues`, bounded by
  `PLAY_TIMEOUT_S`, beside the recap's drain — on an exit's and on a restart's).
- **`/btw`** is `AgentLoop.ask` — the session prompt plus `SIDE_QUESTION_PROMPT`, no tools, nothing
  recorded — answered in a float over the block whose rows **the block reserves** (`popup_height`,
  `layout._reserve`: a float cannot leave the block); both `/btw` paths buffer the answer and end in
  `Repl._show_btw`, so a side answer never moves the window. **`AgentLoop.collect_ask` is the one
  collector** of a side question: the REPL's two paths and the headless client's `/oneshot` go through
  it, and no frontend writes its own loop over `ask`. The spend is the side questions' own
  (`loop.side_usage`; no record). `/oneshot <question>` is `/btw` in a REPL session. **`/status [focus]`** is
  the same path with the session as its context (`ask(transcript=True)`, 2026-12-19): the request is the
  conversation as a turn would next send it (`wire()`), the question — `prompts.status_question`: the harness's
  facts of this moment (`loop.live_facts`, the REPL's plan, tasks and queue) and "current status" — as its last
  message, the system prompt untouched, so the endpoint's cache holds; usable beside a running turn, the box
  titled by its kind (`btw_kind`). In the chat the same name reaches the session too — a headless one through
  `TelegramFrontend._oneshot`, under a running turn beside it (`_status_beside`, a task of its own: the turn's
  status model untouched, `/stop` not its canceller), a REPL's through the inbox (`_start_btw(from_chat=True)`) —
  **out-of-band**: the daemon hands a busy session its `/status` with its taps. The harness's own one line, the
  chat's `/status` until then, is `/metro_status`.
- **`--output-format json` is the third front-end** (`json_ui.py`): Claude Code's `stream-json` lines; with
  `--input-format json` stdin's lines answer the asks and start turns until EOF. **`/schedule "<cron>"
  <prompt>`** (`schedules.py`): `~/.metro/schedules.json`; an open session ticks and `metro schedule run` lets
  the OS; a fire is a headless `--output-format json` run, **claimed in the file before it runs**.
- Inputs during a turn: a prompt or skill *joins* the turn (`AgentLoop.inject`); a slash command
  queues (`_enqueue`: a dim `(queued #n: … — waits for the turn)` row at once, the toolbar counting too —
  silent until 2026-12-18) and `_drain` runs it in order —
  **`/loop [N|off]` is the plan going on by itself** (2026-12-20, the user: "so i don't need to tell you go every
  time a bullet point is complete"): the last plan the model published (`Repl.last_plan`, kept past the turn —
  the status line's row is the turn's — and past the process: `session.last_plan` reads the transcript's last
  `progress` record at start and at every swap) has its next bullet become the next turn, after what the user queued
  runs (`_loop_continue`, a loop over `_run_input(drain=True)` inside `_run_then_drain`), each looped turn
  marked `[loop]` (the recap's `asked:` row quotes the bullet, never the wording). Stops, each said: every
  bullet done; a cancelled turn (Ctrl-C is a stop, never a continuation) or one that ended in an error; the
  plan did not move (the same bullet again — stuck); the cap (`LOOP_TURNS` 12; `/loop N`); `/clear`, `/resume`
  (a loop is this runtime's plan). An ask pauses it, never stops it — the user's pick. From the chat it passes
  as a command (nothing TTY-bound).
  `_run_input(drain=…)` is the single dispatcher; `Popups` is one state (`effort`, `agents`, `btw`, `queue` are
  views over it). **`/queue` is a picker** over all three waiting places (`queue_pick`: `_queue_items` — a
  pending injection `in`, a queued input `q`, a chat message taken under the turn `tg`; the toolbar's count is
  the inputs' alone): enter puts the item on the prompt
  line as `/queue edit <n> <text>`, x drops, c clears; it closes with its list and before a waiting ask;
  from the chat it is the list — and a new waiting prompt invalidates the prompt, so an open picker grows.
  **A chat message edited in the chat is replaced where it waits, never a second message** (N10): the daemon
  replaces a queued record (a ✏️), sends an edit of a taken one on to the instance that took it (`Router.taken`,
  taken under a turn by its heartbeat), and the REPL swaps its words in `_telegram_taken` or says it ran. An MCP `/server:prompt` is a command there (under a turn it queues), and from the
  chat neither it nor a `/skill` is marked — what it fetches is the prompt. Both resolve **inside the
  turn task** (`Repl._resolved`): the prompt stays live for a slow fetch, Ctrl-C cancels it, and the
  resolved text goes to `_turn` directly.
- **`/restart`** replaces the process by `metro --resume <id>` between prompts only: the sources
  import-checked first (`startable`), the runtime closed as an exit closes it, `os.execve` with the
  carry — **`metro.restart` is the one place that knows its names** (`RestartCarry.to_env()` at a
  restart's end, `from_env()` at the successor's start, popped): the successor clears nothing, prints
  no banner, and carries the draft, the live effort and permission mode, the mirror (`RESTART_TG_ENV`),
  `/mcp off` (`RESTART_MCP_ENV`), what ran from the chat (`RESTART_TG_RUN_ENV`) and the inbox's routing key
  (`RESTART_TG_SESSION_ENV`); **the exit holds
  the terminal** (`_hold_terminal`: no canonical lines, no echo, Enter kept until the exec — cooked
  mode turns an Enter into a newline; an exit under the hold releases it). **A restart's successor is handed its predecessor's last take
  again**: the daemon acknowledges a take only when the same client polls idle again, and a process
  that execs never polls — so the last message run per chat is carried, and a re-handed record at or
  below it is dropped with a row. A Telegram message taken under the turn is the daemon's to hand the
  successor. The same happens by itself (`[repl] auto_restart`) at the end of a turn that changed the
  package's `.py` files — the end against the turn's *start*, never the last look, or two REPLs on one
  tree restart each other on every turn; a refused restart (the tree does not import) is a kept row.
- `/help` is generated from `COMMANDS` in `commands.py`: add a command there — the name (with its
  `ARG_HINTS` entry), its `COMMAND_HELP` line and `Repl._cmd_<name>` in `_HANDLERS`; the import-time
  check and `test_help_lists_every_command` fail on a name missing. Typing `/` completes
  (`completion.py`). `/context` (`metro.context`) says what one request is made of (`prompts.system_prompt_parts`: the parts' join is the prompt, byte for byte; a resume on an older prompt is told so), and at the start
  one note when a fresh request is over `PROMPT_BUDGET` (50k), naming its largest part. **`/init
  [local]`** (`init.py`): this project's `METRO.md` written by the model from the repository — a
  bounded turn of its own with the read-only tools (`Repl._init_reader`: no shell, no writes, no
  classifier; nothing of the project is built or run), started from what a script reads (`inventory`), the file written as soon as the reading ends,
  never over an existing one; `local` writes `.metro/METRO.md`. **The work is the turn task**
  (`_like_a_turn`, as `/btw`'s is): a handler that awaits the model inside itself holds the only loop
  that redraws and reads keys — proven only by a pty scenario (`run_init`): a scripted test calling the handler directly cannot see the freeze. **A loop whose messages are not the session's keeps its rows**
  (`Printer.side_call`): the window draws the transcript from the session's messages. **A folder new
  to metro is offered, once, at start** (`_offer_startup`: no `METRO.md` found for it — another
  tool's file is not read): a Question menu on the first prompt, a task of its own (default `Init + trust`: nothing waits on a future with no prompt up), never for a restart's successor, a
  resumed session or a terminal nobody can ask on. The one in-place rewrite of a printed row is
  `Printer._recolor`.

## Things that have bitten

Full list with dates in `notes/00-learning-log.md`; the ones most likely to recur:

- JSON-Schema `"type"` may be a list (`["string", "null"]`) — never use it as a dict key.
  `null` on an optional argument means "use the default", not an error. A number or a boolean the model wrote as
  text (`"10"`, `"true"`) is coerced to the declared type before the check (`coerce_args`).
- Model ids carry no `[1m]` suffix — that is Claude Code's client-side alias; Z.ai rejects it.
- Resent thinking is billed as input by Z.ai — hence `prune.py`; and an assistant message may not
  arrive empty, so the wire view never strips a message to nothing.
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
- `ruff format` between a Read and an Update trips the read-before-write guard: format before
  reading, or expect one re-read.
- The machine asleep under a turn: the request in flight is frozen and dies at the first dark wake —
  a retryable `ProviderError`, retried while no text was shown; otherwise the turn ends in
  `turn_error`. The `caffeinate` hook (`SessionStart → ~/.metro/hooks/claude-caffeinate.sh`) does not
  prevent a closed lid on battery (Clamshell Sleep); `sudo pmset -a disablesleep 1` would, and is the
  user's to set. `pmset -g log` and the session's `ts` fields reconstruct the night.
- A daemon rebuilt under a **running** REPL: the new daemon is live at once, the REPL's clients in minutes
  (the poll's bound, then the reopen), at once on a restart — a rebuild from a terminal turn, never a
  Telegram one, whose answer would be lost with the old connection. Under an idle poll the dead transport
  says nothing: a poll is bounded (`TelegramInbox._poll_call`), past it the daemon is marked dead
  (`MCPManager.mark_dead`); a clean
  `docker stop` closes the socket and the recovery fires at once.
- Ctrl-O's `suspend()` and its first `lines()` sit inside the `try` (`Repl._show_transcript`): a renderer
  fault there must still resume the Printer — else every later row is held for the rest of the session.

## Conventions

- Ruff: line length 140, rules `E,F,I,B,UP,ASYNC,RUF`. Dataclasses (`slots=True` in
  `types.py`). Every module opens with a docstring stating its contract; inline comments give
  the *why* with its evidence ("doctor, 2026-11-29").
- `notes/00-learning-log.md` gets one entry per work session (`did / learned / broke / next`);
  design decisions go to `CHANGELOG.md`'s decisions table (a row at its bottom: what changed, why — the
  measurement or the incident; it left the README on 2026-12-18), progress to the README's "Phases" list.
  `notes/turn-stats.py` measures turn economy over `~/.metro/sessions` (steps, calls by tool,
  re-reads, edits per file, check time) — the numbers behind README "Product phase 2 → Turn
  economy", re-run after a cut lands; read-only, not linted by `make lint`.
- `notes/tools/` is the kept scripts — a probe that earned a second use moves there from `notes/scratch/`
  (`verify_index.sh` checks the staged tree before a commit; `stage.py` / `revert_hunks.py` split a shared
  file between two); `notes/reviews/` keeps a sweep's report whole, with its JSON block.
- Secrets policy: keys only via `${VAR}` / key files; `~/.metro/config.toml` is
  user-local and never committed.
- `tests/test_source.py` guards what the interpreter accepts silently: no class defines one method twice.
  Before a method is added to `Repl`, its name is searched for.
