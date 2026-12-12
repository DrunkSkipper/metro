# Architecture review: the terminal REPL — `repl.py` and its satellites

**Date:** 2026-12-12, at `bce4f1e` plus the uncommitted fixes of the suite's sweep · **Depth:** standard — every view, four
sub-agent inventories, every lead re-read or run
**Target:** the terminal front-end: `src/metro/repl.py` (the `Repl`) and its satellites — `layout.py`, `commands.py`,
`render.py`, `status.py`, `transcript.py`, `viewer.py`, `scroll.py`, `mouse.py`, `widgets.py`, `text.py`, `completion.py`,
`recap.py` — with the REPL's Telegram side (`telegram_ui.py`'s `TelegramInbox`) and the two sibling front-ends as its boundary.

**Purpose / drivers** (inferred from "another architecture sweep": pre-refactor, after three weeks of growth): (1) a turn
and the prompt stay correct through every way in and out — cancel, `/clear`, restart, a swap; (2) the terminal stays
responsive; (3) a change lands in one place; (4) what is true for one front-end is true for the others; (5) the REPL keeps
its white-box tests useful without a rewrite.
**Constraints:** one developer and an agent writing most of the code — the file grew from 379 to 4,273 lines in 15 days;
the suite's `test_repl.py` (5,695 lines) is not to be rewritten (the project's own rule 4); prompt_toolkit is pinned `<3.1`.
**Confidence:** high for what was run (three probes, the measurements) and traced; medium where marked.
**Summary:** under `repl.py` the lattice is right — small single-purpose satellites, no import cycle, a frame that costs
milliseconds — and above it sits one object: 212 methods, 90 attributes, eight reasons to change. Three things matter.
**The newest feature is broken on its main path:** the watcher that should wake an idle prompt when a background task
ends dies on its first notice under a turn (`self._idle` does not exist) and is bound to the runtime it started with.
**`/clear` unwires what `__init__` wired:** callbacks set once on the runtime's own objects are never set on the next
runtime — the watcher's loop, the model list's refresh, the sub-agents' bar — and it stops the session's background tasks
without saying so. And **the front-end's protocol is written five times**, which already shows: the chat front-end never
runs a SessionStart hook. The single next move: one moment where a runtime is bound and unbound (`_bind_runtime()`), an
afternoon.

## The system as built

```
 cli.py — run_oneshot: its own event loop (cli.py:180) ─────────────┐
 metro telegram — TelegramFrontend: its own loop (telegram_ui.py:613)│  three front-ends over
                                                                     │  AgentLoop.run_turn; one vocabulary
 ┌────────────────────────────────────────────────────────────────┐ │  (types.UIEvent: 21 events)
 │ Repl (repl.py:349–4219) — 212 methods (80 async) · 90 attributes │ │
 │   the prompt loop (run) · _turn, its event loop (r:2933)         │ │
 │   three more loops of its own: _init (4042) · _compact (4164) · _side_event (3497)
 │   asks & questions · the Telegram presence · the restart carry    │ │
 │   the window's rows · popups & /btw · 30 slash commands           │ │
 └──┬──────────┬───────────┬──────────┬───────────┬────────────────┘ │
    ▼          ▼           ▼          ▼           ▼                  ▼
  Printer   StatusModel  commands   layout · widgets · scroll      loop.py (on_activity,
  (render)  (status)    (the table) · mouse · viewer · completion   notice_event) · app.Runtime
                                      prompt_toolkit: 4 private   (swapped by _swap, r:4199)
                                      touches, one redraw funnel
```

- **`Repl` is everything above the satellites.** 3,627 method lines; `__init__` is 246 lines and sets 86 attributes; 51 of its
  212 methods are called by no other method (the 30 commands and the entry points). Its hub is `_invalidate`, called from
  53 methods; `self.rt` is read in 87 methods, `self.printer` in 78, `self.model` in 35.
