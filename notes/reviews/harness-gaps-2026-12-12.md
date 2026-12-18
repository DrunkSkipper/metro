# What the harness still lacks — the 12-10 list, checked against the tree (2026-12-14)

**Purpose:** the user's "what is missing for harness?", then "generate documentation for you to use". The third
reading of that question: 12-08 read the sessions' failures, 12-10 the overview and its gaps
(`harness-gaps-2026-12-10.md`). This one takes that list item by item and says of each what the tree holds
tonight, so "what's next" starts from a list that is true. **For metro's own use:** pick from §2 and §5, re-check
the one item's `file:line` before designing it, and take its number again before leaning on it.
**Read:** the 12-10 review, METRO.md, each item's code.
**Measured:** `notes/tools/harness_gaps.py` and `metro stats` on 2026-12-14 — 48 real sessions (415 turns,
13,234 steps), 67 residue files apart.
**Confidence:** a "still missing" is a read in the code at `f36b251`. The evidence of absence is a search that
found nothing, so a feature spelled another way would be missed. Lines drift: the file is the anchor.
**Changed in the tree:** nothing but this file.

**The same night, on the user's word** ("go with 2, 3, 4, then add a feature to edit queued prompt messages"):
built — items **1** (the JSON mode, both halves), **2** (schedules), **8**, **9**, **13** and **14**, and, not in
this list, the queue picker (`/queue`: edit what waits behind a turn). Item **15** was measured and skipped on
the numbers (below, and README's log: 3 of 298 checks). Nineteen of the twenty-five stand; §5's order is now
its items 3 and 5.

## 1. What the 12-10 list became

| 12-10 | Tonight |
|---|---|
| G1 tool weight | built: `mcp.disabled`, `/mcp off`, `[mcp] defer_tools` — **on by default since tonight** (162 tools: 150,175 chars listed, 49,744 riding) |
| G2 secrets in the sandbox | built: `HOME_MOUNTS`, `[permissions] deny_paths` (ships empty), `redact.py` |
| G3 background tasks | built: `Bash(background: true)`, the `Task` tool, `tools/tasks.py` |
| G4 hooks | built: before the asks, the JSON answers, four more events |
| G5 checkpoints | built: `/rewind` |
| G6 named sub-agents | built: `agents.py`, the `subagent` record |
| G7 soft ceiling | built: `compact_turn_end`, 250k |
| B1 `/context` | built |
| B6c a wire debug log | built tonight: `--debug` |
| B9.1 `/untrust` | built tonight |
| B9.2 a stale venv | **partly**: the shebangs (`sandbox status` says so); a changed `uv.lock` is still unnoticed (§2, item 22) |
| B9.3 console scripts | built tonight, with the shebangs that kept every script from starting |
| B9.6 a Dockerfile comment | fixed tonight |
| D1 CI | **written, untracked**: the push token has no `workflow` scope (item 20) |
| D3 a tag | `v0.3.0` |
| D4 the docs' weight | METRO.md 104k → 74k chars |

A tool's report drawn as markdown was not on that list: reported and built tonight (README, the day's last row).

## 2. Still missing

Each: the evidence (a search or a line), the size, the first step. S is an hour or two, S–M an afternoon, M a
day or two.

### A. Ways to drive metro without a keyboard

**1. A headless JSON mode.** `metro "prompt"` prints for a person: `run_oneshot` hands every event to the
`Printer` (`cli.py:194`); nothing follows a turn while it runs, and `metro.records` reads it after. S–M.
`--output-format json`, one event a line; `--input-format json` after. The base for 2 and for anything that
drives metro.

**2. Scheduled turns.** A turn starts from a typed prompt, the chat, `/retry`, `/oneshot` or `/btw` alone — no
`schedule` in `COMMANDS` (`commands.py:23`). Kinded turns since 12-08: terminal 45, Telegram 29. M, on 1:
`/schedule "<cron>" <prompt>`, kept under metro's home, run headless, reported to the chat.

**3. The prompt line.** Completion answers inside a slash command alone (`completion.py:63`); `FileHistory` is
wired (`layout.py:257`) with no search on a key; no `@file`, no bracketed-paste block, no `#` line to remember.
S each.

