# METRO.md

This file is metro's own instructions file (`src/metro/instructions.py`: `METRO.md` at the user level `~/.metro/`, in a project's root, in `.metro/`; Claude Code's `CLAUDE.md` beside it is the fallback, loaded where metro's is not — a repo keeps working through either; where both sit in one directory, metro's wins). All edits go here; `CLAUDE.md` is a frozen copy for Claude Code — refreshed by hand when wanted, never mirrored (the user, 2026-12-05).

## What this is

metro is a from-scratch LLM agent harness: a Claude-Code-style terminal coding agent (`metro`
one-shot / REPL) that can also be driven headlessly from Telegram. It has its own home, `~/.metro`
(`METRO_DIR`), in Claude Code's layout — the same file names and formats, metro's own copies — and
in a project it reads `<cwd>/.metro/` first and then Claude Code's `<cwd>/.claude/` (`@path` imports are inlined one level deep), so **this file
is metro's, loaded first wherever it is; Claude Code reads its own `CLAUDE.md` copy of it.**
Keep it useful for both, and keep it short: it was 62 % of the system prompt, which every step
re-sends (2026-12-03: 49k chars here, cut to 30k; the narratives moved to the code and the README's log).

## Commands

Python 3.12 + uv. The code uses PEP 695 generics (`def f[T]`), which macOS system `python3`
(3.9) cannot parse — always go through `uv run` or `.venv/bin/python`.

```
make bootstrap                                  # uv sync
make test                                       # uv run python -m pytest -q  (~18 s under xdist, no network)
make fast                                       # lint + the non-slow suite (~7 s) — the edit loop's check
uv run pytest tests/test_loop.py -k pairing     # one file / one test by keyword (`-n 0` to debug: addopts runs workers)
uv run pytest -m "not slow"                     # skip tests that spawn real subprocesses/servers
make lint                                       # ruff check + ruff format --check
make format                                     # ruff format + ruff check --fix
make check                                      # lint + test (~20 s: the pty scenarios in parallel) — once before done
make build                                      # pyinstaller (metro.spec) → dist/metro, one file per OS/arch — only when asked for a binary; metro itself runs from the sources via uv
make install [PREFIX=~/.local]                  # build + install -m755 into $(PREFIX)/bin (sudo … PREFIX=/usr/local)
make run P="prompt" | make repl | make doctor | make telegram
```

`metro doctor` is a live probe of the configured provider (SSE shapes, thinking, caching, limits,
error shapes, the pruned wire). Run it after any SDK, provider-endpoint or wire-format change; its
findings are what the `[providers.*]` flags in `config.py` are based on.

Tests need no keys or network: `tests/conftest.py` (autouse) points `METRO_DIR` — the sessions and
the whole user-level setup — at a tmp dir, `CLAUDE_CONFIG_DIR` (Claude Code's session registry,
the one thing metro still reads under `~/.claude`) at another, and strips the key env vars.

## Test harness (`tests/conftest.py`)

- `FakeProvider(script)` — scripted provider, each `stream()` call consumes one step:
  `Say(text)`, `Call(name, input, text=…)`, `Calls(...)`, `Stop(reason, tool=…)`, `Fail(err)`,
  `FailAfter(text, err, think=…)` (fails after the deltas); `Say`/`Call`/`Calls` take `think="…"`
  (streamed as `ThinkingDelta` before the text). Every request lands in `.requests`.
- `make_loop(provider, tmp_path, tools=…, permissions=…)` builds a loop on a tmp session;
  `collect(loop, prompt)` runs a turn and auto-answers permission asks (`answer=False` denies).
- `build_runtime(Config(), tmp_path, provider=fake)` wires the *real* runtime around a fake
  provider (used by the REPL tests via `ScriptedRepl`, which overrides `_prompt()` and writes
  to `io.StringIO()`); a test that must drive `Repl` internals goes through `ReplDriver`
  (`driver(repl)` in conftest: start_turn, cancel, wait_idle, submit_during_turn, enqueue, run_input,
  answer, rebuild) — the one place that knows their names. `FakeTool` (`is_read_only`, `delay`, `block`, `error`), `AllowAll`,
  `retryable()`.
- `fast_sleep` fixture makes `asyncio.sleep` instant and records the requested delays —
  `retry_call` resolves `sleep` per call for exactly this reason; never bind it as a default arg.
- `fresh_rich_styles` (autouse) clears rich's style caches (`Style.parse`, `Style._add`,
  `text.rich_theme`) around every test: rich memoises a style's ANSI codes at its first render
  and shares `Style` objects by value, so one test's colour system would fix the next test's.
  The pty fixture runs its child with `COLORTERM=truecolor`: the theme's hexes come out whole.
- Provider wire tests replay recorded SSE through `httpx2.MockTransport`; MCP tests spawn
  `tests/fixtures/echo_mcp_server.py`.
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
  handling; `status.py` the toolbar fragments and the Telegram status text.
- **`types.py` is the only shared vocabulary.** Loop, session, compaction and UI never import
  `anthropic`; the wire format lives in `provider/` alone (`block_to_dict` / `block_from_dict`,
  `RawBlock` carries unknown blocks through untouched). A second adapter is planned — keep it
  that way.
