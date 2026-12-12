# Architecture review: `tests/` — the suite as it stands

**Date:** 2026-12-11, at `bce4f1e` · **Depth:** standard — every view; four sub-agent inventories, each lead re-read or run
**Target:** `tests/` — 56 test modules, `conftest.py`, `fixtures/`: 879 test functions, 936 cases, 25.4k lines

**Purpose / drivers** (inferred from the ask, "an architectural sweep over tests"): the suite exists to (1) fail when
behaviour breaks and only then, (2) keep the edit loop short, (3) change with the product at the product's own cost,
(4) run off the machine — a Mac, the sandbox, a Linux host, no keys, no network — and (5) never hang, never flake.
**Constraints:** one developer and an agent writing most of the code — 175 commits in 15 days; xdist on 11 workers; no
CI file in the repository; the suite was born three weeks ago and doubled in the last week.
**Confidence:** high on what was measured or run (the times, the history, the two experiments, the hang); medium on the
inventories a sub-agent read and I spot-checked; nothing below rests on less.
**Summary:** a young, disciplined suite whose shape mirrors the product's — 135 of 175 commits change tests with the
product, and only 8 of 745 touches of `src/` carried none. Three things matter. **A red MCP test hangs the run instead of
failing** — a per-site `aclose()` where a fixture belongs, and no per-test timeout. **One green unit test takes 30 s or
0.3 s by a race that is the product's**: the Telegram inbox parks after an empty poll and a typed turn's start does not
wake it, so a tap on such a turn's ask waits up to 30 s. And **the suite's world is not closed to the real daemon**:
`TELEGRAM_MCP_URL` is not stripped. The single next move: the wake-up (one line in the product) and three harness holes —
an afternoon, no refactor.

## The system as built

```
 layer  what a test drives              the seam                               the modules
 L6     real processes, a server        a subprocess, a loopback server        test_mcp · test_docker_relay · test_sandbox · test_tools_bash · test_hooks
 L5     the real terminal               a child REPL on a pty (fixtures/_pty)   test_pty — 37 scenarios, 6.7 s each
 L4     the headless front-ends         FakeBus · FakeAPI · FakeTelegram       test_telegram_ui · _daemon · _mcp
 L3     the REPL, in process            ScriptedRepl and its doubles          test_repl (165) · test_init/plan/context/question (by import)
 L2     the loop                        FakeProvider's Steps · make_loop · collect   test_loop · test_agent · test_permissions · test_tools_* · test_hooks…
 L1     pure functions                  none needed                            test_transcript · test_render · test_scroll · test_text · test_types…
 ─────────────────────  conftest.py — the world (three autouse fixtures), the scripted provider, make_loop  ─────────────────────
```

- **The tests mirror the product.** `test_repl.py` is 5,747 lines and 165 tests over twelve concerns (29 on the Telegram
  inbox, 18 on restart and resume, 15 on the viewer, …); `repl.py` is 4,273 lines and 200 methods, 173 of them private. They
  changed together in 68 of the module's 71 commits.
- **The vocabulary is small and central.** `conftest.py` (559 lines): `FakeProvider` is imported by 24 modules, `Say` by
  20, `Call` by 18, `collect` by 16, `make_loop` by 14. Around it, 45 top-level doubles and 80 nested ones, 108 helpers and
  15 local fixtures live in the test modules.
- **Time is in one layer.** 380 worker-seconds in a whole run; `test_pty` holds 65 % of it, `test_repl` 13 % (30 s of
  that one case), `test_mcp` 12 %. The median case is 5 ms. The slow marker is used 49 times and all 49 are over a second.
- **White-box by design.** `test_repl.py` reaches `repl._x` 442 times (`_start_turn` ×48, `_wait_idle` ×48,
  `_conversation_lines` ×20, `_prompt_message` ×20, 41 more names); the suite imports 57 private names from metro and
  patches 153 targets of 31 kinds.
- **The harness itself moves.** `conftest.py` in 24 commits, `fixtures/_pty.py` in 39, `test_pty.py` in 38.
- **Flat and named by sentence.** No test classes for grouping; 9 parametrized functions; one marker; selection is by words
  of the test's name.