**4. Telegram out.** Text only: `send_message`, `edit_message_text`, `send_chat_action`, a reaction
(`telegram_api.py:259–325`); a photo *in* is built. A picture or a file with the answer, a voice note in. S–M,
and the daemon's — a rebuild to go live.

### B. The provider

**5. One adapter.** `provider/`: `anthropic_provider.py` over `transport.py`; `zai` and `anthropic` are two
names, one protocol. An OpenAI-compatible endpoint is a sibling assembler over the same transport.

**6. `context_limit` is the provider's, not the model's** (`config.py:144`; `ModelInfo` carries an id, a name
and a date — `types.py:347`): `/model` to a model with another window keeps the old limit, so compaction fires
at the wrong place. S.

**7. No fallback model.** Six attempts, then the turn ends (`loop.py:1012`). Nine turns lost to provider
timeouts and connections all time: low, until z.ai fails more often.

### C. MCP

**8. `tools/list_changed` is not honoured.** A server's tools are read at connect and at `/mcp reload` alone
(`mcp_client.py:372`, `:425`). S.

**9. An empty call to a deferred tool with no required argument runs on its defaults.** Under
`[mcp] defer_tools` the schema reaches the model through `LoadArguments` or through a refusal — and `{}` on a
tool with nothing required is refused by nothing. S: refuse a deferred tool's empty call until its arguments
were loaded.

**10. `sampling`, `elicitation`, `roots`, OAuth.** The client declares no capabilities (`mcp_client.py:473`);
an HTTP server's auth is static headers. No server in use needs one.

**11. Permission rules where the work is.** A trusted project can add `deny_paths` alone (`config.py:535`);
allow, deny and ask stay in `~/.metro/config.toml` (`config.py:630`), and Claude Code's `permissions` table in
`settings.json` is not read. S–M. The user's to change: it shapes the guards.

### D. What a session leaves

**12. Sessions.** No title (`SessionMeta.first_prompt` alone, `session.py:205`), no search by content, no fork
on a resume, no retention sweep — 115 transcripts, 67 of them residue. S each.

**13. A retry leaves no record.** `RetryScheduled` is a UI event (`loop.py:1021`): provider flakiness is
invisible to `metro stats`. S.

**14. `metro stats` lists invented tool names as tools.** `stats.norm` maps six old spellings and passes the
rest through (`stats.py:34`). Tonight's table has dozens — `Bashashort`, `B Russia`, `Bash血的`, the cut
bursts' leftovers — and two spellings unmapped (`glob` and `list_dir` beside `List_dir`). S: one row for the
names outside the registry.

### E. Tools

**15. Diagnostics on an edit.** No `lint` beside `check` (`config.project_check`, `config.py:495`): a wrong
anchor or an unused import is the next check's finding, a whole step. 486 failed `Update` calls of 4,865. S–M,
**after a measurement** — what a lint on the edited file would have caught in the recorded failures.
**The same night**: measured (`notes/scratch/lint_gap.py`) — 3 of 298 checks failed on a lint finding in a
file metro had just edited; 10 of the 16 failures were checks killed at their timeout, all before a test may
not hang. On the numbers, and on the user's word, **not built**: the lever is a tree with long builds.

**16. `Git` stops at twelve operations** (`tools/git.py:41–43`): `restore`, `revert`, `tag`, `blame`, `merge`
and `rebase` are the shell's.

**17. `Read` of a PDF** is "a binary file": no text out of it.

**18. Skill frontmatter.** `allowed-tools`, `when_to_use` and `context` are parsed and used nowhere
(`skills.py:108–117`); `model` is the defined agents' alone.

**19. Plugins.** The cache is read (`installed_plugins.json`, `skills.py:163`); nothing installs or updates one.

### F. The project around it

**20. CI.** `.github/workflows/check.yml` is written (`make check` on ubuntu and macos) and untracked: the
token that pushes here has no `workflow` scope. A "stage everything" commit would pick the file up and the
push be refused again — stage by path until the token changes.