- **metro's home is `~/.metro`** (`config.metro_dir`, `METRO_DIR`), in Claude Code's layout: the
  sessions and logs, and the user-level setup — `CLAUDE.md`, `settings.json` (the `hooks` tables,
  `enabledPlugins`, `env` as the API key's last resort), `mcp.json`, `skills/`, `plugins/`,
  `projects/<slug>/memory/`, `telegram_chat_id`. Nothing under `~/.claude` is read for setup but
  its `sessions/<pid>.json` registry (`telegram_mcp.session_identity`). In a project
  `config.project_dirs` is `[<cwd>/.metro, <cwd>/.claude]`: a later source wins a skills clash,
  hooks concatenate in that order, `CLAUDE.md` candidates per ancestor are the plain file, then
  each dir's. metro's own `config.toml` and its `themes/` live in `~/.metro/` too (2026-12-03; the
  XDG directory was the one thing metro kept elsewhere).
- **`app.py` is the wiring** every frontend goes through: config → provider → skills →
  instructions/memory → *frozen* system prompt → tools → `PermissionPolicy` (with
  `AutoModeClassifier` attached as `.auto`) → `MCPManager` → `Compactor` → `AgentLoop` →
  `Runtime`. `resume_runtime` reuses the frozen prompt, repairs the transcript tail and seeds the
  read-before-write guard from the transcript (`tools.files.seed_read_files`). Every way a runtime
  ends is `Runtime.aclose(reason=…)` — the `session_end` record, the SessionEnd hooks, then the
  closes; never a by-hand record or a second close (it is idempotent); a project's executable
  config (`.mcp.json` servers, settings hooks) loads only where `config.cwd_trusted(cwd)` is true —
  or `build_runtime(trusted=True)`: the Telegram front-end's `allowed_dirs` are trusted (`_default_factory`).
  A frontend built around an existing loop gets its activity through `AgentLoop.on_activity`.
  Permission asks reach the frontend as `PermissionRequest.future`; each frontend resolves it its
  own way (terminal `y/n/a`, Telegram buttons, one-shot = deny without a TTY).
- **The loop owns transcript validity.** `assert_pairing` runs before every API call; every
  `tool_use` gets exactly one `tool_result` in the immediately following user message — success,
  error, denial or Ctrl-C (`_close_open_tool_uses` in `finally`); a partial assistant message is
  never appended; a `max_tokens` tool call is answered with errors and never executed. No turn cap
  by default (`max_turns=None`; `--max-turns` opts in). Tool step: permissions decided first in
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
  "pruned wire" row is the check that the endpoint takes the shape.
- **metro owns retries** (`max_retries=0` on the SDK client): `ProviderError.retryable` +
  `backoff_delay`, up to 6 attempts, `RetryScheduled` is a UI event. `wrap_stream_error` turns a
  failure *after* visible deltas into non-retryable `StreamInterrupted` — text already on screen
  is never duplicated. Visible is text only (2026-12-05): thinking is buffered and a call's input is
  not drawn until it is whole, so a failure after thinking alone is retried — the Printer drops the
  failed attempt's thought on `RetryScheduled` — and a turn stalled by the machine's sleep no longer
  ends with nothing on screen.
- **Permissions are pure rules** (`permissions.py`): deny rules > allow rules > session grants
  > MCP trust > class default (`is_read_only` → allow, else ask). The trust table is the specs'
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
  a dim `auto-check: …` line); static rules always win. Write roots (`app.project_roots`: cwd,
  the memory dir, `/tmp`, `[tools] write_roots`, metro's config entries under its home
  (`config.METRO_CONFIG`) and its checkout) confine the write tools; `allow_paths`
  (`config.default_permissions`: the memory dir, those entries, the checkout's `OWN_SOURCE` —
  `src/`, `tests/`, `notes/`, `docker/` (the Telegram daemon's source, 2026-12-04), `METRO.md`, the
  build files — and `allow_bash`'s `docker compose` for the daemon's rebuild, a grant the user made,
  with docker's read-only queries `ps` / `logs` / `images` / `inspect` beside it, 2026-12-05),
  `/tmp/*`) lets a write through without the ask — a static allow the classifier never sees; a
  pattern's literal prefix is resolved (`/tmp/*` is `/private/tmp/*` on macOS). Bash has no path
  rules, so a deletion under `~/.metro` still asks. The loop takes a `PermissionPolicy` as it is
  (`decide_async`, `.auto`); the classifier's spend rides the turn's `extra_usage`.
- **Cache-prefix stability is a design constraint.** The system prompt is composed once per
  session (no timestamps) and tools are sorted by name everywhere (`ToolRegistry.specs`,
  `to_sdk_tools`) because tools render before the system prompt. Don't introduce per-request
  variation into anything that precedes the message list — and none between prompts inside it
  (the wire view changes where a prompt starts only).
- **Sessions** are append-only JSONL under `$METRO_DIR/sessions/`: records `session_start`,
  `turn_start`, `message`, `tool_result`, `turn_end`, `turn_error` (every `LoopError`: the audit
  log says why a turn ended), `hook_error`, `compaction`, `checkpoint`/`restore`, `session_resume`,
  `session_end`. `replay()` rebuilds the message list (compaction and restore records applied);
  the transcript is the audit log (`metro sessions <id> --dump`). A result block records
  `duration_ms`, `truncated`, `summary` and `diff` with the message — the frontends' rows, never
  on the wire. Records are additive: a new `type` is fine, an existing record's shape never
  changes. A new session's file is created by its first record (`SessionStore.create` keeps the
  header in memory): one that ran no turn and saved no context is never saved.
