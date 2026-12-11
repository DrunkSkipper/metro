# What else the harness might need — the overview and the gaps (2026-12-10)

**Purpose:** the user's "what else harness might need? read the docs/code, generate a document with overview, list
missing features". The second reading of that question: the first (2026-12-08) read the sessions' *failures* and
built thirteen needs (README, "Added on the record's word"); this one reads what the harness *is*, and what its own
records say it never does.
**Read:** the README (phases, "the tree as it stands", the decisions log), METRO.md, the learning log since 12-08,
every module's contract under `src/metro/` and `docker/`, the three reports in `notes/reviews/`.
**Measured:** `metro stats`, and `notes/tools/harness_gaps.py` over the 43 real sessions under `~/.metro/sessions`
(the other 67 files are test and probe residue — 117 of 11.5k steps).
**Confidence:** high for what the code does — each claim names a `file:line`. Measured where a record exists — the
number and its window are given. Estimates say so. Claude Code's contracts are quoted from memory of its
documentation: check the current reference before one is coded against.
**Changed in the tree:** nothing but this file and the script above. No proposal here was built.

## 1. Overview — the harness as it stands

### What it is

metro, `v0.1.0` plus 21 commits: a terminal coding agent with its own provider client, loop, tools, permissions,
sandbox, sessions and a Telegram front-end.

- 56 modules, 22,550 lines under `src/metro/` — `repl.py` is 3,894 of them (17 %); 1,266 lines in the two Docker
  pieces (`docker/telegram/server.py`, `docker/sandbox/relay.py`).
- 49 test files, 23,361 lines, 871 tests; `make check` 41 s, inside the sandbox.
- Four runtime dependencies: `httpx2`, `prompt-toolkit`, `rich`, `mcp`. No SDK since 2026-12-09.

### The request path

```
terminal ─ Repl (repl.py · layout · commands · completion · widgets · viewer · scroll)
chat ───── TelegramFrontend (telegram_ui.py) ⇄ the dockerised daemon ⇄ the REPL's inbox
one-shot ─ cli.run_oneshot                                │
                                                          ▼
app.build_runtime / resume_runtime → Runtime: provider · frozen prompt · tools · policy · MCP · hooks · loop · session
                                                          ▼
AgentLoop.run_turn: stream → (permissions → hooks → tools)* → answer — every tool_use answered exactly once
    ├ provider/      metro's own Messages client (transport + stream assembler; the recorded wire as fixtures)
    ├ tools/         Read Write Update list_dir · glob Grep · Bash (sandboxed) · Git · Skill Agent · Question
    │                Progress · ExitPlanMode · the MCP wrappers
    ├ permissions.py per-call risk classes, one function for the policy, the loop and a sub-agent · auto_mode.py
    ├ prune.py       the wire view (old thinking and big results left off) · compact.py the summary
    └ session.py     append-only JSONL — the audit log → records.py / stats.py
```

### The surfaces

| Surface | What it has |
|---|---|
| REPL | 29 slash commands (`commands.py:23`); Ctrl-O viewer, Ctrl-T effort, Ctrl-A agents, Ctrl-G mirror, `/` completion; `scroll = metro` |
| Telegram | 11 bot commands; asks and questions as keyboards; a photo in; the `/` menu with the session's MCP prompts |
| CLI | one-shot, `--resume`, `--worktree`; the verbs `doctor sessions stats telegram mcp sandbox` (`cli.py:25`) |
| Tools | 13 of metro's own — 13,830 chars of description and schema — plus 2 for MCP resources, plus the servers' |
| Hooks | 10 events, Claude Code's format (`hooks.py:31`) |
| MCP | stdio and streamable HTTP; tools, resources, prompts; trust classes |
| Config | `~/.metro/config.toml`; a project's `.metro/settings.json` carries `hooks`, `check`, `sandbox` — only when trusted |
| Records | 20 record types; `metro.records` and `metro stats` read them |

### What the record says

43 real sessions, 360 turns, 11.4k steps, since 2026-11-28:

- **Calls:** Bash 12.7k · Read 5.2k · Update 4.1k · Grep 1.0k · Write 0.5k · MCP 97 (telegram 88, codegraph 9) ·
  Agent 36 · Question 44.
