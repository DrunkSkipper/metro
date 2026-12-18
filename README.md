# metro

**Goal:** a from-scratch LLM agent harness — a Claude-Code-style terminal coding agent for daily use
on my own repos, also drivable from Telegram (no tmux send-keys bridge, no Stop-hook pending markers).
Its own home, `~/.metro`, in Claude Code's layout — the same file names and formats for the instructions,
memory, skills, hooks and MCP, metro's own copies; nothing of another tool's is read (2026-12-05).
Built by me, for me.

## Architecture

```
 terminal ── REPL (prompt_toolkit + status line)     Telegram ── metro telegram (headless)
     │ input                                   │            │ poll / send / edit / callback (MCP tool calls)
     ▼                                         │            ▼
   cli.py ────────────────► repl.py + layout.py + commands.py      telegram_ui.py
                                + render.py + text.py + status.py
     │                                         │            │
     ▼                                         ▼            ▼
   app.py ─ build_runtime() → Runtime: config → provider → frozen prompt → tools → permissions
     │        → MCP → hooks → AgentLoop; resume_runtime() the same around a loaded transcript
     ▼                                         ▼ UIEvents   ▼
   loop.py  AgentLoop.run_turn()  ◄── both frontends drive it, render its events, resolve its asks
     ├─► provider/       Provider protocol → AnthropicProvider (SDK streaming, cache_control, retries)
     ├─► compact.py      token metering, trigger, split point, fast-model summary
     ├─► permissions.py  pure rules → Allow | Deny | Ask (an Ask is a Future the frontend resolves)
     ├─► tools/          files, search, bash, Skill (+ MCPTool wrappers) → ToolOutput
     ├─► skills.py       instructions.py   (CLAUDE.md hierarchy, rules, memory dir) → prompts.py
     ├─► session.py      JSONL transcript, resume repair, usage + cost totals
     ├─► mcp_client.py   MCPManager: stdio Client per server; ~/.metro/mcp.json + <cwd>/.mcp.json (a trusted directory)
     └─► telegram_mcp.py `metro mcp telegram [--poll]`: the Telegram MCP server
                              └─► telegram_api.py  Bot API over httpx2, markdown→HTML, 3800-char splits
   hooks.py — Claude Code's lifecycle hooks: sh commands from ~/.metro/settings.json and the project's (trusted) settings
   config.py — ~/.metro/config.toml (${VAR}, flag overrides, key resolution, prices)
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
`tool`, `ok`, `error`, `warn`, `dim`, `prompt_bg`, `diff_*`, `code_theme`) defines or overrides one — or a
theme file does: `<name>.toml` in `themes/` next to the config (`~/.metro/themes/`), the same
table, its stem the name, `extends` reaching the built-ins and the other files alike, read before the
config's own `[themes.*]` — and `/theme` lists them, switches for the session and reads a file's theme
again (an edit needs no restart). 24-bit when `COLORTERM` says so, else the nearest xterm-256 entry.

```
metro "prompt"                     one-shot in the cwd (piped stdin is appended to the prompt)
metro                              REPL when stdin is a TTY — on a fresh page (the shell's scrolls into the
                                   scrollback; `--no-clear` keeps it above)
