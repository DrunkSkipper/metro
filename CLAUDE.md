# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

metro is a from-scratch LLM agent harness: a Claude-Code-style terminal coding agent (`metro`
one-shot / REPL) that can also be driven headlessly from Telegram. It has its own home, `~/.metro`
(`METRO_DIR`), in Claude Code's layout — the same file names and formats, metro's own copies — and
in a project it reads `<cwd>/.metro/` first and then Claude Code's `<cwd>/.claude/`, so **this file
is loaded by both tools** (`src/metro/instructions.py`; `@path` imports are inlined one level deep).
Keep it useful for both.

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
error shapes). Run it after any SDK or provider-endpoint change; its findings are what the
`[providers.*]` flags in `config.py` are based on.

Tests need no keys or network: `tests/conftest.py` (autouse) points `METRO_DIR` — the sessions and
the whole user-level setup — at a tmp dir, `CLAUDE_CONFIG_DIR` (Claude Code's session registry,
the one thing metro still reads under `~/.claude`) at another, and strips the key env vars.

## Test harness (`tests/conftest.py`)

- `FakeProvider(script)` — scripted provider, each `stream()` call consumes one step:
  `Say(text)`, `Call(name, input)`, `Calls(...)`, `Stop(reason, tool=…)`, `Fail(err)`,
  `FailAfter(text, err)` (fails after visible deltas); `Say`/`Call`/`Calls` take `think="…"`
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
  (`BottomPromptSession`, `ConversationControl`, `painted`, `SHOWMODE`) and nothing else; `commands.py` is the slash
  table (`COMMANDS`, `ARG_HINTS`, `COMMAND_HELP`, `help_text`) and the parsers (`parse_slash`,
  `parse_shell`, `shell_body`); `text.py` is pure text geometry (sanitising, widths, wrapping,
  the diff box rows, rich's markdown in the theme) with no terminal writes; `render.py` is the
  `Printer` alone; `mouse.py` is the wheel (`wheel`, `dispatch`) the viewer — and, under `scroll =
  metro`, the REPL's conversation window — reads before prompt_toolkit's mouse handling; otherwise
  the prompt never asks for mouse reporting and the wheel is the terminal's. `status.py` is the
  toolbar fragments and the Telegram
  status text (the old scratch-row `StatusBar` is gone: no frontend attached it).

- **`types.py` is the only shared vocabulary.** Loop, session, compaction and UI never import
  `anthropic`; the wire format lives in `provider/` alone (`block_to_dict` / `block_from_dict`,
  `RawBlock` carries unknown blocks through untouched). A second adapter is planned — keep it
  that way.
- **metro's home is `~/.metro`** (`config.metro_dir`, `METRO_DIR`), in Claude Code's layout: the
  sessions and logs, and the user-level setup — `CLAUDE.md`, `settings.json` (the `hooks` tables,
  `enabledPlugins`, and `env` as the API key's last resort), `mcp.json` (user-scope `mcpServers` +
  `projects/<cwd>.mcpServers`, the shape `.claude.json` has), `skills/`, `plugins/installed_plugins.json`
  + `plugins/cache/`, `projects/<slug>/memory/`, `telegram_chat_id`. Nothing under `~/.claude` is
  read for setup (the one exception: Claude Code's `sessions/<pid>.json` registry, which
  `telegram_mcp.session_identity` reads to stamp pushes from Claude Code sessions). In a project
  `config.project_dirs` is `[<cwd>/.metro, <cwd>/.claude]` — metro's own first, Claude Code's as the
  fallback a repo's skills/rules/settings keep working through: a later source wins a skills clash,
  hooks concatenate in that order, `CLAUDE.md` candidates per ancestor are the plain file, then
  each dir's. metro's own `config.toml` stays at `~/.config/metro/` (XDG).
- **`app.py` is the wiring** every frontend goes through: config → provider → skills →
  instructions/memory → *frozen* system prompt → tools → `PermissionPolicy` (with
  `AutoModeClassifier` attached as `.auto`) → `MCPManager` → `Compactor` → `AgentLoop` →
  `Runtime`. `resume_runtime` reuses the session's frozen prompt and repairs the transcript tail. Every way a
  runtime ends is `Runtime.aclose(reason=…)` — the `session_end` record, the SessionEnd hooks, then
  the closes; never a by-hand record or a second close (it is idempotent); a project's executable
  config (`.mcp.json` servers, settings hooks) loads only where `config.cwd_trusted(cwd)` is true.
  A frontend built around an existing loop gets the loop's activity through `AgentLoop.on_activity`
  (a property; the REPL and Telegram both set it).
  Permission asks reach the frontend as `PermissionRequest.future`; each frontend resolves it
  its own way (terminal `y/n/a`, Telegram buttons, one-shot = deny without a TTY).
- **Sub-agents** (`tools/agent.py`): the `Agent` tool spawns a fresh `AgentLoop` (session prompt +
  `SUBAGENT_PROMPT`, read-only tools only, `NullSession`, the parent's provider/prices/policy,
  `max_turns` = the model's ask clamped to `1..max_turns_cap`, the cap `Config.max_agent_turns`
  — `--max-agent-turns`, default `config.DEFAULT_MAX_TURNS` 60); the tool itself is `is_read_only`, so it runs beside its siblings, capped by
  `Config.max_agents` (4) through a semaphore; a sub-agent cannot ask (an `Ask` is answered
  `False`); its usage rides `ToolOutput.usage` into `st.extra_usage` — those requests never pass
  through the parent's `_stream`. `app.attach_agent` binds tool and loop after both exist. Every
  sub-agent in flight is a `SubAgent` in `AgentRegistry` (`Runtime.agents`, `on_change` → the
  frontend redraws): the sub-loop runs in a task of its *own* inside the call (the call's task is
  the parent's gather child — cancelling it would cancel the turn) with a `resume_gate`
  (`AgentLoop(resume_gate=…)`, awaited before each step): `pause` shuts the gate, `resume` opens
  it, `cancel` cancels that task and the call answers `[sub-agent cancelled by the user]` as an
  error result — unlike Ctrl-C, which the tool re-raises. `rec.loop.messages` is its history.
- **The loop owns transcript validity.** `assert_pairing` runs before every API call; every
  `tool_use` gets exactly one `tool_result` in the immediately following user message — success,
  error, denial or Ctrl-C (`_close_open_tool_uses` in `finally`); a partial assistant message is
  never appended; a `max_tokens` tool call is answered with errors and never executed. No turn
  cap by default (`max_turns=None`; `--max-turns` opts in) — Ctrl-C is the brake. Tool step:
  permissions decided first in model order (so asks appear in order), then `is_read_only` tools
  run concurrently, everything else sequentially in model order.
- **metro owns retries** (`max_retries=0` on the SDK client): `ProviderError.retryable` +
  `backoff_delay`, up to 6 attempts, `RetryScheduled` is a UI event. `wrap_stream_error` turns a
  failure *after* visible deltas into non-retryable `StreamInterrupted` — text already on screen
  is never duplicated.
- **Permissions are pure rules** (`permissions.py`): deny rules > allow rules > session grants
  > MCP trust > class default (`is_read_only` → allow, else ask). Bash: an allow-prefix must
  cover *every* shell segment, a deny prefix any one (including inside `$(...)`/backticks), and
  a command with substitution, backticks, redirection, a background job or a newline is never
  auto-allowed by a prefix — a session prefix included. Double quotes do not suppress `$(...)`
  — only single quotes do. `a` (always) on a Bash command grants
  the exact command and its `always_prefix` (the first plain command's word — `rm`, or two for a
  wrapper: `git push`, `uv add`) as a session prefix, added to the configured ones, so a later
  simple command made of it and allowed segments runs unasked; the question says what it grants
  (`always_choice` → `always rm… this session`); any other tool is granted by name.
  In `auto` mode only the "ask" bucket goes to the classifier model (`auto_mode.py`; the
  provider's `fast_model` by default — `auto_mode_model` top-level or per provider names another),
  and the classifier's own "ask" carries its reason to the question (`Ask.reason` → a dim
  `auto-check: …` under the call line); static rules always win. The write roots
  (`app.project_roots`: cwd, the memory dir, `/tmp`, the
  configured `[tools] write_roots`, metro's own config entries under its home
  (`config.METRO_CONFIG` → `metro_config_paths()`: `CLAUDE.md`, `settings.json`, `mcp.json`,
  `skills/`, `hooks/`, `plugins/`, `certs/` — not the sessions, history or logs: the transcript is
  the audit log), and metro's own checkout) confine the write tools; `allow_paths`
  (default, built per Config by `config.default_permissions`: the memory dir —
  `<METRO_DIR>/projects/*/memory/*` — those config entries, the checkout's sources
  (`config.OWN_SOURCE`: `src/`, `tests/`, `notes/`, `CLAUDE.md`, `README.md`, `Makefile`,
  `pyproject.toml`, `metro.spec` — not `.git/`, `.venv/`, `uv.lock`) and `/tmp/*`) lets a write
  through without the ask — a static allow the classifier never sees; a pattern's
  literal prefix is resolved (`/tmp/*` is `/private/tmp/*` on macOS) because the targets are. Bash
  has no path rules (its prefixes are words), so a deletion under `~/.metro` still asks.
  The loop takes a `PermissionPolicy` as it is (`decide_async`, `.auto`) — the
  test fakes subclass `conftest.Policy`; what the classifier spends rides the turn's
  `extra_usage` with compaction's and the sub-agents' (`TurnFinished` and the record count every
  request the turn made).
- **Cache-prefix stability is a design constraint.** The system prompt is composed once per
  session (no timestamps) and tools are sorted by name everywhere (`ToolRegistry.specs`,
  `to_sdk_tools`) because tools render before the system prompt. Don't introduce per-request
  variation into anything that precedes the message list.
- **Sessions** are append-only JSONL under `$METRO_DIR/sessions/` (default `~/.metro`): records
  `session_start`, `turn_start`, `message`, `tool_result`, `turn_end`, `turn_error` (every
  `LoopError`: the audit log says why a turn ended), `hook_error`, `compaction`, `session_resume`,
  `session_end` (`Runtime.aclose(reason=…)` — the one way a runtime ends: the record, the SessionEnd
  hooks, then the closes; a bare `aclose()` only closes, the Telegram front-end's path until phase 2).
  `replay()` rebuilds the message list (applying compaction records); the
  transcript is also the audit log (`metro sessions <id> --dump`). A `tool_result` block records its
  `duration_ms` and `truncated` with the message, as it does `summary` and `diff` — the frontends'
  rows, never on the wire. A new session's file is
  created by its first record (`SessionStore.create` keeps the header in memory; `session_end`
  alone does not start it): one that ran no turn and saved no context is never saved — not in
  `metro sessions`, and the REPL's exit line names no way back.
- **Compaction** (`compact.py`) is client-side: `loop.context_used` is the last response's
  usage, trigger at `context_limit × compact_at`, split at the k-th-from-last *real* user turn
  so a tool_use/tool_result pair is never cut; the fast model's `<summary>` becomes the first
  user message and is billed on the fast model.
- **MCP** (`mcp_client.py`): `mcp` is imported lazily (keeps `--no-mcp` / `--version` fast);
  the servers are owned by **one task** (`MCPManager._owned`): an anyio cancel scope must be
  exited by the task that entered it, while connect and close are requested from different tasks
  (the prompt task connects, a queued `/clear` closes) — never `gather()` the handshakes or
  close the exit stack from another task; tools become
  `mcp__<server>__<tool>` with `$ref`-stripped schemas; server stderr →
  `~/.metro/logs/mcp-<name>.log`. Server specs: metro's `[mcp.servers.*]` wins by name over
  `~/.metro/mcp.json` (user + `projects/<cwd>` local scope) and `<cwd>/.mcp.json` — the project
  file only in a trusted directory (`config.cwd_trusted`; `/trust` writes the marker
  `projects/<slug>/trusted` under `~/.metro`, outside `allow_paths`, and swaps in a session that loads
  it; untrusted: read, skipped, a note at the start — the same gate as the project's hook files);
  stdio transport only.
- **Hooks** (`hooks.py`) are Claude Code's format, from metro's own settings files
  (`~/.metro/settings.json`, then `<cwd>/.metro/settings.json`, `<cwd>/.claude/settings.json`,
  `.metro/settings.local.json`, `.claude/settings.local.json`; `Hooks.load`, concatenated per
  event — the project's files only in a trusted directory, untrusted they are `Hooks.skipped`, a
  note at the start; malformed entries → `problems`, said at startup). `Hooks.run(event, data, tool_name=)`
  fires the matching commands (`matcher`, `async`) with Claude Code's JSON + newline on stdin,
  bounded by `timeout`, in the hook's own process group, and returns a `HookOutcome`: all hooks
  run, the **first** block (exit 2) is kept (`message`), exits 0 give `context` and a JSON
  decision (`_decide`: PreToolUse's `hookSpecificOutput.permissionDecision` — `ask` reads as deny,
  metro cannot ask after its rules — and Stop/SubagentStop's top-level `decision: block`), the
  rest are `errors` → `HookNotice` events (a dim `⚠` line). The loop's moments: UserPromptSubmit
  at the top of `run_turn` (a block → `LoopError`, nothing appended; context → `HOOK_CONTEXT_NOTE`
  under the prompt), PreToolUse after the permission decisions — one run per call, in parallel, the
  answers in model order (a denial is `finished[i]` with an
  error output, permission `"hook"` in the record, so the pairing holds), PostToolUse in `one(i)`
  (a block appended to the content as `[PostToolUse hook]`), PermissionRequest + Notification
  before a `PermissionRequest` is yielded, Stop after `_steps` ended with END_TURN (`block` →
  `STOP_HOOK_NOTE` as the next user message, `STOP_HOOK_CONTINUATIONS` = 5 per turn), PreCompact
  in `_compact`; the Agent tool fires SubagentStop with the parent's hooks (sub-loops have
  `hooks=None`); the frontends call `rt.session_start()` (stdout → `loop.hook_context`, for the
  first turn only) and `rt.session_end()`. `--no-hooks` / `no_hooks` → `Runtime.hooks is None`.
- **Prompts** (`prompts.py`): the environment block names ripgrep when `rg` is installed, and
  the Bash/Grep tool descriptions point at `rg` / the `Grep` tool instead of shell `grep` —
  keep that nudge. The tools are `Read`, `Write`, `Update`, `list_dir`, `glob`, `Grep`,
  `Bash`, `Skill`, `Agent` (Claude Code's casing, so its hook matchers apply; the config's
  permission lists use the same names). Tools: Bash and `rg` are subprocesses (own process group,
  cancellable); file tools do their I/O through `asyncio.to_thread` so the status line never
  stalls. `Write`/`Update` answer with a summary line (`Created …` / `Updated path (+N -M)`)
  and then a unified diff (`_changed`, worked out in a thread, cut at `MAX_DIFF_LINES`); the
  output carries both apart as well (`ToolOutput.summary`/`.diff`, kept on the result block and
  in the session record, never on the wire; `Update` takes one pair or `edits: [{old_string,
  new_string}, …]` — every change to a file in one call, all anchors located first so one miss writes
  nothing, and a failed anchor's error carries the nearest lines (`_nearest`) so the retry needs no
  Read): a tool declares its one line, the loop and the
  frontends read it — no result is parsed by tool name. The call line is `● name (args)` in both
  (`Printer._call_line`, the viewer's tool row). The REPL prints the summary and the
  diff as a box (`text.diff_box`: a rounded frame — top, bottom and the side `│` cells are the
  frame's, dim; the ground paints only the inside — `-`/`+` rows on the theme's red/green grounds;
  markdown goes through `_write` too, so `_rows` is exact — rich wraps it at the terminal width
  itself, list items included: under soft wrap its line renderer *cropped* them at the width,
  and its plain trailing pads are stripped per line) and the Ctrl-O viewer the same rows by
  class, its box one column short of the width (its window wraps a row that reaches the edge —
  a blank row under every line). A line of an answer ending in `?` is
  bold (`text.model_markdown`: strong tokens added around rich's parsed inline tokens, so no
  `**` in the text clashes; thinking is rendered with `questions=False`; Telegram's
  `markdown_to_html` flattens inner `<b>` into one span).
- **Themes** (`theme.py`, vim's colorschemes): a `Theme` is hex colours by role (`fg` the text
  colour, `bg` the ground under everything metro prints, `dim`, `accent` the thinking marker and
  the model's headings/links, `tool` the tool names ("" = accent), `ok`, `error`, `warn`, `user`,
  `shell` (the input line while it is a `!` command; Monokai's pink, the palette's magenta in
  `terminal`), `prompt_bg`, `diff_frame`, `diff_*_bg`, `diff_remove`, `diff_add`) plus `code_theme`; built in
  `monokai` (the default — a whole scheme, `#f8f8f2` on `#272822`, functions green) and `terminal`
  (the basic-ANSI look, no ground). The `Printer` takes SGR codes from it — 24-bit when
  `COLORTERM` says so (`truecolor()`, read once at import; prompt_toolkit's apps get the matching
  depth, `transcript.ui_color_depth`), else the nearest xterm-256 entry (`xterm256`) — and with
  `ground=True` (the REPL and one-shot) puts `base_code` under every row (`_ground`): re-applied
  after every reset inside the row (a coloured fragment's `␛[0m` would drop the ground for the
  plain text after it), the row padded to the terminal width, closed with a reset; `_partial`
  carries a write's row without a newline. The model's markdown wears the theme in both renderers:
  `Theme.markdown_styles()` as rich's `markdown.*` rules (`text.rich_theme`, cached — rich's own
  are the ANSI palette). The viewer: `transcript.viewer_style` (the base rule `""`, the block
  classes, the diff grounds) on styled windows (`class:transcript` — prompt_toolkit writes no
  cell of an unstyled Window's empty area). The prompt block: the base rule and the toolbar rule
  of `toolbar_style(fg=, bg=, rules=)` (`Repl._ui_style`, reassigned on `/theme`; `rules` carries
  `layout.SHELL` in the theme's `shell` colour), its Windows styled (`painted`, `BLOCK`); the input
  Window's style is the callable `BottomPromptSession.input_style`, read per render — `BLOCK` plus
  `SHELL` while the buffer starts with `!` (the dispatch's own test), so a shell command is pink as
  you type it. The toolbar keeps its `[status]` palette, on the theme's ground unless
  `[status] bg` says otherwise. `[ui] theme = "name"`, `[themes.<name>]` with `extends = "…"`
  define or override one (roles are `#rrggbb` or `""`; a layer's `[markdown] code_theme` beats the
  theme's) — or a theme file does: `<name>.toml` in `themes/` next to each config file
  (`themes_from_dir`, read before that file's tables; the stem the name, `extends` across files in
  any order, a bad file a `ConfigError` naming it), its path kept in `Config.theme_files` so
  `/theme <name>` reads it again;
  `/theme [name]` lists and switches for the session (`printer.theme`/`code_theme`,
  `app.style`; the next Ctrl-O takes it). No colour literal outside `theme.py`:
  `_c(self.theme.X_code, …)` in the `Printer`, `self.printer.theme.*` in the REPL.
- **Config** (`config.py`): defaults → `~/.config/metro/config.toml` → `--config FILE` → CLI
  flags; `${VAR}` expanded from the environment, so no keys live in files. Provider key
  resolution: `key_env` → `key_file` → `ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY` →
  `~/.metro/settings.json`'s `env`. Default provider `zai` = GLM via Z.ai's Anthropic-compatible
  endpoint (bearer auth, `thinking={"type": "adaptive", …}` — without it reasoning leaks into
  the text channel; `cache_control=False` — accepted but never reports cache reads). `[status]`
  is the toolbar `StatusTheme`; `[markdown] code_theme` (the theme's `monokai` unless set;
  `ansi_dark` = the terminal's own palette) drives rich code blocks through
  `Printer(code_theme=…)`; `[providers.<name>] effort`
  (`EFFORT_LEVELS`, default `high`) is sent as `output_config.effort` per streamed request —
  `AnthropicProvider.effort` is read at request time so the REPL can change it live (Ctrl-T),
  while `complete()` (classifier, compaction summaries) is pinned to `utility_effort=low`. The
  classifier's model is `auto_mode_model` — top-level (also `--auto-mode-model`), then the
  provider's, then its `fast_model`, then the main model (`Config.active_provider` resolves it;
  `/model` and `/permissions` show it).
- **Telegram is MCP end to end.** `telegram_mcp.py` is the stdio MCP server (`send_telegram`
  keeps the schema of the older hand-rolled server so Claude Code keeps working; `--poll` adds
  the receive side and is for metro's own `METRO_BOT_TOKEN` only — one long-poller per token).
  `telegram_ui.py` talks to Telegram *only* through that private server (`MCPBus`), one runtime
  per chat — launched as `sys.executable -m metro.telegram_mcp --poll`, or as
  `metro mcp telegram --poll` when `sys.frozen` (a PyInstaller build, `metro.spec`, is its own
  interpreter and has no `-m`).
- **REPL**: one live prompt_toolkit prompt with `patch_stdout`; the bottom toolbar *is* the
  status line (`StatusModel` → toolbar / Telegram text; the turn's progress `turn N · api` while
  something runs, the context %, the cost, the mode). What the turn is *doing* and its tokens are
  the prompt block's first row, above the thinking line (`Repl._prompt_message`): `… thinking… 12s`
  or `⏵ executing bash 3s` (`loop._run_tool` sets the activity; the arguments stay on the call
  line), then `↓ in · ↑ out` — the *current step's* count (`StatusModel.step_counts`; the API
  turn the toolbar's `· N` numbers, never a running sum): its **uncached** input, `Usage.input_tokens`
  (a cache read is a re-read, not this request's), as the API reports it (`StepUsage` at
  `message_start`; Z.ai reports zeros there, so a stand-in holds until `message_done` — the context
  the prompt carried less `model.cached`, what the previous request found in the cache, seeded by
  `resume_from` from `loop.last_cached_input` and kept by each step's usage), its output as the API
  counts it once the message is done (shown through the step's tool calls) and until then its
  estimate from its chars (`AgentLoop.streamed_chars`, chars per token re-measured on each finished
  step). The session's totals are `/usage`'s. Colours come from the
  `[status]` table (`StatusTheme`): a `Style` rule on `class:bottom-toolbar` passed to
  `PromptSession(style=…)` drops prompt_toolkit's default `reverse` — default is plain coloured
  text, `bg` opts into a bar background; `--no-status` → `bottom_toolbar=None`. No ANSI cursor
  save/restore of our own (it corrupted terminals); Ctrl-C cancels a running turn, clears a
  non-empty buffer, and on an empty prompt warns like Ctrl-D — one quit guard (`_quit`,
  `_QUIT_AGAIN_S`): the first press says "press it again to quit", the second within the window
  quits, any edit disarms. A Ctrl-C that cleared the line does not arm it, so the double tap
  that means "clear" never leaves the REPL. The last line of a run says how to come back
  (`metro --resume <id>`, `metro --resume` for the latest of this directory, `metro sessions`
  for all; `cli._run` resumes before the prompt or the one-shot — `--resume [ID]` is the one
  flag, the id before a one-shot prompt would be read as the id, so the prompt goes first.
  `--sessions [all]` lists this directory's sessions (`all`: every one) and exits before the
  config is read — the verb's table, `_sessions_table`; the parser is `allow_abbrev=False` so
  the removed `--session` stays gone next to it).
  The loaded transcript is drawn into the scrollback as the live REPL drew it (`Printer.replay`,
  from `Repl._replay`: at the start of a resumed run, and on `/resume <id>` for a session this
  screen has not shown — `Repl._drawn`, so a reload or a bare `/resume` back onto live rows draws
  nothing twice): prompts as `> ` lines, text as markdown, calls as finished `●` lines coloured at
  once (nothing to recolour), the `⎿` previews with their duration rows and diffs, the usage line
  per turn (the steps' usage summed, seconds from the timestamps, cost from the loop's prices); no
  thinking — the REPL never prints it, Ctrl-O has it — and a compaction's summary as a `⚙` note and
  its text. A resumed run's rows are the terminal's to scroll.
  `/restart` replaces the process by `metro --resume <id>` (`restart_argv`: this interpreter,
  `-m metro`, this start's flags minus any `--resume`; a frozen build re-execs itself) —
  `Repl._restart`: between prompts only (the prompt_toolkit app not running, or the exec would
  leave the tty in its raw mode), the runtime closed as an exit closes it (`session_end` with the
  reason `restart`, MCP down, `_runtime_closed` so `run`'s finally does not close twice), the
  sources import-checked first (`startable`: `python -c 'import metro.cli'` in a subprocess —
  refused and said so otherwise), `os.execve` with `RESTART_ENV` (`METRO_RESTART`) in the
  environment for the successor, which pops it, clears nothing and prints no banner — the
  predecessor's page stays on screen as the context (`run`: `clear_screen` and `_banner` are
  skipped; prompt_toolkit places the block below the cursor it finds) — and says
  `restarted metro <version> · session …` (`_welcome`) without drawing the transcript again. The same happens by itself (`[repl] auto_restart`, default on;
  `--no-auto-restart`) at the end of a turn that changed the package's `.py` files
  (`source_fingerprint` of `src/metro`, by mtime and size, read at the turn task's end —
  `_spawn_turn` adds `_restart_if_due` as its done callback): the prompt app is told to return
  the `_RESTART` sentinel as a queued `/exit` is, at once — a draft on the line does not wait:
  `_restart` reads it off the buffer and the successor gets it back on the line
  (`RESTART_DRAFT_ENV`, seeded in `__init__`); something still running waits for its end. The
  fixture's child names its own `restart_command` and `sources_dir` for the pty test.
  `/sessions` lists this directory's sessions (the id `/resume` takes), `/sessions all` every one.
  The run opens with `Printer.clear_screen()` (`[repl] clear_screen`, `--no-clear`): a *soft*
  clear — the cursor to the bottom row, a newline per screen row, home — so the shell's page
  scrolls into the scrollback instead of being dropped as `\x1b[2J` would; the ledger restarts.
  Not the alternate screen: the conversation must keep landing in the terminal's scrollback.
  Thinking is buffered in `Printer` and never written in the REPL: the prompt `message` is a
  callable that prepends the turn's row (above) and a dim tail line (`printer.thinking_lines`; the turn's text kept in
  `thinking_all` until `TurnFinished` clears it — the pane is the running turn's) and, while
  `Repl.pending` is set, the bold
  permission question in the theme's `warn` colour — layout rows, never printed, so they are always the rows before the glyph
  (styles are prompt_toolkit strings there, not ANSI codes). Dispatched inputs are echoed by
  `Repl._echo` as `> ` lines on the theme's prompt ground (`Printer.prompt`: every row padded to
  the terminal width — the bar marks the running prompt) — an idle one at once, an injected
  prompt when it is sent, a
  queued command when `_drain_rest` picks it up, never while it merely waits (a command dropped
  with the queue was never in the transcript); the prompt
  block is erased on accept (`erase_when_done`).
  Ctrl-O makes `prompt_async` return the `_TRANSCRIPT` sentinel; `run()` shows
  `transcript.show_transcript(render_transcript_lines(loop.messages, live…))` on the alternate
  screen and re-prompts with the typed draft (`prompt_async(default=…)`): the lines are
  prompt_toolkit fragments — model text and thinking rendered by rich in colour (cached per
  block, `color` = `rich_color_system()` from prompt_toolkit's colour depth), prompts, calls
  and results plain with a marker class; the buffer holds their text and `_LineLexer` hands the
  fragments back per line. The lines come from `Repl._viewer_lines` — per message, thinking
  included, kept in `_viewer_done` by message index and warmed in the background, newest first
  (`_warm_viewer`, a thread hop per message, 5 ms apart: rich holds the GIL): only the last
  `VIEWER_TAIL` (40) messages while the viewer is closed — the end it opens at, a few screens — and
  the rest while it is open, where a dim row (`… N earlier messages are still rendering`) stands
  for what is not there yet and the 0.4 s poll (a key compare; it re-rendered the lot each time)
  picks up the growth; on close the rows past the tail and the memo go (`_viewer_closed`). A cold
  open rendered every thought block at once — 1.3 s on a 777-message session — and the per-message
  copies of the cached rows held 54 MB for one session; now the steady state is the window's caches
  (~8 MB) and the viewer's tail, a full open peaks at ~26 MB and is released. rich emits a fragment
  per token (one per character in a highlighted code block), so `_markdown_lines` merges neighbours
  of one style (a tenth of the fragments, a fifth of the memory) and is `lru_cache`d per block at 128.
  The live thinking it adds is `Printer.uncommitted_thinking` (blocks
  the loop has not appended yet — cleared on `TurnStep`), never `thinking_all`: the pane's copy
  would show the last block twice. One-shot (`thinking="expanded"`) prints `✻ ` markdown
  paragraphs instead, rendered like the answer. The viewer's keys are vim's normal mode
  (`transcript._Pager`, counts through `event.arg`; the footer is one row, the title and the quit
  hint — no key list on screen): `j k h l`, `gg`/`G`, `0 ^ $`, `w b e`,
  `{ }` across the blank lines between blocks; the scrolling ones — `Ctrl-D/U/F/B`, `Ctrl-E/Y`,
  `H M L`, `zt zz zb` — move the window and read the last render's `WindowRenderInfo` line
  heights, so a wrapped line counts as its rows; the cursor keeps its line unless it would leave
  the window, and is moved *before* the scroll offset is set — the next render clamps the offset
  to what keeps the cursor's line whole and visible, which would otherwise undo the scroll.
  Under `--scroll terminal` the wheel is the terminal's while the prompt runs: the prompt never asks
  for mouse reporting
  (the earlier `mouse_support` / `Config.mouse` / `[repl] mouse` / `--no-mouse` are gone), so a notch
  scrolls the terminal's own scrollback — tmux with `mouse on` scrolls the pane's history — and text
  selects without a bypass modifier. The viewer (`transcript.py`, alternate screen) asks
  (`mouse_support=True`), and `Keys.Vt100MouseEvent` is bound there ahead of prompt_toolkit's
  own mouse binding (the app's bindings win there): `mouse.wheel(data)` names the notch's direction
  (+1 / −1; SGR, urxvt and the legacy encoding, 0 for anything else) and `mouse.dispatch(event)`
  is prompt_toolkit's handler for the rest — a click focuses, a drag selects. In the viewer a notch
  moves `mouse.WHEEL_ROWS` (3, vim's `mousescroll`) rows and a notch down at the end
  (`_Pager.at_end`) closes it — tmux's `copy-mode -e`.
  **`scroll = metro`** (`[repl] scroll`, `--scroll`; the default — `terminal` is the above) is phase
  2's "scrolling by metro", live: the conversation is a window, not the terminal's
  scrollback. `Printer(silent=True)` writes nothing (every write to a sink; `live_text`, the thinking
  and the bullets kept as ever) and keeps what the message list does not hold in `lines` (`_keep`:
  the banner, notes, a `! command`'s output, a `btw` answer, hook notices — never the turn's own
  rows); `layout.BottomPromptSession(conversation=…, conversation_cursor=…)` builds the filler as a
  `Window(ConversationControl)` over the rows above the block, and `Repl._conversation` renders them
  — memoised on (messages, live text, notes, theme) — message by message through
  `render_transcript_lines([m], thinking=False)` (the viewer's rows minus what only Ctrl-O shows:
  the thinking — the block's pane keeps the live tail — and a hook's context under a prompt, which is
  one dim `⚙ <event> hook: …` row there (`text.split_hook_note`; a SessionStart note follows the
  UserPromptSubmit one after a restart); the window shows the typed words alone, as the printed REPL
  echoed them — the iTerm status hook answers every prompt, and its row stood under each one), the
  finished messages'
  lines kept across rebuilds (`_convo_done`: a streaming delta re-renders the live message alone;
  re-rendering 500 messages per delta was 32 ms), and `ConversationControl` (a `UIControl`) reads
  the lines per frame as they are (`conversation=_conversation_lines`: no joined text to split —
  `FormattedTextControl` split on every render, 60k fragments, ~40 ms a frame, every wheel notch a
  visible step — and the joined copy was another 8 MB), each
  turn closed by `Printer.turn_usage_lines`, the head notes
  (`_convo_head`: the banner, the resumed line) above and the rest under. **A Window with line
  wrapping scrolls only to its cursor, one direction per cursor line** (`_scroll_when_linewrapping`
  ignores `get_vertical_scroll`; the offset is raised until a cursor *below* the window is the last
  whole row, and lowered only as far as a cursor *above* it): `conversation_cursor` is
  `Point(0, _cursor_line())` — the last line while following, `_convo_first` after a scroll up, the
  last line that fits below `_convo_first` after a scroll down (`_convo_down`, heights from the last
  render). `_scroll_conversation` counts lines from the REPL's own state, not the last render —
  notches arrive in batches — and the footer says `↑ scrolled · q to follow`; the wheel (`WHEEL_ROWS`
  a notch), PgUp/PgDn, Home/End, vim's `c-d c-u c-f c-b g g G q` in normal mode (Ctrl-D quits only
  outside that combination) scroll it, `q` follows from insert mode too while scrolled with the line
  empty, down past the end follows again. The call line is `● name (args)` in both renderers: the
  name in the tool colour, the arguments plain. Mouse reporting is asked
  for only in this mode (`mouse_support=Condition(…)`); `--resume` replays nothing (`_replay` is a
  no-op: the window has the list) and a restart's successor hard-clears like a fresh start (the
  window has the list too); the viewer's block classes ride the app style (`_ui_style` merges
  `viewer_style`). **What the window shows besides the list**: the startup notes — banner, the
  resumed/restarted line, the MCP and hook notes — are head notes (`_anchor_head`, after the last of
  them — and again after the line `/clear` or `/resume` names a transcript, whose reconnected MCP
  notes and `started a new session` were tail notes under every output): above the transcript, gone
  with the scroll (as tail notes they stood under every output);
  a prompt typed during a turn is a pending `> … (joins the running turn)` row at once (`_echoed`,
  `echo_lines`; cleared when its message lands — the printed REPL echoed it, the window renders the
  list, where it lands a step later); a hook's context under a prompt is not a row here — Ctrl-O's, like
  the thinking. **Enter must not move the screen**: the layout owns the whole screen, so before every prompt
  `Printer.home()` puts the cursor on the top row (`erase_when_done` off: the block is not erased),
  the app's done-state redraw is skipped (its `\r\n` below the layout scrolls the page up one row
  per Enter), and the renderer's last screen is kept across its per-run reset and handed back
  (`_last_screen` through a wrapped `renderer.reset`) so the next first frame diffs instead of
  erasing the screen (which flashed the terminal's background for a frame). At exit the block's rows
  are erased in place (`erase_bottom(_block_rows())`) and the `resume:` line announced on the real
  stream. The scripted
  unit tests and the older pty scenarios pin `scroll = "terminal"` (they read printed rows);
  `run_metro`, `run_metro_resume` and `run_metro_restart` cover the default — porting the rest of the
  pty suite to the viewer's row geometry is the open step.
  The prompt sits at the screen bottom just above the toolbar (`layout.BottomPromptSession`: a filler
  `Window` above, painted like the block so the theme's ground covers the whole screen from the
  first frame — the output that scrolls in takes its rows; the input capped at its own height,
  `─` rules around the input row; the block is gated on `renderer_height_is_known` so it does not
  jump a frame after CPR).
  Vim keys by default (`Config.editing_mode`, `[repl] editing_mode`, `/keys vi|emacs`): **no
  binding may start with Escape under vim** — prompt_toolkit holds a key back while it could
  prefix a longer binding, until the next key or its 1 s `timeoutlen`, so Esc reached normal mode
  a key late and the `-- NORMAL --` words with it (`escape, enter` → a newline is emacs-only).
  Both of prompt_toolkit's timers are Vim's and set low on both apps (`layout.KEY_FLUSH_TIMEOUT`,
  `KEY_PREFIX_TIMEOUT`): 0.1 s for a lone ESC in the input layer (`ttimeoutlen`; the default 0.5 s
  made every Esc late even with no binding in the way), 0.3 s for a key that prefixes a longer
  binding (`timeoutlen`); `test_pty` takes the words within 0.4 s, which neither default meets. In
  normal mode `j`/`k` walk history on a one-line buffer (`vi_navigation_mode & one_line`),
  multi-line buffers keep prompt_toolkit's line moves. Ctrl-T opens the effort slider
  (`Repl.effort_pick`; a modal full-width `Float` over the input block's bottom rows —
  `widgets.effort_slider`: h/l/arrows move the pick, Enter sets, Esc cancels, `Keys.Any`
  swallows every other key, the other bindings carry `~slider`, the input cursor is hidden
  while open); `/effort [level]` sets directly. The outline's lower rule carries vim's mode in
  vim's own showmode words (`Repl._showmode`, written over the `─` fill at the left as
  `BottomPromptSession(label=…)`: `─ -- INSERT -- ───…`, bold and `nodim` over the rule's style;
  `_SHOWMODE`; nothing under emacs — vim's last line, the one above the ruler), and the footer
  row (`Repl._footer`, under the toolbar) the permission mode — auto yellow, yolo bright red,
  ask dim; Shift+Tab cycles it. Esc never denies a permission
  ask — it is vim's normal-mode key; y/n/a answer. Sub-agents in flight get a row *under* the
  footer (`BottomPromptSession(agents_bar=…)`, a `ConditionalContainer` on
  `rt.agents.active` — out of the layout otherwise; `Repl._agents_bar`: glyph, number,
  description, state, steps, age, `↓ or Ctrl-A manage`) and a menu over the input block like the
  slider (`_agents_float`, `widgets.agents_menu`/`menu_box`; Ctrl-A — it shadows emacs'
  beginning-of-line — `/agents`, or ↓ on an *empty* prompt while something is in flight
  (`_agents_from_prompt`, bound only then: otherwise ↓ keeps prompt_toolkit's meaning)): one
  sub-agent per row, cut to the box's inner width (`_agents_menu_rows`: the description gives way
  before the state, steps and age); `j`/`k` move `agents_pick` — off the top row they close the
  menu, the cursor back in the prompt, the way ↓ opened it — `p` pause/resume, `x` cancel,
  Enter hands `rec.loop.messages` to `show_transcript` on the Ctrl-O detour's path
  (`_AGENT_HISTORY` → `_AgentHistorySignal` → `_show_agent_history`; the draft survives), Esc
  closes; `rt.agents.on_change` is `Repl._agents_changed`, which closes the menu with the last
  record. The registry's `active` is a property (`registry.active`, like `SubAgent.active`).
  Inputs typed during a turn (`Repl._submit_during_turn`): a prompt or skill *joins* the turn
  (`_inject` → `AgentLoop.inject`; `_run_tools` appends it to the results message after the
  `tool_result` blocks, `UserInjected` tells the frontend; still pending when the turn ends →
  `_drain_rest` runs it as the next turn); a slash command queues behind the turn and
  `_drain` runs the queue in order — `_run_input(drain=…)` is the single dispatcher, so a
  command queued mid-turn is never sent to the model as text. `_enqueue` is silent (the toolbar's
  `N queued` is the acknowledgement; `(queued #N)` only under `--no-status`).
  `/btw <question>` is a side question outside the session (`AgentLoop.ask`: the session's prompt
  plus `SIDE_QUESTION_PROMPT`, no tools, no transcript, nothing recorded; it runs like `/compact`
  — a task from the idle prompt, inline from the drain — and renders and cancels like a turn).
  `/help` is generated from the `COMMANDS` table in `commands.py` — add commands there, not in
  prose: the name in `COMMANDS` (with its `ARG_HINTS` entry), its line in `COMMAND_HELP` (the popup
  needs one) and its handler `Repl._cmd_<name>` in `repl._HANDLERS`; the import-time check and
  `test_help_lists_every_command` fail on a name missing from either.
  Typing `/` completes (`completion.py`): `SlashCompleter` over the commands (alphabetically),
  the skills and the values `/effort` `/keys` `/theme` `/queue` `/resume` `/model` take; the list is a row
  of the input block between the thinking row and the upper rule (`BottomPromptSession(menu=…)`,
  `COMPLETION_ROWS = 6`, a `ConditionalContainer` over a `dont_extend_height` Window — painted
  with the block's ground like every other row of it (`painted`, the hint row's Window included):
  an unpainted Window leaves the cells right of its text unwritten, and a short row (`low`, `max`)
  showed the terminal's own background to the edge), so the
  block grows by its height: the scrolled output above moves up while the list is open and blank
  rows stay there until the next output (the renderer never shrinks its region; a terminal cannot
  unscroll). Not a `Float` over those rows: a float cannot leave the layout region, which ends
  where the output begins. prompt_toolkit's own menu floats at the cursor inside the two-row
  input container, so it is dropped in `_create_layout`, and `reserve_space_for_menu=0` (its
  default would grow the input Window to 8 rows). Selection is prompt_toolkit's: Tab / arrows
  *replace the word in the buffer*, so Enter runs the input; ↑ past the first item restores the
  typed text, Backspace re-completes (ours), Esc cancels in emacs mode and in vim mode leaves
  insert mode (cursor left), which closes the list too; in vim normal mode `j`/`k` move in the
  list instead of the history.
  The one in-place rewrite of a printed row is `Printer._recolor` (finished call's `●` →
  green/red): one write from that row down, skipped after a resize. `tests/fixtures/_pty.py`
  + `test_pty.py` run the real prompt_toolkit path in a pty (pyte answers CPR) — use them for
  anything `ScriptedRepl` cannot see.

## Things that have bitten

Full list with dates in `notes/00-learning-log.md`; the ones most likely to recur:

- JSON-Schema `"type"` may be a list (`["string", "null"]`) — never use it as a dict key.
  `null` on an optional argument means "use the default", not an error.
- Model ids carry no `[1m]` suffix — that is Claude Code's client-side alias; Z.ai rejects it.
- SDK parsed stream events use the plain SSE names (`message_start`, `content_block_delta`);
  the `raw_*` names are the wire union's discriminators.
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

## Conventions

- Ruff: line length 140, rules `E,F,I,B,UP,ASYNC,RUF`. Dataclasses (`slots=True` in
  `types.py`). Every module opens with a docstring stating its contract; inline comments give
  the *why* with its evidence ("doctor, 2026-11-29").
- `notes/00-learning-log.md` gets one entry per work session (`did / learned / broke / next`);
  design decisions go to the README's "Decisions log" table, progress to its "Phases" list.
  `notes/turn-stats.py` measures turn economy over `~/.metro/sessions` (steps, calls by tool,
  re-reads, edits per file, check time) — the numbers behind README "Product phase 2 → Turn
  economy", re-run after a cut lands; read-only, not linted by `make lint`.
- Secrets policy: keys only via `${VAR}` / key files; `~/.config/metro/config.toml` is
  user-local and never committed.
