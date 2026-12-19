## Architecture review: metro — standard, after a week of features (2026-12-19)

**Purpose / drivers:** post-feature readiness, pre-trim: a week of features landed (the brief, the shadow
classifier, the OpenAI wire, `/status`, `Fetch`, the degenerate artifact) on a structure reviewed on 12-12.
Drivers, from METRO.md and the record: **modifiability** (one operator, several features a day — a change must
touch one place), **turn economy** (every step re-sends the context: a cached prefix is a design constraint),
**a session's record as the audit log**, and **operability** (a desktop app that runs for days: nothing may
leak, every end is recorded). Scale is not a driver: one user, one process, a handful of sessions a day.
**Constraints:** Python 3.12 + uv, no SDK, the stdlib first; Claude Code's formats where they exist (hooks,
settings); the transcript JSONL is append-only and its records additive.

**Confidence:** high on the map and the three reproduced findings (traced end to end, one by a probe); medium
on the `Repl` coupling (measured by counts and co-change, the scenario walked but not run); the four
inventories were sub-agents' leads, each re-read here before it became a finding.

**Summary:** metro is a well-layered harness around one loop — `types` the vocabulary, `loop` the owner of
transcript validity, `app` the wiring, four front-ends over `run_turn` — and its enforced rules mostly hold
in one place (`TurnFacts`, `_redacted`, `aclose`, `wire()`). Three things matter now: **a turn's slice is an
index into a list the loop can cut mid-turn** (reproduced: a turn that compacted loses its recap and its
unchecked-edit check); **`Runtime.aclose` is not exception-safe and does not close what the runtime owns**
(the shadow's provider client leaks per runtime — this week's feature); and **`Repl` is one class of 4,875
lines with 211 reach-throughs into the runtime**, co-changing with five modules — the theme of the 12-12
review, grown. The single next move: give the turn an identity the loop preserves across a cut (A3), then
make `aclose` a `try/finally` over an owned-resources list (A1, A2).

### The system as built

```
cli ── one-shot ── json_ui ─┐                      telegram ── daemon (docker/telegram, MCP over HTTP)
     └─ Repl (repl+layout+render+viewer+status+widgets+commands+completion) ── TelegramInbox
                              │            │
                              ▼            ▼
                        app.build_runtime ──► AgentLoop.run_turn ──► events ──► each front-end reads TurnFacts
                              │
        provider/(Base → Anthropic | OpenAI) · tools/(files, search, bash, git, fetch, agent, tasks…) ·
        permissions(+auto_mode) · mcp_client · hooks · compact · prune · session(JSONL) · rewind · redact
                              │
                           types.py  (the only shared vocabulary: imported by 33)
```

- 72 modules, 30.0k lines; `repl` 4,875 (16 %), `loop` 1,610, `telegram_ui` 1,312; the rest under 1,000.
- One import cycle (`config ↔ prompts ↔ sound`), held broken by three lazy imports — deliberate, the price
  of `prompts` reading the project's check.
