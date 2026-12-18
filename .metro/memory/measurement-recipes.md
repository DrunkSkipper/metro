---
name: measurement-recipes
description: How the measured numbers in metro's README and code were got — each as a re-creatable recipe (what to build, where to point it, which instrument), since their one-shot probe scripts were deleted 2026-12-07; ask "which instrument" before trusting a number
metadata:
  type: reference
---

The probes under `notes/scratch/` were deleted on 2026-12-07 (about 280 one-shot scripts; the twelve a
memory named as tools moved to `notes/tools/`, tracked). Their verdicts live in `CHANGELOG.md` (the decisions
log — the README's until 2026-12-18) and the code comments. These are the recipes behind the numbers that are still cited —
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
- What a step's context is made of (2026-12-12): the fixed parts from the records — `len(session_start.system_prompt)`
  (or the last `prompt` record's) and the latest `tool_weight` (`chars`, `tools`) — against the conversation, read at
  ≤80 sampled steps a session from `prune.wire_messages(session.replay(records[:i]))` (`i`: the record of the step's
  assistant message): chars by kind of block and by age (the turn being sent, an older one's), scaled to the step's
  recorded conversation tokens (usage input + cache read + cache creation). Shares only: such a script spreads the
  recorded tokens over whatever wire it is given, so it cannot show a saving — its first table also printed a sum
  as "a step". Found: 76 % conversation, 28 % the inputs of past tool calls (`Update` 12, `Write` 9), 14 % the tool list.
  - A rule before it is built: simulate it over the same wire (`input_sizes.py`); after, a before/after that prices
    each wire in its own chars at the step's tokens a char (`wire_saving.py`) — the old inputs' rule saved 13 % on
    paper, 11 % built.
  - A rule that removes a block from a message already sent (`thinking_cache.py`): per request, the message and result
    it turns uncached against the dropped thinking over the steps it rode — a break-even cache-read ratio (38 %;
    Z.ai's list price 19 %). A token saving is priced, not counted.
  - The prices: `[prices]` in `~/.metro/config.toml` is not mounted in the sandbox, and Python's home there is
    `/home/metro` — read that table with the `Read` tool's `grep`, or the provider's public page.
  - The tool list's weight, whole against as it rides: `notes/tools/tool_chars.py` on the host, from `notes/scratch/`
    — `mcp.disabled` is the cwd's project setting, so from the repo root the script lists nothing here. `chars` is
    the whole list, `as sent` what rides under `[mcp] defer_tools`; this list runs ≈3.8 chars a token
    (2026-12-12: 150,175 → 49,744 chars over four servers, 133 of 162 tools deferred).

**Over the real terminal** (`tests/pty_harness.py` — importable: `sys.path.insert(0, "tests")`, `import pty_harness`; until
2026-12-11 it was `tests/fixtures/_pty.py`, loaded by path; its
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
importing metro, as `tests/conftest.py` does; `sys.path[:0] = ["tests", "."]`, then `import conftest` — `ScriptedRepl` and
`FakeMCP` are conftest's since 2026-12-11 (`import test_repl` before that); silence the speaker with `snd._play`):
- The memo key's two blind spots: build the runtime around a `FakeProvider` whose `complete` sleeps
  0.3 s (the recap lands after a frame), and a `settings.json` with a `Stop` hook of `sleep 0.4`
  (a frame is drawn while `loop.running`).
- The viewer's memory (A9): a synthetic session of alternating prompts and `Message(Role.ASSISTANT,
  [ThinkingBlock(...), TextBlock(...)])`, a `ViewerCache` warmed closed then open, measured with
  `tracemalloc`: ~3 KB a message.

**Over the REPL** (2026-12-12, the sweep: `notes/reviews/repl-architecture-2026-12-12.md`):
- The map of a class: `notes/scratch/replmap.py` over `src/metro/repl.py` by `ast` — methods by concern (a regex table),
  the attributes each reads and writes, the hubs (which methods call which), the widest, the ones nothing calls, tasks
  (`create_task` sites and where each is awaited or cancelled), `isinstance(ev, X)` branches per method against the
  `UIEvent` union, the tests' hold (`repl._x(` counts, the attributes they assign), fifteen days of growth (`git show` at
  each commit touching the file) and co-change. Two of its counters were wrong on the first run (a `dict` without
  `most_common`; method names counted as attributes) — a counter that prints `×0` is a bug in the counter.
- Which concern can leave a class — the touch matrix (`notes/scratch/concerns.py`): for each group of attributes (by
  name) the methods that read or write them, split into the concern's own (a method-name pattern) and the others. The one
  with the fewest outsiders that touch more than a handle extracts first (the Telegram presence: 17 attributes, 18
  outsiders, 11 of them reading `self.telegram` alone).
- A frame's cost: a `ScriptedRepl(scroll="metro")` over N turns of two tool calls and an answer (`frame_cost.py`), then
  `_conversation_lines()` five times — 0.3 / 1.2 / 2.8 ms at 511 / 1,701 / 4,081 rows.
- **A probe sets `METRO_DIR` before it imports `conftest`** (2026-12-12): the one section that did not ran against the
  read-only real home — its session writes failed and it reported "messages 0" for 20, 70 and 200 turns, where the isolated
  probes recorded 40, 140 and 400. A probe's zero is the probe's until a second, isolated one agrees.
- **A fix is proven against the old tree** (2026-12-12): `git archive HEAD src tests pyproject.toml | tar -x -C
  /dev/shm/<dir>`, the new test and harness copied in, run with `PYTHONPATH=<dir>/src:<dir>/tests` — the new pty scenario
  failed on the old watcher where it passes on the new one, and its failure screen said more than the scripted probe had
  (prompt_toolkit's "Unhandled exception in event loop"). In one Bash call: each call has its own `/dev/shm`, and a tree
  extracted in one is gone in the next.
- **A concern's seam before an extraction** (2026-12-12, `notes/scratch/tg_presence.py`): by `ast` over the class, close
  over three sets from a seed of methods and attributes — the state any member reads or writes (`self.x` and
  `self.x.y…`, both depths: a first table missed every `self.list.append`), the `Repl` methods the members call, and
  **the outside methods that touch the members' state** (the direction a touch matrix grouped by name never sees).
  The seam is the third set plus the second. The restart carry's was ~0 and left in an hour; the Telegram presence's
  was 12 host calls and 51 reverse references over 17 attributes, and it stayed. A table that groups attributes by a
  name pattern is a lead, not a measurement.

**Over the test suite** (2026-12-11, the architecture sweep: `notes/reviews/tests-architecture-2026-12-11.md`):
- Where the time goes: `pytest -q --junitxml=notes/scratch/junit.xml` — a file pytest writes itself, no shell
  redirect; each case's seconds under xdist — then join each case to its file's `mark.slow` names (read by `ast`):
  the fast set's sum and its slowest member, the floor of `make fast`'s wall on one worker. One sandbox run: 936
  cases, 380 worker-seconds, `test_pty` 65 % of them.
- Who uses which fake: a script over `tests/*.py` with `ast` — the `conftest` names each module imports (fan-in),
  imports between test modules, private names imported from metro, `monkeypatch.setattr` targets, classes at top
  level against inside functions. `notes/archmap.py --src tests` gives hotspots and co-change but no import graph
  (test modules import `conftest` by a bare name). Top-level means `id(node) in {id(n) for n in tree.body}` —
  `ast.walk` with a parents map counts nested functions as helpers.
- A hung run, the generic way: a `-p` plugin with `faulthandler.dump_traceback_later` writing to a **file**
  (pytest's capture takes stderr), `faulthandler.register(SIGUSR1)`, and on SIGUSR2 the loop's tasks with their
  `cr_await` chains, the loop found through `sys._current_frames()` (the frame named `run_forever` keeps it in
  `f_locals['self']`). Start the run in the background of the same shell, signal it, read the file: a piped run
  (`| tail`, `| cat`) shows nothing when the group is killed. In the sandbox keep `src` on the path:
  `PYTHONPATH=src:notes/scratch`.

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