metro --resume [ID|"prompt"]        resume a session (id or prefix); no id = the latest for this cwd
                                   (the REPL's last line names the session; `metro sessions` lists them);
                                   the REPL draws the transcript into the scrollback as it was drawn live
metro --sessions [all]               list this directory's sessions (`all`: every one) and exit — no REPL, no config
metro sessions [--cwd] [--limit N] [<id> [--dump|--usage]]
metro doctor                       live provider compatibility report
metro mcp telegram [--poll]        the Telegram MCP server (register in Claude Code without --poll)
metro telegram [--cwd DIR] [--allow CHAT_ID]…   headless, driven from Telegram
```

Flags: `--provider` `--model` `--base-url` `--max-tokens` `--effort low|medium|high|xhigh|max`
`--max-turns` `--keep-thinking-turns N` `--keep-results-turns N` `-p/--permission-mode auto|ask|yolo` `--scroll metro|terminal` (metro by default)
`--sessions [all]` `--no-auto-restart`
`--no-mcp` `--no-hooks` `--no-status` `--no-clear` `--config FILE` `--cwd DIR` `--version`. `doctor` and `telegram` reuse the
same parser (`--resume` and a prompt are ignored there). Hooks — Claude Code's format, from
`~/.metro/settings.json` and the project's — are a section below.

REPL: the prompt stays live during turns, at the bottom of the screen just above the toolbar and
outlined by a rule above and below the input row — text scrolls above it and the toolbar is the
status line. Enter during a turn: a prompt (a skill included) joins the running turn — echoed at
once with `(joins the running turn)`, the model reads it with the next tool results, and if the
turn ends first it runs as the next turn; a command queues behind the turn, in order, silently —
the toolbar shows `N queued`, the bold `> ` line comes when the drain dispatches it, so a command
dropped with the queue never was in the transcript;
`/queue` lists both kinds and `/queue clear` drops them — both act at once, even mid-turn — and Ctrl-C cancels the turn together with the queue and the pending prompts. `/help /exit /quit /clear /compact [focus] /usage
/skills /permissions /model <id> /effort [level] /theme [name] /agents /reload /retry /sessions /resume [id] /restart /mcp
/queue [clear] /btw <question> /oneshot <question>`, `/<skill-name> args` loads a skill and `/<server>:<prompt> args` runs
an MCP server's prompt (`/mcp` lists them; `/server_prompt` in Telegram). `/btw <question>`
(from the chat, `/oneshot`) asks a
side question outside the session — the same instructions and model, no tools, no transcript: the
answer prints like a turn's and nothing is kept (its one usage line is the only record). `/tg [on|off]` (Ctrl-G)
is the session's Telegram mirror: on, every reply goes to the chat as well as here. Typing `/`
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
colour, the call as `● name (args)` — the name in the theme's tool colour, the arguments plain, in the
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
between the blocks, `Ctrl-D/U`, `Ctrl-F/B`, `H M L`, `zt zz zb`, counts (`5j`) — or the wheel, three
rows a notch — the footer is the title and the quit hint, no key list; `q` / Ctrl-O — or a notch down
at the end — returns to the prompt with whatever was typed intact. The conversation itself is a window
metro renders and scrolls by default (`[repl] scroll = "metro"`): the viewer's rows above the prompt
block, the wheel, PgUp/PgDn and vim's scrolling keys metro's, `q` back to the end, nothing written to
the terminal's scrollback, and `--resume` needs no replay — the window has the list. `--scroll terminal`
(`[repl] scroll = "terminal"`) is the older mode: the rows are printed under `patch_stdout` into the
terminal's scrollback, the prompt never asks for mouse reporting there (a notch scrolls the terminal's
own scrollback — tmux with `mouse on`, the pane's history — and text selects without a bypass
modifier); the viewer takes the wheel once it is open.
`--resume` (and `/resume <id>` for a session this screen has not shown) draws the loaded transcript
into the scrollback first, as the live REPL drew it — `> ` prompts, answers as markdown, calls as
finished `●` lines, their `⎿` previews with durations and diffs, the usage line per turn — without
the thinking (Ctrl-O has it): the terminal's scrollback scrolls it. A permission question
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

Effort (`[providers.<name>] effort`, default `medium`; `--effort`; Ctrl-T opens a slider popup
over the prompt — `h`/`l`/arrows move, Enter sets, Esc cancels — and `/effort [level]` sets it
directly; the toolbar shows the level): sent as
`output_config.effort` (`low` `medium` `high` `xhigh` `max`, the API's own set) alongside
adaptive thinking, on Anthropic and on Z.ai's endpoint alike; the classifier and compaction
summaries always run at `low`.

Permission modes (`-p`, config `permission_mode`):
- `auto` (default) — static rules first (deny > allow > session grants > class default); only the
  calls the rules would *ask* about go to a classifier model that answers allow / ask / deny. A
  denial is printed (`⚡ auto-denied: …`), an allow is silent, and the classifier's own "ask" shows
  its reason under the call (`auto-check: …`) before the question. Classifier failures fall back
  to asking. The model is `auto_mode_model` — top-level or `[providers.<name>]` — else the
  provider's `fast_model` (glm-5.3-flash on zai), else the main model; `--auto-mode-model` for a run.
- `ask` — always prompt for risky calls. `a` (always) grants a tool for the session; a Bash
  command exactly, and its first plain word as a session prefix (`always rm… this session`). Offered
  only where a grant holds: a call that asks in every mode (`!host`, a `Git` `push`) offers none.
- `yolo` — never ask.
- `read-only` — only read-only tools run; everything else is denied without asking (never a
  prompt, never a button: the mode to leave running unattended).

Where `Bash` runs (since 2026-12-09): in a sandbox container by default — `docker run --rm --network
none --read-only`, one a call, the repo at its own path, nothing of the home directory but a read-only
`~/.metro`, `git`/`rg`/`uv` in the image. Docker's read-only side (`ps`, `logs`, `inspect`, `images`)
passes through a gate; `run`, `exec`, `compose up` are refused. `!host <command>` (or `host: true`) runs
one command on the host and asks every time; `--no-sandbox` or `[sandbox] enabled = false` turns the
sandbox off. `metro sandbox build` builds the image (`metro-sandbox:latest`), `metro sandbox warm` the
project's venv, `metro sandbox status` says where things stand; `[sandbox]` takes `image`, `enabled`,
`network`, `extra_volumes`, `packages`, `shell`, `docker = "read" | "off"` — in the config, or in a
trusted project's `.metro/settings.json`.

Telegram: `/start /new /cd <dir> /mode [auto|ask|yolo|read-only] /stop /status /usage /sessions /resume <id> /help`
and `/skill args`; a message written as one `> ` quote block is unwrapped (the Claude-to-Claude
prompt convention). A bare `/mode` is an inline keyboard (the current mode marked, a tap sets it
and takes effect at once, mid-turn too). metro needs its **own** bot token (`METRO_BOT_TOKEN`): Telegram allows one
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
- [x] live end-to-end: the headless front-end from 2026-12-03; the daemon (`docker/telegram/`) and the
      REPL's inbox from 2026-12-04 — the private `--poll` child above is the fallback where no daemon is configured

### Phase 8 — dogfood ✅ (terminal and Telegram)
- [x] metro reviewed its own README against `cli.py`/`repl.py` through the real loop (4 api turns,
      42k cached tokens) — its findings fixed the `/help` text and produced the Usage section above
- [x] the same from Telegram: the records carry 17 turns asked from the chat since 2026-12-08 — the sandbox,
      the docker gate, the classifier's prompt and `Git`'s classes among them

### Phase 9 — metro's own home, Claude Code's casing, the step's tokens, the pink `!` line ✅
- [x] `~/.metro` is the one home (`METRO_DIR`): setup read there in Claude Code's layout, nothing under
      `~/.claude` any more; a project's `.claude/` stays a fallback behind its `.metro/` (2026-12-02)
- [x] `Grep`, `Write` as `Read`/`Update`/`Bash` before them; the token row counts the current API step,
      `↓` uncached; the input line pink while it is a `!` command; `thinking…`; the sub-agents' menu by
      ↓ on the empty prompt and back by ↑ off its top row, its rows cut to the terminal; the sub-agent
      step budget 60 and a config knob (`max_agent_turns`); metro's own config and sources writable
      without the ask (`METRO_CONFIG`, `OWN_SOURCE`)

Later: subagent definition files (`~/.metro/agents/*.md`), tool search, windowed compaction (images, the
markdown rendering and the Telegram daemon are built).

## Product phase 2 — the feature list

Phase 1 (the harness: build phases 0–9 above, 2026-11-28 → 2026-12-02) ended with metro as the daily
driver. Phase 2 is three things the harness leans on others for:

- [x] **HTTP MCP transport.** `mcp_client._absorb` used to note `"<name>: http transport arrives in
      a later phase"` and skip the server — `youtrack` and `wiki` in `~/.metro/mcp.json` never
      arrived. The streamable-HTTP client of the mcp 2.x SDK (`mcp.client.streamable_http`),
      the spec's `headers` as they stand (`${VAR}` for the tokens), the same `mcp__<server>__<tool>`
      wrapping, `trust` classes and `/mcp` view as the stdio servers; `[mcp.servers.*]` keeps winning by
      name. Accepted when `metro doctor` lists an http server's tools beside the stdio ones.
      *Done 2026-12-03:* `ServerSpec.url`/`headers` (`is_http`), `_connect` over
      `streamable_http_client`, a real-server test (`tests/fixtures/http_mcp_server.py`, the SDK's own
      server on 127.0.0.1 — headers reach it, a dead URL is one failed status), `metro doctor`'s
      `mcp <name>` rows (youtrack 23 tools, wiki 35, live).
- [x] **Scrolling by metro, not by the terminal.** Today history is the terminal's scrollback: output
      is written under `patch_stdout`, and what the user can scroll back through, with what keys, with a
      mouse or not, depends on the terminal's own capabilities (scrollback size, alternate screen,
      mouse reporting). metro owns the scroll instead: the rows above the prompt block are a window
      over the message list, rendered by the viewer's engine — a metro-rendered, metro-scrolled region,
      SGR mouse wheel events included, the terminal asked only for a plain grid. The design:
      `Printer(silent=True)` writes nothing and keeps metro's own rows; `BottomPromptSession` builds the
      region as a `Window` that scrolls to a cursor line (the end while following, the first line to
      show once scrolled); the wheel, PgUp/PgDn and vim's scrolling keys move it, down past the end
      follows again; `--resume` and the restart successor need no replay — the window has the list; the
      transcript goes into the real scrollback on exit (copying is the terminal's from there —
      `/export`, once in this list, was dropped: not needed, 2026-12-03). Accepted when a
      long turn can be scrolled with the keys and the wheel in a terminal with a 0-line scrollback, and
      the pty suite passes under it.
      *Landed 2026-12-02, and the default since the same day (`[repl] scroll = "terminal"` /
      `--scroll terminal` is the older mode):* the
      silent printer, the window and its cursor-based scrolling, follow and scrolled state with the
      footer hint, the keys and the wheel, resume without replay, the per-turn usage lines
      (`Printer.turn_usage_lines`), a pty scenario (`run_metro`, `run_metro_resume`, `run_metro_restart`).
      *The suite ported, 2026-12-03:* every pty scenario's child now runs under the default and reads
      the window's rows — the four about the terminal's scrollback say `terminal` explicitly — and the
      port found two window bugs (a dispatched slash command's `> ` row was never shown under `metro`:
      `effort: low` and the `/btw` answer stood with no command above them; the `metro-*` fixture modes
      were the scroll flag in disguise). *The exit replay, 2026-12-03:* under the default the window's
      rows go into the terminal's scrollback on exit (`Printer.to_scrollback`, a pty scenario of its
      own) — quitting leaves the conversation selectable as the `terminal` mode's did. Done
      2026-12-03: the acceptance above is met (19 pty scenarios on the window, the scrollback four
      on `terminal`).
- [x] **Turn economy — what the phase-1 transcripts show, and the cuts.** `notes/turn-stats.py` over the 40
      sessions of phase 1 (95 user turns, ~3.1k API steps, ~3.7k tool calls, 23 h wall): a turn costs its
      steps, not its output — every step re-sends the whole context (median 144k tokens, p90 432k; ~780M
      cached against 10M uncached and 2.2M output), and the 37 turns of ≥ 20 steps hold ~94 % of the steps
      and ~95 % of the context. Where the steps went, and what to cut:
      - *One edit per step.* 807 steps (26 %) carry a single `Update` and nothing else, 119 carry several;
        897 of the 1 204 edits land in files edited 3+ times in the same turn (370 file-turns). Plan a
        file's changes after one read and send them together: an `Update` that takes a list of `(old, new)`
        pairs (one call, one diff), and the prompt rule "every edit you can see now goes in this step".
        Target: single-edit steps under 10 %.
      - *The check ratchet.* 399 check runs (296 bare pytest, 53 `make check`, 47 ruff) take 2.0 h — 56 %
        of all tool time — and the heaviest turns run 15–30 each (274 steps / 30 checks for a colour
        change, 174 / 20 for the effort slider). The suite is ~80 s of pty scenarios run one after another
        (17 of them, 2–7.4 s each). Cuts: `pytest-xdist -n auto` for the pty tests (wall ≈ the longest
        scenario), a `make fast` (lint + the non-slow suite, ~13 s) for the edit loop with `make check`
        once before "done" (the prompt says so), ruff on the changed files only. Target: check time under
        25 % of tool time, `make check` under 20 s.
      - *Reads that repeat.* ~360 re-reads of a file already read in the turn, ~180 reads right after an
        edit of that file (the result carries the diff); 437 steps (14 %) hold one `Read`/`Grep` and
        nothing else; 210 Bash calls were `rg`/`ls`/`cat`/`sed -n` — a sequential step each, where the
        read-only tools run side by side in one step. Cuts: the prompt rules "the diff is the file;
        re-read only after a failed anchor or a change underneath" and "every read a change needs goes
        in one step"; Grep with context over Read for a region; a failed `Update` returns the nearest
        lines so the retry needs no `Read` (75 of the 156 errors are failed anchors). Target: re-reads and
        reads-after-edit under 1 per turn of ≥ 20 steps.
      - *Bash as the Swiss knife.* 958 steps (31 %) are one Bash call: 109 `git status`/`diff` (a step of
        context for a glance — it could ride the next edit's call), 619 commands prefixed `cd <repo> &&`
        (the shell starts there: noise, not steps). Target: git-status steps under 5 %.
      - *Thinking.* 5.3M chars of it against 0.2M of text — ~65 % of the output tokens. Not a cut by
        itself: mechanical turns (a rename, a colour) do not need `effort high`, and the prompt should
        say when to lower it.
      - *Second reading (2026-12-03, 44 sessions, 114 turns, 3.8k steps, 30 h wall): where the carried
        context goes.* Every step re-sends the transcript: of 1.1B carried tokens 67.5 % was earlier
        turns' history (sessions end at 500–725k; `compact_at` 0.8 × 1M is never reached — 1 compaction
        in 44 sessions), 9.7 % this turn's thinking (resent thinking is billed as input: a
        thinking-dominated step's context growth equalled its output), 5.9 % Read results, 5.4 % system
        + tools, 4.5 % Update (its input and the diff echo). Wall: API 10.5 h (10 s/step), tool
        execution 5 h, 13.3 h waiting on asks. Cuts landed: the wire view (`prune.py`: earlier turns'
        thinking left out, big results of older turns stubbed — ~55 % of what was carried), the Update
        echo reduced to the hunk ranges (1.7M chars), `read_files` seeded on resume (40 refused Updates
        after restarts), a capped sub-agent's findings returned as a result (4 of 18 were asked again),
        Bash cut at 10k (the 30k cap only met file dumps), `effort` default `medium` (thinking was 64 %
        of output tokens), the prompt's two rules (Grep over shell `rg`; an experiment over a long
        trace), CLAUDE.md 49k → 30k chars (the prompt 78k → 56k). Open: 348 re-reads of
        unchanged files (30 % of Reads) and 812 single-Update steps (21 %) — the anchor protocol's cost.
      - *The loop's own scripts.* `tests/fixtures/_pty.py` settles 0.4 s after every wait (~80 waits a
        run) and boots a Python child per scenario (~1 s each, the whole app imported); with xdist the
        two overlap, alone they are the second-order cut.
      Accepted when a re-run of `notes/turn-stats.py` over the sessions after these land shows:
      single-edit steps < 10 %, check time < 25 % of tool time, reads-after-edit < 1 per turn of ≥ 20
      steps, and the median steps of a "small UI change" turn under 40 (phase 1: 147–274).
      *Landed 2026-12-02:* `make fast` (7 s), `pytest-xdist --dist worksteal` (`make check` 95 s → 19 s —
      the default `load` left nine workers idle while two ran the pty tests, 38 s), the multi-edit
      `Update` with nearest-lines errors and line numbers on an ambiguous anchor, the prompt rules
      (`prompts.py`: one `Update` per file per step, reads side by side, no re-read after an edit, the
      narrowest check while iterating), the Bash description's "no `cd` into the working directory".
      *Open:* ruff on the changed files only, the pty fixture's settle and boot, the effort note.
      *Third reading (2026-12-05, 83 sessions, 262 turns, 7.1k steps, 30 h):* single-`Update` steps 12 %
      (860), one-`Read`/`Grep` steps 9 % (615), 1,620 of 2,370 edits in files edited 3+ times, 358
      reads right after an edit, checks 56 % of tool time (1,059 runs, 358 errored), the 89 turns of
      ≥ 20 steps holding 92 % of the steps — the rules above were in the prompt the whole time, and one
      day's own session broke all three (33 reads after an edit, 63 of 75 `Update`s in files edited 3+
      times). *The rules rewritten with their prices* (`prompts.py`): one `Update` per file, the diff
      is the file's state, the narrowest check while iterating and the suite once — each its own
      bullet with the measured cost in it; "a step costs the conversation" kept for the reads rule.
      Accepted by the fourth reading against these numbers.
      *Fourth reading (2026-12-05, 85 sessions, 275 turns, 7.5k steps), with the three new rows of
      `turn-stats.py` — the targets for the next cut:* checks 15 per 100 steps (1,122 runs, 56 % of
      tool time); **reads through the shell 50 % of all file reads** (2,498 range prints of a source
      file against 2,489 `Read` calls); **failed edits 9 % of `Update` calls** (230 of 2,493: 70
      anchors not found, 66 files not read first, 64 modified since read, 30 other). The reads cut
      moved from the prompt to the tools (`Read`'s description says what a range is and that several
      `Read`s go in one step; a failed anchor's error shows whole lines, cut at 100 characters before;
      `Grep` takes `context`), and the prompt keeps one rule per fact: a range with `Read`, a match
      is not a read, a check is a step.
      *Fifth reading (2026-12-07, `turn-stats.py --since 20261206`: 20 sessions, 84 turns, 1.3k steps —
      a cut is judged on the window after it; the cumulative line above holds phase 1):* **worked:**
      single-`Update` steps 2 %, file reads through the shell 8 % of reads (50 %). **Retired as targets:**
      re-reads and reads-after-edit — not one step in the window held a single `Read` of a file already
      read: the 534 re-reads ride in steps with other calls (80 % a different range of a file walked at a
      median 26 lines a read, 16 % after a formatter run, 3 % after a refused edit). **Still the item:**
      checks — 17 per 100 steps, 61 % of tool time (7 % of the wall: every other tool is instant), 40 %
      of the runs errored. Landed: `make check` 30 s → 20–22 s — the pty fixture's settle 0.4 → 0.2 s
      (measured over the suite's 147 waits: the screen's last change comes within 38 ms of the
      waited-for text), the 18-second test split in three (three scenarios in one function), its tool
      call's 3 s → 1.5 s, the recap's hang case at a 0.3 s timeout. Measured and dropped: ruff over the
      whole tree is 0.03 s (not "the changed files only"); `make fast`'s fixed cost is 2–3 s of 12; the
      slow tests first under xdist changes nothing (21–23 s). Open: the pty child's boot (25 × 1.2 s of
      CPU, about a second on the wall) — and the count of checks, which is the prompt's and the task's,
      not the suite's.
      *Closed 2026-12-07, on the user's word — one target unmet.* The sixth reading (`--since 20261206`:
      21 sessions, 99 turns, 1.9k steps): single-`Update` steps 1.5 % (28 of 1,907; phase 1: 26 %) — met;
      shell reads 10 % of the file reads (50 %); re-reads and reads-after-edit retired above; the "small UI
      change" median was not taken after the first reading (the script ranks turns by size, not by kind).
      **Checks: 52 % of tool time against the 25 % target** — 348 runs, 18 per 100 steps (17 at the fifth
      reading), 35 % errored; 10 % of the wall and 78 % of the shell's own running time, "tool time"
      holding the waits on `Question` and the sub-agents too. The suite's share is at its floor
      (`make check` 20 s); how many checks a turn runs is flat since the prompt's prices landed, and the
      item leaves it to the model and the task. Open with it: the pty child's boot.
- [x] **The Telegram front-end's runtime lifecycle.** `telegram_ui.py` closes runtimes with a bare
      `aclose()` and writes the `session_end` record by hand on `/new` and `/cd` — not on `/resume`,
      not at shutdown — so the SessionEnd hooks never fire from a chat and the fire-and-forget hooks
      are never waited for; its turn loop shows no tool call, retry or hook notice; and a chat has no
      way to answer the trust ask for a project's `.mcp.json` servers and hooks (untrusted there, as
      a one-shot is). `aclose(reason=…)` on every path, `allowed_dirs` doubling as the trusted
      directories, a row per call and per retry. Accepted when a SessionEnd hook fires on `/new`,
      `/cd`, `/resume` and shutdown from a chat, and a project server's tools arrive in a trusted one.
      *Done 2026-12-03:* `aclose(reason=…)` on `/new`, `/cd`, `/resume` and shutdown (the by-hand
      records gone; the cancelled turns are awaited before the close, so nothing streams into a
      closed runtime), `build_runtime(trusted=)`/`resume_runtime(trusted=)` with the front-end's
      `allowed_dirs` as trusted, `⟳ retry` and `⚠ hook` notices to the chat. A hook fires once per
      path in the test (`fixtures/write_reason_hook.py` appends the reason: `/new /cd /resume telegram
      exit`). The tool-call rows stayed out on purpose: the status post carries the turn, and a row
      per call was noise in a phone chat.
- [x] **`/btw` answers in a pop-up block.** The side answer prints inline today (`Printer.side_answer`
      under `scroll = terminal`, a kept row under `scroll = metro`). A float over the input block, as
      the effort slider is: the answer as markdown in a boxed block, Esc / Enter closes it, `j`/`k`
      scroll a long one. Accepted when a side answer never moves the conversation window and closes
      with Esc.
      *Done 2026-12-03:* `widgets.answer_box` (a `menu_box` frame, at most `ANSWER_ROWS` 12 rows,
      `…` where rows are cut, `⏹ btw` when Ctrl-C cut the answer; `answer_text` is the pure
      geometry), the third float over the block (`Repl._btw_float`), `Popups.btw` — one popup at a
      time, the slider or the sub-agents menu closes it — and the bindings: Esc / Enter / `q` /
      Ctrl-C close, `j`/`k`/arrows/PgUp/PgDn scroll, the rest swallowed. Both `/btw` paths end
      there (idle: buffered, no longer streamed into the window; beside a turn: as before), the
      usage line a dim row under the question. A pty scenario drives the real keys (`run_btw`:
      the box over the turn's open ●, the window not moved, `j` inert on one row, Esc closes).
- [x] **What the transcripts say the tools should be.** Over `~/.metro/sessions` (2026-12-04,
      3468 Bash calls): `rg` 2296, `head` 1777, `sed` 1743, `cut` 1457, `tail` 1033 — the top five
      segments are one thing, *reading lines out of files* (`sed -n 'Np'`, `head | tail`), 8300
      segments, most of them retries because a multi-line `Update` anchor missed. Then `uv run` 694
      (tests and probes), `cd` 668, `echo` 645, `timeout` 449, `git` ~300 (status, log, add, commit).
      The user, 2026-12-04: "go to transcripts, find the most used commands — convert them to tools".
      *Cut down to what the record supports, 2026-12-05 (the user):* **the lines tool is `Read`** —
      the 1,667 shell prints of a source file's lines split into 35 % one file's one range (`Read`'s
      exact job), 25 % a range piped into `cut` (a *column*: long lines trimmed), 19 % fingerprints
      and byte views (`md5`, `od -c`, `cat -A`), 5 % a search inside one file — so `Read` takes a
      `width`, a `grep` within the range and a `bytes` mode, and no second tool. **No test runner**
      (the user: "will be different for every project" — Bash runs it). **The git tool covers all git
      operations, a plain commit included** — one decision each for ~300 calls. Both below.
- [x] **A tool that restarts the REPL itself.** `/restart` is a slash command: only the prompt loop
      can run it, so the model cannot restart the process it runs in — and when every turn ends by
      Ctrl-C (two hours on 2026-12-04), the auto-restart never fires either, and the fixes never
      load. The user, 2026-12-04.
      *Closed 2026-12-05, as proposed and on the user's yes:* not built. The auto-restart at a turn's
      end covers the common case and since 12-05 carries the draft and the effort level; a stalled
      turn is a retried request and a Ctrl-C, not a restart; and a model restarting itself mid-turn
      would cancel its own turn, which must never happen silently. One piece kept as the open item:
      **a restart's successor runs the queued input** instead of waiting at the prompt (below).
- [x] **A better architect prompt, then the system and sub-agent prompts reworked on it.** The
      2026-12-04 architecture pass ran as three sub-agents with long briefs; two timed out, and the
      one that returned found what the day's bugs had already shown — the Telegram ask path twice,
      the trust rule three times, the restart state hand-threaded through seven flags — none of it
      visible from the docs. A prompt that makes the *map* first (modules, fan-in, co-change), then
      asks for the duplicated rule rather than the smell, and that survives a sub-agent timeout
      (a map the orchestrator keeps, findings as leads to re-read). Then `prompts.py` and
      `SUBAGENT_PROMPT` on its findings: the day's 8300 `sed/head/cut/tail` segments say the
      Read/Update contract is the prompt's biggest cost. The user, 2026-12-04.
      *Done 2026-12-05, on the record rather than the recollection.* The 24 sub-agents on file say
      the two that "timed out" died of a provider read timeout (`[ReadTimeout: ]`, 8 and 10 minutes
      in — the cap path kept its findings, the provider-death path dropped them all), and that
      brief length was not the variable: the 1,300–2,200-character briefs ran as long as the
      6,000-character ones. The map is a script now (`notes/archmap.py`: inventory, fan-in/out,
      cycles with `TYPE_CHECKING` imports apart, hotspots and co-change from the log) and stays with
      the orchestrator; the `architecture-review` skill's fan-out is one finite question per
      sub-agent with a step budget; a sub-agent is told its budget and writes each finding down as
      it confirms it (`SUBAGENT_PROMPT`), and the tool hands back what it wrote when it ends early
      (`tools/agent.py` — a limit, a provider failure, a cancel), `LoopError.kind` telling a
      provider death from a fault. The real-provider check (three runs, 4 steps and 24 s each under
      `max_turns=18`) found the real drift in both targets. The system prompt lost one rule that was
      never the problem: 96 % of the 2,000 shell searches are pipelines or filters, which the
      `Grep` tool cannot express (the rule covered the other 76); and the re-read-after-edit rule
      now says where the next anchor comes from. *Corrected the same afternoon, on a finer cut*
      (a scan of the session records): of the 354 reads right after an edit, 29 % were first reads
      of the next region — right behaviour — and of the 251 that re-read a range seen before, more
      than half followed a *failed* edit (70 refusals for a file not `Read` in the session, each
      answered by a token re-read of at most 12 lines; 64 "modified since read"; 68 anchors not
      found, whose "copy the exact text" lines are cut at ~100 characters). The lever is the failed
      edit, not the re-read. *Open:* a raw `ReadTimeout` inside a stream
      body is not a `ProviderError` and is never retried (seen in a live probe); a
      model that keeps findings in its head writes no trail to hand back — the prompt asks, the
      harness cannot make it.
- [x] **The queued input runs after a restart** (measured 2026-12-07, then fixed). The item said a
      prompt typed during the turn, or a Telegram message taken, sat queued after a restart and waited
      for a keystroke. Measured first: a prompt typed during a turn joins it, and the turn's drain
      delivers it before the turn task ends; a Telegram message taken under a turn is the daemon's to
      hand the successor (a record stays its taker's pending until it polls *idle* again, and the inbox
      does not while a taken message waits — the successor, a new client, is handed it:
      `test_a_message_taken_under_a_turn_…`, through the real `Router`). The keystroke was the
      terminal's: the restart's exit runs with no prompt up, the terminal back in cooked mode, where the
      line discipline turns Enter into a newline — two prompts typed in that second reached the
      successor as one unsubmitted draft on its line. Now `_restart` holds the terminal until the exec
      (no canonical lines, no echo, Enter kept): the successor's prompt reads each key and submits it
      (`run_restart_typed`: without the hold the scenario fails every time). The one piece kept of
      "a tool that restarts the REPL" (closed above), 2026-12-05.
- [x] **A git tool — the frequent operations, vetted, a plain commit included** (2026-12-06).
      Measured first (a scan of a week of sessions): 9,487 Bash calls held
      git, and `git status --short` alone was 4,346 of them — the most frequent shell command of
      all. One `Git` tool, a fixed operation list (`status diff log show branch add commit checkout
      stash fetch pull push`), each a known argv: the model cannot pass a flag string, an option, or a
      shell metacharacter, and `commit`'s message is a parameter, never a quoted line. **A tool's risk
      is per call** (`is_read_only_call`, `tools.read_only_call` — the one answer the policy, the loop's
      grouping and a sub-agent's view share): the reads run unasked and parallel-safe, the writes ask
      as the Bash call they replace does, and `push` asks in every mode but read-only and under any
      session grant (`always_asks`: publishing is the user's call every time). A sub-agent gets the
      read operations alone (`ReadOnlyView`). The user, 2026-12-05: "Git tool should cover all git
      operations, including just commit"; 2026-12-06: structured, and no test-run guard on `commit`.
- [x] **A docker MCP — investigated, not worth it** (2026-12-05). Two servers exist: one abandoned
      (`QuantGeekDev/docker-mcp`, last pushed 2024-12), one active but all-or-nothing
      (`ckreiling/mcp-server-docker`, 761 stars: the Docker socket mounted, `build_image`,
      `create_container`, `create_network`, `create_volume`, `docker_compose`, and no tool filter or
      read-only mode). The read-only queries it would replace — `docker ps/logs/images/inspect` — are
      allowed in Bash since 12-05; the rest is power the model should not have unasked. Closed.
- [x] **A web tool: the provider's own server-side fetch and search.** A URL in the transcripts was
      read through `curl` in Bash (one ask each) and a search was not possible at all. Investigated
      (2026-12-05) — a fetch server bought, or built in-house — and then the user: "z.ai has built in
      fetch tool - try that". It does, and it runs server-side: the endpoint takes `web_fetch` /
      `web_search` in the tools list, runs them itself, and returns a `mcp_tool_use`/
      `mcp_tool_result` pair in the answer (`ProviderConfig.server_tools`, zai's default;
      `RawBlock`s to metro — the pairing rule never sees them, `tool_uses()` counts no `ToolUseBlock`).
      Probed live: a page fetched and quoted, a dated search answer the model could not know (Python
      3.14.10, 2026-10-25), two whole turns through `AgentLoop` with metro's own `Read` beside them —
      the turn ends, the blocks ride the wire back untouched. No key but the provider's, nothing
      fetched or installed on this side; the third-party survey is moot. The docker MCP: closed above.
  No test runner tool: one per project (the user).
- [x] **The transcript viewer: a full architecture sweep.** The scroll mechanics live in four
      places — `Repl._conversation*` (the rows, the memo, `_convo_first`, `following`),
      `layout.ConversationControl` (the per-frame read), `transcript._Pager` (the Ctrl-O viewer's own
      cursor), and the `vertical_scroll`/`render_info` coupling with prompt_toolkit's
      `_scroll_when_linewrapping` (a cursor-driven rule that only raises). The day's bugs all lived
      on those seams: the crawl (a per-frame preset fighting the rule), `G` not landing, whole
      answers vs streamed re-renders, the recap's anchor, the head-without-end frame. One owner for
      "where the window is and why", in rows; the viewer and the window share it. The user, 2026-12-04.
      **The sweep is done (2026-12-06), the one owner is not.** Three sub-agents, one question each
      (the row kinds rendered in both places; the Ctrl-O → first-frame hand-offs; what `Repl` knows of
      the viewer), every lead re-read; two reproduced and fixed: a message replaced in place left the
      viewer's memo stale (`ViewerCache` counted, never looked — the identity pass runs on every call
      now, a generation in the key), and `suspend()` sat outside the `try` in `_show_transcript` (a
      renderer fault held every later row for the session). One lead did not survive: "`/theme` leaves
      two themes in one viewer" — the rows carry class names, the hexes are applied at paint time.
      Measured drifts still open, each a deliberate-or-not to decide: the running `●` is bold base-fg
      in print and tool-blue in the window; the `> ` prompt bar exists in print only; a result is the
      summary in print and 12 content lines in the window, at another indent; warn/error rows kept
      under `metro` lose their colour; `transcript.py` (1,238 lines) is the style, the row renderer, the
      cache and the prompt_toolkit app in one file, and co-changes with `repl.py` 19 times and
      `render.py` 15 in a week. **Decided by the user (2026-12-06): 1–3 are deliberate; 4 and 5
      fixed.** *4:* a kept row is `(text, dim, at[, kind])` — `theme.WARN` / `ERROR`, named by the five
      coloured callers, painted by `note_lines` from `transcript.warn` / `transcript.error`. *5:*
      `viewer.py` — `ViewerCache`, `_Pager`, `show_transcript` — split out of `transcript.py` (493
      lines: the rows, the one renderer the window, the viewer and the replay share), its tests into
      `test_viewer.py` / `test_viewer_cache.py`, `startable` names the new module. **The one owner,
      built to its honest size (2026-12-06, the user's "go ahead"): `scroll.py`.** The two surfaces
      scroll by different rules on purpose — the window through prompt_toolkit's cursor, by lines; the
      viewer owning its offset, by screen rows — so one object cannot drive both. `Scroll` owns the
      state (`following`, `first`) and the questions: `cursor()`, `scroll_by()`, `at_end()`, and
      `keep_top()` — the row the reader had at the top, found again after a rebuild, the window's rule
      since 2026-12-03 and the viewer's now. `Repl._conversation*`, `_scroll_conversation` and
      `_follow_conversation` ask it (the old names are properties over it); the viewer's refresh asks
      `keep_top`. `test_scroll.py` is the contract, no terminal. **Not proven end to end for the
      viewer:** a pty scenario that passes with the rule disabled was written and removed — a turn's
      rebuild grows the transcript at its end, so no row above the reader ever moves; the case that
      would (rows inserted above the top) needs a compaction or a resume under an open viewer.
      **The second sweep (2026-12-07, deep — four read-only sub-agents, every lead re-read) and the one
      owner made true, on the user's "go" after the design was agreed (`scroll.py` re-authored):**
      `Reader` names its quantities (`height`, `first`, `shown`, `rows_of`, `offset`) — two adapters had
      answered the same `rows` with a count of lines in one and the screen rows in the other;
      `WindowReader` is the one adapter (`repl._WindowReader`, `viewer._WindowView` and the duplicate
      `viewer._View` are gone); `at_end` is exact over wrapped rows, and `end_in_view` is the one answer
      both surfaces ask; `Scroll.preset` replaces the REPL's direct `vertical_scroll` write; the aliases
      (`following`, `_convo_first`, `_convo_down`) are gone. *Found and fixed with it:* **the Ctrl-O
      viewer never followed a turn on a real session** — its refresh read "at the end" off the Window's
      offset, past zero on any transcript taller than the screen (the suite's scenario passed on one
      that fits); `run_live_transcript_tall` is its regression, `run_wide_scroll` the window's over
      wrapped rows. A first cut of `scroll_by` broke the window's own scenario — a batch of notches
      re-read a stale frame; `end_first` keeps the state the source in a batch. `test_scroll.py` is the
      contract (11 tests); `make check` 669 in 21 s.
      **Found, each a small fix or a product call (the next item):** *A1, critical, reproduced in a
      real pty:* the window's memo key misses two events that change rows in place — the recap landing
      (the window keeps the answer's opening) and the turn's usage line whenever a Stop hook outruns the
      0.25 s ticker (this machine's is 0.28 s): with a 0.4 s Stop hook seeded into the suite's child the
      usage line never appears. *A2:* the viewer has no error boundary. *A3:* an ask under the open
      viewer is invisible in the terminal. *A4:* the endpoint's own tool blocks (`mcp_tool_use` /
      `mcp_tool_result`: `web_search`, `web_fetch`, `web_reader`) are drawn by no surface. *A5:* the
      suite's blind spots — no hooks, an instant recap, transcripts that fit the screen (the third is
      closed by `run_live_transcript_tall`). *A7:* a `!` command's output sits above its prompt in the
      window. *A8:* the viewer has none of metro's own rows. *A9:* the open viewer's memory is linear in
      the session.
- [x] **The viewer sweep's fixes.** A1, A2, A3, A5 — done 2026-12-07, each with a test that fails
      without it; the product calls taken one at a time, by menu. *A1, the memo key:* it carries
      `loop.running` and the recap lines as they stand, and the kept-rows rule what each message's rows
      were drawn with (its usage line, its recap) — the key alone was not enough: the answer's old rows
      were reused (three attempts; the recap is the one message field that changes in place after its
      rows are drawn). Tests: the recap lands after a frame; a frame under a 0.4 s Stop hook; a real pty
      under the hook (`_Pty(stop_hook=…)` — the suite's child had run no hook at all). *A2, the
      viewer's boundary:* a fault on Ctrl-O or a sub-agent's transcript is a note and the prompt
      returns; the live refresh, which died silently, says its fault in the footer and keeps polling.
      *A3 (the user's choice: leave the viewer):* `show_transcript(leave=…)` — a permission ask or a
      `Question` waiting closes the viewer on its beat and makes every motion refuse a key
      (`Binding.filter` is a plain attribute: one walk, not forty handlers); the prompt block draws the
      question. *A5:* the fixture's `stop_hook`; a frame drawn before the recap lands. *A4 (the
      user's choice: call and result rows):* `transcript.server_tool_rows` — a `mcp_tool_use` and
      its `mcp_tool_result` in one message as `● name (args)` with the result under it, the `●` green
      or red; the window and the viewer, from the list. *Named open:* the printed REPL never sees an
      event for these blocks (the loop emits none), so under `scroll = terminal` they show on a
      replay alone. *A7 (the user's choice: under its prompt, as print):* a `!` run's output is spliced
      into its prompt's own lines (`_message_lines(under=…)`), right under the `> !` row and before the
      usage line — until 2026-12-07 it stood above, filed at the index its prompt's message took before
      that message existed. *A8 (the user's choice: usage and recap in the viewer):* `ViewerCache` takes
      a `closing` callback — the window's own two builders over the whole list — and splices a turn's
      usage line and `↳` recap under its answer (`_with_closing`); the key says the recap lines and a
      cached message is drawn again when its closing rows change (the same two facts A1 needed). The
      kept rows and the resumed line stay the window's. *Cost of the change:* five pty scenarios pinned
      to sixteen rows — the vim keys, the search, the wheel, the window's own scroll — were re-derived
      from the viewer's real screens, not by hand; `gg` in the window's scenario instead of a notch
      count. *A9, measured (2026-12-07; the recipe is in the memory note `measurement-recipes`):* the
      open viewer holds ~3 KB a
      message — 5 MB on 2,000 messages, ~51 MB at 20,000; the join adds references, not bytes;
      `closed()` releases it all (the dropped rows have no referrers — checked with `gc`, not inferred)
      and keeps the tail's 0.2 MB. Not a defect at any session a person reads; the "54 MB at 777" the
      docstring carried was the cold open's one-shot render, not the cache — corrected there. **The
      sweep is closed:** A1–A5, A7–A10 fixed or measured; the printed REPL's live path for the
      endpoint's own tool calls is the one named open. The sweep's report, whole, with its JSON block:
      `notes/reviews/viewer-2026-12-07.md`.
- [x] **Rework the recap message.** The end-of-turn `↳` line (`recap.py`) was a ledger of what the
      turn's tool calls did — `files: a.py (+3 -1)`, `checks: ✓ make check`, `bash: docker ×2` — and
      the day's turns showed its limits: a recap that names no file when a write's summary does not,
      a turn of repairs to the model's own scratch scripts reading like work, a `checks: ✓` on a
      check that passed after three that errored. The user, 2026-12-05.
      *Done 2026-12-05, on the user's two lines:* "cut all the verbose data - only number of tool
      calls without tool names, no checks; also a small recap of what was done this turn - standing
      questions and what is ready - small summary in a few sentences". The ledger is one row, the
      count with its failures; the summary is the answer's own opening, quoted verbatim (up to three
      lines, cut at a sentence) — measured first: 116 of 135 final messages already named what is
      open or ready in their first sentences. No second model call. Telegram's receipt carries the
      count alone, its answer being the message above.
      **Rewritten 2026-12-06, the user: "does not look correct", then "2".** A scan of the day's 21
      turns (a scan of the session records) named it: `asked: 1` for a one-word menu answer; the
      summary was the answer's status opener ("make check is green…", "Sent (1/1)…") and not its
      result; raw markdown in a dim row; and a Telegram prompt's `asked:` began with the morning's
      marker. The summary row is the fast model's one line now (`recap.summarise`, `RECAP_PROMPT`:
      what was done and what is open, identifiers copied exactly) — measured ~1.4 s, ~1,140 tokens in,
      ~35 out — kept on the answer (`Message.recap`, a `recap` record), replayed on a resume, fetched
      off the prompt's path, drained on the way out; a `-` or a failure is no line, the opening stands.
- [x] **A fork in the work is a menu, not a guess.** The user, 2026-12-06, as `/model` was being
      designed around three open choices: "if there are multiple choices along the way to be made —
      go with interactive menu to choose one each step — like claude does". Claude Code's
      `AskUserQuestion`: when a turn meets a fork the model asks, a few options and one question at
      a time, and the front-end renders the menu — ↑/↓ and Enter over the input block here, buttons
      in a Telegram chat; a one-shot has no one to ask and takes the default. Until it lands the fork
      is a numbered menu in the reply, one per message. The shape to design first (it touches the
      loop, both front-ends and the tools): a question asked the way a permission ask is
      (`PermissionRequest.future`, each front-end resolving it its own way) behind a read-only
      `Question` tool whose result is the answer; a bounded wait with a stated default, as the
      Telegram ask has. Accepted when a pty scenario shows the menu and answers it by key, and the
      transcript says what was asked and chosen.
      *Done 2026-12-07:* `tools/question.py`, a read-only `Question` tool — the loop asks in a
      pre-pass before anything else of the step runs (`QuestionRequest`, each front-end resolving it as
      it does a `PermissionRequest`), the answer the call's result. Three menus: the terminal's box over
      the input block, the line under it the answer field (↑/↓ or a digit, Enter, Esc, typed text); the
      Telegram keyboard with `⌨ Type something` and `✕ Skip` — in `metro telegram` and in the REPL with
      the inbox on, both menus at once and whoever answers first wins; a one-shot's on stdin (the default
      on a pipe, said). Unbounded, not a bounded wait: the menu holds until answered, skipped or the
      turn cancelled (the design's choice, 2026-12-07). Accepted as written — the pty scenario
      (`run_question`, five turns), the options under the call and the answer under them — and live
      from the phone: a tap, and a typed reply.
- [x] **Sound is the harness's, with a mute** (2026-12-06). The user: "rework sound capability from
      hook to harness natural feature, together with mute ability". It was two hooks in
      `~/.metro/settings.json` shelling out to `afplay`. Now `sound.py`: the cues ride metro's own events
      — a turn's end, an ask, an error — in a task of their own; the mute is `~/.metro/sound-muted`, so
      a restart keeps it; `/sound [on|off]`, Ctrl-S, a 🔇 in the toolbar; `[sound]` names the files (the
      two hooks' carried forward). A turn answered within 5 s of the last key is being watched — no cue;
      a cancelled turn is silent; an error sounds whatever the watching. **Open:** the pty scenario of
      its acceptance (the bell on a turn's end, none muted, the mute across a restart) is not written —
      the cues are unit-tested (`test_sound.py`, two `Repl` tests), not driven through a terminal yet.

## Product phase 3 — the feature list

The items that outgrew phase 2 (the user, 2026-12-05: "move metro api client to phase 3").

- [x] **metro's own API client** (2026-12-09). `provider/` was the one module that imported `anthropic`, and the SDK
      decides a lot metro then works around: the `[1m]`-suffix alias quirk, the `[1m]`-less ids Z.ai
      wants, the buffered tool-input streaming Z.ai does, the parsed-event names (`message_start` vs
      `raw_message_start`), retries metro already owns (`ProviderError.retryable`, `max_retries=0`),
      the error shapes `metro doctor` probes by hand. An inventory of what the SDK is used for
      (the stream call and its event union, the auth headers, `cache_control` placement, the thinking
      and `output_config.effort` fields, the message types `block_to_dict`/`block_from_dict` already
      translate, and — since 2026-12-05 — the server-side `web_fetch`/`web_search` tool declarations,
      whose `mcp_tool_use`/`mcp_tool_result` blocks must arrive as `RawBlock`s), then a client of
      metro's own over `httpx2` — SSE parsing, the event shapes as
      `types.py` events, bearer / `x-api-key`, the error classification `ProviderError` already carries —
      and the `anthropic` dependency dropped; an OpenAI-compatible provider becomes a second
      `provider/` module on the same client. Accepted when `metro doctor` reports the same findings
      against zai and anthropic with the SDK uninstalled.

  **Built (2026-12-09), on the inventory and the wire recorded raw — `notes/scratch/wire_record.py`, its
  frames kept as fixtures under `tests/fixtures/wire/`).** The SDK did five things for metro, behind one seam
      (`Provider`): the streamed message, the one-shot, the models list, the timeouts, the error classes.
      Two files imported it (`provider/anthropic_provider.py`; `doctor.py`, the instrument).
      What the recording showed a client must reproduce:

  - **`signature_delta`** ends a thinking block on the wire; metro forwards `thinking_delta` alone, and
    the signature reaches the transcript only through the SDK's *final message*. The stream assembler
    accumulates it — else a thinking block loses its signature on resend.
  - **Usage is split**: z.ai reports zeros at `message_start` and the real counts in `message_delta`; the
    SDK merges them, and so does the assembler (`Usage` at `MessageStart` from the start frame, at
    `MessageDone` from both).
  - **Errors are JSON with a status** (`{"type":"error","error":{"type","code","message"}}`):
    the classification is a function of `(status, body)` — `RETRYABLE_STATUS`, `RETRYABLE_ERROR_TYPES` —
    not of SDK classes; a `retry-after` header rides along.
  - **The SDK's request headers** (`anthropic-version: 2026-10-21`, a dozen `X-Stainless-*` telemetry
    ones) are not a specification: the bare request with `2023-06-01` is answered on z.ai, and the client
    sends `anthropic-version` from the config (`ProviderConfig.api_version`, default `2023-06-01`),
    bearer or `x-api-key` by `ProviderConfig.auth`, nothing else.
  - **The models page** is camelCase on z.ai (`hasMore`, `lastId`), snake_case on anthropic: both read.

  As built: `provider/transport.py` (the request builder and the failure classification — pure; the
  frames are `httpx2.EventSource`'s, which httpx2 ships and the SDK had wrapped), and the stream
  assembler, `complete` and `list_models` in `anthropic_provider.py` behind the same `AnthropicProvider`
  class — no wrapper stage was needed, the loop and every frontend never saw the difference. `doctor`
  asks the wire directly (`doctor.Wire`). The SDK's own suite (`test_anthropic_provider.py`) runs
  unchanged against the new client but for the transport's class: it is the regression oracle.
  **The acceptance:** the whole suite with the SDK uninstalled (785), `metro doctor` on z.ai with every
  provider probe `ok`, a real turn with a tool call and a cache read. (The item's text had named real
  Anthropic as a second endpoint; dropped on the user's word — a provider not in use.)
  A second adapter (OpenAI-compatible) is a sibling assembler over the same transport.

### Added on the record's word (2026-12-08)

Thirteen needs read off the sessions and the source ("what else would a harness need?"), built in one day —
each with its test, its decisions-log row below and its line in `METRO.md`:

- [x] **A cut step off the wire.** One stand-in pair for a response the endpoint cut at `max_tokens`; its
      partial inputs never come back (on 2026-12-05 one such step cost about 100M tokens of context).
- [x] **A burst cap.** `max_tool_calls` (32): a response with more calls ends the turn as degenerate, none run.
- [x] **The degenerate guard, on by default.** `degenerate_guard`: off | text | both — the phrase rules and a
      vocabulary rule for the text, measured over the record first.
- [x] **The check, first-class.** `"check"` in a project's `.metro/settings.json`; a run is a `check` record;
      the environment names it.
- [x] **A turn's kind.** A `turn_kind` record: what the turn was asked to be, the size, the origin.
- [x] **A swap invariant.** A test that nothing but the inbox's key names the old session after a `/clear`.
- [x] **A path rule for `rm`/`mv`.** A file read this session, inside the allowed paths, is deleted unasked.
- [x] **The classifier's own words.** Every verdict an `auto_verdict` record.
- [x] **A progress surface.** `Progress`: the plan and the note; a row in the block, a status line in the chat.
- [x] **The loser's answer.** A reply to a question already closed is said once, never run.
- [x] **Images.** `ImageBlock`: an MCP result's, `Read` of a picture, a photo from the chat; files beside the session.
- [x] **A programmatic surface.** `metro.records` and `metro stats`.
- [x] **Worktrees.** `--worktree[=NAME]`, `/worktree`; `/exit` asks keep / merge / drop.
- [x] **Plan mode.** `/plan`, `-p plan`; `ExitPlanMode` presents the plan.
- [x] **The question box, readable** (the user, mid-day): a label on a line of its own, its explanation under it.
- [x] **`/trust` in place** (the user, after the tag's first list: "trust command should not clear the
      session"). The marker written, and the project's servers, hooks and declared `check` loaded into the
      running session — the transcript, the context and the id stay.
- [x] **An unasked scratch tree** (the user: "add explicit permission to modify notes/scratch w/o user
      permission"). `scratch_paths`: an `rm`/`mv` whole inside one runs unasked. `/tmp` joined it the same
      day ("never ask").

### The tree as it stands (2026-12-10)

Where the work is, checked against the code and the records — `v0.1.0` is `bc17c11`. "Seen live" means the
sessions under `~/.metro/sessions` say so (`notes/tools/live_census.py`: each turn's origin and the tools it
called).

**Seen live:**

- The Bash sandbox (2026-12-09, the user's "Go with 1 first — maybe use docker?"): one throwaway container a
  call, proven before a line of the tool was written — the confinement, 0.15 s a call, the venv rule the
  proof's own accident taught — and in use through the 2026-12-10 sessions: this checkout's whole suite runs
  inside it (41 s). Tests against the real daemon: `test_sandbox.py`.
- The docker gate in it (2026-12-10): `ps`, `logs`, `inspect`, `images`, `image inspect` by tag, `history`,
  `top` from a sandboxed call, every change refused. Its first real use found one read refused by mistake —
  `docker image inspect <repo:tag>` — and asking the real CLI named five more; the list is the CLI's own
  word now.
- `Progress` and `Question` from Telegram: of the 17 turns the records carry as asked from the chat since
  2026-12-08, 9 published a plan and 6 asked a question.
- The Telegram `/` menu listing MCP prompts (2026-12-09): the chat's list is the bot's commands and its
  default session's `server_prompt` commands — proven against the rebuilt daemon.
- MCP over streamable HTTP under a real turn: the daemon's own server (loopback) — 61 `send_telegram` calls
  inside turns since 2026-12-06.
- `/trust` in the REPL over this checkout: trusted, its declared `check` loaded (9 `check` records on
  2026-12-10).
- metro's own API client, in its first fifteen hours (the census of 2026-12-10, 14:00): 18 turns, 492 steps
  and no turn error; one compaction and 7 resumes through it; 330 classifier verdicts.
- The new client's failure paths in a real `metro` process (2026-12-10, `notes/tools/client_failover.py`: the
  one-shot against a local endpoint that misbehaves — no network, no key): a stream dying before any text is
  retried and answered; dying after its text began, not retried, the partial text kept and never duplicated;
  a step cut at `max_tokens` keeps its text.
- A sub-agent under the new client (one, 2026-12-10 — a reading of where `doctor` and the client can reach
  response headers).
- `[sandbox] extra_volumes` and `packages` (`notes/tools/sandbox_settings_proof.py`: a throwaway image with
  `procps` built from a project's table, a volume mounted read-only, its write refused).
- Rate limits on z.ai, measured (`notes/tools/rate_limit_headers.py`): a 200's headers say nothing of them.

**Built and tested, not yet seen live:**

- Plan mode's `ExitPlanMode`: no call in any recorded turn since it was built (2026-12-08).
- A real `--worktree` session end to end.
- MCP over HTTP for youtrack and wiki under a real turn (`metro doctor` accepts it: youtrack 23 tools,
  wiki 35).
- `/trust` over a real project `.mcp.json` (unit-tested with the echo server, the pty scenario over a
  settings file; no project has one yet).
- MCP resources and prompts (2026-12-09): `ListMcpResources` + `ReadMcpResource`, and
  `/server:prompt args` — the echo fixture's, unit- and real-server-tested; your gitlab server's three
  resources and three prompts are listed by the live probe; never called inside a turn.

**Wanted, not built:**

- **Cost per turn — TBD** (the user, 2026-12-09: "Price table is unneeded, only rate limits, and they
  require web cookie" — and the API agrees, measured 2026-12-10: a 200's headers on z.ai carry nothing of
  limits, so `doctor` has no row to show; a refusal's `retry-after` is the one the client reads).
  `[prices.<model>]` in the config stays as it is — a table of one's own shows the
  cost — and without one every cost line is left out (a zero cost is never drawn), so nothing reads $0.00.

**Open questions:**

- None at the moment: the phase 3 list is built (above). What a harness might still want: the user's
  question of 2026-12-09, answered in the chat — not yet a list here.

**The `/btw` architecture sweep (2026-12-09) — its six findings, fixed the same day.** The report with
its evidence is in `notes/reviews/btw-2026-12-09.md`, its resolution at the end:

- **A1** — the box is a modal over a live turn and swallowed a waiting ask's keys. Now an ask or a
  Question closes it, and an answer ending under a waiting ask is held until the ask is answered
  (`Repl._btw_yield`, `_show_btw`). A pty scenario for each way round.
- **A2** — a side question's spend (the whole system prompt, ~27.5k input tokens) is kept apart on the
  loop (`side_usage`) and shown by `/usage`. No record: the session vocabulary is untouched.
- **A3** — `/oneshot <question>` is a command in a REPL session: `/btw` under the chat's name.
- **A4** — `AgentLoop.collect_ask` is the one collector (`AskResult`); a stopped `/oneshot` posts its
  partial answer marked `⏹ cancelled`.
- **A5** — `Printer.side_answer` and its two tests are gone; the docstrings that described it are true.
- **A6** — `Popups` is one state (`current`, `index`); the three names are views over it.

**Since `v0.1.0`:** `9f64aa5` — the `/tmp` rule and the push's question; `fdcc12d` — `/tg` (Ctrl-G) and
the sweep's report; `00be138` — the six fixes; `6a0dbb4` — MCP resources and prompts, a `/skill` from the
chat, `Update`'s no-op skip, a restart no longer re-running a Telegram message; `8f8c976` — the first
handshake retried; then the durable prompt (a `prompt` record); `28c080b` — `Bash` in the sandbox;
`302a298` — a question's context; `62ba64a` — a Telegram message under a turn joins it, the bounded
heartbeat, `!host` asks; `80ad954` — the classifier told where a command runs, `Git`'s local changes
unasked; `58aaf3a` — the suite in the sandbox, no `a` where a grant holds nothing; `99a254a` — the docker gate.

Also on the way, outside the block: a prompt recomposed in place (`/trust`, `/reload`) is durable since
2026-12-09 — a resume comes back on the last `prompt` record, its check included.

## Decisions log

The decisions log — one row per decision, with the measurement or the incident behind it — is
[`CHANGELOG.md`](CHANGELOG.md) since 2026-12-18: it had grown to 212 of this file's 294 KB. A new row
goes there, at the bottom.

## Home (`~/.metro`)

metro's own home (`METRO_DIR`), in Claude Code's layout — the same file names and formats, metro's copies,
so the two tools can be tuned apart:

```
~/.metro/
  CLAUDE.md                   the global instructions
  settings.json               Claude Code's format: `hooks`, `enabledPlugins`, `env` (the API key's last resort)
  mcp.json                    user-scope `mcpServers` + `projects/<cwd>.mcpServers` (the shape .claude.json has)
  skills/<name>/SKILL.md      user skills (metro's repo installs its bundled ones here: `make skills`)
  plugins/installed_plugins.json + plugins/cache/   the enabled plugins' skills (`installPath` into the cache)
  projects/<slug>/memory/     the per-project memory (slug: the absolute path with / and . as -)
  telegram_chat_id            the chat `send_telegram` posts to
  sessions/  logs/  history   runtime state
```

metro's own `config.toml` lives in `~/.metro/`, with its `themes/` (2026-12-03: everything metro owns under
the one roof; the XDG directory was the odd one out). A session may change the entries above — and
metro's own sources under its checkout (`config.OWN_SOURCE`: `src/`, `tests/`, `notes/`, the top-level
docs and build files) — with the file tools without the ask: they are write roots and in the default
`allow_paths` (`config.METRO_CONFIG`, `default_permissions`), a static allow the auto-mode classifier
never sees. The `sessions/`, `history` and `logs/` under the same home are not roots (the transcript is
the audit log), nor are `.git/`, `.venv/`, `uv.lock` in the checkout; Bash asks before a deletion there — but not for a plain `rm`/`mv` of a file the
session read inside `allow_paths`, nor for any `rm`/`mv` whole inside a scratch tree (`scratch_paths`: the
checkout's `notes/scratch`, and `/tmp`). Nothing of another tool's is read — not `~/.claude`, not a `CLAUDE.md`,
not its session registry (2026-12-05, the user: metro does not concern itself with Claude Code's
files). In a project `config.project_dirs` is `[<cwd>/.metro]`: metro's own dir, and only it — a
later source wins a skills clash, hooks concatenate in that order, each ancestor's instructions
candidates are the plain `METRO.md`, then `.metro/METRO.md`. A repo works under metro through its own
`METRO.md` and `.metro/`.

## Trust

A project directory's own executable config — the servers of `<cwd>/.mcp.json` and the `hooks` tables of
the `<cwd>/.metro/` settings files — loads only once the directory is **trusted**:
a cloned repo can carry either, and both are processes metro would start before any permission check.
The default is untrusted: the files are read and skipped with a note at the start (`… skipped, the
directory is not trusted (/trust)`). `/trust` in the REPL writes the marker and loads them into the
running session — the servers reconnected, the hooks loaded, a declared `check` named in a prompt composed
again — and the transcript stays (it started a new session until 2026-12-08); `already trusted` otherwise.
The marker is `projects/<slug>/trusted` under `~/.metro` (the memory dir's slug), never in the directory itself and
outside `allow_paths` — the model cannot grant it. A one-shot has no way to ask, so it stays untrusted
there; the Telegram front-end's trust is a phase-2 item. The user's own files (`~/.metro/mcp.json`,
`~/.metro/settings.json`) always load.

## Hooks

Claude Code's hooks, the same format, metro's own files: the `hooks` tables of `~/.metro/settings.json`, then the
project's `<cwd>/.metro/settings.json` and `.metro/settings.local.json` (one event's lists are concatenated in that
order; the project's files load only in a trusted directory — Trust above). A hook is a shell command that gets Claude Code's JSON on stdin — `session_id`, `transcript_path` (metro's
JSONL session file), `cwd`, `hook_event_name` and the event's fields (`prompt`; `tool_name`, `tool_input`,
`tool_response`; `message`) — and answers with its exit code: 0 is success (stdout is context for `UserPromptSubmit`
and `SessionStart`, appended to the user's message and marked as a hook's — Ctrl-O shows it as a dim
`⚙ <event> hook: …` row under the prompt, the conversation window and the printed replay the typed words alone; a JSON `hookSpecificOutput.permissionDecision`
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
MCP server secrets stay in `~/.metro/mcp.json` / the environment — metro's config only references them
with `${VAR}`. `~/.metro/config.toml` and `~/.metro/settings.json` are user-local (chmod 600) and
never committed.

## License

MIT — see [LICENSE](LICENSE). Built for personal use; the Telegram MCP server keeps the
`send_telegram` schema of the earlier hand-rolled server so both tools can share it.

## References

- Design plan: `~/.claude/plans/clever-watching-sparrow.md`
- Claude API reference (skill): `claude-api` (Python README, streaming, tool use)
- Siblings for house style: `~/work/ml/mr_writer`, `~/work/ml/dale-macos`
