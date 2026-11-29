# Learning log

One entry per work session. Format:

```
## <date> — <phase>
- did: ...
- learned: ...
- broke: ...        # failures are the best entries
- next: ...
```

## 2026-11-28 — plan + bootstrap
- did: empty repo → git init on `main`; design plan (two passes: own draft + an independent
  design agent, reconciled) approved; uv package scaffold, Makefile, README skeleton, this log
- learned: `mcp` 2.x replaced `ClientSession(read, write)` with `Client(...)`
  (`mcp/client/client.py`, verified in the sibling venvs) — most examples online still show the
  1.x shape; (correction, phase 1: the plan agent's claim that `anthropic` 2.x *yields*
  mid-stream `error` events was wrong — `_streaming.py` raises via `_make_status_error`; the loop
  still guards `stop_reason=None`); the Z.ai coding plan answers a second `getUpdates` poller on
  the same bot token with 409
- broke: nothing yet
- next: phase 1 — provider + types + instructions/memory + `metro doctor`

## 2026-11-29 — phase 1: provider + types + instructions/memory + doctor
- did: provider-neutral `types.py`, `AnthropicProvider` (SDK streaming, metro-owned retries,
  cache_control placement), `AgentLoop` with the decide-then-execute tool step and the
  `finally` guard for orphaned `tool_use`, CLAUDE.md hierarchy + memory contract in the frozen
  system prompt, `metro doctor`, one-shot CLI; 55 tests (FakeProvider + `httpx2.MockTransport` SSE)
- learned: `glm-5.4[1m]` → `1211 Unknown Model` — the `[1m]` suffix is Claude Code's alias marker,
  the real id is `glm-5.4`; Z.ai's Anthropic endpoint streams tool input **buffered**
  (`content_block_start` carries the full input, no `input_json_delta`), accepts adaptive
  `thinking` with signed blocks, accepts `max_tokens=128000`, tolerates 2 concurrent requests,
  and takes `cache_control` without ever reporting cache reads; the SDK's parsed events use the
  plain SSE names — `raw_message_start` etc. are the *wire* union's discriminators (cost me one
  debug round: the loop saw no events); `DefaultAsyncHttpxClient(transport=MockTransport)` works
  for SSE fixtures
- broke: doctor crashed on `_keys(None)` because I matched the raw names there too
- next: phase 2 — tools (files/search/bash/Skill), permissions, skills

## 2026-11-29 — phase 2: tools + permissions + skills
- did: file/search/bash/Skill tools, permission policy (segment rule), skills discovery
  (user/project/plugin via `installed_plugins.json` + `enabledPlugins`), one-shot `y/n/a` ask,
  `/skill args` in one-shot prompts; 86 tests
- learned: ripgrep's `-g` globs are last-match-wins — `!**/node_modules/**` must come *after*
  the include glob or `*` re-includes everything; `asyncio` subprocess readers default to a
  64 KiB line limit (`limit=` must be raised for tools that can emit long lines); Z.ai caches
  identical prefixes on its own (`cache 6.9k` on turn 2 with `cache_control` off) — doctor's
  isolated two-shot probe just didn't trigger it; the Claude Code auto-mode gate (correctly)
  refused to launch metro with `-p yolo` from inside this session — yolo runs are the user's call
- broke: MCP tools were caught by the `mcp__*` ask rule before the trust/annotation logic
  (decision order); `(cd x && y)` left a trailing `)` in the last segment
- next: phase 3 — REPL (prompt_toolkit, `patch_stdout`), status line, SIGINT semantics