- **The lattice under it is clean.** No import cycle at module level; `repl.py` imports 32 modules and is imported by one
  (`cli.py`); the satellites are 52–960 lines, each one thing (`layout` the prompt block, `commands` the slash table and
  its parsers, `scroll` the geometry, `mouse` the wheel). `Repl` reaches into two other objects' privates in all
  (`printer._usage_line` ×4, `rt.loop._hook_notices` ×1); two `# type: ignore` in 4,275 lines.
- **prompt_toolkit is behind a seam.** Four private touches, each with its reason (`app._redraw` and `renderer.reset`
  rebound at r:584–595, `renderer._last_screen` at r:588, `_create_layout` and the layout tree at layout.py:157–175); one
  redraw funnel (`Repl._invalidate`, 62 of the 64 `invalidate()` calls in the REPL); `ConversationControl` hands the
  window its rows without copying them (layout.py:63–77).
- **A frame is cheap.** The window's rows, memoised per message: 0.3 ms at 511 rows, 1.2 ms at 1,701, 2.8 ms at 4,081
  (1,440 messages) — about 1 % of a core at the 0.25 s ticker's rate. A `Repl` is built in 10 ms.
- **Growth.** 85 commits in 15 days; 17 → 225 methods. The largest days: 12-03 (+708 lines, +33 methods), 12-07 (+418, +27),
  12-09 (+260, +24). It changes with `test_repl.py` in 68 of them, with `render.py` in 39, `cli.py` 32, `loop.py` 28.
- **Eight reasons to change one file.** Of the 85 commit subjects, by their first topic: the viewer, the window, scrolling
  22; Telegram 16; restart, resume, reload 14; `/btw` and popups 8; the turn (inject, queue, cancel, recap) 7; keys,
  effort, model, sound 6; asks and modes 3; context and compaction 1; worktree, trust, `/init` 1.
- **The tests hold it by its privates, by design.** 370 calls of `repl._x(` across 77 names (`_start_turn` ×49,
  `_wait_idle` ×49, `_conversation_lines` ×21), 70 attributes assigned outright in `test_repl.py`. A pty scenario costs
  6.7 s where a scripted one costs 0.3 s.
- **Five loops implement the front-end's protocol.** `_turn` (13 `isinstance` branches), `_init` (10), `_compact`,
  `_side_event` in `repl.py`; `TelegramFrontend` in `telegram_ui.py`; the one-shot in `cli.py`. What they share is the row
  rendering (`Printer.handle`) and the counts (`StatusModel.observe`); what each writes again is the bookkeeping of a
  turn's end.
- **Tasks.** `turn_task`, `btw_tasks`, `_recap_task`, five tickers, the inbox and its call: each closed by its owner's
  `finally`, by `_cancel`, or by the exit's drains. Twelve more starts go into `self._tasks` and are never awaited or
  cancelled by the class.

**Load-bearing decisions:** the loop is the only owner of transcript validity and the front-ends only observe its events
(`AgentLoop.run_turn`, `on_activity`) · the Printer and `StatusModel` are the two sinks every front-end feeds · the
satellites take callables, never the `Repl` (`BottomPromptSession`, layout.py:80–122) · the window's rows are memoised per
message and read per frame · prompt_toolkit's pin, with its private touches listed · the slash table with an import-time
check (`_HANDLERS`, r:4240) · a white-box `test_repl.py` that mirrors `repl.py` · `Runtime.aclose` as the one way a runtime
ends · `Popups`, one state for the three floats.

**Drift from the docs:**
- `METRO.md:418`: "the frontends call `rt.session_start()` … and `rt.session_end()`". `session_start` has two callers
  (`cli.py:178`, `repl.py:2003`); the chat front-end never calls it (`telegram_ui.py:374–385`).
- `METRO.md:505–506`: a task's end "a kept row (`⏹`) at the idle prompt, woken by `loop.notice_event`". The watcher that
  does it dies on its first working notice (R1).
- `repl.py:2209`: "the exit cancels `_tasks`: this is one of them". Nothing in the class cancels that set; `asyncio.run`'s
  shutdown does (`cli.py:233`).
