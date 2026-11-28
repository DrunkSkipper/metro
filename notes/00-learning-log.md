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
