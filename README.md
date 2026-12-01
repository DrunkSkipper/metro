# metro

**Goal:** a from-scratch LLM agent harness — a Claude-Code-style terminal coding agent for daily use
on my own repos, also drivable from Telegram (no tmux send-keys bridge, no Stop-hook pending markers).
Same CLAUDE.md instructions, memory, skills and MCP servers as Claude Code, so both tools share one
setup. Built by me, for me.

## Architecture

```
 terminal ── REPL (prompt_toolkit + status line)     Telegram ── metro telegram (headless)
     │ input                                   │            │ poll / send / edit / callback (MCP tool calls)
     ▼                                         │            ▼
   cli.py ────────────────► repl.py + layout.py + commands.py      telegram_ui.py
                                + render.py + text.py + status.py
     │                                         │            │
     ▼                                         ▼ UIEvents   ▼
   loop.py  AgentLoop.run_turn()  ◄────────────────────────────┘
     ├─► provider/       Provider protocol → AnthropicProvider (SDK streaming, cache_control, retries)
     ├─► compact.py      token metering, trigger, split point, fast-model summary
     ├─► permissions.py  pure rules → Allow | Deny | Ask (ask callback injected per frontend)
     ├─► tools/          files, search, bash, Skill (+ MCPTool wrappers) → ToolOutput
     ├─► skills.py       instructions.py   (CLAUDE.md hierarchy, rules, memory dir) → prompts.py
     ├─► session.py      JSONL transcript, resume repair, usage + cost totals
     ├─► mcp_client.py   MCPManager: stdio Client per server; imports ~/.claude.json + .mcp.json
     └─► telegram_mcp.py `metro mcp telegram [--poll]`: the Telegram MCP server
                              └─► telegram_api.py  Bot API over httpx2, markdown→HTML, 3800-char splits
   config.py — ~/.config/metro/config.toml (${VAR}, flag overrides, key resolution, prices)
   types.py  — the only shared vocabulary; loop/session/compact/UI never import `anthropic`
```

The model **proposes** tool calls; **code decides the risk** (permissions), owns the loop, and keeps
the transcript valid (every `tool_use` gets exactly one `tool_result`, even on error, denial or Ctrl-C).

## Usage

Install: `uv tool install -e .` puts `metro` on the PATH from this checkout (`uv tool install .` for a
copy; the `-e` keeps the self-modification block active, since `own_checkout` finds the repo). `make build`
freezes it with PyInstaller (`metro.spec`, entry `src/metro/__main__.py`) into one `dist/metro` with the
interpreter bundled — per OS/arch, self-editing off, the Telegram poller launched through
`metro mcp telegram --poll` — and `make install` (or `sudo make install PREFIX=/usr/local`) copies it into
place. Colours: `[ui] theme = "monokai"` (the default — a whole scheme: `#f8f8f2` text on the `#272822`
ground, tool names in the function green, the model's markdown in the same palette; `terminal` is the
basic-ANSI look with no ground), `[themes.<name>]` with `extends = "…"` and any role (`fg`, `bg`, `accent`,
`tool`, `ok`, `error`, `warn`, `dim`, `prompt_bg`, `diff_*`, `code_theme`) defines or overrides one, `/theme`
lists and switches for the session. 24-bit when `COLORTERM` says so, else the nearest xterm-256 entry.

```
metro "prompt"                     one-shot in the cwd (piped stdin is appended to the prompt)
metro                              REPL when stdin is a TTY — on a fresh page (the shell's scrolls into the
                                   scrollback; `--no-clear` keeps it above)
metro --resume [ID|"prompt"]        resume a session (id or prefix); no id = the latest for this cwd
                                   (the REPL's last line names the session; `metro sessions` lists them)
metro sessions [--cwd] [--limit N] [<id> [--dump|--usage]]
metro doctor                       live provider compatibility report
metro mcp telegram [--poll]        the Telegram MCP server (register in Claude Code without --poll)
metro telegram [--cwd DIR] [--allow CHAT_ID]…   headless, driven from Telegram
```

Flags: `--provider` `--model` `--base-url` `--max-tokens` `--effort low|medium|high|xhigh|max`
`--max-turns` `-p/--permission-mode auto|ask|yolo`
`--no-mcp` `--no-hooks` `--no-status` `--config FILE` `--cwd DIR` `--version`. `doctor` and `telegram` reuse the
same parser (`--resume` and a prompt are ignored there). Hooks — Claude Code's, from the same
settings files — are a section below.

REPL: the prompt stays live during turns, at the bottom of the screen just above the toolbar and
outlined by a rule above and below the input row — text scrolls above it and the toolbar is the
status line. Enter during a turn: a prompt (a skill included) joins the running turn — echoed at
once with `(joins the running turn)`, the model reads it with the next tool results, and if the
turn ends first it runs as the next turn; a command queues behind the turn, in order, silently —
the toolbar shows `N queued`, the bold `> ` line comes when the drain dispatches it, so a command
dropped with the queue never was in the transcript;
`/queue` lists both kinds and `/queue clear` drops them — both act at once, even mid-turn — and Ctrl-C cancels the turn together with the queue and the pending prompts. `/help /exit /quit /clear /compact [focus] /usage
/skills /permissions /model <id> /effort [level] /theme [name] /agents /reload /retry /sessions /resume [id] /mcp
/queue [clear] /btw <question>` and `/<skill-name> args` load a skill. `/btw <question>` asks a
side question outside the session — the same instructions and model, no tools, no transcript: the
answer prints like a turn's and nothing is kept (its one usage line is the only record). Typing `/`
opens a completion list above the input's rule — up to six rows of commands with their
descriptions, skills, and the values `/effort` `/keys` `/queue` `/resume` `/model` take; the output
above gives way while it is open — that narrows as you type: Tab / ↑ / ↓ put a pick into the
input, Enter runs it, Backspace widens the list. Ctrl-T opens the effort slider
popup over the prompt (`h`/`l`/arrows move, Enter sets, Esc cancels); Ctrl-O opens the transcript; Shift+Tab cycles auto → ask →
yolo. While sub-agents are in flight a row under the hint row lists them (state glyph, number,
description, steps, age); Ctrl-A or `/agents` opens their menu over the prompt: `j`/`k` select,
Enter shows that sub-agent's transcript in the viewer, `p` pauses it (no step starts until `p`
again resumes it; the parent's turn waits on its call like on any tool) and `x` cancels it (its
call answers `[sub-agent cancelled by the user]`, the parent goes on — Ctrl-C would cancel both),
Esc closes. Vim keys by default: Esc enters normal mode (`h j k l`, and `j` / `k` walk the prompt
history on a one-line prompt, as in zsh) — `i` returns to typing; `[repl] editing_mode = "emacs"`
or `/keys emacs` switches back. The prompt's lower rule carries vim's mode in vim's own words
(`─ -- INSERT -- ───…`, `-- NORMAL --`, `-- REPLACE --`; nothing under emacs); a hint row under
the toolbar shows the permission mode. Enter submits (trailing `\` continues the line, Alt+Enter /
Ctrl-J insert a newline), Ctrl-D exits, Ctrl-C cancels the running turn (or exits on an empty
prompt) and also clears a non-empty input line; permission asks are answered at the prompt with
`y` / `n` / `a` (always, this session).
Replies render as markdown in the theme's colours — headings, links and bullets in the accent, inline
code in `ok` on the prompt ground, quotes dim, code blocks in the theme's Pygments style (`monokai` by
default; `[markdown] code_theme` overrides: `ansi_dark` for the terminal's own palette, `ansi_light`, any
style name); a line of the answer ending in `?` — the question to you — is bold (strong tokens added
to rich's parsed markdown, so no `**` in the text clashes; Telegram gets one `<b>`). The model's
thinking is a pane above the prompt, not output: one dim line with its latest text, which stays
after the turn and is never printed. Tool call lines and their results are printed in the normal
colour, the call as `● name(args)` — Claude Code's shape, the name in the theme's tool colour, in the
Ctrl-O transcript too — its duration
on its own dim line under the result and a blank line after the execution (after each `✻` thought
entry too, in one-shot and the transcript); only notes like `⚡ auto-denied` or `· truncated`
are dim; an auto-allowed call prints nothing. Everything metro prints sits on the theme's ground
(`bg`, every row padded to the width) in its text colour (`fg`), the prompt block included; a theme
with neither (`terminal`) leaves the terminal's own. Accepted prompts become bold `> ` lines on the theme's prompt ground — a bar across the width,
marking the running prompt (the input block is erased on accept), so prompts stand out in the
scrollback. Ctrl-O opens the
full transcript on the alternate screen — every prompt, the complete thinking behind a cyan `✻`,
each call with its result, the turn in progress; model text and thinking are rendered as markdown
in colour, like the answers — moved with vim's normal-mode keys: `j k h l`, `gg` / `G`, `{ }`
between the blocks, `Ctrl-D/U`, `Ctrl-F/B`, `H M L`, `zt zz zb`, counts (`5j`) — the footer is the
title and the quit hint, no key list; `q` / Ctrl-O returns to the prompt with whatever was typed intact. A permission question
is a yellow row directly above the input, never a printed line, so it is always the last thing
before the prompt.

Status bar: the REPL toolbar is coloured text on the terminal's own background — no bar
background, no reverse video (prompt_toolkit's default is `reverse`); `--no-status` hides it.
It wears Claude Code's status line palette: bold green `✻`, cyan cwd, bold blue `git:(` around
an uncoloured branch and a red `)`, bold yellow `✗`, bold cyan model, bold magenta `effort`, and
the context used as a bare bold yellow `12%` (`used/limit` is added once it reaches 80 %); a
resumed session shows its context % and totals from the first prompt. A running call shows as
`⏵ executing <tool>` — the bar names the tool, the call line has the arguments; tokens are `↓ in
· ↑ out` with `cache` after them.
`[status]` in config.toml customizes it: `green` `cyan` `blue` `yellow` `red` `magenta` `dim`
`plain` `bold` override the segment styles (full prompt_toolkit style strings; a segment's own
bold is kept unless the override says `bold` / `nobold`), and `bg` opts into a bar
background (`#rgb` / `#rrggbb`, `ansi…` palette names, Pygments colour names; `""` or
`"default"` = none):