## 2026-11-28/29 — phase 3: REPL + status line
- did: prompt_toolkit REPL (`patch_stdout` is `prompt_toolkit.patch_stdout`, not `patch_output`),
  key bindings (Enter submits, `\` continues, Alt+Enter/Ctrl-J newline, Ctrl-D/Ctrl-C exit on an
  empty buffer), slash commands, SIGINT→task.cancel during turns only, `StatusModel` + three
  renderers, `StatusBar` last-line protocol; 98 tests
- learned: a scripted pty (`script -q /dev/null`) is enough to smoke-test the REPL without a
  real terminal (CPR warnings are harmless); ruff's RUF001 flags the `›` prompt glyph — noqa;
  cancelling the consumer task is caught inside the async generator (`run_turn`), which then
  yields `TurnFinished(cancelled=True)` normally — the task completes, no re-raise needed
- broke: a test REPL whose scripted input ran out looped forever on empty input (now exits)
- next: phase 4 — sessions: resume/repair, `metro sessions`, cost from `[prices]`

## 2026-11-29 — phase 4: sessions + cost
- did: session scan/list/find, replay with compaction records, tail repair, `--resume/--continue`,
  REPL `/resume` `/sessions`, `metro sessions` (table / `--dump` / `--usage`), cost aggregation;
  adaptive thinking on by default for zai; 104 tests
- learned: GLM-5.4 without `thinking` dumps its chain of thought into the *text* stream — the
  fix is the API's adaptive thinking (signed blocks, rendered dim), not prompt engineering;
  `Message.from_dict` must keep `stop_reason`/`usage` as `None` when absent, otherwise a replayed
  transcript is not equal to the live one; argparse `--continue` needs `dest=` (`continue` is a
  Python keyword, so `args.continue` is a syntax error)
- broke: `sent[0]` in a test (the first user message has no tool results)
- next: phase 5 — compaction (`compact.py`), then MCP

## 2026-11-29 — phase 5: compaction
- did: `Compactor` (threshold, boundary-safe split, fast-model summary, record/replay),
  `/compact [focus]`, summary usage priced on the fast model; 110 tests; live: `compacted 9.1k → 1.2k`
- learned: `retry_call`'s `sleep` default must be resolved per call — a default arg bound at
  definition time defeats test monkeypatching (the suite took 35 s until I noticed); the footer's
  `ctx` was showing the turn's *summed* tokens — `TurnFinished.context_used` now carries the real
  number; a background `metro` run hung for 8 minutes in `sys.stdin.read()` because stdin was an
  idle open pipe — `_piped_stdin` now drains with `select` and a 200 ms idle timeout
- broke: the compaction test expectations (compaction fires after the first over-threshold
  response, not at turn start, so the kept tail includes the new user message and its tool pair)
- next: phase 6 — MCP client (mcp 2.x `Client`), Claude config import, `metro mcp telegram`

## 2026-11-29 — phase 6: MCP + Claude config import + metro mcp telegram
- did: `MCPManager` on the mcp 2.x `Client(stdio_client(...))` path, Claude config import (user +
  local scope + `.mcp.json`), `/mcp`, `metro mcp telegram` (send/edit, `--poll` tools),
  `telegram_api.py`; 120 tests; live: imported the 3 stdio servers verbatim, drove the user's
  existing telegram server and metro's own `--poll` server through metro's client
- learned: the anyio cancel-scope rule above (cost one debug round); `ToolError` lives in
  `mcp.server.mcpserver.exceptions`; `MCPServer.run(transport="stdio")` is the whole stdio server;
  the SDK wraps plain tool returns as `{"result": …}` in `structured_content`; in tests,
  `CLAUDE_CONFIG_DIR` isolates `~/.claude` but NOT `~/.claude.json` — the test run spawned the
  user's real MCP servers until the lookup learned about the env var
- broke: markdown fences lost/gained newlines; `TELEGRAM_HTTP_PROXY` is set in the user's shell
  and overrode a test's `HTTPS_PROXY`
- next: phase 7 — `metro telegram` front-end (chat-bound sessions, status message, buttons)

## 2026-11-29 — phase 7: telegram front-end
- did: `TelegramFrontend` + `MCPBus` (private `metro mcp telegram --poll` child), commands, live
  status, permission buttons, `/stop`, bindings file, `post_status`/`ask_permission` server tools;
  127 tests on a fake bus
- learned: a dict pushed where a list of updates was expected made the poll loop iterate the
  dict's *keys* and crash silently inside the task — tests must shape fakes exactly like the
  wire; `asyncio.create_task` results must be kept referenced or the loop may drop them (RUF006
  is right); late-binding lambdas in `except` blocks lose `e` once ruff strips the unused name —
  bind `msg = str(e)` first; `main(["telegram"])` became a *real* verb and, with the user's
  `TELEGRAM_BOT_TOKEN` in the shell, started polling Telegram from inside the test run
- broke: `StatusModel(frontend=…)` (no such field); test tool schemas not matching call inputs
- next: phase 8 — dogfood (metro reviews its own README/CLI), live Telegram once the user has a
  second bot token

## 2026-11-29 — phase 8: dogfood
- did: metro (one-shot, default ask mode, read-only tools auto-allowed) reviewed README vs
  cli.py/repl.py on the real loop: 4 api turns, 72.5k in / 42.2k cached, 46 s; fixed `/help`,
  added a Usage section; 127 tests
- learned: dogfooding found real doc drift in one run; GLM-5.4 still puts some reasoning into the
  text channel on longer tasks even with adaptive thinking on (model behaviour, not harness);
  the live Telegram run is blocked on a second bot token (one poller per token)
- broke: nothing this phase
- next: user creates `METRO_BOT_TOKEN` → `metro telegram --allow <chat_id>` live check; then the
  "Later" list (subagents, hooks, OpenAI-compatible adapter, http MCP, daemon mode)

## 2026-11-29 — review + verify + tests
- did: full review (standard `code-review` agent + OCR delegate pass, 34/34 reviewable files
  covered), every finding reproduced with a test before fixing; 141 tests (14 new)
- fixed (confirmed by tests): bare `metro` could not reach the REPL (leftover empty-prompt check
  from phase 4 — the Phase-3 pty check predated it); `-p` had never actually been added (the
  "unrecognized arguments: -p" I had blamed on the safety gate); `/clear`+`/resume` closed only
  the provider — MCP servers leaked, the new runtime's MCP never connected, the model kept the
  old numbers and `/retry` re-sent the previous session's prompt; `/compact` was not Ctrl-C
  safe and did not refresh ctx; five bash allow-rule bypasses (newline, `&`, `$(...)` inside
  double quotes, backticks, redirects) plus `find -delete` and a false deny on quoted `;`;
  the bash tool hung forever when a background child outlived the shell; `pause_turn` with
  tool calls broke the pairing invariant; `keep_turns=0`; Telegram learned any first chat
- learned: double quotes do NOT suppress `$(...)` in shells — only single quotes do, so the
  complexity scan must treat `"` as transparent; `str.replace("", x)` inserts x between every
  character (a reversed `s[a:b]` slice is `""` — it shredded repl.py in the working tree; git
  checkout saved it); the cache-pricing test expectation must exclude cache reads
- next: live Telegram once the user has `METRO_BOT_TOKEN`

## 2026-11-29 — first real REPL run (user-reported)
- did: three fixes from the user's first interactive run — `TypeError: unhashable type: 'list'`
  (codegraph declares `"type": ["string", "null"]`; the validator hashed the type), the status
  bar corrupting the terminal (it relied on `\x1b[s`/`\x1b[u` cursor save/restore, which the
  user's terminal does not honour), and the permission prompt being invisible (the 10 Hz status
  ticker overwrote its row); plus EOF/Ctrl-D at a prompt no longer crashes the REPL; 145 tests
- learned: JSON-Schema `type` may be an array — never use it as a dict key; cursor
  save/restore is not portable — the status bar now uses a scratch row (`CR + EL` only) and
  only redraws at line boundaries; anything that writes to the terminal itself (a prompt)
  must suspend the bar; the pty harness (`script`) sends EOF, which surfaced the EOFError crash
- next: user re-runs the REPL; the dogfood task ("change the status bar bg colour") is theirs

## 2026-11-29 — interactive REPL, round 2: live prompt, markdown, auto mode
- did: rewrote the REPL around a prompt that stays live during turns (`patch_stdout` keeps the
  toolbar as the last line; Enter queues; Ctrl-C binding cancels; y/n/a at the prompt), markdown
  rendering of replies (buffered per message), auto mode (`AutoModeClassifier` on the ask bucket,
  `auto_mode_model` per provider), optional-null arguments; 153 tests; live: classifier approved
  `git -C … log` ("Read-only git log outside working directory"), markdown heading + bullets
- learned: a status bar that must survive scrolling text is a screen-ownership problem — the
  only portable answer here is prompt_toolkit's own prompt + `patch_stdout`; a scripted pty can
  deliver Enter as `\n` (icrnl before raw mode) so the first CR becomes a continuation line —
  harness artifact, not a bug; models send `null` for optional arguments — treat it as absent;
  the classifier prompt must say "outside the working directory" explicitly or it asks
- broke: the type-array validator rejected `"timeout": null` on the first live auto-mode call
- next: user re-runs; tune the classifier prompt on real verdicts; bg colour for the toolbar

## 2026-11-29 — ESC printed as `?` in the REPL
- did: `patch_stdout(raw=True)` + `render.safe_text` (CSI/OSC sequences and C0/C1 controls stripped
  from every event string and the `/mcp` summary); a regression test pins `raw=True`, a pty smoke
  test shows `hello \x1b[1mworld\x1b[0m` landing as real ESC; 156 tests
- learned: `patch_stdout()` defaults to `raw=False`, whose path is `Vt100_Output.write` =
  `data.replace("\x1b", "?")` — the proxy is for plain text; a program printing its own ANSI must
  opt into raw, and then owes the terminal its own sanitising (coloured tool output would otherwise
  be executed). `Printer.message()` is fed pre-styled text by the REPL, so it cannot be the sink —
  the event path is
- broke: the user's first real REPL run (every style printed as `?[2m…?[0m`); the suite never
  noticed because `ScriptedRepl` overrides `_prompt`, so `patch_stdout` itself was never exercised
- next: user re-runs the REPL; the status-bar bg colour task is still open (metro's own attempt
  was cancelled)

## 2026-11-29 — status bar theme (dogfood task: "change statusbar bg to dark, make it customizable")
- did: `[status]` config table (`bg` + per-segment style overrides) → `StatusTheme`; the REPL
  hands `Style({"bottom-toolbar": "bg:… noreverse"})` to `PromptSession(style=…)`; first cut
  defaulted to a dark `#262626` bg, the user then asked for *no* separate bg at all — default is
  now plain coloured text (`noreverse` only), `bg` stays an opt-in; `render_toolbar(theme=)`;
  `--no-status` now actually hides the REPL toolbar (the flag was lost in the toolbar rewrite);
  159 tests; verified in a real pty (bg path: every toolbar cell carries the bg and the row is
  padded to full width; default: no bg codes, no reverse video)
- learned: prompt_toolkit's default UI style paints `bottom-toolbar` with `reverse` — on a dark
  terminal that is a bright strip, the "bg" the user saw; a user `Style` is merged *after* the
  defaults and later rules win per attribute, so an unmentioned attribute stays inherited —
  `noreverse` must be explicit; `Window._apply_style` fills the window's whole area with its
  class style before the body is drawn, so a row-wide bg needs no padding in the fragments;
  "dark bg" was my reading of a complaint about the reverse strip — the actual wish was "just
  coloured text"; ask before inventing a default look;
  macOS `script` reads the controlling tty, not stdin — a pty harness needs `pty.openpty()`
  and must answer `\x1b[6n` (CPR) or `renderer_height_is_known` stays False and the toolbar
  is hidden
- broke: nothing in the product; two harness attempts (a `tuple` where prompt_toolkit wants
  `Size(rows, columns)`, an unanswered CPR)
- next: user re-runs the REPL; a `/status` command for live theme switching if editing the toml
  + restart turns out to be too slow

## 2026-11-29 — thinking erased itself; running line + Ctrl-O
- did: thinking is buffered in `Printer` and never written token-by-token; collapsed (default)
  shows a dim running line above the prompt via a callable `message` (`_split_multiline_prompt`
  gives the row above the input for free), Ctrl-O expands to grey markdown per complete paragraph
  (blank line outside a fence, or a closing fence); the Allow question is bold yellow; 167 tests;
  tmux capture: no thinking in the scrollback when collapsed, full text when expanded
- learned: under `patch_stdout` a write without a trailing newline lands on the prompt's row, the
  renderer redraws the prompt at the cursor but moves rows with `\r\n` (absolute column 0), so
  the next erase (`CR + erase-down` from the prompt's column) wipes that row — consecutive
  thinking batches overwrote each other and only the last flush of each paragraph survived
  (tmux `pipe-pane` showed the exact sequence). pyte alone never reproduces it: it needs CPR
  answers fed back and the real prompt redraw cycle. Also: `patch_stdout()` defaults to
  `raw=False`, whose `Vt100_Output.write` is `data.replace("\x1b", "?")` (the earlier `?[2m` bug)
- broke: the thinking stream erased itself on the user's run; the suite never noticed because
  `ScriptedRepl` overrides `_prompt`, so `patch_stdout` itself was never exercised
- next: user re-runs the REPL; the status-bar bg colour task is in flight in another session

## 2026-11-29 — bottom prompt + rules + command queue (finishing metro's run)
- did: metro's in-flight `_BottomPromptSession` (prompt at the screen bottom, filler Window above,
  CPR-gated) reviewed and finished: `─` rules above and below the input row (the upper one inside
  the main input container, so the thinking line stays outside), a layout regression test, README
  rows; Enter during a turn now queues prompts, skills *and* slash commands — `_drain` (the turn
  task) runs them in order through one dispatcher `_run_input`; `/queue` lists, `/queue clear`
  drops, the toolbar shows `N queued`; 171 tests; tmux: idle and mid-turn frames captured
- learned: metro burned its whole 50-turn budget (110k output tokens) trying to verify the layout
  through a pyte+CPR harness that never showed the real effect — six edit → harness → re-edit
  cycles; the same layout renders correctly in a real tmux pane first time. A layout/visual change
  is verified by capturing a real pane (`tmux capture-pane`), not by a pure-python emulator.
  Also: `HSplit` keeps its rows in `.children` (a list), not `.content`; `Application.exit()`
  raises when the app is not running; pytest's tmp dir name leaks into the toolbar's cwd segment
- broke: nothing in the product; two harness attempts (Ctrl-D during a turn exits the REPL, a pane
  that closes with its child loses the scrollback)
- next: user re-runs the REPL; the max-turns dead end could become a "continue?" ask at the prompt

## 2026-11-29 — review pass on the whole diff (standard + OCR)
- did: five reviewers over `git diff HEAD` plus the OCR delegate rules; every finding fixed with a
  test: `[status]` now merges across config layers, the grey markdown write ends in a newline,
  `thinking_line` is display-width aware and handles width 1, `_paragraph_end` follows CommonMark
  fence rules (~~~ , info strings, indented fences), the CPR gate is closed on the first prompt
  (`NOT_SUPPORTED` instead of `!= SUPPORTED`), `/queue` dispatches at once mid-turn, input typed
  during `/compact` drains after it, a Ctrl-C mid-swap waits for the swap, the filler's preferred
  height keeps the done-state render in place on Enter; 178 tests
- learned: a queued `/clear` closed MCP servers from the drain task while the prompt task had
  opened them — anyio's "exit cancel scope in a different task" silently killed the live prompt
  and leaked the servers (the fixture has zero servers, so the suite never saw it); `MCPManager`
  now owns the servers in one task (`_owned`). Shielding `_rebuild` moved the `current_task()`
  check into the inner task, where it is no longer the drain — `_wait_idle` then gathered the
  drain that was waiting on it: a hang, found by the faulthandler timeout, not by an assertion.
  The done-state render uses *preferred* heights, so a preferred-0 filler teleports the accepted
  line to the layout's top row
- broke: nothing shipped; two review rounds caught a deadlock and a cross-task cancel-scope bug
  of my own
- next: user re-runs the REPL; consider a "continue?" ask at the max-turns limit

## 2026-11-29 — thinking pane instead of printed thinking; ANSI code theme
- did: the REPL no longer prints thinking at all — the prompt `message` shows a pane built from
  `Printer.thinking_lines` (the turn's text kept in `thinking_all` until the next `TurnStarted`):
  one dim tail line, Ctrl-O → up to half the spare rows with headings/bullets/code as plain
  structure, column-aware wrapping (CJK counts twice); the toggle note is gone; markdown code
  blocks use the terminal palette (`[markdown] code_theme`, default `ansi_dark`) instead of
  monokai's fixed RGB; 181 tests; tmux: collapsed → expanded → collapsed → persists after the turn
- learned: "expand/collapse" is only honest for layout — once text is in the scrollback it cannot
  be taken back, so the first cut (printed paragraphs) could not satisfy "Ctrl-O collapses
  previous thinking" and its note landed as a transcript line instead of the last row;
  `textwrap` counts characters, not display columns, so wide text still wrapped the pane rows;
  rich's `Markdown(code_theme=…)` is all it takes to leave monokai
- broke: nothing shipped
- next: user re-runs the REPL; maybe a pane that is scrollable (PgUp/PgDn) when expanded

## 2026-11-29 — effort level (Ctrl-T), and metro's second max-turns run
- did: `effort` per provider (`[providers.<name>] effort`, `--effort`, default `high`) sent as
  `output_config.effort` on every streamed request; Ctrl-T cycles low→medium→high→xhigh→max,
  `/effort [level]` sets, the toolbar shows `effort <level>` (yellow at max); `complete()` (the
  classifier, compaction summaries) pinned to low; 188 tests incl. metro's bullet-recolour tests
- learned: Z.ai's Anthropic endpoint accepts `output_config.effort` and it matters — probed with a
  tiny request: `max` produced 56 output tokens with real thinking, baseline and `low` 4 tokens.
  metro's second max-turns run (prompt "what is in my status bar", then a bullet-recolour feature)
  was not a loop: ~50 distinct single-call steps for a medium feature, 4 turns wasted on
  `edit_file` without `path`, 2 on "modified since read" conflicts with my own concurrent edits.
  The budget, not the logic, is the problem for a one-call-per-turn model on medium tasks
- next: raise `max_turns` or make the limit a "continue?" ask; metro left `tests/fixtures/_pty.py`
  (works) without the `tests/test_pty.py` its docstring promises

## 2026-11-29 — no turn cap; metro's leftover finished
- did: `max_turns` is optional and off by default (`--max-turns` opts in); metro's bullet-recolour
  feature kept (one atomic in-place rewrite, size-guarded), its pty harness wired into the suite
  as `tests/test_pty.py` (the real prompt_toolkit + patch_stdout path, CPR answered from the
  emulated screen); bash non-zero exits are now `is_error` (the red bullet never fired for
  `false` — metro's run ended while investigating exactly that); 190 tests
- learned: the first pty test showed two green bullets — `[exit 1]` was text, not an error, and
  the model was never told the call failed; an emulated terminal (pyte) records colours, so a
  recolour is testable end-to-end. A cap of 50 turns on a one-call-per-turn model is a budget
  for a small task, not a safety net — Ctrl-C is the real brake
- next: user re-runs the REPL; consider a "N api turns, Ctrl-T effort, Ctrl-O thinking" hint in
  the banner

## 2026-11-29 — status bar in Claude Code's palette
- did: the toolbar follows `~/.claude/statusline-command.sh`: bold green `✻`, plain cyan cwd,
  bold blue `git:(` + uncoloured branch + red `)`, bold yellow `✗`, bold cyan model, bold magenta
  `effort` (every level), context used as a bare bold yellow `NN%` (was a dim `ctx NN%`); one
  `_STYLES` table (SGR code + prompt_toolkit name) replaces the per-renderer colour dicts and
  `Seg.bold`; `StatusModel.resume_from(loop)` seeds the REPL and Telegram models so a resumed
  session shows its ctx % and totals before the first turn ends
- learned: prompt_toolkit emits `ansigreen bold` as `\x1b[0;32;1m` — colour first, bold after,
  leading `0;` — so the plain `ansi*` names give the same codes as the shell script's `1;32`
  (the old theme mixed `ansibrightgreen`/`ansibrightred` with plain cyan/yellow). A theme
  override's own `bold`/`nobold` must win over the segment's flag, else `cyan = "#0ff nobold"`
  became `nobold bold`. Another session was editing `repl.py`/`test_repl.py` in this tree while
  I worked — anchored `edit_file` replacements, never whole-file writes
- broke: nothing; one of their in-progress tests (`Allow?` layout row, transcript view) fails
  independently of this change
- next: the user looks at the bar in a real terminal (iTerm2 bright-bold setting); maybe a red
  context % once compaction is near

## 2026-11-29 — bold `> ` prompts, Ctrl-O transcript viewer, permission row in the layout
- did: accepted inputs echoed as bold `> ` lines (`erase_when_done` wipes the input block);
  Ctrl-O opens `transcript.py` — the whole session rendered from `loop.messages` (prompts, full
  thinking, calls with results, the live turn) on the alternate screen, scrollable, q/Ctrl-O
  closes, the typed draft survives via `prompt_async(default=…)`; the half-screen thinking pane
  is gone (one tail line stays); the permission question is a bold-yellow layout row above the
  input instead of a printed line; 196 tests; tmux captures for all three
- learned: a layout fragment's style is a prompt_toolkit string — an ANSI code there crashes
  the renderer ("Wrong color format"), and StringIO tests never render fragments, so only the
  real pane showed it. Replacing a test by slicing a file from its name to the next test is a
  trap: the slice ran to the end of the file and silently dropped six tests (caught by diffing
  test names against HEAD). `prompt_async(default=…)` is the clean way to hand a draft back
- next: user re-runs the REPL; maybe a `/transcript` command and search inside the viewer

## 2026-11-29 — vim keys, effort slider, hint row, transcript renders markdown
- did: `thinking_lines`'s reducer became `plain_markdown` and the transcript viewer renders
  thinking and answers with it (no backticks/###/fences); vim editing by default, `j`/`k` history
  in normal mode, Ctrl-T opens an effort slider row (h/l, Enter, Esc), Shift+Tab cycles the
  permission mode, a hint row under the toolbar shows `vim normal mode` + the mode; 200 tests;
  tmux captures for the footer, slider, Shift+Tab and k/j history
- learned: prompt_toolkit filters take no argument — evaluate them inside `set_app(app)` in
  tests; `vi_navigation_mode` is the filter name here (not `in_vi_navigation_mode`); a new layout
  row shifts every row-index assertion in the pty test (and scrolls the first bullet off a 10-row
  screen) — assert relative to the `›` row; writing files after a failing assert in the same
  script silently skips the write — do the source edit and the test edit as separate scripts
- next: user re-runs the REPL; maybe `h`/`l` horizontal scroll in the viewer

## 2026-11-29 — the effort slider becomes a popup
- did: Ctrl-T's slider moved from a prompt row to a modal `Float` (`widgets.py`: a 41x4 box —
  labels over a track with the knob under the pick, the title in the top border, the key hint
  in the bottom one — as a full-width Window with the box centred per render, floated with
  `left=right=bottom=0` over the input block's own `FloatContainer`: it covers the input, the
  lower rule, the toolbar and the hint row, blank flanks, nothing scrolls); h/l/arrows move the
  pick, Enter sets, Esc/Ctrl-C cancel, `Keys.Any` swallows everything else, the other bindings
  carry `~slider`, the input cursor is hidden while open; pty scenario `--slider` +
  `tests/test_widgets.py`; 205 tests
- learned: a `Float` cannot leave the layout region, and in a `patch_stdout` REPL that region
  ends where the scrolled output begins (`rows_above_layout = rows - last_height`) — the
  filler above the block is whatever is left of the screen, zero rows once output has filled
  it. My first pty test passed only because it ran right after the short banner; a mid-turn
  run showed the box clipped to its top border. The block is the one area that always exists,
  so the popup covers it instead of floating above it (the first dump also showed the block's
  own text beside a 41-cell float: a narrower float cannot blank its flanks — go full width
  and centre inside). `KeyProcessor` calls `matches[-1]`: within one `KeyBindings` the later
  registration wins and a specific key beats `Keys.Any` (verified: `['any', 'enter']` for
  Enter) — the `~slider` guards are still explicit. A lone ESC is buffered by the vt100 parser
  until the next byte or `flush_keys()`, so the pty harness waits with a settle time.
  `ruff --fix --select RUF100` strips `noqa: RUF001` because the suppressed rule is not
  selected — never narrow `--select` when fixing unused noqas. `PromptSession` has no
  `default_buffer_control`; the control is `app.layout.current_control`
- broke: a save from the concurrent vim-keys session dropped two of my import lines (its
  editor buffer was older than the file) — re-added; its slider-row test and the filler
  `isinstance(…, Window)` assertion were rewritten for the popup
- next: the user looks at the box in a real terminal (ambiguous-width `●`/`━`); maybe the same
  popup for the model picker (`/model`)

## 2026-11-29 — tool lines un-greyed, auto-allows silent, ripgrep nudge
- did: tool call and result lines in the normal colour (notes stay dim; the transcript viewer's
  `⎿` rows too); `⚡ auto-allowed` is no longer printed (a denial still is); the environment
  block and the bash/grep tool descriptions name `rg` when it is installed; metro's float
  slider (`widgets.py`) kept from its own turn; 207 tests
- learned: metro's own tests pinned the dim preview, which is what a pinned string is for — the
  colour change was a two-line edit plus four expectation lines. Two agents on one file is still
  a bad idea: the tree was broken at startup for a while during metro's turn, and only its
  `turn_end` made it safe to continue
- next: user re-runs the REPL