- The loop owns transcript validity; `compact.py:161` is the one mutator of `loop.messages` outside it.
- Four front-ends, one closing-facts reader (`types.TurnFacts`, since 12-12) — a copy removed, not added.
- `wire()` is one function; `_redacted` is one; `aclose` has 8 callers across three front-ends, none by hand.
- **Load-bearing decisions:** `types.py` as the only vocabulary (enforced by nothing but review — a grep
  for `anthropic` outside `provider/` finds none); the loop as the one owner of the transcript
  (`assert_pairing` each step); the frozen system prompt and sorted tools (cache prefix); `Runtime.aclose`
  as the one end; records additive (`records.py`'s readers switch on `type`). Each holds in the code today.
- **Drift from the docs:** METRO.md says `aclose`'s closes cover "the provider" — true of one provider; a
  runtime with a shadow classifier owns two (A2). METRO.md's "Module sizes say what goes where" names `repl.py`
  as "the `Repl` (state, dispatch, the command handlers)" — the class also holds the Telegram presence, the
  restart carry, the recap, the queue, the `!` marks and the compaction refiling (A4).

### Findings

#### Critical

- **A1 — `Runtime.aclose` is not exception-safe: one raising close leaves the rest unclosed and the end
  unrecorded** (`runtime`; origin accidental; confidence high). Evidence: `app.py:314-334` — `_closed = True`
  is set *before* any close; `tasks.aclose()` (327), `session_end` hooks (330), `mcp.aclose()` (332),
  `provider.close()` (333), `session.close()` (334) run bare. A `SessionEnd` hook that raises (hooks are
  the user's: `hooks.py` bounds them by timeout but an `asyncio.TimeoutError` inside `run` propagates), or
  an MCP transport that dies mid-close (recorded: `DEAD_CLOSE_S` exists because it happens), leaves the
  provider client and the session file open and `session_end` unwritten — and the later `aclose("exit")`
  in `Repl.run`'s `finally` returns at line 321 without a word. Scenario: the REPL exits; the Telegram
  front-end's shutdown gathers every chat's `aclose` — one raising hook cancels the rest, three runtimes
  never close, their records never say why. Fix: `try/finally` per stage over an explicit list of owned
  closers (`[tasks, session+hooks, mcp, provider, shadow, session_file]`), each attempted whatever the
  previous did, each failure noted and surfaced in `last_task_rows`' manner; `_closed` set at the end.
  Cost S.
- **A2 — a runtime with a shadow classifier leaks one HTTP client per runtime** (`runtime`; origin
  accidental — this week's; confidence high by reading, not shown live: the probe built a runtime without
  the `auto` mode, so no shadow existed to leak). Evidence: `app.py:353` builds the shadow's provider
  (`build_provider`, whose `AsyncClient` is eager: `base_provider.py:82`), `app.py:674` drops its return
  value; `aclose` closes `self.provider` alone (`app.py:333`). `attach_shadow`'s docstring (343) says "the
  provider it returns is the runtime's to close" — it is not. Scenario: `auto_mode_shadow` is on in the
  user's config now; every `/clear`, `/resume`, `/worktree` builds a new runtime (`_swap`) and the old
  shadow client stays open — a socket and a task per swap, for a session of hours. Fix: `Runtime.shadow`
  as a field, closed in `aclose`'s list (A1); the return value assigned at `app.py:674`. Cost S.
- **A3 — a turn's slice is an index into a list the loop cuts mid-turn** (`data-ownership`; origin
  accidental; confidence high — reproduced). Evidence: `repl.py:3252` `first = len(loop.messages)` at the
  turn's start, read at its end (`_recap` 3317 → `messages[first:]`, `unchecked_edit` 3329, the Telegram
  answer's count); `telegram_ui.py:637/685/688` the same pair. `Repl._compacted` (`repl.py:2869`) refiles
  the Printer's rows and the `!` marks — it *knows* the list was cut — but not `first`. The probe
  (`notes/scratch/probe_midturn_compaction.py`, the harness of `test_an_auto_compaction_moves_the_kept_rows…`):
  a third turn with `compact_at=0` compacts mid-flight, `first: 4`, the list is 5 at the end, and
  `messages[4:]` is `[<summary>…]` — the turn's recap finds no answer (`recap_answer` → None), the
  unchecked-edit row is never computed for that turn, the chat's count is wrong. Scenario: the ngfw day
  (2026-12-18): four mid-turn compactions in 8 h; four turns without a recap or the ⚠ row — silent.
  Fix (smallest): `_compacted` refiles `first` as it does `_shell_at` (`first = max(0, first - cut + 1)`) —
  both front-ends, one helper on the event. The path: then give the turn an identity the loop preserves
  (the first message's id, or a `turn_start` marker the compactor keeps) so no index is held across a cut.
  Cost S now, M for the identity.

#### High

- **A4 — `Repl` is one class holding seven concerns, and every feature lands in it** (`coupling`; origin
  accidental, grown; confidence high on the counts, medium on the cost). Evidence: 4,875 lines, 87 of the
  window's commits touch it, 211 references into `loop`/`rt`, fan-out 34 (the next is `app` at 32 — the
  wiring); co-change with `render` 35, `cli` 31, `config` 27, `loop` 26, `app` 23, `transcript` 25.
  Inside: the prompt loop and keys, 60+ command handlers, the Telegram presence (inbox, asks to the chat,
  `_answer_to_chat`, the mirror), the restart carry, the recap, the queue, `/btw` and `/status`'s side
  questions, the effort/agents/queue pickers, the compaction refiling, the worktree. The 12-12 review's
  theme ("a concern's cohesion is never judged by name") extracted `commands`, `layout`, `render`,
  `transcript`, `viewer` — and the class grew 1,100 lines since. Scenario: "add `/status` to the chat
  out-of-band" (this week) touched `repl.py` in five places and `telegram_ui.py` in three for one
  behaviour; "add a picker" (the user's choice for `/queue`) lands in `Popups`, `_bindings`, the handler
  and `layout`. Every feature pays a reading of 4,875 lines; two features a day collide in it (the other
  REPL's auto-mode work and this one did, twice). Fix, incremental: extract by the seams that already
  have a name and a boundary — (1) the Telegram presence (`_tg_*`, `_answer_to_chat`, `_reply_goes_to_chat`,
  the inbox: ~600 lines, a `TelegramPresence` bound like `_bind_runtime` — the 12-12 review said "does not
  extract" because its methods share `Repl`'s attributes; that is the work: pass the four it needs);
  (2) the side questions (`_btw*`, `_status_question`, `_ask_side`, ~300 lines); (3) the restart carry.
  Each a move, not a rewrite; `test_source.py`'s no-duplicate-method guard and the pty suite hold the
  behaviour. Cost M each, in that order.
- **A5 — the top-level config has no unknown-key check, and `apply_toml`'s key list is by hand**
  (`config`; origin accidental; confidence high). Evidence: `config.py:601-792` — every table refuses an
  unknown key; the top level copies a hand-written list of scalar keys (`"provider", "model",
  "auto_mode_model", "auto_mode_shadow", …`), and a key not in it is dropped without a word. A user who
  writes `context_limit = 400000` or `fast_model = "…"` at the top level (both are `[providers.<name>]`
  keys) gets silence; `[artifactory]` is parsed by `artifactory_mcp.py:52-69` around Config and is unknown
  to it. `ProviderConfig.auth`, `context_limit`, `max_tokens` are unvalidated. Scenario: the user sets the
  shadow's model as `fast_model` at the top level — it is ignored, the shadow judges on `qwen3:4b`
  (`pc.model`), nothing says so. Fix: the dataclass's fields are the list (`fields(Config)` minus the
  tables) — one line — and an unknown top-level key is a `ConfigError` naming the nearest table it may
  belong to; a test compares the fields with what `apply_toml` copies. Cost S.
- **A6 — blocking I/O on the loop's thread at every turn's start and end** (`runtime`; origin
  deliberate-and-expired; confidence medium — durations estimated). Evidence: `loop.py:815/830/846` —
  `_snapshot_start`, `_snapshot_end` call `rewind.git_dir` (`rewind.py:62`, an uncached `git rev-parse`
  subprocess) on the event loop; `repl.py:3253/2981` `source_fingerprint` (`rglob` + stat per `.py`) at
  each turn's end and in `_restart_if_due`'s done callback; `repl.py:3664/3696/4256` a sync
  `build_runtime`/`resume_runtime` inside `_rebuild`. The inventory found 12 unwrapped sites against 38
  wrapped; these four are the ones with a duration over a redraw (0.25 s under a turn). Scenario: a
  session in a large worktree (the user's: `pt-ngfw`) — `source_fingerprint` over a cold cache is
  50–300 ms at each turn's end, in the done callback, before the prompt returns; the rewind snapshots
  add 20–200 ms per turn. Fix: `cache git_dir` per process (it never changes under a runtime);
  `source_fingerprint` and the snapshots through `asyncio.to_thread`; the sync builders in `_rebuild`
  already have a `_like_a_turn` path — use it. Cost S.

#### Medium

- **A7 — the config's truth is split between `Config`, `StatusModel`, the loop and the session record**
  (`config`; origin deliberate; confidence high). Evidence (the inventory): `effort` lives in
  `StatusModel.effort` (`repl.py:1622`) and is carried across a restart by `RESTART_EFFORT_ENV` only when
  it differs from the configured one; `mode` is written into `Repl.cfg` *and* `loop.permissions.mode`
  (`repl.py:1157-1160`) while `rt.cfg` keeps the startup value; `theme` is `printer.theme` only — **not
  carried**: a restart under `/theme solarized` returns to `[ui] theme`; `/keys` likewise. Scenario: a
  feature that changes metro's own `.py` auto-restarts after the turn (this week, every turn): the user's
  `/theme` is undone by each one. Fix: a `LiveSettings` the restart carry serialises whole (effort, mode,
  theme, keys, scroll, mirror, mcp-off), not one env var per setting. Cost S–M.
- **A8 — `Config` is read at call time by 18 modules through the `project_*`/`metro_dir()` functions**
  (`boundary`; origin deliberate; confidence high). These re-read the filesystem per call so `/trust` and
  `/mcp reload` take effect without a restart — the right trade-off — but `Runtime.check` (`app.py:252`)
  re-parses the settings files on every read, `project_sandbox` ignores its `cfg` argument
  (`config.py:547`), and `PERMISSION_MODES` is declared twice (`permissions.py`, `telegram_ui.py:47`).
  Fix: the duplicate constant into `permissions`; the rest is the trade-off's price. Cost S.
- **A9 — `resume_runtime` opens the session before `build_runtime`, unguarded** (`runtime`; origin
  accidental; confidence medium). `app.py:723-737`: the store is opened and `session_resume` appended,
  then `build_runtime` runs — a raise (a bad provider config, an unwritable skills dir) leaves the handle
  open and the record without its `session_end`. Same family as A1; the fix is A1's list plus a `try`
  around the second half. Cost S.

#### Low

- `tools/fetch.py:213` — the HTML → markdown of a 2 MB page runs on the loop's thread (CPU, ~100 ms at
  the cap): `to_thread` it. `repl.py` `_swap` hands `Repl` the live `cfg` or the startup one depending on
  the path — not checked (the inventory's last line). `tools/bash.py:279` and `tools/agent.py:49` read
  module constants (`SHELL`, `DEFAULT_MAX_TURNS`) at call time — harmless, a test's seam only.

## Outcome (2026-12-19, "go" — the "Now" list)

- **A3 fixed, and its mechanism corrected.** The loss is at a compaction on a turn's *first* step (where they
  fire: the context is over the cliff when the turn starts), which removes more messages than the turn holds —
  not mid-turn, as first written: the probe's mid-turn cut left `[answer]` in the slice, off by one, the recap
  still found. The owner is the loop: `loop.turn_first` set at `turn_start`, moved by the compactor's cut
  (`compact.py`), read by both front-ends (`repl.py`, `telegram_ui.py`) instead of an index of their own. The
  test (`test_a_turn_that_compacted_mid_flight_keeps_its_recap_and_its_rows`) is red on the old tree with
  the behaviour alone — three recaps for five turns — and green here (five).
- **A1 + A2 + A9 fixed.** `aclose` runs each close whatever the one before did (`_stage`), a failure a row in
  `last_task_rows`, `_closed` set at the end; `Runtime.shadow` is the shadow classifier's provider, closed with
  the main one (`attach_shadow`'s return is kept now); `resume_runtime` guards the build and leaves the file
  shut with `session_end` naming the cause. Three tests (`test_session.py`). *Left:* a `build_runtime` that raises
  after building its provider (an MCP connect that fails) still leaks that client — closing it means a
  try/except around its whole body, a move for its own change.
- **A5 fixed.** The scalar keys are `Config`'s fields minus the tables, derived (`SCALARS`: the same 29 names
  as the hand list, nothing lost); an unknown top-level key is a `ConfigError` naming the table it belongs to
  (`fast_model` → `[providers.<name>]`); `[artifactory]` stays a table (`artifactory_mcp.settings` reads it). The
  user's config loads under the check.
- **A6, measured and reduced.** Warm: `git_dir` 2.4 ms, `source_fingerprint` 5.2 ms (`notes/scratch/
  measure_turn_end_io.py`) — two orders under a redraw; the review's "50–300 ms" was a cold-cache guess, not a
  measurement. The subprocess is gone anyway (`git_dir` kept per cwd once found; the test in `test_rewind.py`);
  the fingerprint is not worth threading through a sync done callback; the sync builders in `_rebuild` stand
  as they were (`_like_a_turn`'s path is the move, when a slow resume is measured).
- **A4, A7, A8 stand** as the "Next" list. METRO.md and its brief carry the two rules (`aclose`'s stages and
  the shadow; `turn_first`).

### Worth checking

- Whether `_swap` (`/resume`, `/reload`) hands `Repl` the live or the startup `cfg` — A7's fix depends on it.
- Whether `secret_named` (`redact.py:33`) covers `ARTIFACTORY_TOKEN` — the Artifactory MCP reads its own
  config around Config; a declared-secret name it does not know would be shown.
- `tests/test_init.py`'s tool list is hand-kept like `stats.TOOLS` and `test_agent.py`'s — the onboarding
  scenario's trap, met while writing this review: `Fetch` (built hours before) was in none of the three.

### Scenarios

- **A turn compacts mid-flight** → `compact.py:161` cuts the list → `Repl._compacted` refiles rows and
  marks → **bends at A3**: `first` is stale; the turn's recap, its ⚠ row and the chat's count are lost.
- **The REPL exits while a SessionEnd hook raises** → `Repl.run`'s `finally` → `aclose("exit")` →
  **bends at A1**: the provider and the session file stay open, `session_end` unwritten, and the
  Telegram front-end's gather of every chat's close cancels the rest.
- **Add a new front-end command** (say `/schedule`) → `commands.py` (table, help, parser) + `Repl._cmd_*`
  + `_HANDLERS` + the completion + the chat's `_command` + the daemon's `BOT_COMMANDS` → **bends at A4**
  in the `Repl` half: six places, four of them in one class.
- **Swap the provider** (the OpenAI wire, this week) → `provider/openai_provider.py` + `ProviderConfig.wire`
  + `build_provider`'s dispatch → **holds**: the wire stayed in `provider/`, the loop unchanged — the
  layering earned its keep.
- **A restart under a turn that changed `.py`** → `metro.restart`'s carry → **bends at A7**: theme and
  keys are not carried; effort and mode only when they differ.
- **Rollback after new records** (a session written by this week's build, read by the last release) →
  `session.replay` keeps unknown `type`s as `RawBlock`/skipped; `records.py` switches on `type` → **holds**
  (records additive).
- **Onboarding: a small change on day one** (a new tool) → `tools/<x>.py` + `build_tools` + `stats.TOOLS`
  + `tests/test_agent.py`'s list + the brief's tool line → **holds, with a trap**: three hand-kept lists
  to remember (this week's `Fetch` hit all three).
- **Scale 10×** (a 10 MB transcript): `session.replay` reads it whole on resume (`session.py` sync),
  `ViewerCache` warms newest-first in one thread → **holds** for the window; the resume's read is the
  one blocking second (A6's family).

### Recommendations

1. **Now** (cheap, high impact): A3's one line (`_compacted` refiles `first`, both front-ends, with the
   probe as its test); A1 + A2 together — `aclose` as a `try/finally` over the owned resources, the
   shadow's provider among them; A5's two lines (the fields are the list; an unknown top-level key is an
   error); A6's `git_dir` cache and `to_thread` on the turn's two fingerprints.
2. **Next** (plan it): A4 by its seams, in the order above (the Telegram presence first — it is the one
   that collides most); A7's `LiveSettings` for the restart carry; A9 inside A1's list.
3. **Leave**: `types.py` imported by 33 is a hub *by design* — a vocabulary, not a god module; the lazy
   `config ↔ prompts` cycle is the price of the project's check on the prompt and should stay lazy, not be
   "fixed" by moving the check; `loop.py` at 1,610 lines is cohesive (one owner, one turn) and should not
   be split by size; the hand-kept `apply_toml` table check (A5's other half) stays by hand for the tables.

### Preserve

- **`types.py` as the only vocabulary, `provider/` as the only wire** — the OpenAI adapter landed in a day
  without touching the loop because of it; a client library imported into `types` would break the
  sub-agent's `NullSession`, the record's replay and every test fake at once.
- **The loop owns transcript validity** (`assert_pairing` each step, `repair_pairing` on resume) — every
  front-end and the compactor rely on it; a second mutator of `loop.messages` (a front-end "fixing" a
  message) is the first step to an unpaired transcript on the wire.
- **The frozen system prompt and sorted tools** — the cache prefix is a design constraint (METRO.md); a
  timestamp or a per-request tool order costs money on every step, as the 12-04 measurement showed.
- **`Runtime.aclose` as the one end** — the rule is right; A1/A2 repair its body, not its place.
- **The brief beside the reference** (`METRO.brief.md`, this week) — the reference may grow; the guard test
  holds the brief; the audit's method (fresh readers, small batches) is in the memory note.

### Coverage & limits

Views examined: boundaries (archmap: fan-in/out, the one cycle, lazy edges), data ownership (the
transcript's readers and mutators, the config's readers), runtime (the close paths, blocking calls),
contracts (the wire, the record), testability (the seams the inventories used), evolution (co-change,
hotspots). Not examined line-by-line: `render.py`, `viewer.py`, `layout.py`, `widgets.py` (the 12-12
review's subject, unchanged in structure since), `mcp_client.py`'s task ownership (reviewed 12-04),
`docker/telegram/server.py` (a separate process; its `Router` was reviewed with the inbox on 12-12).
The sub-agents' four inventories were leads; every finding above was re-read here, A3 was reproduced by a
probe. Durations in A6 are estimated, not measured. Assumptions: one operator, sessions of hours, the
user's config as it stands (the shadow on).

**Verdict:** the layering holds — a week of features landed without a wire type in the loop or a second
transcript mutator; the debt is concentrated where the 12-12 review left it (`Repl`) and in two seams this
week opened (`aclose`'s ownership, the turn's index across a cut) — both small repairs, both next.

```json
{"target": "metro (src/metro, 72 modules, 30.0k lines)", "depth": "standard",
 "drivers": ["modifiability", "turn economy", "the record as audit log", "operability"],
 "findings": [
  {"id": "A1", "title": "Runtime.aclose is not exception-safe: one raising close leaves the rest unclosed and the end unrecorded", "category": "runtime", "severity": "critical", "origin": "accidental", "confidence": "high", "evidence": ["app.py:314-334", "app.py:321", "app.py:330", "app.py:332"], "scenario": "a SessionEnd hook raises on exit: provider and session file stay open, session_end unwritten, the Telegram shutdown's gather cancels the other chats' closes", "fix": "try/finally per stage over an explicit list of owned closers; each attempted whatever the previous did; _closed at the end", "cost": "S"},
  {"id": "A2", "title": "a runtime with a shadow classifier leaks one HTTP client per runtime", "category": "runtime", "severity": "critical", "origin": "accidental", "confidence": "high", "evidence": ["app.py:353", "app.py:674", "app.py:333", "base_provider.py:82"], "scenario": "auto_mode_shadow on: every /clear, /resume, /worktree builds a runtime and leaves the old shadow's client open", "fix": "Runtime.shadow as a field, closed in aclose's list", "cost": "S"},
  {"id": "A3", "title": "a turn's slice is an index into a list the loop cuts mid-turn", "category": "data-ownership", "severity": "critical", "origin": "accidental", "confidence": "high", "evidence": ["repl.py:3252", "repl.py:2869", "repl.py:3317", "repl.py:3329", "telegram_ui.py:637", "telegram_ui.py:688", "compact.py:161", "notes/scratch/probe_midturn_compaction.py"], "scenario": "a mid-turn compaction (four in the ngfw day): the turn's recap finds no answer, the unchecked-edit row is never computed, the chat's call count is wrong", "fix": "_compacted refiles first as it does _shell_at, both front-ends; then a turn identity the compactor preserves", "cost": "S"},
  {"id": "A4", "title": "Repl is one class of 4,875 lines with seven concerns; every feature lands in it", "category": "coupling", "severity": "high", "origin": "accidental", "confidence": "medium", "evidence": ["src/metro/repl.py", "notes/archmap.py output: 87 commits, co-change render 35 / cli 31 / config 27 / loop 26"], "scenario": "/status out-of-band touched repl.py five places and telegram_ui.py three; two features a day collide in the file", "fix": "extract by named seams: the Telegram presence, the side questions, the restart carry — a move each", "cost": "M"},
  {"id": "A5", "title": "the top-level config has no unknown-key check; apply_toml's key list is by hand", "category": "config", "severity": "high", "origin": "accidental", "confidence": "high", "evidence": ["config.py:601-792", "artifactory_mcp.py:52-69"], "scenario": "fast_model written at the top level is dropped silently; the shadow judges on the wrong model", "fix": "the dataclass's fields are the list; an unknown top-level key is a ConfigError naming its table", "cost": "S"},
  {"id": "A6", "title": "blocking I/O on the loop's thread at every turn's start and end", "category": "runtime", "severity": "high", "origin": "expired", "confidence": "medium", "evidence": ["loop.py:815", "loop.py:830", "rewind.py:62", "repl.py:3253", "repl.py:2981", "repl.py:3664"], "scenario": "a large worktree on a cold cache: 50–300 ms before the prompt returns, at each turn's end", "fix": "cache git_dir per process; the two fingerprints through to_thread; _rebuild on the _like_a_turn path", "cost": "S"},
  {"id": "A7", "title": "a live setting's truth is split across Config, StatusModel, the loop and the carry; theme and keys are not carried", "category": "config", "severity": "medium", "origin": "deliberate", "confidence": "high", "evidence": ["repl.py:1622", "repl.py:1157-1160", "repl.py:3940", "restart.py"], "scenario": "the auto-restart after a turn that changed .py undoes /theme and /keys", "fix": "a LiveSettings the carry serialises whole", "cost": "S-M"},
  {"id": "A8", "title": "Config read at call time by 18 modules; PERMISSION_MODES declared twice; project_sandbox ignores its cfg", "category": "boundary", "severity": "medium", "origin": "deliberate", "confidence": "high", "evidence": ["config.py:547", "telegram_ui.py:47", "app.py:252"], "scenario": "a mode added to one list and not the other", "fix": "the duplicate into permissions; the rest is the re-read trade-off's price", "cost": "S"},
  {"id": "A9", "title": "resume_runtime opens the session before build_runtime, unguarded", "category": "runtime", "severity": "medium", "origin": "accidental", "confidence": "medium", "evidence": ["app.py:723-737"], "scenario": "a bad provider config on resume: the handle stays open, session_end unwritten", "fix": "A1's list plus a try around the second half", "cost": "S"}],
 "preserve": ["types.py as the only vocabulary; provider/ as the only wire", "the loop owns transcript validity", "the frozen system prompt and sorted tools", "Runtime.aclose as the one end", "METRO.brief.md beside the reference"],
 "verdict": "the layering held through a week of features; the debt is in Repl (the 12-12 theme, grown) and two seams this week opened — aclose's ownership and the turn's index across a cut — both small repairs"}
```