```toml
[status]
cyan = "#66d9ef bold"
# bg = "#111111"

[markdown]
code_theme = "ansi_dark"   # or ansi_light, monokai, dracula, …
```

Effort (`[providers.<name>] effort`, default `high`; `--effort`; Ctrl-T opens a slider popup
over the prompt — `h`/`l`/arrows move, Enter sets, Esc cancels — and `/effort [level]` sets it
directly; the toolbar shows the level): sent as
`output_config.effort` (`low` `medium` `high` `xhigh` `max`, the API's own set) alongside
adaptive thinking, on Anthropic and on Z.ai's endpoint alike; the classifier and compaction
summaries always run at `low`.

Permission modes (`-p`, config `permission_mode`):
- `auto` (default) — static rules first (deny > allow > session grants > class default); only the
  calls the rules would *ask* about go to a classifier model that answers allow / ask / deny.
  Every verdict is printed (`⚡ auto-allowed: …` / `⚡ auto-denied: …`). Classifier failures fall
  back to asking. The model is `[providers.<name>] auto_mode_model`, or the main model when empty.
- `ask` — always prompt for risky calls.
- `yolo` — never ask.

Telegram: `/start /new /cd <dir> /mode auto|ask|yolo /stop /status /usage /sessions /resume <id> /help`
and `/skill args`; a message written as one `> ` quote block is unwrapped (the Claude-to-Claude
prompt convention). metro needs its **own** bot token (`METRO_BOT_TOKEN`): Telegram allows one
long-poller per token, so the old bridge and `metro telegram` cannot share a bot.

## Phases

### Phase 0 — bootstrap ✅
- [x] repo (git `main`), uv package scaffold, `.gitignore`, Makefile, README, learning log, secrets policy

### Phase 1 — provider + types + instructions/memory + `metro doctor` ✅
- [x] `types.py` (provider-neutral blocks/messages/events), `prompts.py`, `instructions.py`
      (CLAUDE.md hierarchy + rules + @imports + memory dir/contract), `config.py`
- [x] `provider/` — `Provider` protocol, `AnthropicProvider` (streaming, conversion, metro-owned
      retries), one-shot `metro "prompt"`; full `AgentLoop` with the pairing guard (tools arrive next)
- [x] `metro doctor` — live provider compatibility probe + instruction/memory sizes
- [x] minimal append-only `session.py` (records written; resume arrives in phase 4)

### Phase 2 — tools + permissions + skills ✅
- [x] `tools/` — read/write/update/list, glob/grep (rg with pure-Python fallback), bash (own process
      group, timeout + cancel kill the group, truncation), `Skill`, `Agent` (sub-agents: read-only
      tools, own transcript, `max_agents` = 4 at a time, usage in the turn's totals)
- [x] full loop: permissions first in model order, read-only calls concurrent, `finally` guard
- [x] `permissions.py` — deny > allow > session grants > class default; segment-based bash prefixes
- [x] `skills.py` — user/project/plugin discovery, frontmatter parser, `Skill` tool, `/name args`

### Phase 3 — REPL + status line ✅
- [x] `repl.py`/`render.py` — prompt_toolkit + ANSI rendering, slash commands (`/help /exit /clear
      /usage /skills /permissions /model /reload /retry` + `/skill args`), Ctrl-C cancels the turn
      (a `c-c` binding; second Ctrl-C skips the bash grace wait), `patch_stdout` keeps prompt and
      output apart
- [x] `status.py` — one `StatusModel`, two renderers: bottom toolbar while prompting (colours
      from `[status]` / `StatusTheme`; the toolbar *is* the status line — the scratch-row
      `StatusBar` of this phase and its OSC title were removed on 2026-12-01, no frontend attached
      them), Telegram text; cost segment

### Phase 4 — sessions + cost ✅
- [x] resume/repair (`--resume <id>|latest`, `--continue`, REPL `/resume`, `/sessions`), orphaned
      `tool_use` tail gets "Interrupted" results; `read_files` is *not* restored (re-read before edit)
- [x] `metro sessions [--cwd] [--limit N] [<id> [--dump|--usage]]` — rich table, transcript dump
- [x] `[prices.<model>]` → `Usage.cost_usd` at `turn_end`, `$` in the bar/footer/`/usage`, aggregated per session

### Phase 5 — compaction ✅
- [x] `compact.py` — meter (`loop.context_used` = last response usage), trigger at `limit × compact_at`,
      split at the k-th-from-last real user turn (never inside a tool pair), summary via the fast
      model with `SUMMARY_PROMPT`, `<summary>` as the first user message, record + replay, `/compact [focus]`

### Phase 6 — MCP + Claude config import + `metro mcp telegram` ✅
- [x] `mcp_client.py` — mcp 2.x `Client`, sequential hand-shakes (anyio cancel scopes are per task),
      paginated `list_tools`, namespaced `mcp__<server>__<tool>` tools with sanitized schemas,
      server stderr → `~/.metro/logs/mcp-<name>.log`, per-server failure isolation, `/mcp`
- [x] Claude config import: `~/.claude.json` (user + `projects/<cwd>` local scope) and `<cwd>/.mcp.json`,
      stdio only (http noted as later); metro's `[mcp.servers.*]` wins by name
- [x] `telegram_mcp.py` — `metro mcp telegram [--poll]`: `send_telegram` (identical schema and reply
      text to the old hand-rolled server, session-name stamp ported), `edit_telegram`, and with
      `--poll` `poll_telegram` (allowed chats only, learns the chat id like the old bridge) + `answer_callback`
- [x] `telegram_api.py` — Bot API over httpx2 with `telegram_lib.py`'s proxy rules, markdown→HTML,
      3800-char numbered parts

### Phase 7 — Telegram front-end ✅
- [x] `telegram_ui.py` — `metro telegram [--cwd DIR] [--allow CHAT_ID]…`: private `metro mcp telegram --poll`
      child driven through metro's own MCP client; chat-bound sessions (`~/.metro/telegram.json`),
      `/start /new /cd /mode /stop /status /usage /sessions /resume /help` + `/skill args`;
      FIFO queue per chat; live status message (edited in place) that becomes `✅ turn N · …`;
      permission asks as inline buttons `Allow / Deny / Always (session)` (timeout → Deny);
      `> ` quote unwrapping; unknown chats ignored; reconnect with backoff
- [x] server side: `post_status` and `ask_permission` (`--poll` only), `edit_telegram` tolerates
      "message is not modified"
- [ ] live end-to-end (needs metro's own `METRO_BOT_TOKEN`; the old bridge still polls the current bot)

### Phase 8 — dogfood ✅ (terminal) / ⏳ (Telegram)
- [x] metro reviewed its own README against `cli.py`/`repl.py` through the real loop (4 api turns,
      42k cached tokens) — its findings fixed the `/help` text and produced the Usage section above
- [ ] the same from Telegram, once metro has its own bot token

Later: subagents (`~/.claude/agents/*.md`), hooks, OpenAI-compatible adapter, images, tool search,
HTTP/SSE MCP transports, `metro telegram --daemon`, windowed compaction, markdown rendering.

## Decisions log

| Date | Decision | Why |
|---|---|---|
| 2026-11-28 | Python 3.12 + uv as an installable package (`src/metro/`, `[project.scripts]`) | multi-module interactive tool; siblings' `package = false` numbered-script layout fits pipelines, not a REPL |
| 2026-11-28 | Anthropic Messages format via the official `anthropic` SDK with `base_url` override | one protocol reaches GLM through Z.ai's `/api/anthropic` and real Claude by swapping base URL + key; native `tool_use` blocks and cache controls |
| 2026-11-28 | Provider-neutral dataclasses + `RawBlock` passthrough in `types.py` | transcripts, compaction and UI must survive a second adapter; the SDK went 0.x→1.x→2.x within a year, so conversion lives in one file |
| 2026-11-28 | metro owns retries (`max_retries=0` on the SDK client) | retries can be shown in the UI and never duplicate text that is already on screen |
| 2026-11-28 | Client-side summarization compaction (fast model) | portable across providers; server-side compaction can plug in behind the same interface later |
| 2026-11-28 | Permissions: deny > allow > session grants > class default; bash allow-prefix must cover every `&&`/`\|\|`/`;`/`\|` segment | `echo hi && rm -rf x` must never ride on an `echo` allow |
| 2026-11-28 | Telegram MCP end-to-end: `metro mcp telegram` + `metro telegram` front-end through metro's own MCP client | one transport shared with Claude Code (same `send_telegram` schema); dogfoods the MCP client; no tmux |
| 2026-11-28 | Same CLAUDE.md hierarchy, memory dir, skills and MCP config as Claude Code | one setup for both tools; no duplicated instructions or servers |
| 2026-11-28 | One `StatusModel`, three surfaces (terminal bottom line, Telegram status, cost segment) | same facts everywhere; the line is the single last terminal line so output never interleaves |
| 2026-11-28 | JSONL sessions under `~/.metro`, append-only, write-through | crash-safe resume; the transcript is the audit log |
| 2026-11-29 | Model ids without the `[1m]` suffix (`glm-5.4`, `glm-5.3-flash`) | Z.ai answers `1211 Unknown Model`; `[1m]` is Claude Code's client-side context-window alias marker |
| 2026-11-29 | `cache_control = false` for the zai provider | accepted by the endpoint but `cache_read_input_tokens` stays 0 (doctor) — no point paying for a marker |
| 2026-11-29 | Parsed stream events are matched by the plain SSE names (`message_start`, `content_block_delta`) | the `raw_*` literals are the wire union's discriminators; the SDK's `ParsedMessageStreamEvent` uses plain names plus accumulated `text`/`input_json` events |
| 2026-11-29 | `doctor` is a permanent command, not a throwaway spike | the probe is reusable after every SDK/provider change and documents the compat facts |
| 2026-11-29 | One-shot permission asks deny without a TTY (`[denied: no terminal to ask]`); the model adapts | fail-safe: piped/scripted runs never hang on a prompt |
| 2026-11-29 | `rg` grep exclusions come *after* the include glob | ripgrep's last matching glob wins; exclusions first were silently overridden by `*` |
| 2026-11-29 | Z.ai reports `cache_read_input_tokens` in the real loop even with `cache_control` off | the endpoint caches identical prefixes on its own; doctor's two-shot probe just missed it |
| 2026-11-29 | Status bar on a scratch row (`CR` + erase-line, no cursor motion), hidden while model text streams, `✻` glyph | cursor save/restore is not portable (corrupted the user's terminal) and a bar that flashes at every line boundary reads as a zsh prompt |
| 2026-11-29 | SIGINT handler installed only while a turn runs; the loop swallows the task cancellation and finishes with `TurnFinished(cancelled=True)` | prompt_toolkit owns Ctrl-C while prompting; the transcript stays valid after a cancel |
| 2026-11-29 | `thinking = adaptive` by default for the zai provider | without it GLM-5.4 writes its reasoning into the text channel ("The user wants… I'll…"); with it the answer is clean and thinking blocks are signed |
| 2026-11-29 | Resume does not restore `read_files` | mtimes are not in the transcript; forcing a re-read before an edit is the safe default |
| 2026-11-29 | A `<summary>` message does not count as a user turn for the split | repeated `/compact` would otherwise re-summarize the summary |
| 2026-11-29 | Piped stdin is read only while data keeps arriving (200 ms idle → stop) | `sys.stdin.read()` blocks forever on an idle open pipe (background runs, the future Telegram daemon) |
| 2026-11-29 | MCP servers connect sequentially, in the caller's task | a `Client`'s anyio cancel scope must be exited by the task that entered it — `gather()` + a shared `AsyncExitStack` raises "exit cancel scope in a different task" |
| 2026-11-29 | `.claude.json` is read from `$CLAUDE_CONFIG_DIR` when set, else `~/.claude.json` | without the env check the test suite imported and started the user's real codegraph/gitlab/telegram servers |
| 2026-11-29 | `structured_content` is appended unless it is the SDK's `{"result": <text>}` wrapper | that wrapper just repeats the text content |
| 2026-11-29 | The Telegram front-end talks to Telegram *only* through the private MCP server (`MCPBus`) | dogfoods the MCP client on the real path; one transport shared with Claude Code |
| 2026-11-29 | Per-chat runtimes (each chat owns its MCP servers) | simplest correct v0; sharing one `MCPManager` across chats is a later optimisation |
| 2026-11-29 | Bash allow-prefixes never auto-allow commands with substitutions, backticks, redirects, background jobs or newlines; deny prefixes are also checked inside `$(...)`; `find` left out of the defaults | review: `git status\nrm -rf x`, `git status & rm -rf x`, `git status "$(rm -rf x)"` all rode a `git status` allow; `find -delete` ran under a plain `find` |
| 2026-11-29 | The Telegram server learns a chat only with `--learn` | a bot is reachable by anyone; the first stranger must not become the trusted chat (the shared `~/.claude/telegram_chat_id` covers the usual case) |
| 2026-11-29 | `/help` is generated from `COMMANDS` | three hand-maintained copies had already drifted |
| 2026-11-29 | The REPL keeps the prompt live during turns (`patch_stdout`); the toolbar is the status line | a bar that must stay the last line while text scrolls needs an owner of the screen bottom — prompt_toolkit already is one; our own ANSI (cursor save/restore, scratch row) corrupted terminals or flashed like a zsh prompt |
| 2026-11-29 | Assistant text is buffered and rendered as markdown when the message completes | rich `Markdown` cannot stream token-by-token under a live prompt; the toolbar shows streaming size instead |
| 2026-11-29 | Auto mode: a classifier model decides the "ask" bucket; model = `auto_mode_model` or the main model | static prefix rules cannot cover real commands (`git -C … log`), and a prompt for every one of them is unusable |
| 2026-11-29 | REPL uses `patch_stdout(raw=True)`; `render.safe_text` strips control sequences from untrusted event text | the proxy's default goes through `Vt100_Output.write`, which replaces every ESC with `?` — the REPL printed its own ANSI as `?[2m…?[0m`; raw mode must not let tool output drive the terminal |
| 2026-11-29 | The toolbar is coloured text on the terminal bg by default; a `[status]` theme (`StatusTheme`, optional `bg`, per-segment `styles`) is applied as a `Style` rule on `class:bottom-toolbar`, not baked into the text fragments | prompt_toolkit's default `bottom-toolbar` rule is `reverse` — a glaring light strip on a dark terminal; a user `Style` is merged *after* the defaults and later rules win per attribute, so `noreverse` must be explicit. The toolbar Window fills its whole row with the class style, so an optional bg spans the width without padding while the fragments only colour text |
| 2026-11-29 | Tool calls and results in the normal colour, auto-allows silent, ripgrep preferred (environment block + tool descriptions name `rg` when installed) | grey tool lines read like thinking, and `⚡ auto-allowed: …` before every call was noise; the `grep` tool was already rg-backed, but the model used shell `grep` in bash because nothing told it `rg` exists |
| 2026-11-29 | Vim keys by default (`[repl] editing_mode`, `/keys`): vi editing of the prompt, `j`/`k` walk history in normal mode on a one-line buffer; Ctrl-T opens an effort *slider* popup (a full-width `Float` over the input block's bottom rows: h/l/arrows move, Enter sets, Esc cancels; modal — `Keys.Any` swallows the rest); a hint row under the toolbar shows `vim normal mode` and the permission mode, Shift+Tab cycles auto → ask → yolo | one consistent modal vocabulary — history, effort and prompt all take vim keys; the slider shows all five levels at once instead of cycling blind; Esc is vim's normal-mode key, so it no longer denies a permission ask (y/n/a do); a float rather than another prompt row — the rows above the input are for thinking and permission asks, and a modal with `Keys.Any` cannot leak keystrokes into the buffer; over the block, not above it: a float cannot leave the layout region, which ends where the scrolled output begins, so the filler above the block is often zero rows |
| 2026-11-29 | Accepted inputs are echoed as bold `> ` lines and the input block is erased on accept (`erase_when_done`); a pending permission question is a layout row above the input | prompts must stand out running and finished, like Claude Code's `>` lines — and a printed question is scrollback, so a layout change mid-turn skewed it; a layout row is always the row before the prompt |
| 2026-11-29 | Ctrl-O opens the full transcript (`transcript.py`: alternate screen, read-only buffer, prompts/thinking/calls/results/live turn; model text and thinking are fragment lines rendered by rich in colour, `_LineLexer` hands them back per line, the live thinking is `uncommitted_thinking`) instead of a taller thinking pane | half a screen of tail is not "the full transcript"; the viewer renders `AgentLoop.messages` directly, so nothing new is stored, and the prompt app exits with a sentinel and re-prompts with the typed draft (`prompt_async(default=…)`) |
| 2026-11-29 | No turn cap by default: a user turn runs until the model stops or Ctrl-C; `--max-turns` / `max_turns` opt into a cap | 50 API turns was too small for a one-call-per-turn model on a medium feature — two runs died mid-task, and the only way on was a new "continue" prompt |
| 2026-11-29 | A finished tool call's `●` is repainted green (ok) or red (error) in place (`Printer._recolor`: one write from that row down, cursor back where it was, skipped after a resize); a non-zero bash exit is an error result | the transcript is the audit log, but the eye wants the outcome at the call — and `false` used to show a green bullet because `[exit 1]` was not `is_error`; the pty harness (`tests/fixtures/_pty.py`, `test_pty.py`) exercises the real prompt_toolkit path the StringIO tests never did |
| 2026-11-29 | Effort is `output_config.effort` (`low`…`max`): per provider in config, `--effort`, Ctrl-T / `/effort` live; utility `complete()` calls fixed at `low` | one knob for both Anthropic and Z.ai's endpoint (probed 2026-11-29: accepted, and `max` visibly thinks where `low` does not); the classifier and summaries are short utility answers, deep reasoning there only costs time |
| 2026-11-29 | Thinking is a pane in the prompt layout (`thinking_lines`: one tail line, Ctrl-O → up to half the spare rows), never printed in the REPL; the turn's text stays until the next turn | the printed "expanded" view could not be collapsed — scrollback is irreversible — and the collapsed line vanished when a block ended; layout is the only thing Ctrl-O can honestly toggle. One-shot has no pane and prints `✻ ` markdown paragraphs |
| 2026-11-29 | Thinking is buffered, never written token-by-token: a running line above the prompt (collapsed, default) or full `✻ ` markdown per complete paragraph (Ctrl-O) | under `patch_stdout` a partial line lands on the prompt's row and the next erase (`CR + erase-down` from the prompt's column) wipes that row — the dim stream erased itself, leaving only each paragraph's last flush; every write must end in a newline. Rendering is rich's own (`no_color` would drop the attributes along with the colours; the grey `color_system=None` variant did) |
| 2026-11-29 | MCP servers are owned by one task (`MCPManager._owned`); connect and close may be requested from any task | a queued `/clear` closes them from the drain task while the prompt task opened them — anyio forbids exiting a cancel scope from another task, which silently killed the live prompt and leaked the servers (supersedes "in the caller's task") |
| 2026-11-29 | The prompt sits at the screen bottom just above the toolbar (`_BottomPromptSession`: an empty filler Window above, the input capped at its own height), outlined by `─` rules above and below the input row | prompt_toolkit's layout gives the input every spare row, so the prompt landed at the top with the toolbar far below; the rules hug the input row inside the main input container, so the thinking line above it stays outside the outline. The block is drawn only once the rows below the cursor are known (CPR), else it jumps a frame later; the filler's *preferred* height equals the spare rows so the done-state render on Enter keeps the block in place instead of redrawing it at the top |
| 2026-11-29 | Enter during a turn queues any input — prompts, skills and slash commands alike — and `_drain` runs them in order after the turn; `/queue` lists, `/queue clear` drops, and both dispatch at once rather than being queued; a runtime swap (`/clear`, `/resume`) runs shielded so a Ctrl-C mid-swap waits for it | a slash command typed during a turn used to be queued as a *prompt* and sent to the model as text; the drain task is the turn task, so Ctrl-C cancels whatever runs there and `/retry`, `/compact`, `/clear` work from the queue too. Queue commands queued behind the turn could only ever act on what was queued *after* them |
| 2026-11-29 | The toolbar wears Claude Code's status line palette (bold green `✻`, bold blue `git:(`, bold cyan model, bold magenta `effort` at every level, bold yellow context `NN%`); one `_STYLES` table (SGR code + prompt_toolkit name) drives both the one-shot ANSI line and the toolbar fragments; `StatusModel.resume_from` seeds a front-end's model from the loop | the reference bar is the user's `~/.claude/statusline-command.sh` (`1;32` `36` `1;34` `31` `1;33` `1;36` `1;35`); `ansigreen bold` emits `\x1b[0;32;1m`, the same SGR codes, so no second palette; a resumed session's bar used to show no context % and zero totals until its first turn ended |
| 2026-11-29 | The `/` completion popup is a `Float(bottom=0)` over the rows *below* the input (lower rule, toolbar, hint row) with the list's own height; prompt_toolkit's menu floats are dropped from the input container and `reserve_space_for_menu=0` | prompt_toolkit's menu floats at the cursor inside the input container, two rows tall in the bottom-pinned layout, so it shows one clipped row over the upper rule; the reserve would grow the input Window to 8 rows; menu rows added to the block would push the scrolled output up for good and leave blank rows behind each time the list narrows or closes; over the rows below the input so the typed line and its cursor stay visible. Selection stays prompt_toolkit's (Tab / arrows replace the word in the buffer, so Enter runs the input) |
| 2026-11-29 | `/btw <question>` is a side question outside the session: `AgentLoop.ask` streams one answer under the session's prompt plus `SIDE_QUESTION_PROMPT`, with no tools and no transcript; nothing is appended, counted or recorded (its one usage line is the only record). It runs like `/compact` — a task from the idle prompt, inline from the drain when queued mid-turn — and renders and cancels like a turn | a quick "what does X do" should not become a transcript turn: the question and answer would ride in the context of every later request and move the turn counter. The same prompt keeps the answer inside the project's conventions, and the appended note keeps a model offered no tools from promising to look things up instead of answering (live, 2026-11-29: a question the CLAUDE.md answers is answered from it, one that needs the repo is declined with "no tools are available") |
| 2026-11-30 | `edit_file` is `update_file`; it and `write_file` answer with a one-line summary (`Created p (N lines)` / `Updated p (+N -M)`, root-relative) followed by a unified diff of the change (`_changed`: hunks only, 3 context lines, cut at `MAX_DIFF_LINES` with the totals whole); `_result_preview` shows only the summary for the two, so the REPL line is `⎿ Updated a.py (1 replacement, +2 -1)` and the diff is in the transcript (Ctrl-O) | the result used to be a cat -n snippet of the *new* text: the model could not see what it had replaced (or whether `replace_all` hit the right places) and the human saw nothing of the change — a diff shows both sides with line numbers. The REPL keeps one line per call: results are previews there, the full diff is Ctrl-O away, and a hunk header as the second preview line read as noise. The name: "update" says what it does to an existing file, next to "write" |
| 2026-11-30 | The base prompt gains five rules, each tied to a harness behaviour: stop and report when the task is done (no re-checking, no unrequested extras); a permission denial is an answer — never retried or routed around; `update_file` for existing files, `write_file` for new ones, matching the surrounding code; no files the task does not need (README/summary/docs unless asked); no echoing secrets (the transcript is on disk). CLAUDE.md is stated to win over these rules where they conflict; the intro is frontend-neutral ("working in the user's own repositories") and the environment line is `Frontend: telegram` / `terminal` instead of `terminal (terminal)` | the prompt said "small targeted edits" without naming the tool that makes them, and said nothing about the two things the loop cannot enforce: there is no turn cap, so a model that keeps re-checking or asks "shall I continue?" is the runaway case; a denial comes back as a plain `Permission denied: …` tool result, which reads like an error to work around rather than a decision. Unrequested README/summary files and `cat .env` are the two most common agent habits with nothing in the prompt against them; the precedence line is what makes a CLAUDE.md "reply in Russian"-style instruction reliably override the "be concise" defaults. 190 → 290 words, one screen; tool descriptions are left to the tools |
| 2026-11-30 | A `# Changing metro itself` section after the environment block (`SELF_MODIFICATION` + `own_source_block()`): the model may edit the harness it runs under when asked for a tool or behaviour it lacks (and offers to, when a task needs one); the package dir and repo root are composed from the running `metro.__file__` — the editable install (`metro.pth` → `src/`) makes an edit live on the *next* start, which the model must say; `make check` before done, the tree stays startable; `permissions.py`, the prompt and `session.py` only on an explicit ask, named in the report. The parallel-calls bullet now says what the loop does: several `tool_use` blocks in one response, read-only ones concurrently, the rest in order | metro could already edit its own tree when started from the checkout (it is the working directory), but nothing told the model that the tree *is* metro, where it is from another cwd, or that a change is not live — a model that edits and reports "done" without the restart fact misleads the user; one that edits `permissions.py` to get past a denial is the self-modification failure mode, so the guard files are called out. "Read-only calls in parallel" under-stated the loop (non-read-only calls in one message run in order) and never said *one response*, which is the part a model has to be told. No checkout → the block asks for the tree instead of claiming `make check` |
| 2026-11-30 | The `/` completion list is a row of the input block between the thinking row and the upper rule (`_BottomPromptSession(menu=…)`, a `ConditionalContainer` over a `Window` with `dont_extend_height`, `COMPLETION_ROWS = 6`): the block grows by the list's height, so the output above scrolls up while the list is open and the typed line, cursor and status rows stay put; on a terminal too short the block's `HSplit` squeezes the list (its minimum is zero), never the input; hidden while the effort slider is open | three rows over the status rows were too tight (`/effort` alone has five values) and covered the toolbar; the list belongs above the prompt, like Claude Code's. A `Float` cannot be the answer: it cannot leave the layout region, which ends where the scrolled output begins — zero rows of room on a full screen, and `_draw_float` would clamp a too-tall float down over the input. Layout rows do push the output up "for good" (the renderer never shrinks its region), but that is what a terminal does when a menu opens at the bottom — Claude Code behaves the same — and the blank rows go with the next output; a re-anchor through `reset()` + CPR was rejected for the one-frame flicker it costs on every open |
| 2026-11-30 | The base prompt is `# Harness` → the code-style line → `# Working rules` (Claude Code's shape, checked against metro): markdown in the terminal; permission modes with "a denied call was declined — adjust, don't retry verbatim or route around it"; dedicated tools over shell and *independent calls in one response* (several `tool_use` blocks, read-only concurrently, the rest in order); `file_path:line_number` refs; `/reload` as the mid-session refresh. On its own initiative metro makes only small self-changes — a default, a one-line fix — and reports them; a larger one (a new tool, command or behaviour) is proposed first, in a line or two, and made only on a yes; never silent either way: every change made ends with a note in the reply summarising what changed and why, what it fixes, that the checks passed, that it is live on the next start (only `permissions.py` and the audit log `session.py` still need the explicit ask; the prompt file is a self-change like any other, with its new wording quoted in the note). `MEMORY_CONTRACT` says save on your own initiative, and names the code as the second sink for a lesson about how *metro* should work | the Claude Code bullet on hooks and mid-conversation system turns describes nothing metro has — `/reload` is the real equivalent, so the bullet says that instead of a mechanism the model would wait for; "read-only calls in parallel" under-stated the loop and never said *one response*, the part a model has to be told. The memory contract had the mechanics but no initiative, so a model would only save when asked; and a lesson encoded in a memory note has to be recalled every time, the same lesson encoded in a tool or default never does. Unrequested self-changes are the one case where "don't start work the user did not ask for" must yield — for a small change, with the summary note as what makes that safe (the user always learns what moved, why, and that a restart is needed); a larger one unasked is scope the user never agreed to and a restart they did not expect, so it is a proposal, not a diff. The prompt file is not behind the explicit-ask guard (the user's "fix 1"): a rule, tool and its own wording are the same kind of self-change, and the quoted wording in the note is the check on it — the guards that keep the explicit ask are the ones nothing else can check, the permission rules and the audit log |
| 2026-11-30 | A queued input is echoed (`> ` line) only when the drain dispatches it, never at Enter, and `_enqueue` prints no `(queued #N)` — the toolbar's `N queued` is the acknowledgement | the transcript (the scrollback, as the Ctrl-O view always did) was showing prompts that had not run yet, above output they did not belong to, and a prompt dropped by Ctrl-C or `/queue clear` stayed there as if it had been asked; the `> ` line is the record of a prompt *sent*, so it belongs at dispatch time. Nothing printed at all because the erase-on-accept input block already removes the typed text and a second line for the same input was noise |
| 2026-11-30 | The write tools' diff is printed under the `⎿ Updated … (+N -M)` line: `ToolCallFinished.diff` carries the hunks (`_result_diff`), `render.diff_rows` turns them into numbered rows — `-` red, `+` green, context and the hunk gap dim, Claude Code's layout — and the Ctrl-O viewer shows the same rows whole (not cut at `MAX_RESULT_LINES`), styled by class | the one-line summary with totals said *that* a file changed, not *what*; the model saw the hunks, the human had to open the viewer for them. Claude Code prints the change itself, and that is what the eye wants right after an edit. The hunks ride the event rather than being re-derived in the frontends: the loop already owns the result, and the viewer reads the message list, where the same text sits |
| 2026-11-30 | `/btw` typed during a turn goes out beside it, not into the queue (`Repl._submit_during_turn` → `_start_btw` → `_btw_beside`, its own task in `btw_tasks`): the question is echoed at once and the request is sent while the turn's tools run. It is rendered apart — buffered, printed as a block when no ● is in flight (`Printer.side_answer`: dim `btw`, the answer as markdown, the usage line under the same marker, timed by the caller) — and `_running`/`_cancel`/`_wait_idle` cover it, `_drain_rest` waits for it (one live buffer). Ctrl-D on an empty prompt warns first (`press Ctrl-D again to quit`), the second press within 3 s quits; a character disarms | a side question shares nothing with the turn — no tools, no transcript — so queueing it only delayed the answer until the moment it was no longer interesting; and the user could not tell "queued" from "lost" because nothing was echoed. Two streams through one `handle()` is not possible: `TurnStarted` resets the pane and `TurnFinished` flushes the live text, and `_render_markdown`'s rows are not counted for `_recolor`, so the block waits for `when_quiet` (an event set when the last ● closes — a poll would miss the one network await a real provider leaves between calls). Ctrl-C on an empty prompt already had a second step (clear the buffer); Ctrl-D was the one key that quit outright |
| 2026-11-30 | A write tool's diff is a box (`render.diff_box`, one layout for the REPL and the viewer): a rounded frame two cells in, every row the terminal width on its ground — `-` rows `48;5;52`, `+` rows `48;5;22`, context and the `⋯` gap on `48;5;235`, the code block's own backdrop — the markers bold in their colour, the text never dimmed, long rows cut with `…` (never wrapped: one counted line each). The viewer styles the same rows by class (`transcript.diff.*`, the same grounds as `bg:`) | the rows were coloured *text* with the context and the gap dimmed: grey lines of code read as disabled, and the diff did not look like the markdown code blocks around it; the ground carries the colour now, as in Claude Code, where a diff is a tinted block in an outline rather than tinted words. The REPL paints with ANSI through `_line` (counted, so `_recolor` stays right with sibling calls open), the viewer with a class per kind — `diff_box` hands both the same rows |
| 2026-11-30 | The Ctrl-O viewer takes vim's normal mode (`transcript._Pager`): `j k h l`, `gg`/`G`, `0 ^ $`, `w b e`, `{ }` (the blank lines between blocks), counts through `event.arg` (the digits are bindings that build it; a `0` is a count only when one is under way); the scrolling keys — `Ctrl-D/U/F/B/E/Y`, `H M L`, `zt zz zb` — move the window and the cursor keeps its line unless it would leave the view, in screen rows from the last render's `WindowRenderInfo` (`get_height_for_line`), the cursor placed before the offset because the next render clamps it to what keeps the cursor visible; `Home`/`End` are `^`/`$` as in vim; the footer is two rows: the title with the quit hint, then the keys | the viewer had arrows, PgUp/PgDn and Home/End, paged by logical lines (`cursor_up(count=rows-3)`) — on wrapped lines a page was not a page — and the REPL is vim by default, so the one screen a vim user reads had no vim keys. prompt_toolkit's own `scroll_forward` family moves the cursor by a page and lets the window follow: with the cursor near the top the view stays still, where vim scrolls the view and leaves the cursor on its line. `Window.vertical_scroll` is the first document line shown, clamped every render to keep the cursor's line whole and visible, so a scroll that would leave the cursor outside has to move the cursor first. A lone `g` could not stay a binding next to `gg`: a key that prefixes a longer binding waits for the next key |
| 2026-11-30 | The thinking pane is the running turn's: `TurnFinished` clears `thinking_all` (`_think_done`/`_think_open`), so the idle prompt has no `✻ …` row | the pane kept the finished turn's last thought "until the next `TurnStarted`", and the row sat under the turn's usage line at the idle prompt — `✻ …Let me run make check.` under a 22-minute turn's answer — reading like a new thought starting. Nothing needs it there: Ctrl-O reads the thought from the message list, and the next turn's `TurnStarted` cleared it anyway |
| 2026-11-30 | Review fixes on the `/btw`-beside work: `ask()` reports no activity (`_stream(activity=False)`) and turns any fault into a `LoopError` line like `run_turn`; the side block prints `btw: retry …`; `_turn`'s finally closes the ●s a turn that died in the handler leaves (`Printer.close_calls`; the `when_quiet` gating it also served went with the next row); `ToolCallStarted` clears `_think_open` (the call's message is in the list by then); any edit disarms the Ctrl-D warning (`on_text_changed`); `--no-status` prints `(queued #N)` | a side request beside a turn flipped the toolbar to `streaming…` and then to nothing while the tool ran; a non-`ProviderError` in a side stream killed the task with nothing printed, and from the idle prompt left the queue undrained; a frontend fault after a call line left a ● nobody recolours, the side question parked on it forever and the REPL read "running"; Ctrl-O showed the last thought twice for as long as a tool ran, because `TurnStep` comes *before* a response streams and the message is appended before its calls run; Ctrl-D's "anything typed disarms" was true only for Ctrl-D itself; and without a toolbar the echo-at-dispatch change left Enter mid-turn without any sign |
| 2026-11-30 | Tools declare their result: `ToolOutput.summary`/`.diff` — bash its line without the timing, the write tools their summary line and the hunks — kept on `ToolResultBlock` and in the session record (`block_to_dict(for_wire=False)`), never on the wire; the loop's `_BASH_TIME`/`_result_diff` and the viewer's `_is_diff` sniffing are gone (`tools.summary_of` is the fallback for a tool that declares nothing). `_render_markdown` renders rich into a buffer with the terminal's colour system and width (a probe Console on the stream) and goes out through `_write`: `_rows`/`_since` are exact, so the `when_quiet` gating is gone — a side answer prints mid-turn and a ● recoloured later reprints it. The write tools work the diff out in a thread; metro's own checkout is a write root (`app.project_roots` via `prompts.own_checkout`), so it may change itself from any directory (the ask unchanged); the `/` popup measures in cells; `/resume`'s session scan runs in a thread once per prompt, never on the keystroke | three places parsed a result by tool name, and a sniff (`@@ ` on the second line) drew any patch-shaped output as a diff box — the tool knows what its result is, the frontends should read it; the diff cost the loop's thread on a multi-megabyte file; the self-modification block promised edits the write roots refused from another cwd (the user's choice: the checkout becomes a root); the gating existed only because `_render_markdown` bypassed `_write` — fixing the renderer removes the class, not the symptom; `len()` is not a width once `考` is in a label; and the transcript scan was a visible stall on the first `/r` of every prompt |
| 2026-11-30 | The `Agent` tool (`tools/agent.py`): a sub-agent is a fresh `AgentLoop` under the session's prompt plus `SUBAGENT_PROMPT`, with the read-only tools only (never `Agent` itself, never bash or a write), a `NullSession` (nothing recorded), the parent's provider/model/prices/permission policy — a sub-agent cannot ask, what is not allowed is denied — for at most `max_turns` (25) steps; its last assistant message is the tool result, a capped one reports what it has as an error in its own wording. The tool is `is_read_only`, so the loop runs it beside its siblings; `Config.max_agents` (default 4, `--max-agents`) is a semaphore — more wait in launch order. What a sub-agent spends reaches the turn's totals through `ToolOutput.usage` (`_run_tools(st)` adds it to `extra_usage`/`extra_cost`); `app.attach_agent` binds the tool to the loop once both exist | "running queries in parallel" cannot mean turns of one conversation — the transcript is one message list with strict pairing — so the unit is the sub-agent with its own transcript, the Claude Code shape the user picked. Read-only tools inside, because a sub-agent that could write or ask would need the parent's permission flow (several at once, one `pending` slot); read-only *as* a tool, because that is what makes the loop schedule it concurrently with no scheduler change; a semaphore because the model cannot be trusted to count. Usage has to ride the tool output: those requests never pass through the parent's `_stream`, and the totals shown at `TurnFinished` would otherwise under-count a turn that spent most of its tokens in sub-agents |
| 2026-11-30 | A prompt typed during a turn joins it: `Repl._inject` echoes it at once with `(joins the running turn)` and hands it to `AgentLoop.inject`; `_run_tools` appends it to the step's results message as a text block after the `tool_result` blocks (`INJECTED_NOTE`, a `UserInjected` event), so the pairing stands and the model reads the clarification with the results; a turn that ends first leaves it pending and `_drain_rest` runs it as the next turn, already echoed. Commands still queue; `/queue` lists both kinds; Ctrl-C and `/queue clear` drop the pending ones with the queue. The Harness section tells the model what the marked message is | a clarification typed while a tool runs was queued as the next turn: the model finished the task on the stale prompt, then got the correction as a separate turn and redid work — Claude Code delivers mid-turn messages alongside the next tool result for the same reason. After the results, never before: the API wants the `tool_result` blocks to answer their `tool_use` right there. Pending at the end rather than dropped: a clarification that arrived during the final answer is still the user's next turn |
| 2026-11-30 | The blank line after a tool result closes the *step*: `Printer._open_calls` counts the calls of a step still running, and the blank is printed when the last sibling's result is out — one per step, after it, not after every result | three sibling `grep`s finishing one by one printed `⎿ … 0.0s` + a blank each: a blank after a result reads as "done", and the two still-running calls said otherwise; Claude Code groups a step's results and separates steps. Reset with the ●s (`TurnStarted`, `TurnFinished`, `close_calls`) |
| 2026-11-30 | Review fixes on the sub-agents and the injection: the drain re-takes pending injections after every turn and command it runs (one typed during a turn the drain itself started was stranded); the sub-loop gets a copy of the context with `read_files={}` (a sub-agent's read no longer satisfies the parent's read-before-write guard) and a copy of the policy without `.auto` (no classifier spend lost with the sub-loop; asks stay denials); `Agent.run` re-raises on a cancelled sub-loop instead of returning (a direct `await` would have carried the parent past Ctrl-C); `max_turns` is clamped to `1..25`; `max_agents = 0` means no Agent tool, and `--max-agents 0` is honoured; `ToolOutput.api_turns` makes the usage line count a sub-agent's requests; `preview_of` keys the description on `name == "Agent"`; `/queue` shows the typed `/<skill> args`; the note says "runs as the next turn" when no turn is under way; `_expand_skill` is shared with `_run_input`; `/help`, `COMMAND_HELP` and the docstrings say what happens now | a review (standard + OCR) of the two features found each of these; the stranded injection was reproduced before the fix and the regression test fails without it (the turn stuck at 2, the prompt never sent). The read-before-write bypass mattered most in principle: the guard is the one thing between a blind `write_file` and a file the model never saw, and a sub-agent reading it is not the model seeing it |
| 2026-11-30 | Colour themes (`theme.py`): hex colours by role + the Pygments style, `monokai` the default and `terminal` the basic-ANSI look; `[ui] theme`, `[themes.<name>]` with `extends`, `/theme` for the session; the `Printer` takes SGR codes (each hex the nearest xterm-256 entry), the viewer prompt_toolkit rules (`viewer_style`), the diff box its grounds and markers | colours lived as module constants in `render.py`, one literal `\x1b[2m` at a time in `repl.py`, and a `Style.from_dict` in the viewer — three places to change for one look, no way to switch; the toolbar keeps its own `[status]` table |
| 2026-11-30 | A dispatched prompt is printed on the theme's prompt ground (`Printer.prompt`, every row padded to the terminal width); a line of model text ending in `?` is bold (`model_markdown`: strong tokens around the parsed inline tokens), thinking is not | the running prompt is the line to find in a scrollback; a question is the one line of an answer that waits for the user — adding tokens after parsing means no `**` in the text can clash and an already bold one is not doubled; Telegram's converter flattens inner `<b>` instead (nested `<b>` is rejected) |
| 2026-11-30 | `uv tool install` for the PATH, PyInstaller (`metro.spec`, `make build` → one `dist/metro` per OS/arch, `make install`) for a standalone binary; `MCPBus` launches `metro mcp telegram --poll` when `sys.frozen` | the frozen binary is its own interpreter, so `sys.executable -m` cannot start the poller; `collect_all` for `anthropic` and `mcp` (submodules resolved by name; `mcp.cli` left out — it exits at import without `typer`) and pygments' lexers/styles; verified with `metro doctor` on a dummy key: real 401s over TLS (httpx2 uses the OS trust store, no certifi) |
| 2026-11-30 | Sub-agent control: the Agent tool registers every sub-agent in flight in `AgentRegistry` (`Runtime.agents`: waiting / running / paused / cancelled / done, its loop, its task); the sub-loop runs in a task of its own with a `resume_gate` awaited before each step; the REPL shows a bar under the hint row only while sub-agents run and a menu over the prompt (Ctrl-A / `/agents`: j/k select, Enter the transcript in the viewer, p pause/resume, x cancel) | sub-agents could only be watched; a pause between steps needs no streaming interrupt (the step under way finishes, the parent waits on the call like on any tool); a cancel must reach that sub-agent's task alone — the call's task is the parent's gather child, so cancelling it would cancel the turn, hence the inner task and the `[sub-agent cancelled by the user]` error result; the viewer reuses the Ctrl-O detour (`_AGENT_HISTORY`) so the draft survives like Ctrl-O's |
| 2026-11-30 | Tool calls print as `● name(args)` (Printer and viewer); the status bar's activity is `⏵ executing <tool>` and its tokens `↓ in · ↑ out`; the diff box paints only its inside (the side `│` are the frame's) and, in the viewer, is one column short of the width; the viewer's footer is one row (title and quit hint, no key list) | Claude Code's call shape; the bar is a glance — the arguments are on the call line; the ground on the side cells made the outline look broken against the plain top and bottom; a row that reaches the viewer window's edge wraps into a blank row under every line; the keys are in the README, a vim user does not read them off a footer |
| 2026-11-30 | Ruff line length 140 (was 100); the working rules forbid editing through shell scripts (`sed -i`, `python - <<EOF` + `write_text`) — the file tools only; a project-level `code-review` skill (`.claude/skills/code-review`) for the standard pass of `review-full` | 100 wrapped the dataclass and f-string lines the theme and menu code is made of; the user: "this won't fly on built binary" — a frozen build has no source tree, and the file tools' read-before-write check and diff are the audit trail; the user-level skill dir is agent configuration the agent may not write |
| 2026-11-30 | Hooks, Claude Code's: `hooks.py` reads the `hooks` tables of the same settings files (user, project, project-local; concatenated per event), runs the commands with Claude Code's JSON on stdin and reads Claude Code's exit codes (0 = context or a JSON decision, 2 = block; anything else = a dim notice), with `matcher`, `timeout`, `async`; the loop asks at UserPromptSubmit (refuse or context), PreToolUse (deny → the call's error result), PostToolUse (a block appended to the result), PermissionRequest + Notification, Stop and SubagentStop (`decision: block` sends the model on, five times a turn at most), PreCompact; the frontends fire SessionStart (context for the first turn) and SessionEnd; `--no-hooks`; sub-loops carry no hooks | the user's own `~/.claude/settings.json` already has the full set (iTerm status, caffeinate, a Telegram note and a beep on Stop) — "same setup as Claude Code" means they run under metro unchanged; a Stop hook's block must be bounded or a hook loops the model forever; a PreToolUse denial is answered like any error result so the transcript stays paired; `async` hooks are awaited at the session end, bounded by their timeouts |
| 2026-12-01 | The theme is a whole scheme, applied in the REPL and the viewer alike: `fg` (text colour), `bg` (the ground under everything), `tool` (tool names; Monokai's function green) are roles next to the old ones; `Printer(ground=True)` (the REPL and one-shot) re-applies `base_code` after every reset inside a row, pads it to the terminal width and closes it with a reset (`_ground`); the prompt block takes the same as the base rule of `toolbar_style(fg=, bg=)` and gives its Windows a style (`painted`, `_BLOCK`), the toolbar its ground unless `[status] bg` says otherwise; `Theme.markdown_styles()` dresses rich's markdown in both renderers (`render.rich_theme`); the SGR codes are 24-bit when `COLORTERM` says so, prompt_toolkit's apps at the matching depth (`ui_color_depth`); the viewer drops rich's OSC 8 hyperlinks before prompt_toolkit's ANSI lexer. The footer: auto mode yellow and without the "safe calls pass" memo; vim's mode in vim's own showmode words (`-- INSERT --`, `-- NORMAL --`, `-- REPLACE --`; insert was not shown before) sits in the prompt outline's lower rule, `─ -- INSERT -- ───…`, not in the footer | the user: "current color scheme is definitely not monokai … not only markdown, but the background, tool names colors and text color" — the roles coloured the chrome alone, rich's markdown wore its ANSI palette (magenta headings, cyan code), the text and ground were the terminal's own and the hexes rounded to xterm-256 on a 24-bit terminal; prompt_toolkit writes no cell of an unstyled Window's empty area (a `""` base rule paints only written cells), and rich memoises a style's ANSI codes at its first render while sharing Style objects by value (`Style.parse`, `Style._add`), so both renderers must agree on the colour system and the tests must clear those caches (`fresh_rich_styles`); vim's mode words went into the outline's lower rule at the user's ask — vim's showmode is its last line, the one above the ruler, and the words belong to the input's frame, not to the hint row |
| 2026-12-01 | An architect's pass over the tree: `repl.py` (1657 lines) split into `repl.py` (the `Repl`), `layout.py` (the prompt block: `BottomPromptSession`, `painted`, `SHOWMODE`) and `commands.py` (the slash table and parsers); `render.py` into `text.py` (pure text geometry: `safe_text`, widths and wrapping, `diff_rows`/`diff_box`, `plain_markdown`, `model_markdown`, `rich_theme`, `thinking_lines`) and the `Printer`. The 22-branch `/command` chain is one handler per command (`Repl._cmd_<name>`) behind `repl._HANDLERS`, checked against `COMMANDS` at import; `/retry`, `/compact` and `/btw` are handlers too (`_like_a_turn`: awaited in the drain, the turn task from the prompt), and `_run_then_drain` is the one place the queue is dropped after a run. Gone: the scratch-row `StatusBar` with `render_line`/`render_title`, `Printer(status=…)` plumbing, `set_thinking_expanded`, `summary_from_record`, `PHASE_NOTE`, `bash_tool`, `Config.prices_for`. Typed seams: `AgentLoop.permissions: PermissionPolicy` (the `getattr` duck-typing is gone; test fakes subclass `conftest.Policy`), `PermissionPolicy.auto`, `Compactor` declares `last`/`fast_model`, `ProviderError.retry_after`, `STOP_HOOK_CONTINUATIONS` public, `SkillTool.registry`. One factory for the `<summary>` message (`types.summary_message`/`is_summary`), one `Usage.next_context` for the "context the next prompt carries" arithmetic (was four copies), `hooks` imports `claude_dir` from `config`. `AgentLoop.on_activity` is a property — Telegram's `loop.on_activity = …` had set an attribute the loop never read, so its live status never showed the loop's activity. The classifier's spend now rides the turn's `extra_usage` (it used to land in the live totals but not in the `turn_end` record, so a resumed session showed less than the live one had). `SkillRegistry.for_user`/`for_model` wire the two invocation flags that were parsed and never read: `/name` refuses `user-invocable: false`, the `Skill` tool refuses `disable-model-invocation: true`. `Printer.note()` replaces sixteen `message(_color(…, dim_code))` pairs | four things lived in `repl.py` and two in `render.py` by accretion, and three parallel tables (`COMMANDS`, `_ARG_HINTS`, `COMMAND_HELP`) plus a chain had to agree; a 1657-line file is where the next feature goes wrong. Dead paths are worse than absent ones: `StatusBar` was "kept but unattached" and the `Printer` carried its branches in five places. The duck-typing existed for the test fakes, which is the tail wagging the dog; the Telegram assignment is what untyped attribute writes cost. Tests: 344 |
| 2026-12-01 | Esc is normal mode at once, and the whole screen wears the theme from the first frame. `escape, enter` (a newline) is bound under emacs only: under vim it made prompt_toolkit hold every Esc back as a possible prefix until the next key or its one-second `timeoutlen`, so the cursor step left and the `-- NORMAL --` words landed a key late, and Esc then Enter inserted a newline instead of accepting (vim's command line accepts). The filler Window above the prompt block is painted like the block (`style=BLOCK`): an unstyled Window leaves its rows on the terminal's own background, which showed as a plain band between the banner and the block until enough output had scrolled in; every erase of the layout is followed by its redraw in the same loop turn, so the painted rows do not flash. Two pty tests: Esc taken well inside the second (fails on the old binding with "never showed `-- NORMAL --`"), and every row of the startup screen on the ground (the old screen's filler rows were never written) | the user: "metro shows normal mode in status only after additional keystroke" and "metro should fill the whole screen on start" |
| 2026-12-01 | Vim's two timers, set low on both prompt_toolkit apps (`layout.KEY_FLUSH_TIMEOUT` 0.1 s, `KEY_PREFIX_TIMEOUT` 0.3 s): `ttimeoutlen` is how long the input layer holds a lone ESC before it is the Esc key (prompt_toolkit's default 0.5 s made every Esc half a second late even with no binding in the way), `timeoutlen` how long a key that could prefix a longer binding (`g`, `z`, `d`…) waits for the next one (default 1 s). The pty Esc test now takes the words within 0.4 s — neither default meets it. And: the REPL's last line names the session and the way back (`resume: metro --resume <id> · the latest here: metro --resume · all of them: metro sessions`); `--resume [ID]` is the one flag — no id (or `latest`) resumes the newest session of this directory where it ran, an id resumes it here — replacing `--continue` and a day-old `--session`; `/sessions` lists this directory's sessions with the id `/resume` takes and `/sessions all` every one with its directory; `list_sessions` orders by start time to the millisecond (two sessions of one second ordered by the random half of their ids before) | the user: "make it snappier", "add line before exit saying how to resume the last session", "switch --session to --resume, also need /sessions command to list available sessions" |
| 2026-12-01 | The REPL starts on a fresh page: `Printer.clear_screen()` — the cursor to the bottom row and one newline per screen row scroll the shell's page into the scrollback whole (no blank padding; a hard `\x1b[2J` would drop it), then home; the row ledger and any open ● restart. A terminal only (a pipe keeps its bytes); `[repl] clear_screen = false` or `--no-clear` keeps the shell's output above. Not the alternate screen: the scrollback is where this REPL's history lives, the viewer aside | the user: "metro should start full screen" — the block sat at the bottom of a screen that still showed the shell above the banner; the alternate buffer would take the conversation away with it on exit |
| 2026-12-01 | Ctrl-C on an empty prompt warns like Ctrl-D instead of quitting at once: one quit guard (`Repl._quit`, `_QUIT_AGAIN_S` 3 s) behind both keys — the first press says "press it again to quit", the second within the window quits, any edit disarms, either key completes the other's warning. Ctrl-C with text still clears it (and cancels a running turn); the clearing press does not arm the guard. A pty scenario drives the real key path (`run_ctrl_c`: clear → warn → quit), which the old code fails with "the REPL exited before warned" | the user: "ctrl-c should clear current entered text in prompt line, not exit metro" / "it quits without warning on empty prompt" / "should at least issue warning like ctrl-d" — the Ctrl-C that cleared the line and the one right after it are one gesture; the ScriptedRepl tests called `_cancel()` directly and never touched the binding, so the key path was unwitnessed until a tmux pane showed the double tap quitting |

## Hooks

Claude Code's hooks, the same setup: the `hooks` tables of `~/.claude/settings.json`, `<cwd>/.claude/settings.json`
and `<cwd>/.claude/settings.local.json` (`CLAUDE_CONFIG_DIR` honoured; one event's lists are concatenated in that
order). A hook is a shell command that gets Claude Code's JSON on stdin — `session_id`, `transcript_path` (metro's
JSONL session file), `cwd`, `hook_event_name` and the event's fields (`prompt`; `tool_name`, `tool_input`,
`tool_response`; `message`) — and answers with its exit code: 0 is success (stdout is context for `UserPromptSubmit`
and `SessionStart`, appended to the user's message and marked as a hook's; a JSON `hookSpecificOutput.permissionDecision`
denies a `PreToolUse` with its reason, a top-level `decision: block` sends a `Stop` or `SubagentStop` on with its
`reason`, five times a turn at most), 2 blocks — stderr goes to the model as the call's result (`PreToolUse`,
`PostToolUse`), to the user as a line while the prompt is not sent (`UserPromptSubmit`), or to the model as the next
user message (`Stop`) — anything else is a non-blocking error, a dim `⚠` line. `matcher` is a tool name or a regex over
it ("" = every tool), `timeout` seconds (60), `async: true` fires and forgets (waited for at the session end). Events:
`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PermissionRequest` and `Notification` (a permission
ask), `Stop`, `SubagentStop`, `PreCompact`, `SessionEnd`; events metro has no moment for are ignored, malformed entries
are skipped and said at startup. `--no-hooks` or `no_hooks = true` turns them off; sub-agents fire no hooks of their
own — the parent's `SubagentStop` is their moment.

## Secrets policy

No keys in the repo. Providers read `ZAI_API_KEY` or `~/.zai_key` (Z.ai) and `ANTHROPIC_API_KEY`
(Anthropic) at runtime; Telegram reads `METRO_BOT_TOKEN` (metro's own bot) or `TELEGRAM_BOT_TOKEN`.
MCP server secrets stay in `~/.claude.json` / the environment — metro's config only references them
with `${VAR}`. `~/.config/metro/config.toml` is user-local (chmod 600) and never committed.

## License

MIT — see [LICENSE](LICENSE). Built for personal use; the Telegram MCP server keeps the
`send_telegram` schema of the earlier hand-rolled server so both tools can share it.

## References

- Design plan: `~/.claude/plans/clever-watching-sparrow.md`
- Claude API reference (skill): `claude-api` (Python README, streaming, tool use)
- Siblings for house style: `~/work/ml/mr_writer`, `~/work/ml/dale-macos`