**Load-bearing decisions:** the scripted provider as the one seam for the model (`conftest.py:210`) · the scripted REPL as
the seam for the terminal (`test_repl.py:151`), with the pty child as the truth above it (`fixtures/_pty.py:310`) · the
world off the machine as three autouse fixtures (`conftest.py:52–116`) · one scenario a test, with settle-based waits
(`fixtures/_pty.py:408–429`) · tests may call `Repl._x` · the recorded wire as the provider's oracle
(`tests/fixtures/wire/`) · a new event loop per test.

**Drift from the docs:**
- `METRO.md:68`: a test that must drive `Repl` internals "goes through `ReplDriver`… the one place that knows their
  names". `driver(repl)` is used at 5 sites; `repl._start_turn` / `repl._wait_idle` are called directly on 93 lines.
- `pyproject.toml:50`: "the 17 pty scenarios (2–7 s each)". There are 37, averaging 6.7 s, the longest 12 s; 49 cases
  carry the marker.
- `METRO.md:28`, `:33`: `make fast` ~7 s, `make check` ~20 s "in the sandbox too, 41 s". In the sandbox today: `make fast`
  18 s on one path of A1's race and at least 31 s on the other; `make check` 47–50 s.
- `METRO.md`: "a fake's signature is `**kw`". `FakeProvider.stream` names its five (`conftest.py:223–231`).
- The rule "a test that starts an MCP manager closes it in a `finally`" is in a memory note and not in METRO.md's harness
  section — and five tests in `test_mcp.py` do not follow it (A2).

## Findings

### Critical
None. No driver fails on the developer's machine today: A1 needs the inbox on and a prompt typed at the terminal, A2 a red test.

### High

**A1 — A green test carries a product race: the inbox parks, and a typed turn does not wake it**
(runtime · accidental — the code's own comment promises otherwise · confidence: high, traced and run)
- *Evidence:* after an empty idle poll the inbox parks for up to a pulse, 30 s (`telegram_ui.py:1043–1050`); `kick()` is
  called at a turn's end (`repl.py:2716`) and on two reload paths (`:3757`, `:3956`), never at its start (`_spawn_turn`,
  `repl.py:2699`). The timeline, run in the sandbox (`notes/scratch/inbox_park_timeline.py`): the inbox parks at 0.048 s,
  the turn starts at 0.049 s, the question is posted and the phone taps at 0.059 s, and the heartbeat that takes the tap
  goes out at 30.050 s.
- `test_the_lead_in_reaches_the_chat_before_the_question_it_leads_into[True]` (`test_repl.py:5280`) is that run and
  passes either way: 30.03 s in today's whole-suite run, 30.04 s alone (twice), the fast path under a later `make fast`.
  Its `[False]` twin takes 0.31 s. It is unmarked, so it belongs to `make fast`'s set.
- *Mechanism:* with the real daemon an idle poll is held up to 40 s and comes back empty; the inbox then parks for up to
  30 s. A prompt typed at the terminal inside that window starts a turn that nobody wakes: its permission ask and its
  question reach the chat at once, and the tap on them is taken only when the park ends.
- *Scenario:* the user types at the terminal during roughly 30 of every 70 idle seconds and the turn asks; a tap on the
  phone does nothing for up to 30 s.
- *Fix:* `_spawn_turn` kicks the inbox when there is one — one line; the loop then finds `busy()` true and heartbeats at
  once — and the test gets a deadline around `repl.run()`, so a returning race is red instead of slow. Cost: S.

**A2 — A red MCP test hangs the run instead of failing**
(operability · accidental — a rule held per site · confidence: high, run)
- *Evidence:* `test_mcp.py` closes its manager bare at the function's end in five tests (`:291`, `:305`, `:328`, `:341`,
  `:353`) and under `try/finally` in three (`:155`, `:188`, `:383`). A probe that fails after `connect_all()` and before the
  close (`notes/scratch/leak_probe_test.py`) never finished. The stack: pytest-asyncio's `_scoped_runner` →
  `asyncio.Runner.close` → `_cancel_all_tasks`, waiting forever; the task is the MCP SDK's stdio `stdout_reader`
  (`cancelling=1`, never done); the echo server stays alive. No per-test timeout is configured — `pytest-timeout` is in
  neither `pyproject.toml` nor the lock.
- `test_telegram_ui.py` owns the same kind of resource the structural way: the autouse `_stop_every_harness` (`:125`).
- *Scenario:* one of the five goes red on a real regression — `make check` never returns; in an agent session the Bash
  tool's timeout is what ends it, two to ten minutes later, with no failure text.