- `app.py:92`: `last_task_rows` — "what `aclose` stopped: the frontends' rows on the way out". No front-end reads it.

## Findings

### Critical
None found by reading and by the scripted probes; one found while fixing (the pty scenario below): in a real
terminal R1's dead watcher blanked the screen mid-turn — prompt_toolkit's own handler for an exception in the loop
("Unhandled exception in event loop … Press ENTER to continue…"). The severity of R1 was read too low.

### High

**R1 — The notice watcher dies on its first working notice, and belongs to the runtime it started with**
(runtime · accidental — three days old · confidence: high, run)
- *Evidence:* `Repl._watch_notices` (r:1957–1983) takes `loop = self.rt.loop` once (r:1963) and waits on `self._idle`
  (r:1975), an attribute the class never defines (90 attributes; none is `_idle`). `notice()` sets an event only if the loop
  has one (`loop.py:535`); a new runtime's has none until this method runs again — and it runs once, from `run()` (r:2016).
- *Run* (`notes/scratch/notice_probe2.py`, the REPL's own code with a scripted prompt):
  - a notice under a turn — a background task ends as the user keeps working: the watcher dies with
    `AttributeError: 'ScriptedRepl' object has no attribute '_idle'`; a second notice at idle then ends no prompt;
  - after a `/clear`: the new loop's `notice_event` is `None`; a notice on it ends no prompt and stays pending.
  - the notice itself is not lost under a turn: it rides the tool results in both runs (`loop.py:1150`).
- *When it dies:* the branch is taken whenever no prompt is up or a turn runs — a task ending under a later turn, while the
  viewer is open, while a `!` command runs, between two prompts. That is the normal life of a background task. After it,
  the `⏹` row waits for the next time the prompt returns for another reason; and the dead task's exception is never
  retrieved (R6).
- *Scenario:* start `Bash(background: true)` for a two-minute build, keep editing; the build ends: no row. Type a prompt
  an hour later: the row appears above it.
- *Fix:* read `self.rt.loop` on every iteration and (re)create its event; in the branch, wait for the turn to end
  (`self._wait_idle()`) — three lines; a scenario for a notice under a turn and after a swap. Cost: S.
(data-ownership · accidental · confidence: high for the wiring, run; medium for the visible effects)
- *Evidence:* r:369 `self.rt.catalog.on_update = self._models_arrived`; r:505 `self.rt.agents.on_change =
  self._agents_changed`; the watcher's loop (R1). `_swap` (r:4199–4219) rebinds the printer's tool names, the caches, the
  model's counters and MCP — not these. *Run* (`notice_watch_probe.py`): after `_rebuild(…, reason="clear")`,
  `catalog.on_update` is `None` and `agents.on_change` is `None` on the new runtime.
- *Already paid for once:* 2026-12-08, "No metro instance took a button press" — the inbox polled under the id it was built
  with while `/clear` swapped the session (`_tg_session`, r:2186–2194). The guard written then,
  `test_a_rebuilt_repl_keeps_nothing_of_the_old_session_but_the_inbox_s_key`, reads the `Repl`'s attributes; a callback
  stored on another object, and a closure's local, are invisible to it.
- *Scenario:* `/clear`, then `/model ` — the endpoint's list is fetched by a new catalog and never re-offers in the open
  popup (inferred from r:369's comment and the wiring); sub-agents run after a `/clear` — their bar redraws only with the
  next event. A runtime gains a per-runtime object, as `tasks` did on 2026-12-11: one more thing to remember in `_swap`.
- *Fix:* one `_bind_runtime()` — the three wirings, the watcher's re-arm — called from `__init__` and from `_swap`; the guard
  test extended to compare what hangs off the new runtime (`on_update`, `on_change`, `notice_event`) with the old's. Cost: S.

### Medium

**R3 — A `/clear` stops the session's background tasks and says nothing**
(operability · accidental · confidence: high, run)
- *Evidence:* `Runtime.aclose` stops every running task and keeps their rows for the front-ends (`app.py:272`); `_swap`
  calls it (r:4203) and drops the rows; no front-end reads `last_task_rows` (one reader: `tests/test_tasks.py:170`).
  *Run* (`clear_stops_tasks.py`): a `sleep 30` task, then `_rebuild(reason="clear")` — the task is `stopped`, the rows
  `['stopped task 1']` are prepared, the REPL says nothing.
- *Scenario:* a build running in the background; `/clear` to drop a bad context: the build is gone, and nothing on screen
  says so — the row shows at the next `Task(list)` as "no tasks".
- *Fix:* `_swap` prints the rows it was given (`self._say_now`, as the exit path should); whether a task should outlive a
  `/clear` is a product decision (the design note leaves it open: "tasks that outlive metro" is not built). Cost: S for
  the rows.

**R4 — The front-end's protocol is written five times, and the copies drift**
(contract / coupling · the separate loops are deliberate, the copied bookkeeping is not · confidence: high for the copies,
medium for the effects)
- *Evidence:* the loops at r:2933, r:4042, r:4164, r:3497, `telegram_ui.py:613`, `cli.py:180`. Shared through one place:
  `StatusModel.observe`, `Printer.handle` (the calls, the asks, the usage line, the `⏹` row: render.py:873–947). Written
  again by each: a turn's closing facts — the exit code, the failure's text, the cue owed (r:2941–2958;
  telegram_ui.py:615–628; cli.py:181–184; r:4047–4051); the retry row, in three formats (`⟳ retry 1 in 1.5s` at
  render.py:925; `⟳ retry 1 in 2s` at telegram_ui.py:630; `btw: retry 1 in 1.5s` at r:3499); the hook row (render.py:943 /
  telegram_ui.py:632); the closing summary (render.py:492 / telegram_ui.py:645–650); a task's end at idle (the REPL's
  watcher; the chat has no clause for `NoticeDelivered`).
- *Drift that is behaviour:* the chat front-end never calls `session_start` (`telegram_ui.py:374–385`) — a SessionStart hook
  and its notes never run for a chat session, while `aclose` does run SessionEnd. With the user's own setup (a SessionStart
  hook that starts `caffeinate`), a long Telegram-driven turn runs without it.