- **Carried:** 3.71B tokens, 98 % cached (63.5M uncached in, 9.3M out); a step's context: median 200k, p90 492k.
- **How the 19.2k results that carry the field were allowed:** a static rule 10,134 · the classifier 7,953 · yolo 414 ·
  the user's own yes 379 · a session grant 139.
- **Where the prompts come from:** 25 of the 40 turns recorded with their origin since 12-08 came from the chat.
- **Resumes:** 122 `session_resume` records across the 43 sessions — `--resume`, `/resume`, and the automatic
  restart after a turn that changed metro's own sources.
- **Where it has run:** 40 of the 43 real sessions in this checkout, 3 in `work/ml/harness`. One Python repo, one
  provider, one model family (C0).

### What is solid

1. **Transcript validity.** One turn at a time on a loop; the pairing asserted before every call; Ctrl-C, a denial,
   a burst and a provider failure all leave a list the API takes.
2. **A bounded response.** The burst cap cuts while it streams; the degenerate guard; a step cut at `max_tokens`
   costs one stand-in pair on the wire.
3. **metro's own API client.** The wire recorded raw as fixtures; the SDK's own suite as the oracle; `doctor` asks
   the endpoint directly.
4. **The sandbox and the docker gate.** A model's command reaches the repo and `/tmp`; the daemon's read-only side
   passes; the suite itself runs inside.
5. **Risk per call, read one way.** `read_only_call`, `local_call`, `always_asks` — the policy, the loop's grouping
   and a sub-agent's view share each.
6. **A question and a plan everywhere.** `Question` and `Progress` reach the terminal, the chat and a one-shot
   through one loop contract.
7. **One Telegram daemon for every client**, routed by reply, with an ask that both a key and a button answer.
8. **The records as a surface.** Additive, replayed, counted — the numbers in this document come off them.

### Built and not yet seen live (the README's list)

`ExitPlanMode` (no call in any recorded turn) · a real `--worktree` session · MCP resources and prompts in a turn ·
HTTP MCP for YouTrack and the wiki under a turn · `/trust` over a real project `.mcp.json`.

## 2. The gaps

### A. Seven worth building next

#### G1 — Tool weight: about 45k tokens of schema on every request, for tools that are almost never called

**Evidence**

1. This session's first request carried 78,176 tokens before its first word (its record's first step). The system
   prompt is 121,804 chars, ≈32k tokens at ≈3.8 chars a token (the README's 27.5k for a `/btw` on 12-09 against
   that day's 101–110k chars) — so the tool schemas are ≈45k: 58 % of the request. metro's own thirteen are ≈3.6k;
   the rest is MCP.
2. About 185 tools are offered in this checkout, ≈170 of them MCP's (counted by hand from this session's own list):
   GitLab ≈100, the wiki 35, YouTrack 23, telegram 6, codegraph 4, the web two.
3. Of 24,000 recorded calls, 97 went to an MCP tool — telegram 88, codegraph 9. GitLab, YouTrack and the wiki: none.
4. Over 11.4k steps that is ≈0.5B of the 3.71B carried tokens: cached, but read by the model at every step, and the
   largest single block of the prefix.

**Shape**

1. In config, today (S): expose fewer tools where fewer are used. The GitLab server already groups its tools
   (`discover_tools`; `GITLAB_TOOLSETS` names the sets); `[mcp] disabled` drops a server. What is missing is the
   project's say — `mcp.disabled` in a trusted `.metro/settings.json`, and `/mcp off <server>` for the session.