**21. The frozen build ships no `docker/`.** `metro.spec:18–23`; the Dockerfile's path is the checkout's
(`sandbox.py:51`) — in a binary `metro sandbox build` cannot find it, and every `Bash` call falls back to the
host. `dist/metro` is from 11-30. S.

**22. The sandbox venv goes stale in silence.** `warm` mounts the lock and writes no stamp (`sandbox.py:216`):
a changed `uv.lock` is not noticed, and the check then fails inside and passes on the host. S: the lock's hash
beside the venv, `sandbox status` and the fallback saying why.

**23. The daemon's refused list names `/export` and `/doctor`** (`docker/telegram/server.py:85`), commands
that do not exist.

**24. The sound cues have no pty scenario.** The pty child is always silenced (`tests/pty_harness.py:105`);
`test_sound.py` is unit-level.

**25. Under `scroll = terminal` the printed REPL draws no rows for the endpoint's own tool calls.** The window
and the viewer do (`transcript.py:500`); `Printer.handle` has no branch.

### Asked later the same night: what the list above never asked (H26–H35)

The user: "other features missing in metro?" — so the ones **not** in items 1–25 (`@file`, path completion,
history search and a session fork are items 3 and 12, and are not repeated). Each a search of `src/` and
`docker/` that found nothing, 2026-12-14:

- **The chat sees what a turn changed — built 2026-12-14, `/diff`** (the rest of this entry is as it stood):
  `_answer_to_chat` sent the answer's text alone; from the phone a turn's edits were invisible, and the
  workaround, `! git diff --stat`, makes a turn of it. `rewind.py` already held a tree per turn: `/diff` is
  `git diff` of the two, to the chat as one document (`send_file`). One turn deep, as `/rewind` is — an older
  turn's diff would need the pairs kept.
- **A document sent to the chat** — item 4 gains a clause: the daemon fetches photos alone (`get_file`,
  `docker/telegram/server.py:742`); a log forwarded from the phone reaches nothing.
- **A status line of the user's own** (S). The toolbar's palette is that of the user's own
  `~/.claude/statusline-command.sh` (`status.py:3`), but its segments are fixed; `[status]` recolours them.
  Claude Code's `/statusline` is a command of the user's, run every second, JSON on stdin.
- **A desktop notification** (S) when a turn ends or asks while the terminal is not frontmost: a cue is
  sound (`sound.py`) or the chat today.
- **Custom keybindings** (S): `[keys]` names `vi` or `emacs` alone.
- **Structured output** (S–M): `--json-schema` for a headless run — nothing in `provider/` sends an output
  schema. After `metro doctor` says whether the endpoint takes one.
- **A spend cap** (S) per session, turn or day: `max_turns` and `max_agent_turns` alone.
- **Hooks at four more moments** (S each): a question asked, a background task's end, a config change, an
  instructions reload — `hooks.py` names none of `PreQuestion`, `TaskCompleted`, `ConfigChange`,
  `InstructionsLoaded`.
- **Sub-agents that write** (L, an architecture pass first): the Agent tool is read-only by design and the
  loop runs write tools one at a time; a writer of its own needs a worktree of its own.
- **A remote tree** (L, the same): a session whose files and shell are on another machine — `sbx` is reached
  today by `ssh` commands from `Bash`, each a host call.
- **A benchmark** (M, after 1): the same recorded tasks against two prompts or two efforts, counted in steps
  and tokens. A prompt edit is judged by the next live sessions alone; the JSON mode is what makes it runnable.

## 3. The experiments, re-read on tonight's numbers

- **C0 — sessions in another tree.** Still first. On 12-10, 40 of 43 real sessions ran in this checkout, and
  every session since is metro's own work. Not re-measured tonight. One day in pt-ngfw or FRR re-ranks §2
  better than this file can.