- *Scenario:* a new `UIEvent` that every front-end must react to (a task's end with its output): `types.py`, `loop.py`,
  `render.py`, `status.py`, and each of the five loops that needs it — the README's decisions log already carries three
  rows where one front-end got a fix and the other did not.
- *Fix:* one small thing that owns a turn's closing facts — `turn_facts(ev) -> (code, failure, cue)` beside `UIEvent`, or a
  `TurnLedger` the five loops feed — adopted one loop at a time; `session_start` in `_ensure_runtime`; the retry's seconds
  from one function. Cost: S for the first two, M for the ledger.

**R5 — `Repl` is one class with eight concerns**
(coupling · deliberate so far: the mirrors `test_repl.py ↔ repl.py` and "no mass rewrite" · confidence: high for the
structure, medium for its cost)
- *Evidence:* the numbers above. Which concerns can leave, measured by where their state is touched
  (`notes/scratch/concerns.py`):

  | concern | attributes | own methods | others touching its state |
  |---|---|---|---|
  | the Telegram presence | 17 | 25 (363 lines) | 18 — 11 of them only read the handle `self.telegram` |  | the restart carry and the auto-restart | 14 | 5 (116 lines) | 10 — reading `restarted`, `restart_why`, `_tg_run` |
  | side answers and popups | 7 | 26 (249 lines) | 10 |
  | questions, the option menu | 5 | 11 (77 lines) | 6 |
  | the window's rows | 13 | 12 (287 lines) | 21 |
  | the turn and the queue | 14 | 32 (488 lines) | 33 |

  *This table groups attributes by name.* Its first row was wrong (found when the extraction was attempted, 2026-12-12):
  following the data instead, **none** of the 22 attributes the 24 Telegram methods touch is theirs alone — 11 of the
  `_telegram_*` ones are set in `__init__` and read by `pending_ask_for`, `pending_question_for`, `run`, `_turn` and
  `_turn_over`; the methods call 12 host methods; and 23 host methods reach into 17 of their attributes from 51 places
  (`notes/scratch/tg_presence.py`). The restart-carry row was right: `RestartCarry` left the class the same day.
- *Scenario:* a second presence (a Slack inbox beside the Telegram one): its hooks belong in `_turn`, `_ask`,
  `_ask_question`, `_footer`, `_spawn_turn`, `_turn_over`, `run`'s `finally` — the 18 places the first one occupies — or the
  concern leaves first. Any change at all lands in one 4,275-line file and one 5,695-line test file.
- *Fix:* extract in the order of cohesion, tests moving with each — no rewrite of `test_repl.py`: (1) the Telegram presence
  (its 29 tests to their own file); (2) `RestartCarry`, one dataclass with `from_env` / `to_env`; (3) the window's rows
  only when the scroll work resumes — the least separable and the most changed. Cost: M each.

**R6 — `self._tasks` is never cancelled or awaited by the class**
(runtime · accidental · confidence: high)
- *Evidence:* twelve `self._tasks.add(…)` sites (r:1101, 1807, 1982, 2167, 2295, 2308, 2317, 2383, 2387, 3025, 3228, 3899),
  a discard on done, no cancel and no gather anywhere in the class; `run()`'s `finally` (r:2112–2137) handles the turn,
  the inbox, the viewer, the recap and the cues. What ends them is `asyncio.run`'s shutdown (`cli.py:233`); under another
  driver they would outlive `run()`. A dead one's exception is never retrieved — R1's `AttributeError` surfaces as a stray
  "Task exception was never retrieved" whenever the task is collected.
- *Scenario:* `/exit` while the inbox's handshake is in its backoff: the exit says nothing, the runner cancels the task on
  the way out of the process; with a test driver that is not `asyncio.run`, it reopens the bus after `run()` returned.
- *Fix:* in `run()`'s `finally` and in `_swap`: cancel the set and gather it, bounded. Cost: S.

### Low
- **R7 — Four lines the code contradicts** (docs · expired · high): `METRO.md:418`, `METRO.md:505–506`, the comment at
  `repl.py:2209`, `app.py:92`'s "the frontends' rows". Fix: with R1–R4. S.
- **R8 — `__init__` wires four callbacks inline** (r:369, 370, 444–446, 505) in 246 lines: the same fact as R2, and the reason
  the swap forgets them. Fix: `_bind_runtime()` is the answer to both.

### Worth checking
- The `/model ` popup after a `/clear` in a real terminal: a pty scenario would turn R2's inferred effect into a fact.
- Whether a background task should survive a `/clear`: the design note leaves "tasks that outlive metro" open; R3 assumes
  only that its end is said.
- What a sub-agents bar looks like after a `/clear` (R2): the frames redraw on every loop event, so the bar may be right by
  accident until an agent changes between events.

## Outcome (2026-12-12, "fix")
- **R1** fixed: the watcher reads `self.rt.loop` on every look (`_bind_runtime` gives each runtime its event); a notice
  under a turn waits for the turn's end (`_wait_turn_over`); a swap sets the old loop's event, so a watcher parked on it
  takes one look and moves on. **The severity was read too low:** running the new pty scenario against the old code
  (`git archive HEAD` into a scratch tree) showed what a real terminal did with the dead watcher's exception —
  prompt_toolkit's handler printed `Unhandled exception in event loop … Press ENTER to continue…` and blanked the screen
  mid-turn. Not "the row waits for the next prompt": the session's screen broke the moment a background task ended under a
  turn. The scenario (`test_a_task_ending_under_a_later_turn_keeps_the_next_end_a_row_of_its_own`) fails there and passes
  here, 4 of 4.
- **R2** fixed: `Repl._bind_runtime()` — the three callbacks and the loop's event — from `__init__` and from `_swap`; the
  guard test of 2026-12-08 reads the callbacks too.
- **R3** fixed: `_swap` and `run()`'s exit print `last_task_rows` (kept rows, under both scroll modes).
- **R4**, partly: `session_start` in the chat's `_ensure_runtime` (a SessionStart hook's context reaches the chat's first
  turn — tested); `status.retry_row`, one format for the three front-ends. Then whole ("go with r4 r5", the same day):
  **`types.TurnFacts`** — `see(ev)` over a run's events gives `failure`, `exit_code` and `cue`, the one reader for every
  front-end — adopted in the one-shot, the chat's `_turn`, the terminal's `_turn` and `/init`. `/compact` was never a copy
  (its failure comes from exceptions, not from loop events) and stays. One drift closed on the way: the terminal and the
  chat resolved "cancelled, then an error" in opposite orders — and `run_turn` never emits that order (a `LoopError`
  before the `TurnFinished`; a cancelled turn yields no error), so neither branch had ever run.