2. The feature (M–L): deferred loading. MCP tools beyond a budget — a count of tools, or chars of schema — ride the
   wire as one-line entries: a name and a short description, no input schema. A `ToolSearch` tool (or a first call
   answered with the real schema) loads the full definitions. It touches `ToolRegistry.specs` (the wire's list
   becomes a view), the loop (a load applies from the next step), the policy (a loaded tool's first call) and
   `/mcp`.
3. The constraint that shapes it: tools render before the system prompt, so a change to the list re-reads the whole
   prefix uncached once (METRO.md, "cache-prefix stability"). A load must be rare and at a step's boundary — worth
   it exactly when a server is used in few steps of a long session, which is what the record shows.

**Accepted when:** this checkout's first request is under 50k tokens, and no recorded session loses a tool it called.
**Measured the same day** (`notes/tools/tool_chars.py`; the sweep: `notes/reviews/tool-weight-2026-12-10.md`):
162 tools from four servers, 150,175 chars — gitlab 98 (91,919), wiki 35 (33,650), youtrack 23 (20,973), telegram 6
(3,633); 75 % of it input schema, 25 % descriptions. So the lever is the schema: every description can stay
while a schema waits for the tool's first use.
**Status (the same evening): built** — the project's `mcp.disabled` and `/mcp off|on <server>`, and `[mcp]
defer_tools` with `LoadArguments`, default off (`notes/reviews/tool-weight-2026-12-10.md`). G2a is in too (the
sandbox mounts the safe parts of `~/.metro`); G2b and G2c are next.

#### G2 — Three live credentials are readable inside the sandbox, and the file tools read anything

**Evidence**

1. `sandbox.py:307` mounts the whole `~/.metro` read-only into every call. Checked from inside a sandboxed call
   today — existence and key names only, no value printed: `settings.json` (its `env` holds
   `ANTHROPIC_AUTH_TOKEN` as a literal), `mcp/telegram.env` (`TELEGRAM_BOT_TOKEN`, the proxy, the allowed users),
   `mcp.json` (YouTrack's `Authorization` header as a literal), `history` (51 KB of prompts) and `sessions/` (every
   transcript) are all readable.
2. `cat` is an allow prefix (`config.py:284`): `cat ~/.metro/settings.json` is a static allow — no question, no
   classifier — in every mode but read-only. Its output goes to the provider and stays in the transcript.
3. The file tools run on the host (only `Bash` is sandboxed), are in `allow_tools` (`config.py:268`), and
   `permissions.py` has no path rule: a deny is a whole tool or a shell prefix. `Read` of a key file asks nothing.
4. In practice: 152 of 4,650 `Read` results were of a path outside the session's directory, 150 of them under
   `~/.metro` (metro reading its own docs and transcripts), none with a secret-looking name. A guardrail is
   missing; nothing happened.

**Shape**

1. Mount what a `metro` command inside needs, not the home: `config.toml`, `METRO.md`, `sessions/`, `projects/`,
   `themes/` — and leave `settings.json`, `mcp.json`, `mcp/`, `history`, `logs/` out (S, `sandbox.plan`).
2. A path rule for the file tools and the shell — `deny_paths` (`~/.ssh`, `~/.aws`, the configured key files,
   `*.pem`, `.env`): a `Deny` with its reason, which a trusted project may extend (S–M, `permissions.py` — the
   user's to change).
3. Known-secret redaction: the credential values metro itself resolves (the provider key, the bot token) are
   replaced by their names in a tool result before it is recorded or sent (S–M).

**Accepted when:** from a sandboxed call, `cat ~/.metro/settings.json` is "No such file"; `Read` of a key file is
refused with a reason; a result holding a key's value is stored redacted.

#### G3 — A command that outlives the call: background tasks

**Evidence**

1. `Bash` kills its process group at `timeout` — 120 s by default, 600 at most (`bash.py:23`). In the sandbox one
   `docker run --rm` is a call: nothing outlives it, and `/tmp` is a tmpfs of that call.
2. All time, 29 of 12.7k Bash calls were killed at their timeout (the limits asked: 30–420 s) and 6 ran 300 s or
   more. Rare in this repo (a check is 41 s), the rule in a C++ tree: the sbx recipe in the global METRO.md ("Bash
   tool calls cap at ~2 min; build detached and poll") is the workaround.
3. Nothing in the harness knows about a running thing — no tool, no event, no row (`run_in_background`, `detach`:
   no hits under `src/`).

**Shape**

1. `Bash(background: true)` answers with a task id at once; the process keeps running — on the host as now, in the
   sandbox as a named container (`docker run -d`, then `logs`, `wait`, `rm -f`, run by metro itself, never by the
   model).
2. A task table on the runtime: the output and a stop (one `Task` tool with `list | output | stop`, or two tools); a
   row in the block and in the chat (`/tasks`). The head-and-tail buffer `_read_capped` already keeps is the one.
3. The end is an event: a notice delivered with the next tool results, as a typed prompt is (`AgentLoop.inject`), or
   the next prompt when the turn is over; a `TaskCompleted` hook (G4).
4. The permission is decided once, at the start, as now.

**Size:** M–L (`tools/bash.py`, `sandbox.py`, `loop.py`, a row in three front-ends). Nothing depends on it; B3, B4
and "wake me when the build ends" build on it.
**Measure first:** no record comes from a tree with long builds — the first real sessions there (C0) say how often a
turn waits.

#### G4 — Hooks: Claude Code's format, ten of its events, half of its answers

**Evidence**

1. Ten events (`hooks.py:31-42`); the rest of Claude Code's are ignored and unsaid (`hooks.py:128`).
2. `PreToolUse` runs *after* the permission asks (`loop.py:961`), so its `ask` can only be a deny — "metro cannot
   ask after its rules" (`hooks.py:280`); its `allow` sets a field nobody reads; `updatedInput`, a hook rewriting
   the call's input, is not applied.
3. `PostToolUse` knows exit 2 alone (`loop.py:998`): its JSON `decision: block` with a `reason`, and
   `additionalContext`, are not read.
4. No moment exists for a sub-agent's start, a tool that failed, a directory change (the chat's `/cd`), a file
   changed on disk, a background task's end.

**Shape**

1. Hooks before asks: `PreToolUse` runs first; then its `ask` is the user's question (source `hook`), its `allow` a
   bypass, its `deny` a deny; `updatedInput` replaces the input and is validated again.
2. `PostToolUse`'s JSON: `block` → the reason to the model, as exit 2's stderr is; `additionalContext` → appended
   to the result.
3. Events where a moment exists: `SubagentStart`, `PostToolUseFailure`, `CwdChanged`, `TaskCompleted`.

**Size:** S–M. One behaviour changes on purpose: today the hooks never see a call the rules deny.
**Accepted when:** a Claude Code `PreToolUse` hook that answers `ask` asks; one that rewrites the input runs the
rewritten call; the record names `hook` as the source.

#### G5 — A turn's edits can be undone: checkpoints

**Evidence**

1. `/save <name>` and `/resume <name>` restore the *context* alone: "The files on disk are whatever they are: this
   is the conversation, not the tree" (`loop.py:497`).
2. `/retry` runs the prompt again on the tree as it now is; `--worktree` isolates a whole session — a step too heavy
   for one bad turn.
3. 4,107 `Update` calls and 12.7k shell calls changed trees with no way back but git by hand; 9 real turns ended in
   a provider failure and one stopped as degenerate output, their edits in place.

**Shape**

1. At each `turn_start`, in a git tree: a snapshot that leaves no trace in `git status` — a temporary index,
   `git add -A` (ignores respected), `git write-tree`: a tree hash and nothing else. Ignored files are not kept, said
   once.
2. `/rewind [turn]`: the tree back to that snapshot (the differing paths restored, the files that appeared removed),
   the context back as `/resume` does, a `rewind` record. The transcript stays append-only: what was undone is still
   in it.
3. A restore overwrites the user's tree: it asks, with the count of files it would touch.

**Size:** M (`loop.py`, `repl.py`, a small module beside `worktree.py`). The reference is Claude Code's `/rewind`.
**Accepted when:** after a turn that edited five files, `/rewind` leaves `git status` as it was before the turn and
the context at the turn's start.

#### G6 — Sub-agents: named, with a model of their own, and kept

**Evidence**

1. `Agent` takes a free-text brief, the parent's model and prompt, and the read-only tools (`tools/agent.py:178`):
   `description`, `prompt`, `max_turns` — no agent to pick, no model to choose.
2. A sub-agent records nothing — `NullSession` (`session.py:42`): "its transcript lives and dies with the call".
   After the turn the audit log holds the result alone; what it read and concluded on the way is gone.
3. 36 calls, 3.5 h in all, 6 errors. "Later: subagent definition files" has stood in the README since phase 9.

**Shape**

1. `~/.metro/agents/<name>.md` — frontmatter `description`, `tools`, `model`, `max_turns`; the body is the prompt —
   and a project's `.metro/agents/`, as the skills are. `Agent(agent="name", prompt=…)`, listed for the model beside
   the skills.
2. `model`: the fast model for an inventory, the main one for a judgement (the classifier's model resolution,
   reused).
3. A `subagent` record: the sub-agent's messages when it ends, an additive record type — in Ctrl-O, on a resume, and
   in `metro stats`.

**Size:** M. A sub-agent that writes, in a worktree of its own, is a later item — not this one.

#### G7 — Compaction only at the cliff: a soft ceiling at a turn's end

**Evidence**

1. The trigger is `context_limit × compact_at` = 800k on z.ai (`config.py:170`, `config.py:366`): 8 compactions in
   all, over 360 turns — reached mid-task, or `/compact` by hand.
2. 16 of the 43 real sessions ran above 300k at their largest step, 7 above 500k, 3 above 700k. 53 % of all steps
   ran above 300k and carried 72 % of the 3.71B tokens; 14 % ran above 500k and carried 25 %.
3. The burst of 12-10 came at ≈305k after 45 tool-only steps, and the memory note drawn from it says to compact
   before a long stretch — by hand.

**Shape:** `compact_at_tokens` — at a turn's end, above it, compact, where the summary costs the task in hand
nothing. The hard trigger stays for mid-turn. S (`compact.py`, `loop.py` at a turn's end).
**Measure first, no code:** `compact_at = 0.35` for a week, then `metro stats --since` — tokens carried a step
against rework (re-reads, failed edits) and turn outcomes. A compaction breaks the cache once and loses detail;
whether it pays is a reading, not an argument.

### B. Real and smaller

**B1 — `/context`, and a size note at start.** The project's METRO.md is 87 KB; the composed prompt went from
76–78 KB on 12-05 to 122 KB on 12-10, ≈32k tokens a request — against its own rule, "Keep it short: every step
re-sends it".
`doctor` reports the sizes; nothing in a session does. `/context` would show what a request is made of —
instructions by file, the memory index, skills, tools by server, the turns — and the start row would say when the
prompt is over a budget.

**B2 — Permission rules where the work is.** Rules live in `~/.metro/config.toml` `[permissions]` alone
(`config.py:544`): a project cannot ship an allow or a deny, even trusted — its `.metro/settings.json` carries
`hooks`, `check` and `sandbox`, not rules. And `permissions` in `settings.json` — Claude Code's `allow`/`deny`/`ask`
with `defaultMode` — is not read, though the file's other tables are. S–M; `permissions.py` is the user's to change.

**B3 — A headless JSON mode.** `metro "prompt"` prints for a person (`cli.py:153`); nothing can follow a turn while
it runs — `metro.records` reads it after. `--output-format json`: one event a line. `--input-format json`: prompts
and answers on stdin. S–M. The base for anything that drives metro.

**B4 — Scheduled turns.** Nothing starts a turn but a typed prompt; 25 of the 40 kinded turns since 12-08 came from
the chat. A `/schedule "<cron>" <prompt>` — kept under metro's home, run headless, reported to the chat — is how the
harness wakes itself: a nightly review-queue scan, a build check. M; on G3 and B3.

**B5 — The prompt line.** `/` completes; "anything else yields nothing" (`completion.py:6`). Missing, each small:
`@file` — a path completed, its content attached to the prompt; an incremental history search (`~/.metro/history`
is 51 KB, walked by `j`/`k` alone; prompt_toolkit's `search.start_reverse_incremental_search` is bound to no key);
a pasted block as `[Pasted text #1 +23 lines]`; a pasted or dropped picture (a photo from the chat is the only way
in today); `#` before a line to remember it.

**B6 — Provider.** (a) A second adapter, OpenAI-compatible — named in METRO.md as the next `provider/` module.
(b) `context_limit` is a provider's, not a model's (`config.py:121`): `/model` to a model with another window keeps
the old limit. (c) A wire debug log — `--debug`: each request's shape and usage, redacted, under `~/.metro/logs/`;
the provider work so far was done with a scratch script each time. (d) A fallback model on repeated failure: 9 turns
ended in a provider failure — low, until z.ai fails more often.

**B7 — Sessions.** A title of their own (`/rename`; the table shows the first prompt); a search by content
(`metro sessions --grep`); a resume as a copy (`--fork-session`: the original stays); a retention sweep (110
transcripts, the `.images/` dirs, the 67 residue files — the test ones dated 11-30..12-07). S each.

**B8 — Telegram out.** Text only: `send_telegram`, `edit_telegram`, `post_status` (`telegram_mcp.py:273`). A picture
or a file with the answer, and a voice note in. S–M.

**B9 — Small things, each an hour or two.**

1. `/untrust` — the marker can be written, not removed.
2. The sandbox venv goes stale in silence: it is warmed by hand and a changed `uv.lock` is not noticed — the check
   then fails inside and passes on the host. A lock's hash beside the venv, and a fallback that says why.
3. A project's console scripts are not on the sandbox venv's PATH: `uv run metro stats` inside is `Failed to spawn:
   metro` (`uv run python -m metro` is the way).
4. `metro stats` lists invented tool names as tools: 67 of the 83 rows in its calls table are the cut bursts'
   leftovers. Names outside the registry belong in one row.
5. A retry leaves no record (`RetryScheduled` is a UI event): provider flakiness is invisible to `metro stats`.
6. `docker/sandbox/Dockerfile`'s comment promises `[sandbox] extra_packages` and a `.metro/sandbox.Dockerfile`; the
   code has `packages` and no project Dockerfile (`sandbox.py:177`).
7. The daemon's refused list names `/export` and `/doctor` (`docker/telegram/server.py:85`), commands that do not
   exist.
8. `Git`'s operations stop at twelve (`tools/git.py:38`): `revert`, `restore`, `tag`, `blame`, `merge`, `rebase` are
   the shell's — and `restore` and `revert` are what an undo is made of (G5).
9. `Read` of a PDF: "looks like a binary file (not displayed)" (`files.py:162`).
10. Skill frontmatter: `allowed-tools`, `model`, `context`, `when_to_use` are parsed into a dict and used nowhere
    (`skills.py:105`).
11. A plugin's lifecycle: the cache is read (`installed_plugins.json`); nothing installs or updates one.
12. MCP's other client features — `sampling`, `elicitation`, `roots`, `tools/list_changed` (a server's tools change
    and metro sees it at `/mcp reload` alone), OAuth for an HTTP server. No server in use needs one today.