- *Fix:* one fixture in `test_mcp.py` — it connects, yields, and closes under `wait_for(aclose(), 10)` in its teardown —
  and the five tests take it. `_Pty` gets `__enter__`/`__exit__`: 38 of its 40 `run_*` functions copy the same
  `except BaseException: t.close(); raise` idiom. Cost: S. Next: a per-test timeout of 120 s.

### Medium

**A3 — The suite's world is not closed to the real daemon**
(testability / config · accidental · confidence: high for the mechanism, unknown for the exposure)
- *Evidence:* `isolated_dirs` redirects `METRO_DIR` and strips three key variables (`conftest.py:52–68`), not
  `TELEGRAM_MCP_URL`, which `telegram_daemon_url` reads from the environment (`telegram_ui.py:1173`); a REPL over a real
  `MCPManager` starts its inbox when the URL resolves (`repl.py:2150–2167`). Run with the variable pointing at a loopback
  listener (`notes/scratch/tg_env_leak.py`): a REPL built the way most tests build one started a real inbox, and one
  connection reached the URL within 3 s.
- The variable is unset in the sandbox shell; whether the host's profile exports it, the sandbox cannot see. `test_repl.py`
  builds 175 runtimes over `build_runtime`, replaces `rt.mcp` with a fake in 39 places, and calls `repl.run()` 60 times.
- *Scenario:* the variable is exported — dozens of REPL tests register phantom sessions on the real daemon for as long as
  they run, and the chat's `/sessions` lists them; a daemon that is down turns each into a backoff-retrying task.
- *Fix:* `monkeypatch.delenv("TELEGRAM_MCP_URL", raising=False)` in `isolated_dirs`. The pty child inherits `os.environ`
  (`fixtures/_pty.py:361`), so the one line closes both worlds. Cost: S.

**A4 — The REPL's harness lives inside a test module**
(coupling · accidental · confidence: high)
- *Evidence:* `ScriptedRepl` (`test_repl.py:151`), `FakeMCP` (`:661`), `_App` (`:1974`) and the chat and inbox doubles
  (`:5158–5191`, `:5380`) are defined in `test_repl.py`. Three modules import `ScriptedRepl` from there (`test_init.py`,
  `test_plan.py`, `test_context.py`); `test_question.py` imports the private `_runtime` from `test_agent.py`. `conftest.py`
  cannot import a test module, so its `PromptMCP` re-declares `FakeMCP`'s seven methods by hand (`conftest.py:459–501`
  against `test_repl.py:661–695`). The inbox's manager is doubled twice more with the same two-line interface
  (`test_repl.py:5176`, `test_telegram_ui.py:929`), and the daemon's tool surface is spelled into `_ChatMCP`
  (`test_repl.py:5158`) and `FakeBus` (`test_telegram_ui.py:34`) for two callers.
- *Scenario:* `MCPManager` grows a method the REPL calls — as `reconnect_mcp` did on 2026-12-10 — and two hand-kept copies
  change, in two files; a module that needs one class imports 5,747 lines for it.
- *Fix:* `tests/support/repl.py`, importable as `conftest` is: `ScriptedRepl` and its doubles move there, `PromptMCP`
  subclasses the one `FakeMCP`, the three importers follow. Cost: S–M, mechanical.

**A5 — `ReplDriver` is a seam on paper**
(coupling / docs · expired · confidence: high)
- *Evidence:* `conftest.py:387–436` — "the one place that knows their names, so a rename in `repl.py` touches this class
  and not the tests". `driver(repl)` at 25 sites — the commands a test dispatches (`run_input`), a rebuild, the question
  menu (the map said 5: its regex missed `driver(repl).x(`); `Repl._start_turn` and `Repl._wait_idle` are called directly
  48 times each, 442 direct private accesses in all.
- *Scenario:* `Repl._wait_idle` is renamed or split: 93 lines change in `test_repl.py`, the driver's promise notwithstanding.
- *Fix:* a decision. The white-box tests are the right trade — this is not "make them black-box": a pty scenario costs
  6.7 s where a scripted one costs 304 ms — so either adopt the driver by a mechanical replace, or say in METRO.md what
  is true: `test_repl.py` calls `Repl._x` by design and moves to the driver as a change touches those tests. The second:
  the project's own coding recommendations forbid a mass rewrite of `test_repl.py` (rule 4) — the adoption was tried
  and put back. Cost: S.