- **R6** fixed: `_stop_tasks` / `_gather_tasks` on the exit.
- **R5**, partly — and the rest **not available at the price the sweep assumed**: `RestartCarry` left the class
  (`metro/restart.py`: the seven names, `from_env` at a successor's start and `to_env` at a restart's end, where two
  hand-kept lists sat 2,300 lines apart; the 17 restart tests in `test_repl.py` pass unchanged, the names re-exported).
  **The Telegram presence does not extract.** Measured, not guessed (`tg_presence.py`): all 22 attributes those 24
  methods touch are shared with the class, they call 12 host methods, and 23 host methods reach into 17 of their
  attributes from 51 places. A `TelegramPresence` object would relocate 373 lines with every dependency intact — as
  back-references instead of `self` — and would rewrite the ~165 phone-turn tests in `test_repl.py`. The user's choice,
  asked: stop here. A real extraction is a refactor of `repl.py` and `test_repl.py` together, by concern, tests moving
  as each is touched (rule 4) — its own plan when a second presence makes it worth its cost. *Left open, narrow:* an
  explicit seam (the 12 host calls and the 17 shared attributes as a documented, tested contract) — about an hour, no
  test changes; offered, not asked for.
- **R7** fixed: the four lines.

## Scenarios
- **A new `UIEvent` every front-end must react to** → `types.py`, `loop.py`, `render.py`, `status.py`, then each of the five
  loops → bends at R4.