### C. Experiments before features

**C0 — First sessions in another tree.** 40 of the 43 real sessions ran in this checkout, 3 in `work/ml/harness`:
one Python repo, one provider, one model family. The sandbox image is sized for it (git, rg, make, uv, jq, gcc) —
no meson, ninja or a cross toolchain; `ssh sbx` cannot run inside (`--network none`), so every remote build is a
`!host` question; the MR and YouTrack flows of the global METRO.md have never run through metro (G1's zero calls).
One real day in pt-ngfw or FRR would rank G1–G7 better than this document can. Nothing to build: a session, and a
reading of its record.

**C1 — Let the sandbox vouch for a contained command.** In the sessions since the sandbox, all 40 classifier
verdicts were `allow` (at the time of reading); before it, 34 of 777 were not. In `auto` mode a sandboxed command
could skip the classifier
and keep the deny prefixes and the tree-destroying patterns (`rm -rf` on the mount, `git reset --hard`): the
container already holds what a wrong "allow" could reach. A small sample — a week of records decides.
(`permissions.py` is the user's to change.)

**C2 — An edit's diagnostics ride its result.** Checks are 45–52 % of tool time, 17–21 per 100 steps, and 44 % of
the runs since 12-08 error (109 of 249); 60 of 466 `Update` calls failed (13 %). Their *count* is closed as a prompt
target (README, 12-07). The lever not tried is the tool's side: a project declares a `fix` or `lint` command beside
`check`, metro runs it on the file an `Update` touched and appends the output to the result (ruff on one file:
≈30 ms). A wrong anchor or an unused import is then the same step's answer, not the next check's.

**C3 — G7's week**, above.

### D. The project around the harness

1. **D1 — No CI.** Nothing runs `make check` on a push (no `.github/`). The suite is written to be indifferent to the
   machine ("a test green on one side and red on the other is a world leak"), and that rule is kept by hand. A
   workflow on ubuntu and macos — ruff, `-m "not slow"`, the pty scenarios — makes it a gate.
2. **D2 — The frozen build.** `dist/metro` was built on 11-30, before `v0.1.0`. `metro.spec` ships no `docker/`, so in an
   installed binary `metro sandbox build` cannot find its Dockerfile (`sandbox.py:44`: the checkout's path) and
   every `Bash` call falls back to the host.
3. **D3 — A tag.** `v0.1.0` is 21 commits behind.
4. **D4 — The docs' weight.** METRO.md at 87 KB (B1); the README at 252 KB, 716 rows of decisions log — a log to search,
   not a document to read. The README says so itself: "state the rule, not the incident".

### E. Open items the README already names

1. The sound cues' pty scenario (12-06).
2. The viewer's `keep_top` under rows inserted above the viewport — a compaction or a resume under an open viewer.
3. The printed REPL's live rows for the endpoint's own tool blocks (`scroll = terminal`: a replay alone).
4. The five built-but-unseen features of §1.

### F. Not gaps — closed on the user's word, or by design

A test-runner tool · a docker MCP · `/export` · a tool that restarts the REPL · a rate-limit row in `doctor` · a
built-in price table · real-Anthropic verification of the client. By design: no cap on a turn, `!host` asks every
time, a sub-agent cannot write, non-read-only tools run one after another.

## 3. A suggested order

1. G2 — a guardrail, about a day; nothing waits on it.
2. G1, the config half — an hour; the deferred half after its measurement.
3. G4 — hooks before asks, the JSON answers; small, and it carries G3's `TaskCompleted`.
4. C0 — a day in another tree, and the rest re-ranked on its record.
5. G3, then B3, then B4 — a task that outlives the call, then the ways to start one without a keyboard.
6. G5 and G6 — the two conveniences the record asks for next.
7. G7 — the experiment first.

Medium and large ones get the architecture pass first (the user's rule for medium and big features); none is started
by this document.

## 4. How the numbers were taken

- `uv run python notes/tools/harness_gaps.py` — every number above that names the records: the sessions real and
  residue, a request's weight, the permission sources, the classifier's verdicts, the context's distribution, turn
  errors, MCP calls, Bash durations and timeouts, reads outside the project.
- `uv run python -m metro stats [--since YYYYMMDD]` — the calls by tool, the checks, the edits, the turn kinds (over
  all 110 transcripts; the residue is 117 of 11.5k steps).
- The tool count: this session's own tool list, counted by hand (≈). metro's thirteen are weighed by the script.
- The token estimate of the system prompt: chars ÷ 3.8, calibrated on the README's 27.5k for a `/btw` on 12-09 — an
  estimate, ±10 %.
- The secrets under `~/.metro`: which files a sandboxed call can read, and which key names they hold — never a value.

## JSON

```json
{
  "date": "2026-12-10",
  "measured_with": ["notes/tools/harness_gaps.py", "metro stats"],
  "built_by_this_document": [],
  "items": [
    {"id": "G1", "title": "Tool weight: deferred loading of MCP tool schemas", "tier": "next", "size": "S (config), M-L (feature)", "evidence": "first request 78,176 tokens: about 45k of tool schema; 97 of 24,000 calls reach an MCP tool, none GitLab/YouTrack/wiki", "touches": ["tools/__init__.py", "loop.py", "permissions.py", "mcp_client.py", "repl.py"]},
    {"id": "G2", "title": "Secrets readable inside the sandbox; no path rule for the file tools", "tier": "next", "size": "S-M", "evidence": "~/.metro mounted whole: settings.json env key, mcp/telegram.env, mcp.json header; cat is an allow prefix; Read has no path deny", "touches": ["sandbox.py", "permissions.py", "loop.py"]},
    {"id": "G3", "title": "Background tasks: a command that outlives the call", "tier": "next", "size": "M-L", "evidence": "Bash timeout 120 s default, 600 s max; one container a call; 29 calls killed at their timeout", "touches": ["tools/bash.py", "sandbox.py", "loop.py", "repl.py", "telegram_ui.py", "hooks.py"]},
    {"id": "G4", "title": "Hook parity: hooks before asks, the JSON answers, four events", "tier": "next", "size": "S-M", "evidence": "PreToolUse runs after the asks; ask reads as deny; allow, updatedInput, PostToolUse JSON unread", "touches": ["hooks.py", "loop.py"]},
    {"id": "G5", "title": "Turn checkpoints and /rewind (files and context)", "tier": "next", "size": "M", "evidence": "/save and /resume restore the context alone; 4,107 Updates with no way back but git by hand", "touches": ["loop.py", "repl.py", "commands.py"]},
    {"id": "G6", "title": "Named sub-agents, a model of their own, kept transcripts", "tier": "next", "size": "M", "evidence": "Agent takes free text and the parent's model; NullSession keeps nothing; 36 calls, 3.5 h", "touches": ["tools/agent.py", "session.py", "prompts.py", "viewer.py"]},
    {"id": "G7", "title": "A soft compaction ceiling at a turn's end", "tier": "next", "size": "S, after a measurement", "evidence": "8 compactions in 360 turns; 53 percent of steps above 300k carry 72 percent of the tokens", "touches": ["compact.py", "loop.py", "config.py"]},
    {"id": "B1", "title": "/context and a size note at start", "tier": "smaller", "size": "S", "evidence": "prompt 122 KB, about 32k tokens a request", "touches": ["repl.py", "app.py"]},
    {"id": "B2", "title": "A project's permission rules; settings.json permissions", "tier": "smaller", "size": "S-M", "evidence": "rules in config.toml only", "touches": ["permissions.py", "config.py"]},
    {"id": "B3", "title": "A headless JSON mode", "tier": "smaller", "size": "S-M", "evidence": "the one-shot prints for a person only", "touches": ["cli.py", "render.py"]},
    {"id": "B4", "title": "Scheduled turns", "tier": "smaller", "size": "M", "evidence": "25 of 40 kinded turns come from the chat; nothing starts a turn by itself", "touches": ["cli.py", "telegram_ui.py", "app.py"]},
    {"id": "B5", "title": "The prompt line: @file, history search, paste, a picture", "tier": "smaller", "size": "S each", "evidence": "completion answers inside a slash input alone", "touches": ["completion.py", "repl.py"]},
    {"id": "B6", "title": "Provider: a second adapter, a limit per model, a debug log, a fallback", "tier": "smaller", "size": "S-M each", "evidence": "one adapter; context_limit per provider; 9 turns lost to provider failures", "touches": ["provider/", "config.py"]},
    {"id": "B7", "title": "Sessions: titles, search, fork, retention", "tier": "smaller", "size": "S each", "evidence": "110 transcripts, 67 of them residue", "touches": ["session.py", "cli.py", "repl.py"]},
    {"id": "B8", "title": "Telegram out: a picture or a file; a voice note in", "tier": "smaller", "size": "S-M", "evidence": "text-only tools", "touches": ["telegram_mcp.py", "docker/telegram/server.py", "telegram_api.py"]},
    {"id": "B9", "title": "Small things: /untrust, a stale venv, console scripts, stats names, retry records, doc drift", "tier": "smaller", "size": "S each", "evidence": "each named in the text", "touches": ["various"]},
    {"id": "C0", "title": "First sessions in another tree", "tier": "experiment", "size": "none", "evidence": "40 of 43 real sessions in this checkout", "touches": []},
    {"id": "C1", "title": "The sandbox vouches for a contained command", "tier": "experiment", "size": "S after a measurement", "evidence": "40 of 40 verdicts since the sandbox were allow", "touches": ["permissions.py"]},
    {"id": "C2", "title": "An edit's diagnostics ride its result", "tier": "experiment", "size": "S-M", "evidence": "checks 45-52 percent of tool time, 44 percent of runs error", "touches": ["tools/files.py", "config.py"]},
    {"id": "D1", "title": "CI on a push", "tier": "project", "size": "S", "evidence": "no .github", "touches": [".github/workflows"]},
    {"id": "D2", "title": "The frozen build ships no sandbox Dockerfile", "tier": "project", "size": "S", "evidence": "metro.spec carries no docker/; dist/metro of 11-30", "touches": ["metro.spec", "sandbox.py"]},
    {"id": "D3", "title": "A tag after v0.1.0", "tier": "project", "size": "S", "evidence": "21 commits behind", "touches": []},
    {"id": "D4", "title": "The docs' weight", "tier": "project", "size": "S", "evidence": "METRO.md 87 KB, README 252 KB", "touches": ["METRO.md", "README.md"]}
  ]
}
```
