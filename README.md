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
   cli.py ────────────────► repl.py + render.py + status.py      ui/telegram.py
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

```
metro "prompt"                     one-shot in the cwd (piped stdin is appended to the prompt)
metro                              REPL when stdin is a TTY
metro --resume <id>|latest "…"     continue a session (id or prefix); --continue = latest for this cwd
metro sessions [--cwd] [--limit N] [<id> [--dump|--usage]]
metro doctor                       live provider compatibility report
metro mcp telegram [--poll]        the Telegram MCP server (register in Claude Code without --poll)
metro telegram [--cwd DIR] [--allow CHAT_ID]…   headless, driven from Telegram
```

Flags: `--provider` `--model` `--base-url` `--max-tokens` `--effort low|medium|high|xhigh|max`
`--max-turns` `-p/--permission-mode auto|ask|yolo`
`--no-mcp` `--no-status` `--config FILE` `--cwd DIR` `--version`. `doctor` and `telegram` reuse the
same parser (`--resume`/`--continue` and a prompt are ignored there).

REPL: the prompt stays live during turns, at the bottom of the screen just above the toolbar and
outlined by a rule above and below the input row — text scrolls above it and the toolbar is the
status line. Enter during a turn queues the input (prompt, skill or command) behind it, in order;
`/queue` lists what is waiting and `/queue clear` drops it — both act at once, even mid-turn — the
toolbar shows `N queued`, and Ctrl-C cancels the turn together with the queue. `/help /exit /quit /clear /compact [focus] /usage
/skills /permissions /model <id> /effort [level] /reload /retry /sessions /resume [id] /mcp
/queue [clear]` and `/<skill-name> args` load a skill. Ctrl-T opens the effort slider
popup over the prompt (`h`/`l`/arrows move, Enter sets, Esc cancels); Ctrl-O opens the transcript; Shift+Tab cycles auto → ask →
yolo. Vim keys by default: Esc enters normal mode (`h j k l`, and `j` / `k` walk the prompt
history on a one-line prompt, as in zsh) — `i` returns to typing; `[repl] editing_mode = "emacs"`
or `/keys emacs` switches back. A hint row under the toolbar shows `vim normal mode` and the
permission mode. Enter submits (trailing `\` continues the line, Alt+Enter /
Ctrl-J insert a newline), Ctrl-D exits, Ctrl-C cancels the running turn (or exits on an empty
prompt) and also clears a non-empty input line; permission asks are answered at the prompt with
`y` / `n` / `a` (always, this session).
Replies render as markdown (code blocks in the terminal's own palette — `[markdown] code_theme`,
default `ansi_dark`; `ansi_light` or any Pygments style name such as `monokai`). The model's
thinking is a pane above the prompt, not output: one dim line with its latest text, which stays
after the turn and is never printed. Tool call lines and their results are printed in the normal
colour (only notes like `⚡ auto-denied` or `· truncated` are dim; an auto-allowed call prints
nothing). Accepted prompts become bold `> ` lines (the input block is
erased on accept), so running and finished prompts stand out in the scrollback. Ctrl-O opens the
full transcript on the alternate screen — every prompt, the complete thinking, each call with its
result, the turn in progress — scrollable with ↑ ↓ PgUp PgDn Home End; `q` / Ctrl-O returns to
the prompt with whatever was typed intact. A permission question is a yellow row directly above
the input, never a printed line, so it is always the last thing before the prompt.

Status bar: the REPL toolbar is coloured text on the terminal's own background — no bar
background, no reverse video (prompt_toolkit's default is `reverse`); `--no-status` hides it.
It wears Claude Code's status line palette: bold green `✻`, cyan cwd, bold blue `git:(` around
an uncoloured branch and a red `)`, bold yellow `✗`, bold cyan model, bold magenta `effort`, and
the context used as a bare bold yellow `12%` (`used/limit` is added once it reaches 80 %); a
resumed session shows its context % and totals from the first prompt.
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
- [x] `tools/` — read/write/edit/list, glob/grep (rg with pure-Python fallback), bash (own process
      group, timeout + cancel kill the group, truncation), `Skill`
- [x] full loop: permissions first in model order, read-only calls concurrent, `finally` guard
- [x] `permissions.py` — deny > allow > session grants > class default; segment-based bash prefixes
- [x] `skills.py` — user/project/plugin discovery, frontmatter parser, `Skill` tool, `/name args`

### Phase 3 — REPL + status line ✅
- [x] `repl.py`/`render.py` — prompt_toolkit + ANSI rendering, slash commands (`/help /exit /clear
      /usage /skills /permissions /model /reload /retry` + `/skill args`), Ctrl-C cancels the turn
      (a `c-c` binding; second Ctrl-C skips the bash grace wait), `patch_stdout` keeps prompt and
      output apart
- [x] `status.py` — one `StatusModel`, three renderers: bottom toolbar while prompting (colours
      from `[status]` / `StatusTheme`; the toolbar *is* the status line — the scratch-row
      `StatusBar` from this phase is kept but no frontend attaches it), OSC title, Telegram text;
      cost segment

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
| 2026-11-29 | Ctrl-O opens the full transcript (`transcript.py`: alternate screen, read-only buffer, styles by line marker, prompts/thinking/calls/results/live turn) instead of a taller thinking pane | half a screen of tail is not "the full transcript"; the viewer renders `AgentLoop.messages` directly, so nothing new is stored, and the prompt app exits with a sentinel and re-prompts with the typed draft (`prompt_async(default=…)`) |
| 2026-11-29 | No turn cap by default: a user turn runs until the model stops or Ctrl-C; `--max-turns` / `max_turns` opt into a cap | 50 API turns was too small for a one-call-per-turn model on a medium feature — two runs died mid-task, and the only way on was a new "continue" prompt |
| 2026-11-29 | A finished tool call's `●` is repainted green (ok) or red (error) in place (`Printer._recolor`: one write from that row down, cursor back where it was, skipped after a resize); a non-zero bash exit is an error result | the transcript is the audit log, but the eye wants the outcome at the call — and `false` used to show a green bullet because `[exit 1]` was not `is_error`; the pty harness (`tests/fixtures/_pty.py`, `test_pty.py`) exercises the real prompt_toolkit path the StringIO tests never did |
| 2026-11-29 | Effort is `output_config.effort` (`low`…`max`): per provider in config, `--effort`, Ctrl-T / `/effort` live; utility `complete()` calls fixed at `low` | one knob for both Anthropic and Z.ai's endpoint (probed 2026-11-29: accepted, and `max` visibly thinks where `low` does not); the classifier and summaries are short utility answers, deep reasoning there only costs time |
| 2026-11-29 | Thinking is a pane in the prompt layout (`thinking_lines`: one tail line, Ctrl-O → up to half the spare rows), never printed in the REPL; the turn's text stays until the next turn | the printed "expanded" view could not be collapsed — scrollback is irreversible — and the collapsed line vanished when a block ended; layout is the only thing Ctrl-O can honestly toggle. One-shot has no pane and prints grey markdown |
| 2026-11-29 | Thinking is buffered, never written token-by-token: a running line above the prompt (collapsed, default) or full grey markdown per complete paragraph (Ctrl-O) | under `patch_stdout` a partial line lands on the prompt's row and the next erase (`CR + erase-down` from the prompt's column) wipes that row — the dim stream erased itself, leaving only each paragraph's last flush; every write must end in a newline |
| 2026-11-29 | MCP servers are owned by one task (`MCPManager._owned`); connect and close may be requested from any task | a queued `/clear` closes them from the drain task while the prompt task opened them — anyio forbids exiting a cancel scope from another task, which silently killed the live prompt and leaked the servers (supersedes "in the caller's task") |
| 2026-11-29 | The prompt sits at the screen bottom just above the toolbar (`_BottomPromptSession`: an empty filler Window above, the input capped at its own height), outlined by `─` rules above and below the input row | prompt_toolkit's layout gives the input every spare row, so the prompt landed at the top with the toolbar far below; the rules hug the input row inside the main input container, so the thinking line above it stays outside the outline. The block is drawn only once the rows below the cursor are known (CPR), else it jumps a frame later; the filler's *preferred* height equals the spare rows so the done-state render on Enter keeps the block in place instead of redrawing it at the top |
| 2026-11-29 | Enter during a turn queues any input — prompts, skills and slash commands alike — and `_drain` runs them in order after the turn; `/queue` lists, `/queue clear` drops, and both dispatch at once rather than being queued; a runtime swap (`/clear`, `/resume`) runs shielded so a Ctrl-C mid-swap waits for it | a slash command typed during a turn used to be queued as a *prompt* and sent to the model as text; the drain task is the turn task, so Ctrl-C cancels whatever runs there and `/retry`, `/compact`, `/clear` work from the queue too. Queue commands queued behind the turn could only ever act on what was queued *after* them |
| 2026-11-29 | The toolbar wears Claude Code's status line palette (bold green `✻`, bold blue `git:(`, bold cyan model, bold magenta `effort` at every level, bold yellow context `NN%`); one `_STYLES` table (SGR code + prompt_toolkit name) drives both the one-shot ANSI line and the toolbar fragments; `StatusModel.resume_from` seeds a front-end's model from the loop | the reference bar is the user's `~/.claude/statusline-command.sh` (`1;32` `36` `1;34` `31` `1;33` `1;36` `1;35`); `ansigreen bold` emits `\x1b[0;32;1m`, the same SGR codes, so no second palette; a resumed session's bar used to show no context % and zero totals until its first turn ended |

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