- **A second presence beside Telegram's** → `_turn`, `_ask`, `_ask_question`, `_footer`, `_spawn_turn`, `_turn_over`,
  `run`'s `finally`, `_start_inbox` → bends at R5, and at R2 (a third set of callbacks to re-wire on a swap).
- **A runtime gains a per-runtime object** → wired in `__init__`, forgotten in `_swap` → bends at R2 (three instances today).
- **A background task ends** → under a turn or with the viewer open: R1; under a `/clear`: R3; on `/exit`: R6.
- **The daemon down for 30 s under a turn** → the bounded heartbeat and the reopened stack → holds (2026-12-09, tested).
- **Restart with work in flight** → between prompts only; the recap and the cues are drained; background tasks die with the
  process → holds within its stated limit (phase 3 is documented as not built).
- **Ten times the session** (1,440 → 14,400 messages, 4,081 → 40,810 rows) → the rows cost about 28 ms a frame, 11 % of a
  core at the ticker's rate; `create_content` stays O(1) → holds.
- **A `/tasks` command on day one** → `commands.py` (the table), `_cmd_tasks`, `_HANDLERS` (the import-time check), a test in
  `test_repl.py` → holds; the test file's size is the only bend.

## Recommendations
1. **Now** — an afternoon:
   - R1: the watcher's three lines, and a scenario for a notice under a turn and after a swap.
   - R2: `_bind_runtime()`, called from `__init__` and `_swap`; the guard test extended to callbacks.
   - R3: `_swap` says the rows `aclose` prepared. R6: `_tasks` cancelled and gathered on exit and on a swap.
   - R4: `session_start` in the chat's `_ensure_runtime`, with a test. R7: the four lines.
