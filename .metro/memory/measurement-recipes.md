---
name: measurement-recipes
description: How the measured numbers in metro's README and code were got — each as a re-creatable recipe (what to build, where to point it, which instrument), since their one-shot probe scripts were deleted 2026-12-07; ask "which instrument" before trusting a number
metadata:
  type: reference
---

The probes under `notes/scratch/` were deleted on 2026-12-07 (about 280 one-shot scripts; the twelve a
memory named as tools moved to `notes/tools/`, tracked). Their verdicts live in the README, the
decisions log and the code comments. These are the recipes behind the numbers that are still cited —
recreate the script when a number must be re-measured, not before.

**Over the recorded sessions** (`~/.metro/sessions/*.jsonl`; JSONL, one record a line: `message`
with `role`/`content`/`usage`, `tool_result` with `duration_ms`/`is_error`, `turn_start`/`turn_end`,
`compaction`). A session id starts with its date, so a window is `p.stem >= YYYYMMDD`.
- `turn-stats.py --since` (tracked, `notes/`) — steps, calls by tool, checks, re-reads; the turn-economy
  readings.
- Checks by command: match `Bash` tool_use commands against `make check|pytest|ruff`, join each to its
  `tool_result` by `tool_use_id`, sum `duration_ms`, count `is_error`. (Two days: 247 runs, 82 min,
  `make check` 44 % of it.)
- Re-reads by cause: per turn, track each `Read`'s `(path, offset, limit)`; classify a re-read by what
  came in the three calls before it — a refused `Update` of that file, a `ruff format` run, the same
  range, or another range. The finding was that none cost a step: count steps holding a single `Read`.
- The degenerate guard's corpus: `notes/tools/loop_analysis*.py`.
- How a skill ran (`Skill` / `Agent` calls): match the `Skill` tool_use inputs by name and `Agent` prompts by
  a phrase, join each to its `tool_result` record by `tool_use_id` — the result's text arrives in the next
  user message's block; `session_start.cwd` names the project. (The code-review sweep, 2026-12-07: 5 runs
  under metro, 0 briefs verbatim, 10 of 10 completed reviewers without the diff.)
- `checks: … % of tool time`: the denominator holds the waits on `Question` and on sub-agents — against the
  wall divide by `wall`, against the shell by Bash's total (`calls by tool`).
- Tool errors and runaways over the sessions (2026-12-08): join each `tool_result` block (in the next user
  `message`) to its `tool_use` by id; key the errors by tool and a levelled first line (numbers, quoted
  names). Leave out session `6676dbe3` first — one degenerate response there is 46 % of all steps since
  11-28, and every ratio becomes that session. `message.ts` is a float epoch; `turn_start.turn` is the
  turn's number, not its prompt (the prompt is the first user message); usage rides on both `message` and
  `turn_end` — sum one of them.
- Summary length vs input (`compact.py`'s `SUMMARY_REF`): the `compaction` records' `before` against
  `len(summary)`.

**Over the real terminal** (`tests/fixtures/_pty.py`, loaded by path with `importlib.util`; its
`run_*` functions, or a `_Pty(width, height, mode=…)` driven by hand). **Print every snapshot's screen
and assert what is there** — never hand-count rows (`vim_keys_map.py`, `search_map.py`,
`wheel_map.py` were three-line loops over `run_*`'s `shots`). Pump the pty after a key (`t._pump()`)
before reading `t.screen`, or the screen is the one from before it. A wait under a running turn never
settles past 0.1 s (the block ticks every 0.25 s). Two mouse packets in one write scroll as one.
- The settle: a plugin (`pytest_collection_finish`, wrap the test module's `_fixture()` — the fixture is
  loaded by path under its own name, so the class to instrument is the one it hands out) that
  re-implements `wait`, watches 0.7 s longer and records the screen's last change after the waited-for
  text: within 38 ms over 147 waits.
- A probe of a scenario must replay the *whole* scenario: the window's scroll scenario passes by hand
  until the injected prompt is typed too.

**Over an isolated harness** (set `METRO_DIR` to a temp dir and strip the key env vars *before*
importing metro, as `tests/conftest.py` does; `sys.path[:0] = ["tests", "."]`, then `import conftest`,
`import test_repl` for `ScriptedRepl`; silence the speaker with `snd._play`):
- The memo key's two blind spots: build the runtime around a `FakeProvider` whose `complete` sleeps
  0.3 s (the recap lands after a frame), and a `settings.json` with a `Stop` hook of `sleep 0.4`
  (a frame is drawn while `loop.running`).
- The viewer's memory (A9): a synthetic session of alternating prompts and `Message(Role.ASSISTANT,
  [ThinkingBlock(...), TextBlock(...)])`, a `ViewerCache` warmed closed then open, measured with
  `tracemalloc`: ~3 KB a message.

**Which instrument:** `tracemalloc` answers "allocated since a baseline", not "held" — after
`closed()` it showed 4.8 MB still held where a deep `sys.getsizeof` walk said 0.1 MB. "Who holds it" is
`gc.get_referrers`'s question (the dropped rows had none); "what did this cost" is tracemalloc's.
**A remembered number is a lead, not a finding**: the viewer's "54 MB at 777 messages" was a cold
open's one-shot render, and no one had measured the cache.

**What the classifier really answered** (a push refused with "requires explicit user confirmation",
2026-12-07): the session record holds only metro's rendering (`Permission denied: auto mode: …`),
never the model's JSON. Ask it: `AutoModeClassifier(provider, model).classify(call, tool, ctx, "")`
with `auto_mode.parse_verdict` monkeypatched to record its argument — the production prompt, verbatim.
A past commit's prompt is `git show <rev>:src/metro/auto_mode.py`, exec'd into a fresh
`types.ModuleType` registered in `sys.modules` *first* (its dataclasses look their module up by name).
Ask each call twice: glm-5.3-flash answered deny once and ask once for the same call.

**Does the new test fail without the change?** `git archive HEAD src` into a temp dir, then
`PYTHONPATH=<tmp>/src python -m pytest <the test>`. Print `metro.session.__file__` — it must be the
temp tree's (the venv's `metro` is an editable install pointing at the working tree) — and read the
failure: at the assertion, not on an import.

**How to apply:** when a cited number must be re-checked, recreate from these recipes in
`notes/scratch/` and delete after; when a new number is worth keeping, put the recipe here, not the
script.