**A6 — Six tests assert inside a window of real time**
(runtime · accidental · confidence: medium)
- *Evidence:* `test_tasks.py:44` (0.15 s; asserts `first` logged and `last` not yet), `:108` (0.15 s);
  `test_tools_bash.py:117`, `:134`, `:171` (0.3 s; `assert not alive(pid)` — `alive` is `os.kill(pid, 0)`, which a zombie
  answers, so the three depend on PID 1 reaping orphans: the docker gate had to become a subreaper for exactly these
  tests, 2026-12-10); `test_viewer_cache.py:104` (`time.sleep(0.5)`, then `len(cache.done) == 12`).
- The margins are two to five times; none failed in today's runs; the learning log records two load-sensitive days.
- *Scenario:* a runner with two cores, or eleven workers on a busy machine: a red test that is green when run alone.
- *Fix:* wait on the condition with a deadline — poll `alive(pid)` for up to 5 s; an event for the worker thread — never a
  bare sleep. Cost: S.

### Low
- **A7 — `run_metro_exit` never closes on success** (runtime · accidental · high). `fixtures/_pty.py:1421–1451` calls
  `t.close()` only in its `except`; on the good path the master fd and the scenario's tmp dir live as long as the process.
  Fix: A2's context manager, or a `finally`. S.
- **A8 — Thirteen unmarked cases of one to six seconds are tests of bounded waits** (config · the tests are deliberate,
  their place is not · high). `test_telegram_daemon.py::test_the_chat_s_menu…` 6.02 s,
  `test_mcp.py::test_a_dead_owner…` 4.98 s, `test_repl.py::test_a_failed_first_handshake…` 3.03 s: each waits a real
  deadline, and `fast_sleep` is asked for by 5 tests. Once A1 is fixed these are `make fast`'s floor, about 6 s on one
  worker. Fix: a shorter constant through `fast_sleep`, or the `slow` mark where the real clock is the point. S.
- **A9 — The five doc lines under "Drift from the docs"** (docs · high). Fix: edit them; add the MCP close rule to
  METRO.md's harness section. S.
- **A10 — The pty harness is loaded by path, under a name of its own** (dead-structure · deliberate once · high).
  `test_pty.py:32–38` execs `fixtures/_pty.py` as `metro_pty_fixture` on every `_fixture()` call; it cannot be imported, so
  every measurement tool loads it by path too. `fixtures/` holds four kinds of thing: two runnable servers, a hook script,
  the pty harness, a sample, and the recorded wire. Fix: `tests/pty_harness.py` imported normally; the servers under
  `fixtures/servers/`. S; cosmetic.
- **A11 — Two built-in theme colours are pinned in tests** (docs · accidental · high). `test_transcript.py:312`
  (`"#a6e22e"`) and `test_render.py:146` (`38;5;81`, monokai's h2) sit against "no colour literal in the tests"; the rule
  is held by review. Fix: read them off the theme, as `test_pty.py`'s `_hex` does. S.

### Worth checking
- Is `TELEGRAM_MCP_URL` exported on the host? `env | grep -c TELEGRAM_MCP_URL` settles A3's exposure (a count, never the
  value: the URL carries the token).
- How often the suite catches a removed behaviour (mutation testing) was not measured; the suite's oracles were read by
  sample only (`test_pty`, `test_render`, `test_transcript`, `test_tools_bash`, `test_viewer_cache`).

## Outcome (2026-12-12, "Fix all")
- **A1** fixed in the product: `Repl._spawn_turn` kicks the inbox; the lead-in test runs under a 10 s deadline (30.04 s → 0.3 s).
- **A2** fixed: `test_mcp.py`'s `echo_manager` closes in its teardown (six tests), `run_metro_exit` closes on the good path,
  and `conftest.TEST_TIMEOUT_S` bounds every phase (120 s; a `Failed` raised into the event loop's wait, every thread's
  stack with it; tested in a nested pytest — `tests/test_conftest.py`). Shown on the real hang: a red test, its teardown
  cut at the bound, the run back; the orphaned server lives until the worker exits.
- **A3** fixed: `isolated_dirs` strips `TELEGRAM_MCP_URL` (the pty child pops it too); a test runs the fixture by hand
  over a variable it sets itself.