2. **Next** — plan it:
   - One owner for a turn's closing facts, adopted loop by loop (R4).
   - The Telegram presence out of `Repl`, its tests with it; then `RestartCarry` (R5).
3. **Leave** — the right trade at this scale:
   - The satellites as they are; `repl.py`'s place at the top of the lattice.
   - The white-box `test_repl.py` and its mirror: no rewrite; concerns leave with their tests instead.
   - The prompt_toolkit pin and its four private touches behind one funnel.
   - `ConversationControl`'s zero-copy frame and the memoised rows.
   - `_bindings` as one table of keys; `Popups` as one state.

## Preserve
- **The layering** — `repl.py` imports, nothing imports it but `cli.py`; no cycle. What breaks if "cleaned up": a satellite
  that learns the `Repl`'s names.
- **The two sinks** — `Printer.handle` and `StatusModel.observe`: every front-end's rows and counts come from one place.
- **The callables-only satellites** — `BottomPromptSession` and `ConversationControl` take functions, never the `Repl`.
- **The memoised window rows and `create_content`** — a frame costs the visible rows; a `FormattedTextControl` here was
  40 ms a frame on 500 messages (layout.py:66–69).
- **The one redraw funnel** — 62 of 64 `invalidate()` calls through `Repl._invalidate`.
- **The pin with its reasons written down** — `pyproject.toml:16`, `layout.py:93–95`, `r:574–581`.
- **`_HANDLERS` with the import-time check**, and `Popups`.
- **`Runtime.aclose` as the one way a runtime ends** — the gaps above are in what hangs off it, not in it.