- **C1 — let the sandbox vouch for a contained command.** Weaker than it looked on 12-10 ("40 of 40 verdicts
  were allow"): in the sandbox era the classifier answered 917 Bash verdicts — 894 allow, 19 ask, 4 deny.
  Skipping it would let 23 through. A week more of records, or drop it.
- **C2 — diagnostics on an edit** (item 15): the measurement first.
- **The soft ceiling's week.** It shipped tonight at 250k; `metro stats --since 20261212` after a week says
  what it saved.

## 4. What the record says tonight

- 48 real sessions · 415 turns · 13,234 steps. Over all 115 transcripts: 27,850 tool calls, 158 h of wall
  time, 4.26B tokens carried — 98 % cached.
- **A fresh request is 32k tokens tonight** (the newest session's first step) against 84k at 18:26 and 78k on
  12-10: the four servers switched off in this checkout above all, then METRO.md's trim and `keep_input_turns`.
- **Long contexts are the norm.** 76 % of the steps ran above 200k and carried 90 % of the tokens; 53 % above
  300k (72 %); 19 of 48 sessions went above 300k at their largest step, 9 above 500k, 3 above 700k; 13
  compactions.
- **Calls.** Bash 13,916 (207 errors; 60,640 s) · Read 6,448 · Update 4,865 (486 errors) · Grep 1,289 · Write
  663 · Git 121 · Question 61 (13,033 s — the user's time) · Agent 53 (6 errors; 19,958 s). MCP by server, all
  time: telegram 102 · gitlab 26 · codegraph 14 · youtrack 1 — gitlab's 26 all since 12-10.
- **How a call was allowed.** A static rule 12,234 · the classifier 8,822 · yolo 1,003 · the user's own yes
  467 · a class default 317 · a session grant 139 · local 31.
- **The sandbox.** Since 12-09: 1,062 Bash calls ran in it, 55 on the host by ask, 6 fell back. All time 36
  calls were killed at their timeout; 40 ran between two and five minutes, 12 longer.
- **Reads outside the session's directory.** 242 of 5,918 — 170 under `~/.metro` (metro's own), 40 under
  `~/work`, 20 under `~/git`, 10 under `~/.claude`, 1 under `~/.local`, 1 under `~/.ssh`; no secret-looking
  name among them. `deny_paths` ships empty: `~/.ssh` is the first path to name.
- **Turns that ended early.** Nine provider timeouts or connections, two degenerate outputs, one fault in
  metro under development.

## 5. An order

1. C0 — a day in another tree, then re-rank on its record.
2. 1, then 2 — a headless JSON mode, then schedules.
3. 8 and 9, 14 and 13 — the MCP follow-ups and the record's blind spots: an hour or two each.
4. 15, after its measurement.
5. 20–22, when the token carries the workflow and a release is cut.
6. Of the later ten (the last part of §2): 26 is built (`/diff`); 27 and 28 — an evening; 35 when a prompt edit
   is next judged; 33 and 34 after an architecture pass.

Medium and large ones get the architecture pass first (the user's rule); none is started by this file.

## 6. How the numbers were taken

- `uv run python notes/tools/harness_gaps.py` — on the host: the records are under `~/.metro`. Every number in
  §3 and §4 but the calls table.
- `uv run python -m metro stats` — the calls by tool (§4), over all 115 transcripts, the residue included.
- `notes/tools/tool_chars.py` — the tool list's weight (§1, G1).
- Each "still missing": a search of `src/` and `docker/` for the feature's names, then the line quoted. A
  sub-agent's first pass was the lead; every decisive line was re-read before it was written here.

## JSON

```json
{
  "date": "2026-12-14",
  "measured_with": ["notes/tools/harness_gaps.py", "metro stats", "notes/tools/tool_chars.py"],
  "built_by_this_document": [],
  "items": [
    {"id": "H1", "status": "built 2026-12-14", "title": "A headless JSON mode", "tier": "next", "size": "S-M", "evidence": "run_oneshot prints through the Printer; nothing follows a turn while it runs", "touches": ["cli.py", "render.py"]},
    {"id": "H2", "status": "built 2026-12-14", "title": "Scheduled turns", "tier": "next", "size": "M", "evidence": "no schedule in COMMANDS; 45 terminal and 29 Telegram kinded turns since 12-08", "touches": ["commands.py", "cli.py", "telegram_ui.py"], "after": "H1"},
    {"id": "H3", "title": "The prompt line: @file, history search, paste, # to remember", "tier": "smaller", "size": "S each", "evidence": "completion is slash-only; FileHistory wired, no search key", "touches": ["completion.py", "layout.py", "repl.py"]},
    {"id": "H4", "title": "Telegram out: a picture or a file; a voice note in", "tier": "smaller", "size": "S-M", "evidence": "text alone goes out; a photo in is built", "touches": ["telegram_api.py", "docker/telegram/server.py", "telegram_ui.py"]},
    {"id": "H5", "title": "A second provider adapter (OpenAI-compatible)", "tier": "smaller", "size": "M", "evidence": "provider/ holds one assembler; zai and anthropic share it", "touches": ["provider/"]},
    {"id": "H6", "title": "context_limit per model", "tier": "smaller", "size": "S", "evidence": "the limit is the provider's; ModelInfo has no window", "touches": ["config.py", "types.py", "repl.py"]},
    {"id": "H7", "title": "A fallback model", "tier": "smaller", "size": "S", "evidence": "six attempts, then the turn ends; nine turns lost all time", "touches": ["loop.py", "config.py"]},
    {"id": "H8", "status": "built 2026-12-14", "title": "MCP tools/list_changed", "tier": "next", "size": "S", "evidence": "tools are read at connect and at /mcp reload alone", "touches": ["mcp_client.py"]},
    {"id": "H9", "status": "built 2026-12-14", "title": "An empty call to a deferred tool with no required argument", "tier": "next", "size": "S", "evidence": "passes validation and runs on its defaults; the schema never shown", "touches": ["mcp_client.py", "tools/deferred.py"]},
    {"id": "H10", "title": "MCP sampling, elicitation, roots, OAuth", "tier": "smaller", "size": "S-M each", "evidence": "the client declares no capabilities; no server in use needs one", "touches": ["mcp_client.py", "config.py"]},
    {"id": "H11", "title": "Permission rules in a project; settings.json permissions", "tier": "smaller", "size": "S-M", "evidence": "a project can add deny_paths alone; allow, deny and ask live in config.toml", "touches": ["config.py", "permissions.py"], "note": "the user's to change: it shapes the guards"},
    {"id": "H12", "title": "Sessions: titles, search, fork, retention", "tier": "smaller", "size": "S each", "evidence": "first_prompt alone; 115 transcripts, 67 residue", "touches": ["session.py", "cli.py", "repl.py"]},
    {"id": "H13", "status": "built 2026-12-14", "title": "A retry leaves a record", "tier": "next", "size": "S", "evidence": "RetryScheduled is a UI event alone", "touches": ["loop.py", "session.py", "stats.py"]},
    {"id": "H14", "status": "built 2026-12-14", "title": "metro stats: invented tool names in one row; two spellings mapped", "tier": "next", "size": "S", "evidence": "dozens of rows like Bashashort tonight; glob and list_dir beside List_dir", "touches": ["stats.py"]},
    {"id": "H15", "status": "measured, not built", "title": "Diagnostics on an edit", "tier": "experiment", "size": "S-M", "evidence": "no lint beside check; 486 failed Updates of 4,865", "touches": ["config.py", "tools/files.py"], "before": "a measurement on the recorded failures"},
    {"id": "H16", "title": "Git: restore, revert, tag, blame, merge, rebase", "tier": "smaller", "size": "S each", "evidence": "twelve operations", "touches": ["tools/git.py"]},
    {"id": "H17", "title": "Read of a PDF", "tier": "smaller", "size": "S", "evidence": "binary, not displayed", "touches": ["tools/files.py"]},
    {"id": "H18", "title": "Skill frontmatter: allowed-tools, when_to_use, context", "tier": "smaller", "size": "S-M", "evidence": "parsed and used nowhere", "touches": ["skills.py"]},
    {"id": "H19", "title": "Plugins: install and update", "tier": "smaller", "size": "M", "evidence": "the cache alone is read", "touches": ["skills.py", "cli.py"]},
    {"id": "H20", "title": "CI on a push", "tier": "project", "size": "S", "evidence": "written and untracked: the push token has no workflow scope", "touches": [".github/workflows/check.yml"]},
    {"id": "H21", "title": "The frozen build ships no sandbox Dockerfile", "tier": "project", "size": "S", "evidence": "metro.spec carries no docker/; dist/metro of 11-30", "touches": ["metro.spec", "sandbox.py"]},
    {"id": "H22", "title": "A stale sandbox venv says so", "tier": "project", "size": "S", "evidence": "no stamp beside the venv: a changed uv.lock is unnoticed", "touches": ["sandbox.py"]},
    {"id": "H23", "title": "The daemon's refused list names /export and /doctor", "tier": "smaller", "size": "S", "evidence": "BLOCKED_COMMANDS", "touches": ["docker/telegram/server.py"]},
    {"id": "H24", "title": "The sound cues' pty scenario", "tier": "smaller", "size": "S", "evidence": "the pty child is always silenced", "touches": ["tests/test_pty.py", "tests/pty_harness.py"]},
    {"id": "H25", "title": "scroll = terminal: rows for the endpoint's own tool calls", "tier": "smaller", "size": "S", "evidence": "the window and the viewer draw them; Printer.handle has no branch", "touches": ["render.py"]},
    {"id": "H26", "status": "built 2026-12-14", "title": "The chat never sees what a turn changed", "tier": "next", "size": "S-M", "evidence": "_answer_to_chat sends the answer's text alone; no diff in telegram_ui.py or telegram_mcp.py; rewind.py holds a tree per turn", "touches": ["repl.py", "rewind.py", "telegram_api.py"]},
    {"id": "H27", "title": "A status line of the user's own", "tier": "smaller", "size": "S", "evidence": "status.py: the toolbar's segments are fixed; [status] recolours them, no command feeds them", "touches": ["status.py", "config.py"]},
    {"id": "H28", "title": "A desktop notification when a turn ends or asks", "tier": "smaller", "size": "S", "evidence": "no osascript or terminal-notifier in src: a cue is sound or the chat", "touches": ["sound.py", "repl.py"]},
    {"id": "H29", "title": "Custom keybindings", "tier": "smaller", "size": "S", "evidence": "[keys] names vi or emacs alone", "touches": ["config.py", "layout.py", "repl.py"]},
    {"id": "H30", "title": "Structured output for a headless run", "tier": "smaller", "size": "S-M", "evidence": "no output_schema or response_format in provider/", "touches": ["cli.py", "json_ui.py", "provider/"], "before": "a doctor probe of the endpoint"},
    {"id": "H31", "title": "A spend cap: a session, a turn, a day", "tier": "smaller", "size": "S", "evidence": "max_turns and max_agent_turns alone; no cost limit in config.py", "touches": ["config.py", "loop.py"]},
    {"id": "H32", "title": "Hooks at four more moments: a question, a task's end, a config change, a reload", "tier": "smaller", "size": "S each", "evidence": "hooks.py names none of PreQuestion, TaskCompleted, ConfigChange, InstructionsLoaded", "touches": ["hooks.py", "loop.py", "tools/tasks.py"]},
    {"id": "H33", "title": "Sub-agents that write, in a worktree of their own", "tier": "larger", "size": "L", "evidence": "tools/agent.py: the read-only tools only; the loop runs write tools one at a time", "touches": ["tools/agent.py", "loop.py"], "before": "an architecture pass"},
    {"id": "H34", "title": "A remote tree: the tools over ssh", "tier": "larger", "size": "L", "evidence": "ssh is in src as ~/.ssh alone; sbx is reached by ssh commands from Bash, each a host call", "touches": ["tools/", "sandbox.py", "permissions.py"], "before": "an architecture pass"},
    {"id": "H35", "title": "A benchmark: recorded tasks against two prompts or two efforts", "tier": "larger", "size": "M", "evidence": "no bench or eval verb; a prompt edit is judged by the next live sessions", "touches": ["cli.py", "stats.py", "json_ui.py"], "after": "H1"}
  ]
}
```