- **A4** fixed, smaller than proposed: `ScriptedRepl` and `FakeMCP` live in `conftest.py` (no `tests/support/`: the pty
  child loads conftest by path), `PromptMCP(FakeMCP)`, the three importers follow. Left: `test_question.py` imports
  `OUTER` and `ByPrompt` from `test_agent.py`.
- **A5** resolved as documentation: METRO.md says what the driver covers and that the rest moves as those tests are
  touched. Not adopted — the adoption is the mass rewrite the project's rule 4 forbids.
- **A6** fixed: a flag file (`test_tasks`), `_until`, `gone()` (a bounded poll on the process), a bounded wait for the
  worker thread.
- **A7** fixed (`finally`). **A8** fixed: the fast set's slowest unmarked case is 1.0 s (a real timeout under test);
  five tests carry `slow` with the reason on the line; three bounds shortened; the handshake test asserts the
  backoff's shape under `fast_sleep`.
- **A9** fixed: the doc lines and pyproject's. **A10** done: `tests/pty_harness.py` is imported, the servers under
  `fixtures/servers/` (the 38 scenarios keep `except BaseException: t.close(); raise` — a `with` would re-indent
  1,100 lines for no behaviour change). **A11**: the two lines read the colour off the theme; the two `241`s are rich's
  conversion of the dim colour (the theme's own function says 242) and stay.
- **Found while verifying, not in the review:** `test_an_inbox_parked_after_an_empty_poll_heartbeats_once_a_turn_starts`
  had a race of its own — red in 2 of 6 rounds of the fast set on the committed file, 0 of 6 after (the turn's start
  kicks the inbox).
- **Numbers, sandbox:** `make fast` 31 s or more → 13 s wall (869 cases); `make check` 50 s (927 passed, 11 skipped).
- **A limit seen:** a round of the fast set leaves 18 MB in pytest's tmp and pytest keeps three, on the sandbox's
  64 MB `/dev/shm` — six sessions in one container filled it (360 red with "No space left on device"). One session is
  safe; a probe's rounds want their own `--basetemp`.

## Scenarios
- **The daemon's `send_telegram` grows a parameter** → `telegram_mcp.py`, `server.py`, `repl.py`'s call sites,
  `telegram_ui.py`'s bus; in the tests `FakeBus.send` (named parameters), `FakeAPI`, `_ChatMCP` (it records; unaffected)
  → bends at A4.
- **A private `Repl` method is renamed or split** → `test_repl.py` by name, 93 lines for two methods; `loop._active_tools`
  ×21 in `test_agent.py` → bends at A5.
- **A new scripted step for the provider** (as `Burst` and `Runaway` were) → one more branch in `FakeProvider.stream`, the
  `Step` union → holds: one place.
- **An MCP test goes red** → the run hangs and the server stays alive → the "never hang" driver fails (A2).
- **A loaded machine** → the pty scenarios wait on conditions under 60 s limits and hold; the six window tests can flake
  (A6).
- **`make fast` in the edit loop** → 18 s in the sandbox on the fast path, at least 31 s when A1's race lands the other
  way; about 6 s once A1 is fixed, about 1 s once A8 is.
- **The suite doubles again in two weeks** → `test_repl.py` at eleven thousand lines; forty-five more seconds of pty wall
  unless the workers do; each hand-closed MCP test one more hang (A2, A4).
- **A new session adds a test for a REPL feature** → it finds `ScriptedRepl` by grep inside a 5,747-line module; METRO.md
  names `make_loop`, `collect`, `ReplDriver`, and not where `ScriptedRepl`, `_phone_repl`, `_asking` live → bends, mildly
  (A4).

## Recommendations
1. **Now** — an afternoon, no refactor:
   - A1: the kick in `Repl._spawn_turn`, a deadline on the test. A product fix: the user's yes first.
   - A3: the one `delenv` line in `isolated_dirs`.
   - A2: the `manager` fixture in `test_mcp.py`, `_Pty.__enter__/__exit__`, `run_metro_exit` closed on success.
   - A9: the doc lines.
2. **Next** — plan it:
   - A per-test timeout (`pytest-timeout`, 120 s, above the slowest scenario's 12 s): a hang becomes a red test with a
     stack. A dependency — the user's call.
   - `tests/support/repl.py` (A4).
   - The six windows become condition waits (A6); the thirteen timeout tests take `fast_sleep` or the mark (A8).
   - `ReplDriver`: adopt or retire (A5).
3. **Leave** — the right trade at this scale:
   - The pty harness's settle waits and its `run_*` scenarios, separate from their assertions: measured, and reusable by
     the probes.
   - White-box REPL tests.
   - The flat sentence-named functions with one marker.
   - The mirror `test_x ↔ x`: do not split `test_repl.py` ahead of `repl.py`. When the product's `Repl` is split by
     concern, its tests follow concern by concern.

## Preserve
- **The three autouse world fixtures** — every test is off the machine by default, not by discipline. One leak was found
  (A3); the design is why there is only one.
- **`FakeProvider`'s `Step` vocabulary, `make_loop`, `collect`** — 24 modules stand on them, and a new failure mode is one
  branch.
- **The recorded wire as the provider's oracle** — the client was replaced under it (2026-12-09).
- **`fast_sleep`**, and its rule: `sleep` is resolved per call, never bound as a default argument.
- **No colour literal in the tests**, and the renderer as its own oracle.
- **One scenario a test**, and the settle-based `wait` under a 60 s limit.
- **The tmp root rule** — `/dev/shm` where the system tmp is the policy's scratch ground.
- **`--dist worksteal`** — 38 s to 17 s.
- **`tests/test_source.py`** — a guard on what the interpreter accepts silently.

## Coverage & limits
- *Examined:* the whole tree by script (inventory, imports, fan-in of `conftest`, doubles, private names, patches, marks,
  history and co-change), one timed whole run under xdist (936 cases, 380 worker-seconds, 50 s wall, in the sandbox), four
  sub-agent inventories (the world in conftest against the pty child; 117 sites that start a resource; the Telegram/MCP
  doubles; 30 real-time waits), and by my own reading `conftest.py`, `fixtures/_pty.py` (the class, the waits, the exit
  scenario), the inbox loop, `test_mcp.py:268–357`, the six timing sites, the REPL doubles.
- *Run:* the inbox timeline (both variants); the env-var leak against a loopback listener; the hang, with its stack and
  its task chain; `make fast` once (18 s).
- *Not done:* no mutation testing; the Mac's timings are the docs', not re-measured here; `test_telegram_ui.py:1015–1279`
  and the oracles of `test_render` / `test_transcript` were read by sample; the host's environment is not visible from the
  sandbox.
- *Assumption:* the drivers above, inferred from the ask; a different driver (for example a CI at two cores) moves A6 and
  A8 up.

**Verdict:** the suite is sound where it is deliberate — a small central vocabulary, a world that is off the machine by
default, one layer that owns the time. What it lacks is structure for the rules it already learned by hand: closing what a
test starts, waking what a turn starts, and closing the world at its third edge.

```json
{"target": "tests/ of metro at bce4f1e", "depth": "standard",
 "drivers": ["signal fidelity", "a short edit loop", "change with the product", "off the machine", "never hang or flake"],
 "findings": [
  {"id": "A1", "title": "A green test carries a product race: the inbox parks and a typed turn does not wake it",
   "category": "runtime", "severity": "high", "origin": "accidental", "confidence": "high",
   "evidence": ["src/metro/telegram_ui.py:1043", "src/metro/repl.py:2699", "src/metro/repl.py:2716", "tests/test_repl.py:5280"],
   "scenario": "a prompt typed while the inbox is parked: the tap on its ask waits up to 30 s; the test takes 30 s or 0.3 s and passes either way",
   "fix": "Repl._spawn_turn kicks the inbox; a deadline around repl.run() in the test", "cost": "S"},
  {"id": "A2", "title": "A red MCP test hangs the run instead of failing",
   "category": "operability", "severity": "high", "origin": "accidental", "confidence": "high",
   "evidence": ["tests/test_mcp.py:291", "tests/test_mcp.py:305", "tests/test_mcp.py:328", "tests/test_mcp.py:341", "tests/test_mcp.py:353"],
   "scenario": "one of five tests goes red: pytest-asyncio's _cancel_all_tasks waits forever on the SDK's stdout_reader; make check never returns",
   "fix": "a manager fixture that closes in teardown; _Pty.__enter__/__exit__; then a per-test timeout", "cost": "S"},
  {"id": "A3", "title": "The suite's world is not closed to the real daemon: TELEGRAM_MCP_URL is not stripped",
   "category": "testability", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["tests/conftest.py:52", "src/metro/telegram_ui.py:1173", "src/metro/repl.py:2150"],
   "scenario": "the variable exported: REPL tests register phantom sessions on the real daemon",
   "fix": "monkeypatch.delenv in isolated_dirs", "cost": "S"},
  {"id": "A4", "title": "The REPL's harness lives inside a test module",
   "category": "coupling", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["tests/test_repl.py:151", "tests/test_repl.py:661", "tests/conftest.py:459", "tests/test_repl.py:5176", "tests/test_telegram_ui.py:929"],
   "scenario": "MCPManager grows a method: two hand-kept copies of its fake change; three modules import a 5,747-line file for one class",
   "fix": "tests/support/repl.py; PromptMCP subclasses the one FakeMCP", "cost": "M"},
  {"id": "A5", "title": "ReplDriver is a seam on paper",
   "category": "docs", "severity": "medium", "origin": "expired", "confidence": "high",
   "evidence": ["tests/conftest.py:387", "METRO.md:68"],
   "scenario": "Repl._wait_idle renamed: 93 lines change in test_repl.py",
   "fix": "adopt the driver by a mechanical replace, or delete it and correct METRO.md", "cost": "S"},
  {"id": "A6", "title": "Six tests assert inside a window of real time",
   "category": "runtime", "severity": "medium", "origin": "accidental", "confidence": "medium",
   "evidence": ["tests/test_tasks.py:44", "tests/test_tasks.py:108", "tests/test_tools_bash.py:117", "tests/test_tools_bash.py:134", "tests/test_tools_bash.py:171", "tests/test_viewer_cache.py:104"],
   "scenario": "a loaded machine: a red test that is green alone",
   "fix": "condition waits with deadlines", "cost": "S"},
  {"id": "A7", "title": "run_metro_exit never closes on success", "category": "runtime", "severity": "low",
   "origin": "accidental", "confidence": "high", "evidence": ["tests/fixtures/_pty.py:1421"],
   "scenario": "each run leaks the master fd and a tmp dir for the process's life", "fix": "close in finally", "cost": "S"},
  {"id": "A8", "title": "Thirteen unmarked cases of one to six seconds are tests of bounded waits", "category": "config",
   "severity": "low", "origin": "accidental", "confidence": "high", "evidence": ["tests/test_telegram_daemon.py", "tests/test_mcp.py", "tests/test_repl.py"],
   "scenario": "make fast's floor stays at six seconds after A1", "fix": "fast_sleep or the slow mark", "cost": "S"},
  {"id": "A9", "title": "Five doc lines the suite contradicts", "category": "docs", "severity": "low", "origin": "expired",
   "confidence": "high", "evidence": ["METRO.md:68", "pyproject.toml:50", "METRO.md:28", "METRO.md:33"],
   "scenario": "a reader trusts the harness section and looks for a seam that is not used", "fix": "edit the lines", "cost": "S"},
  {"id": "A10", "title": "The pty harness is loaded by path, under a name of its own", "category": "dead-structure",
   "severity": "low", "origin": "deliberate", "confidence": "high", "evidence": ["tests/test_pty.py:32"],
   "scenario": "nothing can import the harness; tools load it by path", "fix": "an importable tests/pty_harness.py", "cost": "S"},
  {"id": "A11", "title": "Two built-in theme colours are pinned in tests", "category": "docs", "severity": "low",
   "origin": "accidental", "confidence": "high", "evidence": ["tests/test_transcript.py:312", "tests/test_render.py:146"],
   "scenario": "a theme edit breaks them (2026-12-05)", "fix": "read the colour off the theme", "cost": "S"}],
 "preserve": ["the three autouse world fixtures", "FakeProvider's Step vocabulary with make_loop and collect",
              "the recorded wire as the provider's oracle", "fast_sleep", "no colour literal in the tests",
              "one scenario a test with settle-based waits", "the tmp root rule", "--dist worksteal", "tests/test_source.py",
              "white-box REPL tests", "the mirror test_x against x"],
 "verdict": "sound where it is deliberate; the rules it learned by hand — closing what a test starts, waking what a turn starts, closing the world's third edge — want structure"}
```