## Coverage & limits
- *Examined:* the whole target by script (`notes/scratch/replmap.py`: imports and cycles, the class by concern, state,
  hubs, the widest methods, tasks, events, the tests' hold, fifteen days of growth and co-change), the concerns' touch
  matrix (`concerns.py`), four sub-agent inventories (tasks, state, the three front-ends' event intake, the prompt_toolkit
  boundary), and by my own reading `repl.py:1960–2019`, `2098–2235`, `2922–2989`, `3493–3506`, `4018–4057`, `4157–4264`,
  `telegram_ui.py:362–411`, `596–661`, `render.py:918–951`, `cli.py:168–189`, `layout.py:60–83`.
- *Run:* the notice watcher's paths (`notice_watch_probe.py`, `notice_probe2.py`), a `/clear` under a running task
  (`clear_stops_tasks.py`), the frame's cost on 180–1,440 messages (`frame_cost.py`), the live object (`map_zero.py`).
- *Discarded:* the map's own live section ran without an isolated `METRO_DIR`, so its session writes met the read-only real
  home; its numbers (zero messages) are an artifact and none is cited.
- *Not done:* R1 and R2 in a real terminal (the scripted `Repl` with a stand-in for the prompt's app stands in); the `/model `
  effect is inferred from the wiring; no timing on the Mac; the sub-agents' restart findings were read, not run; `CLAUDE.md`
  (a snapshot) was not compared.
- *Assumption:* the drivers above, inferred from the ask; a driver such as "a second terminal front-end" would move R4 and
  R5 to the top.

**Verdict:** the lattice under `repl.py` is right and the frame is cheap; what the `Repl` lacks is one moment where a
runtime is bound and unbound — the seat of yesterday's and today's defects — and one place that says what a turn's end
means for every front-end.

```json
{"target": "the terminal REPL of metro at bce4f1e (+ the suite's uncommitted fixes)", "depth": "standard",
 "drivers": ["correct through every way in and out", "a responsive terminal", "a change in one place",
             "one truth for every front-end", "useful white-box tests without a rewrite"],
 "findings": [
  {"id": "R1", "title": "The notice watcher dies on its first working notice, and belongs to the runtime it started with",
   "category": "runtime", "severity": "high", "origin": "accidental", "confidence": "high",
   "evidence": ["src/metro/repl.py:1957", "src/metro/repl.py:1963", "src/metro/repl.py:1975", "src/metro/loop.py:535"],
   "scenario": "a background task ends under a turn: AttributeError on self._idle kills the watcher; after a /clear the new loop has no event; the row waits for the next prompt",
   "fix": "read self.rt.loop each iteration, create its event, wait for the turn's end; scenarios for both", "cost": "S"},
  {"id": "R2", "title": "What __init__ wires to the runtime's own objects, a /clear unwires",
   "category": "data-ownership", "severity": "high", "origin": "accidental", "confidence": "high",
   "evidence": ["src/metro/repl.py:369", "src/metro/repl.py:505", "src/metro/repl.py:4199"],
   "scenario": "after a /clear the model list never re-offers in an open /model popup and the sub-agents' bar has no on_change; a new per-runtime object is one more thing for _swap to remember",
   "fix": "_bind_runtime() from __init__ and _swap; the guard test extended to callbacks", "cost": "S"},
  {"id": "R3", "title": "A /clear stops the session's background tasks and says nothing",
   "category": "operability", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["src/metro/app.py:272", "src/metro/repl.py:4203", "src/metro/app.py:92"],
   "scenario": "a build running in the background is stopped by /clear; the rows aclose prepared are read by no front-end",
   "fix": "_swap says the rows; whether a task outlives a /clear is a product decision", "cost": "S"},
  {"id": "R4", "title": "The front-end's protocol is written five times, and the copies drift",
   "category": "contract", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["src/metro/repl.py:2933", "src/metro/repl.py:4042", "src/metro/telegram_ui.py:613", "src/metro/cli.py:180", "src/metro/telegram_ui.py:374"],
   "scenario": "the chat front-end never runs session_start (SessionStart hooks); the retry's seconds print in three formats; a new UIEvent is edited into five loops",
   "fix": "one owner of a turn's closing facts, adopted loop by loop; session_start in the chat", "cost": "M"},
  {"id": "R5", "title": "Repl is one class with eight concerns",
   "category": "coupling", "severity": "medium", "origin": "deliberate", "confidence": "medium",
   "evidence": ["src/metro/repl.py:349", "src/metro/repl.py:350"],
   "scenario": "a second presence needs the eighteen places the Telegram one occupies; every change lands in one 4,275-line file and one 5,695-line test file",
   "fix": "extract by cohesion, tests with each: the Telegram presence, then RestartCarry, the window's rows last", "cost": "M"},
  {"id": "R6", "title": "self._tasks is never cancelled or awaited by the class",
   "category": "runtime", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["src/metro/repl.py:496", "src/metro/repl.py:2112", "src/metro/repl.py:2209", "src/metro/cli.py:233"],
   "scenario": "the exit leaves twelve fire-and-forget tasks to asyncio.run's shutdown; a dead one's exception is never retrieved",
   "fix": "cancel and gather the set in run()'s finally and in _swap", "cost": "S"},
  {"id": "R7", "title": "Four lines the code contradicts", "category": "docs", "severity": "low", "origin": "expired",
   "confidence": "high", "evidence": ["METRO.md:418", "METRO.md:505", "src/metro/repl.py:2209", "src/metro/app.py:92"],
   "scenario": "a reader trusts the harness and looks for a wake-up that does not come", "fix": "with R1 to R4", "cost": "S"}],
 "preserve": ["the layering: repl.py imports, only cli.py imports it", "Printer.handle and StatusModel.observe as the two sinks",
              "the callables-only satellites", "the memoised window rows and create_content", "the one redraw funnel",
              "the prompt_toolkit pin with its reasons", "_HANDLERS with its import-time check", "Runtime.aclose as the one way a runtime ends",
              "the white-box test_repl.py and its mirror"],
 "verdict": "the lattice under repl.py is right and the frame is cheap; the Repl lacks one moment where a runtime is bound and unbound, and one place that says what a turn's end means"}
```