- **Compaction** (`compact.py`) is client-side: `loop.context_used` is the last response's
  usage, trigger at `context_limit × compact_at`, split at the k-th-from-last *real* user turn so
  a tool_use/tool_result pair is never cut; the fast model's `<summary>` becomes the first user
  message and is billed on the fast model. The summary streams (`provider.complete(on_text=…)`,
  the same request at `utility_effort`): `CompactionProgress` carries its chars against
  `expected_summary_chars` — a power law measured on the real compactions, never a fixed ratio —
  and the row reads `… compacting 37% · 12s` (`StatusModel.progress`: never back, 99 until done).
- **MCP** (`mcp_client.py`): `mcp` is imported lazily; the servers are owned by **one task**
  (`MCPManager._owned`): an anyio cancel scope must be exited by the task that entered it, while
  connect and close are requested from different tasks — never `gather()` the handshakes or close
  the exit stack from another task. Tools become `mcp__<server>__<tool>` with `$ref`-stripped
  schemas; server stderr → `~/.metro/logs/mcp-<name>.log`. Server specs: metro's
  `[mcp.servers.*]` wins by name over `~/.metro/mcp.json` and `<cwd>/.mcp.json` — the project file
  only in a trusted directory (`config.cwd_trusted`; `/trust` writes the marker
  `projects/<slug>/trusted` under `~/.metro`, outside `allow_paths`; untrusted: read, skipped, a
  note at start). **`/mcp reload`** (`Runtime.reload_mcp`): the specs re-read from the files as they
  are now — every server reconnected with its new spec (the stack is one anyio scope: a single
  server cannot be closed alone; unchanged ones reconnect silently), the old `mcp__*` wrappers
  discarded, the tools re-registered, the trust re-seeded; what changed is said by name. Between
  prompts only (a turn holds the old wrappers). **A dead transport is marked, not fatal** (2026-12-05):
  `call` sets `dead` on `CONNECTION_CLOSED` — the SDK's client has no reconnect; a daemon restart
  *under a call in flight* (the inbox's 40 s poll, its normal idle state) makes every later call answer
  `Connection closed` in 0 ms — and `connect_all()` drops the dead stack first (the close in the owner
  task under `DEAD_CLOSE_S`; the owner is never abandoned, a hung close goes on in its own task) and
  reconnects; `aclose()` on a dead manager is bounded the same way; the REPL's `TelegramInbox` calls
  `connect_all()` when its manager is dead. Two transports: stdio (`command`, `args`, `env`, `cwd`) and streamable-HTTP
  (`type: "http"`, `url`, `headers` — a URL without a `type` is one too; Claude Code's shape), the
  same `Client` over the SDK's `streamable_http_client`, the headers on its httpx client,
  `terminate_on_close`; any other `type` is a note and skipped. `metro doctor` connects every
  server and lists its tools — the live probe of both transports.
- **Hooks** (`hooks.py`) are Claude Code's format, from metro's own settings files
  (`~/.metro/settings.json`, then `<cwd>/.metro/settings.json`, `<cwd>/.claude/settings.json`,
  `.metro/settings.local.json`, `.claude/settings.local.json`; `Hooks.load`, concatenated per
  event — the project's files only in a trusted directory; malformed entries → `problems`, said at
  startup). `Hooks.run(event, data, tool_name=)` fires the matching commands (`matcher`, `async`)
  with Claude Code's JSON + newline on stdin, bounded by `timeout`, in the hook's own process
  group, and returns a `HookOutcome`: all hooks run, the **first** block (exit 2) is kept,
  exits 0 give `context` and a JSON decision (`_decide`: PreToolUse's
  `hookSpecificOutput.permissionDecision` — `ask` reads as deny, metro cannot ask after its rules
  — and Stop/SubagentStop's top-level `decision: block`), the rest are `errors` → `HookNotice`
  events. The loop's moments: UserPromptSubmit at the top of `run_turn` (a block → `LoopError`,
  nothing appended; context → `HOOK_CONTEXT_NOTE` under the prompt), PreToolUse after the
  permission decisions — one run per call, in parallel, the answers in model order (a denial is
  an error output with permission `"hook"` in the record, so the pairing holds), PostToolUse in
  `one(i)` (a block appended as `[PostToolUse hook]`), PermissionRequest + Notification before a
  `PermissionRequest` is yielded, Stop after `_steps` ended with END_TURN (`block` →
  `STOP_HOOK_NOTE` as the next user message, `STOP_HOOK_CONTINUATIONS` = 5 per turn), PreCompact
  in `_compact`; the Agent tool fires SubagentStop with the parent's hooks (sub-loops have
  `hooks=None`); the frontends call `rt.session_start()` (stdout → `loop.hook_context`, the first
  turn only) and `rt.session_end()`. `--no-hooks` → `Runtime.hooks is None`.
- **Sub-agents** (`tools/agent.py`): the `Agent` tool spawns a fresh `AgentLoop` (session prompt +
  `SUBAGENT_PROMPT`, read-only tools only, `NullSession`, the parent's provider/prices/policy,
  `max_turns` = the model's ask clamped to `1..max_turns_cap`, the cap `Config.max_agent_turns`
  — `--max-agent-turns`, default 60); the tool is `is_read_only`, so it runs beside its siblings,
  capped by `Config.max_agents` (4). A sub-agent cannot ask (an `Ask` is answered `False`); at its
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
- **Prompts** (`prompts.py`): the environment block says which search the shell has; the Harness
  sends a plain search to the `Grep` tool over shell `rg` (read-only: no permission decision, runs
  beside its siblings) and says a pipeline is the shell's — 96 % of the 2,000 shell searches were
  pipelines or filters the tool cannot express (2026-12-05; the rule had addressed the other 76);
  a **range is `Read`'s** (`offset`, `limit` — 50 % of all file reads were `sed -n`/`head` through the
  shell, and its line numbers are the next edit's anchors), **a match is not a read** (before the
  first `Update` to a file, `Read` the range — 66 refusals for a file never read, 62 of them
  answered by a token re-read of at most 12 lines), **a check is a step** (lint and the narrow test
  in one command, when a group of edits is in — checks were flat at 12–19 % of the steps of every
  day under the old wording); the tools carry their own facts: `Read`'s description says what a
  range is, `Grep` takes `context`, a failed anchor's error shows whole lines (they were cut at 100
  characters and 35 of 70 were re-read anyway). The own-source block says a throwaway script is a
  file under `notes/scratch/` (heredocs were flat at 45–56 a day against the memory rule). The
  Working rules turn a mental trace past a few dozen lines into an experiment (2026-12-03:
  thinking was 64 % of all output tokens) — keep both, and the third with them: a long turn says
  where it stands, one line between calls when evidence changes the plan (2026-12-05: a 24-minute
  turn showed ten lines and the reader asked for `status`). The architecture map is a script,
  `notes/archmap.py` (inventory, fan-in/out, cycles, hotspots, co-change), kept by the orchestrator;
  sub-agents get one finite question each with a step budget (`~/.metro/skills/architecture-review`). The tools are `Read`, `Write`, `Update`, `list_dir`,
  `glob`, `Grep`, `Bash`, `Skill`, `Agent` (Claude Code's casing, so its hook matchers apply; the
  permission lists use the same names). Bash and `rg` are subprocesses (own process group,
  cancellable); file tools do their I/O through `asyncio.to_thread` so the status line never
  stalls. `Write`/`Update` answer with a summary line (`Created …` / `Updated path (+N -M)`) and
  the hunks' line ranges — the model wrote the text; the hunks (`_changed`, cut at
  `MAX_DIFF_LINES`) ride `ToolOutput.summary`/`.diff` to the frontends and the record, never the
  wire. `Update` takes one pair or `edits: [{old_string, new_string}, …]` — every change to a file
  in one call, all anchors located first so one miss writes nothing; a failed anchor's error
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
  off the theme, or the renderer is its own oracle (`test_transcript._style_of`).** The model's
  markdown: inline code is `code` (blue in Monokai, a function or a variable named in prose), a
  tool named in prose (`` `Bash` ``, `` `get_issue` ``: `text.model_markdown` with the registry's
  names, a `Markdown` subclass with the inline tag `tool`) is `markdown.tool` — the tool colour,
  bold, as the call line; a diff's code is tokenised in its file's language (`text.highlight_diff`,
  Pygments' lexer for the call's path, the code theme's colours on the row's ground — the viewer
  and the window; the printed REPL's box stays plain).
- **Config** (`config.py`): defaults → `~/.metro/config.toml` → `--config FILE` → CLI
  flags; `${VAR}` expanded from the environment, so no keys live in files. Provider key
  resolution: `key_env` → `key_file` → `ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY` →
  `~/.metro/settings.json`'s `env`. Default provider `zai` = GLM via Z.ai's Anthropic-compatible
  endpoint (bearer auth, `thinking={"type": "adaptive", …}` — without it reasoning leaks into the
  text channel; `cache_control=False` — accepted but never reports cache reads). `[status]` is the
  toolbar `StatusTheme`; `[markdown] code_theme` drives rich code blocks. `[providers.<name>]
  effort` (`EFFORT_LEVELS`, default `medium` — thinking was 64 % of output tokens at `high`) is
  sent as `output_config.effort` per streamed request, read per request so the REPL can change it
  live (Ctrl-T), while `complete()` (classifier, compaction summaries) is pinned to
  `utility_effort=low`. `keep_thinking_turns` / `keep_results_turns` are the wire view's (above);
  `compact_at` / `keep_turns` the compactor's. The classifier's model is `auto_mode_model` —
  top-level (also `--auto-mode-model`), then the provider's, then its `fast_model`, then the main
  model (`Config.active_provider` resolves it; `/model` and `/permissions` show it).
- **Telegram is MCP end to end — one dockerised daemon for every client.** `docker/telegram/`
  (`server.py`, `Dockerfile`, `compose.yaml`): the SDK's `MCPServer` over streamable HTTP on
  `127.0.0.1:8765`, its tools over a `Daemon` (`TelegramState` subclass, `telegram_mcp.py` — the
  tool bodies are the state's methods, so the stdio server `metro mcp telegram` shares them), and
  **the one long-poller** in the lifespan (`getUpdates`; Telegram answers a second with 409 — the
  old bridge ran beside it for an hour). Routing by reply-to (`sent: {message_id → session}`), else
  the chat's default session (`/sessions`, an inline keyboard; a tap sets it), a button tap to the
  session whose ask posted that message (`sent` again — the button data is the caller's
  `<decision>:<call id>`, never a session: 2026-12-04); a whitelist of Telegram *users*
  (`whitelist.json` on the volume;
  `/allow`, `/revoke` the admin's); the first line of every message is the instance's name
  (`config.session_label`, plain text — `split_parts` bolds it). **Every tool takes Markdown** and
  `markdown_to_html` is the one conversion (`parse_mode` is HTML; a `<tag>` typed into a text shows
  literally; `Daemon.say` for the daemon's own words, `code_span` for a preview with backticks —
  2026-12-04: the tools split markdown/HTML between them and `<b>` reached the chat literally).
  Secrets: `~/.metro/mcp/telegram.env`
  (`load_env_file`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_HTTP_PROXY`, `ALLOWED_TELEGRAM_USER_IDS`),
  mounted read-only; **the URL carries the token, so no log may quote it** (`TelegramError` names
  the method and the error type only; `redact`; httpx2 at WARNING; a 409 is said, not hidden).
  Clients: metro (`[telegram] url` / `TELEGRAM_MCP_URL` → `MCPBus(url=…)`; `run_telegram` then starts
  no poller and needs no token) and Claude Code (the same http URL). Without a url, the private
  stdio child is the server and `metro telegram` polls through it. What the daemon does around the
  tools (claude-tg's lessons, 2026-12-03): a taken message gets a 🫡 reaction (`Daemon.react`, on
  the poll that takes it); a busy session — its front-end's `pulse` during a turn, `poll_telegram`
  with `busy`, which takes only the session's own taps (an ask waits on them, 2026-12-04) and none
  of its messages — gets `typing` in its chat every 4 s (its own `_typer` task:
  the poller sits in a 25 s long poll) and outlives the TTL; a message nobody takes is answered, not
  lost (`Router.orphaned`: its session left the TTL; `expired`: unclaimed for 120 s — a sweep
  between polls); `/model /permissions /agents /mcp /hooks /doctor /export /queue` and a bare
  `/effort /theme /keys` are refused before routing (`_refuse`: they open a TTY-only picker — with
  an argument they set directly and pass). `/help` is the daemon's (`help_text`, and `setMyCommands`
  at its start — both from the one `BOT_COMMANDS` table, the instance's commands listed too: nothing
  set the menu before, an older bridge's stayed, 2026-12-04; then the lists left in the narrower scopes
  dropped — `all_private_chats` is what a private chat reads, 2026-12-05 — and the per-chat lists,
  `scope: chat` + each known `chat_id`: the narrowest, where the old bridge's actually was; a newly
  remembered chat's at once, `Daemon.note_user`). `/oneshot <q>` is the front-end's: `loop.ask`, on
  `turn_task` so `/stop` cancels it, nothing kept. A bare `/mode` is an inline keyboard over the four
  modes (`auto / ask / yolo / read-only`; the tap a `mode:<name>` callback, `_set_mode` applies it
  mid-turn too). Every way a chat leaves a runtime is
  `aclose(reason=…)` (`/new`, `/cd`, `/resume`, shutdown — the cancelled turns awaited first), the
  front-end's `pulse` sleeps through `_real_sleep` (bound before a test's `fast_sleep` can make it
  a hot loop), and `⟳ retry` / `⚠ hook` notices go to the chat as messages. **The inline keyboard is
  a list of rows** (`[[button, button]]` — the `[label, data]` pairs are one row's columns; a flat
  list is Telegram's 400, and the live daemon's `ask_permission` had never worked until 2026-12-03,
  every fake having accepted the flat shape), a decided ask's edit passes `clear_keyboard` (its
  buttons go with the `→ ALLOW`), and the chat is `chats.json` on the volume (a restart kept
  nothing before: every send said "message it once"). **A taken record is acknowledged by the next
  poll** (`Router.take(session, client)`: the inbox sends a client id of its own, one per process;
  what it took is `pending` until the same client asks again — it is alive and ran it — and a *new*
  client for the session, the successor of a restart, is handed the pending first; a session gone past
  the TTL gets its pending back on the queue, unrouted). Until 2026-12-05 a record was off the queue
  the moment it was handed out: "Why not max effort?" was taken 16 s before a restart and lost with
  the process. A client that names no id (one from before) takes and is done, as it was. The daemon
  logs every update it sees and
  every drop with its reason (`INFO`) — the old bridge dropped an evening of messages silently.
  The front-end's `_worker` re-raises a cancel meant for *it* (`cancelling()`): swallowing that one
  left a zombie the shutdown's `gather` waited on forever; `run()`'s shutdown is shielded in a task
  of its own. **The test harness** (`tests/test_telegram_ui.py`) stops every started harness on
  teardown (an autouse async fixture, `_LIVE`): a failed assert before `h.stop()` left the
  frontend polling and pytest-asyncio's loop close hung the worker with no failure text.
  `run_telegram` finds the daemon in `mcp.json` (an `http` server named telegram) when neither
  `[telegram] url` nor the env var names it — it started a stdio poller beside the daemon otherwise,
  and the two fought over every update with 409s. A receiver polls with an empty session until
  its first message gives it a runtime (claims the unclaimed, registers nothing), and **a default
  whose session is not live holds nothing** (`Router(live=…)`): its chat's messages go unclaimed
  for a fresh receiver — a stale `probe` default answered every message "No metro instance took…"
  for an evening.
  **The REPL receives too** (`TelegramInbox`, 2026-12-03 — no separate receiver needed): with a
  daemon configured (`telegram_daemon_url`: `[telegram] url`, the env var, or `mcp.json`'s `http`
  server) and no `--no-telegram`, `Repl.run` starts an inbox over the REPL's own MCP client
  (`rt.mcp`) — `poll_telegram(session, 40)` while the prompt is idle, the `busy` heartbeat while a
  turn runs (its messages stay queued: the turn is not reading; a tap on the turn's own ask comes
  back with it and resolves the ask — before 2026-12-04 a Telegram turn's ask waited forever). The
  heartbeat is a **long poll** (2026-12-05): the daemon's `wait_callbacks` holds it up to
  `poll_seconds` (a pulse, 30) for a tap — before, it answered at once and the inbox slept a pulse
  between heartbeats, so a tap waited up to 30 s — and the inbox races it against `kick`, called
  from the turn task's done callback (`Repl._turn_over`: by then `busy` is false): the loop polls as
  idle at once, the call in flight hands its taps over when it returns (`_deliver_later`). After
  an empty idle poll the inbox waits for a kick, **never past one pulse**: unbounded — and `kick` had
  no caller — it parked for the rest of the process, no heartbeat went out, the daemon forgot the
  session after its TTL and swept its tap: "No metro instance took a button press" (2026-12-05; the
  12-04 routing fix held, nothing was polling). **A Telegram-originated turn's answer goes back to the
  chat** (`Repl._answer_to_chat`: the text the model showed during the turn, then `✗ …` on an error or
  a cancel, as the Telegram front-end delivers it; until 2026-12-05 the asks went back and the answer
  did not — "status was called from tg"). `turn_origin` lasts the turn it names: reset at `_turn`'s
  end, and in the prompt loop after a Telegram `/command` that ran no turn (it stayed `telegram`
  after one, and the next *typed* turn's ask went to the chat alone). A record ends the idle prompt with
  `_InputSignal` (`app.exit`, or `_telegram_pending` between prompts) and runs as the next turn
  with a `↘ from telegram` row and `turn_origin = "telegram"`; a callback resolves the pending ask.
  **Asks follow "report to tg"**: with the inbox on, *every* permission ask is posted to the chat
  (Allow / Deny / Always; `_post_telegram_ask`) — a typed turn's too, the user may be away — **and
  every ask is the terminal's question too, a Telegram-origin turn's included** (the user, 2026-12-05:
  "duplicate permission requests to repl, even when sent to tg, user may answer in repl" — until then
  such a turn had no terminal question); whichever resolves the future first wins, a tap's answer is a
  kept row in the terminal (`→ Write: allow via Telegram`, 2026-12-05 — the ask row vanished with no
  word and the user pressed three times), a terminal answer edits the chat's message to the decision,
  `_close_telegram_ask` clearing its buttons.
- **REPL** (`repl.py`, `layout.py`): one live prompt_toolkit prompt with `patch_stdout(raw=True)`;
  the bottom toolbar *is* the status line (`StatusModel`: turn progress, the context %, the cost,
  the mode, the effort — Ctrl-T's slider or `/effort [level]`), and the prompt block's first row
  is what the turn is doing plus `↓ in · ↑ out`, the *current step's* uncached input and output
  (`StatusModel.step_counts`; Z.ai reports zeros at `message_start`, so a stand-in holds until
  `message_done`, seeded by `resume_from` from `loop.last_cached_input`). Thinking is buffered in
  `Printer` and never shown in the block — no tail line: the block shows completed text only
  (2026-12-03, the user's call); the thought is Ctrl-O's — and the prompt `message` is a callable
  (the turn's row, the bold permission question while `Repl.pending`); layout rows, never printed.
  On exit under `metro` the window's rows go into the terminal's scrollback (`Printer.to_scrollback`:
  `print_formatted_text` over the app's style with the theme's ground as a base rule, raw through
  `patch_stdout`, after a hard clear — the block's frame must not stay as a duplicate), then the
  `resume:` line.
  Dispatched inputs are echoed by `Repl._echo` as `> ` lines; a `! command`'s prompt shows as the
  typed `> ! command` — never the model's `SHELL_NOTE` wording (`commands.shell_echo`,
  `render_transcript_lines`); a prompt injected mid-turn as the typed words alone
  (`commands.injected_echo`: `INJECTED_NOTE` is the API call's) — one with a newline in it as rows,
  `> ` then the indented lines, for the pending echo and a kept `/btw` row too (`transcript._typed_prompt`:
  a row holding a newline is a control character to prompt_toolkit, drawn `^J`, 2026-12-05). A row metro keeps under `scroll = metro` (`Printer.lines`,
  `(text, dim, at)`) stands where it happened when a turn was running — a `[denied]`, a hook
  notice, a `!` run's output, before the message that followed it (`at = len(loop.messages)` at
  the time, `-1` when idle: a head or tail note, as before). No ANSI cursor save/restore of our
  own. Ctrl-C cancels a running turn, clears a non-empty buffer, and on an empty prompt arms the
  quit guard (`_quit`: the first press says "press it again to quit", the second within
  `_QUIT_AGAIN_S` quits, any edit disarms — a Ctrl-C that cleared the line does not arm it). Esc
  never denies a permission ask (vim's key); y/n/a answer; Shift+Tab cycles the permission mode
  (`auto → ask → yolo`; the fourth, `read-only`, is `-p` and the Telegram `/mode read-only`: only
  read-only tools run, the rest is denied without an ask — never on the cycle, one key-press must not
  land on it).
  The run opens with `Printer.clear_screen()` — a *soft* clear into the scrollback
  (`[repl] clear_screen`, `--no-clear`); never the alternate screen: the conversation must land in
  the terminal's scrollback. The last line of a run names the way back (`metro --resume [id]`,
  `metro sessions`; `--sessions [all]` lists and exits before the config is read; the parser is
  `allow_abbrev=False`). `--resume` draws the loaded transcript as the live REPL did
  (`Printer.replay`, `Repl._replay` / `_drawn`) — a no-op under `scroll = metro`.
  **`scroll = metro`** (`[repl] scroll`, `--scroll`; the default): the conversation is a window over
  the message list, not the terminal's scrollback — `Printer(silent=True)`,
  `layout.BottomPromptSession(conversation=…, conversation_cursor=…)` over `ConversationControl`,
  the rows from `Repl._conversation` (per message through `render_transcript_lines([m],
  thinking=False)`, finished messages' lines kept across rebuilds, the startup notes as head notes
  above). **Whole answers only** (the user, 2026-12-03: "streamed process … duplicate, before being
  erased"): the live message renders with `live=""` — nothing of a streaming answer is in the window
  until its message is done, then it lands once; the memo key has no live length in it, so no
  per-delta rebuild. The block's row says what the turn is doing meanwhile; Ctrl-O keeps the live
  text. **The window opens at its end, once**: `_follow_conversation` (on `G`, on resume, when a
  scroll reaches the end) presets the window's `vertical_scroll` once — in *rows*, the last render's
  `line_count` — and never per frame: a preset on every invalidation fought the cursor rule as the
  wrapped heights settled, and the window crept while idle and `G` never landed (the user, 2026-12-04).
  The window is gated on the height being known like
  the block (`layout`: the painted ground until then) — the pty resume scenario keeps every whole
  frame (`_Pty.record`, a frame = 30 ms of silence) and none may show the head without the end.
  **The recap** (`recap.py`, the user: "add recap to the end of each turn — with summary what's been
  done", 2026-12-03): the ledger of what the turn's tool calls *did*, a dim `  ↳ ` line a kind under
  the usage line — `files: a.py (+3 -1)` (the names up to three, then `files: 5 files`: a list of
  ten paths is no recap, the user, 2026-12-04), `checks: ✓ make check`, `bash: docker ×2`,
  `mcp: telegram 2`, `agents: 1`, `errors: 1` — from the transcript's `ToolUseBlock`s and their
  results' summaries (the path from the input, or the summary's when the input's is empty); a
  prose-only turn has none. `turn_recaps` keys it like `turn_usage_lines` (the turn's last assistant
  message), so the window and `replay` draw the two together; under `terminal` `_turn` prints it at
  the end; Telegram's closing status edit carries it. **A cancelled turn never auto-restarts**: Ctrl-C
  is a stop, not a continuation (`turn_cancelled`, set in `_cancel` — the task's `CancelledError`
  never reaches `_turn`'s loop — and on a cancelled `TurnFinished`); the fingerprint baseline moves
  on, so the next turn that ends on its own restarts if the tree moved again.
  Traps: a Window with line wrapping scrolls only to its cursor — `conversation_cursor`
  drives it (the last line while following, `_convo_first` after a scroll up — re-anchored to the
  top row's text on every rebuild while scrolled (`_keep_top`): rows landing *above* the viewport
  (a usage line, a `[denied]`) moved the transcript under the reader); mouse reporting is
  asked for only in this mode; **Enter must not move the screen** (`Printer.home()` before each
  prompt, the done-state redraw skipped, the renderer's last screen kept across its reset); a
  restart's successor hard-clears; the resumed/restarted line comes after the transcript under `metro`
  (the last row before the block, where the eye lands; as a head note it scrolled away above it). A
  note kept while idle is filed at the message count like a mid-turn one (`Printer.at` — `-1` made it
  a tail note under every later turn: a post-turn compaction's stats three turns later still at the
  bottom), so that line, a `⚙ compacted` or a `!` output sits at the end until the first prompt
  follows it and then stays where it happened. The pty suite runs under the default: every scenario's child is
  `scroll = metro` and reads the window's rows (`_Pty(scroll=…)`, the four scenarios *about* the
  terminal's scrollback — fresh page, resume, restart, the wheel contrast — say `terminal`); the
  scripted unit tests read `_conversation_lines()` the same way. The window is the viewer's
  rendering: a step's calls together, then its results (no interleaved call/result, no `●`
  recolour — the error is its `✗` row), results unindented, a list that shrinks gives its rows back
  to the window (under `terminal` they stayed blank). **Ctrl-O** shows `transcript.show_transcript` on the
  alternate screen (vim normal-mode keys, the wheel `mouse.WHEEL_ROWS` a notch, a notch down at
  the end closes; rows from `Repl._viewer_lines` — cached per message in `_viewer_done`, warmed
  newest first in `_warm_viewer`, the last `VIEWER_TAIL` while closed; `_markdown_lines` merges
  same-style fragments; the live thinking it adds is `Printer.uncommitted_thinking`, never
  `thinking_all`). **Vim keys by default** (`editing_mode`, `/keys vi|emacs`): no binding may start
  with Escape under vim (prompt_toolkit holds a key back while it could prefix a longer binding);
  both timers are Vim's and low (`layout.KEY_FLUSH_TIMEOUT`, `KEY_PREFIX_TIMEOUT`); the lower rule
  carries `-- INSERT --` (`Repl._showmode`), the footer the permission mode. Sub-agents in flight
  get a row under the footer and a menu over the input block (Ctrl-A, `/agents`, ↓ on an empty
  prompt while something is in flight: `j`/`k`, `p` pause, `x` cancel, Enter the history). The
  `/btw` answer is the third float over the block (`widgets.answer_box`, a `menu_box` frame: the
  markdown rows, at most `ANSWER_ROWS` 12, `…` where cut, `⏹ btw` when Ctrl-C cut it; both
  `/btw` paths — idle and beside a turn — buffer the answer and end in `Repl._show_btw`, so a
  side answer never moves the conversation window; Esc / Enter / `q` close, `j`/`k`/PgUp/PgDn
  scroll, `Popups.btw` is one popup at a time like the slider's).
  Inputs during a turn: a prompt or skill *joins* the turn (`_inject` → `AgentLoop.inject`,
  appended to the results message); a slash command queues and `_drain` runs it in order —
  `_run_input(drain=…)` is the single dispatcher; `_enqueue` is silent (the toolbar's `N queued`).
  Typing `/` completes (`completion.py`: `SlashCompleter` over commands, skills and the values
  some take; the list is `COMPLETION_ROWS` painted rows of the input block — the block grows by
  its height, prompt_toolkit's own menu is dropped, `reserve_space_for_menu=0`; Tab/arrows replace
  the word, ↑ past the first item restores the typed text, Esc cancels or leaves insert mode).
  `/restart` replaces the process by `metro --resume <id>` (`restart_argv`) between prompts only,
  the runtime closed as an exit closes it, the sources import-checked first (`startable`),
  `os.execve` with `RESTART_ENV`; the successor clears nothing, prints no banner, carries a draft
  over (`RESTART_DRAFT_ENV`) and the live effort (`RESTART_EFFORT_ENV`, when it differs from the
  provider's default — Ctrl-T and `/effort` are per session no more; the user, 2026-12-05). The same
  happens by itself (`[repl] auto_restart`) at the end of a
  turn that changed the package's `.py` files (`source_fingerprint`, `_restart_if_due`) — *during
  that turn*: the end against the turn's start (`_turn_sources`, set in `_turn`), never the last look:
  two REPLs share one tree, and against the last look the other's edits restarted this one on every
  turn it ended, writes or not (a read-only turn restarted after the parallel session's commit,
  2026-12-04). A **cancelled** turn never auto-restarts (`turn_cancelled`, set in `_cancel` — the
  task's `CancelledError` never reaches `_turn`'s loop — and on a cancelled `TurnFinished`; the user:
  "metro is restarted on ctrl-c"): a stop is not a continuation; if it wrote the sources, the next
  turn that ends on its own brings them in (`_sources_dirty`) — and it is **said** (`_say_now`: a
  kept row, "the sources changed during the cancelled turn — /restart loads them now"), not silent:
  two hours of cancelled turns left a REPL on an old tree with nothing on screen (2026-12-04).
  **The recap sits on the turn's *answer*** — the assistant message without a tool use — so an
  open turn shows none (it was drawn under every call while the turn ran, the user: "recap is being
  shown after every tool invocation"); the names up to three files, then a count; a write whose
  summary names no file is no file. **The usage line follows the viewer's step**: a turn ending on a
  tool step (cancelled, `max_tokens`) has its results after its last assistant message, and the line
  goes under *them* (`turn_usage_lines` keys it to the results message) — keyed to the assistant, it
  landed between the `●`s and the `⎿`s of the step it closed (2026-12-05). A refused
  restart (the tree does not import) is a kept row under `metro` — a raw line was painted over, and
  a REPL went a day on an old tree without saying so. `/btw` is
  `AgentLoop.ask` — the session prompt plus `SIDE_QUESTION_PROMPT`, no tools, nothing recorded.
  `/help` is generated from `COMMANDS` in `commands.py`: add a command there — the name (with its
  `ARG_HINTS` entry), its `COMMAND_HELP` line and `Repl._cmd_<name>` in `_HANDLERS`; the
  import-time check and `test_help_lists_every_command` fail on a name missing from either. The
  one in-place rewrite of a printed row is `Printer._recolor`. `tests/fixtures/_pty.py` +
  `test_pty.py` run the real prompt_toolkit path in a pty — use them for anything `ScriptedRepl`
  cannot see.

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

## Conventions

- Ruff: line length 140, rules `E,F,I,B,UP,ASYNC,RUF`. Dataclasses (`slots=True` in
  `types.py`). Every module opens with a docstring stating its contract; inline comments give
  the *why* with its evidence ("doctor, 2026-11-29").
- `notes/00-learning-log.md` gets one entry per work session (`did / learned / broke / next`);
  design decisions go to the README's "Decisions log" table, progress to its "Phases" list.
  `notes/turn-stats.py` measures turn economy over `~/.metro/sessions` (steps, calls by tool,
  re-reads, edits per file, check time) — the numbers behind README "Product phase 2 → Turn
  economy", re-run after a cut lands; read-only, not linted by `make lint`.
- Secrets policy: keys only via `${VAR}` / key files; `~/.metro/config.toml` is
  user-local and never committed.
