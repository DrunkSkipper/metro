---
name: crash-investigation
description: >
  Investigation of a production crash or hang in a long-running service: from the artifacts
  (core, journal, stats dumps, the running binary) to the proven mechanism and the fixed-tree
  proof — in the order that answers it in a day. Traces the crash shape from the core, reads
  the tracker and the fix change before the code, takes the service's census from counters
  before building a repro profile, attacks the code-read invariant with a test across the
  crossed states, reproduces on the customer's own binary, proves with ASan on the exact tree,
  and gates every "no crash" behind a positive control. Use when asked to find the root cause
  of an abort, SIGSEGV, assert, bad_variant_access, use-after-free or a hang, from a core dump
  or a customer log bundle, or to verify that a fix closes a crash route. The code-level review
  of the fix is `code-review`'s.
argument-hint: <ticket | core | crash bundle path> [build/sha] [--out FILE]
---

# Crash investigation

A crash is a question with a fixed answer already recorded somewhere: in the core's registers,
the ticket's comments, the diff of the change the failing build was cut from, the service's
counters. The work is to read those before building anything. Each rule here was paid for
once: skipped, it cost 10 hours to 1.5 days on one investigation (a NAT/firewall dataplane
abort, 2026-12-18→21: ~78 h for a question that needed ~9 h). The case is gone from the
rules; the hours it cost stay, as the reason each one exists.

Evidence discipline throughout: **never call a result "on the customer's build" without the
identity check** (Step 1.3), **stamp every finding with its time and tree**, and treat every
conclusion as reversible — the day-4 read of the tracker overturned two days of lab work.

Vocabulary, so the rules read the same in any codebase: the **service** is the process that
crashed (a daemon, a dataplane, a server); the **tracker** is where the ticket and its
comments live (YouTrack, Jira, GitHub issues); the **forge** is where the fix change lives
(GitLab, GitHub — an MR or a PR); the **lab** is the box where the customer's topology and
traffic are rebuilt; the **census** is the service's own counters, read twice.

## Step 0 — Frame

- **The artifact set**: cores (with their exe, the sha and the build id), journals, the
  customer's stats dumps, the config, the fix branch. Each named with its path; a core
  without its exe is a hypothesis.
- **The question**, stated in one line with the build(s) it covers: "why does build X abort
  in `f`" — and when the failing build already carries a fix, "what is left of the crash on
  the fixed build" — state it that way at the start: one such question was asked 10 h late.
- **The drivers**: time (a customer waiting), certainty (a route closed by proof or by
  reading), what may be touched (lab, branches, the ticket — posting is the user's call).
- Output: a `findings.md` under the project's scratch, appended as it goes; `--out FILE`
  for the report alone.

## Step 1 — Read what is already recorded (hour one; the core may wait)

The order matters: each item can end the investigation or redirect it — and the core, however
urgent it looks, waits for them.

1. **The tracker, every comment, in full.** Not the summary — every comment, with dates and
   authors: the customer's timeline (what changed before the first crash), the fixes already
   shipped and their ticket/change ids, who is working on what *today*, the build the customer
   runs now. The MCP pages by 10 with truncated text — fetch to a file and read that. Two
   things to carry out: the change the failing build came from, and whether a newer fix exists
   that the customer has not run.
2. **That change's diff and its tests**, at the failing build's sha and at the branch head —
   the tests are the scenario library (each regression test is one way to break the code,
   written by someone who already understood one route), and the commits after the build's sha
   are the team's own answer to "what is still broken". **Re-read it during the investigation**:
   a branch head moves while you are in the lab — on one case the new commit was the exact
   route being hunted, and it sat on the forge unread for 6 h.
3. **The binary's identity.** The customer's file: md5, build id, the sha from its build
   metadata; the lab's running process: `readlink /proc/<pid>/exe`, its md5, the marker
   strings (a guard's log line, a build's feature string) — against the package file, not
   against what was intended. Then the core's exe against that same md5: **disassemble the
   shipped file**, never a local build (register roles and inlined branches differ between
   profiles — one profile kept an index where the other held a constant: 2 h, twice).
4. **The census: two stats dumps Δt apart, per second.** Counters are cumulative since
   start: a single dump has no rates. Per worker and node-wide: the service's own units —
   packets or requests/s, new sessions/s, work on the slow or rejected path per second, the
   translations or lookups it makes, errors, drops by reason. This is the repro profile's
   first draft — the config says what was *intended*, the census says what the service *does*.
   One census said 4 blocked flows/s and 38 pkt/s on blocked flows: the deny was in the
   storm, and 112 lab rounds had none because the copied config's policy was `default:
   allow`.
5. Now the core, and only for the **shape**: the aborting thread's stack, the registers at
   the crash frame, which object, which stage. The shape is the fixed target every hypothesis
   must match (Step 3.1).

## Step 2 — The shape, from the core

- `gdb -batch` with a script, detached (a 10 GB core takes a minute to load; over ssh a
  foreground `docker run` hangs the call): all threads' short stacks → the one in
  `abort`/`throw` → its full stack → the crash frame's registers → the object. Write the
  script before connecting; one pass, one question, one file of output.
- Record: the stage (which loop, which slot/index), the slot's object type and address, the
  object's fields at the moment (state bytes, variant index, epochs, pointers), whether
  other slots hold the same object, what the object *should* hold by the code.
- Sanity: `info registers` of the frame against the shipped binary's disassembly of that
  function (Step 1.3) — a register holding a constant is not an index.
- Output, one paragraph in the service's own nouns — "thread N in `visit<close>` ← `erase`
  ← `input` ← `Task::run`; two slots of the erase mask → one session object at A; the
  second visit reads a destroyed variant." That paragraph is the test every candidate must
  pass.

## Step 3 — Hypotheses, from the code, each with the test that kills it

1. **Every hypothesis is tested against the shape first.** A route that produces a different
   slot, a different thread, or a different object is wrong, however well argued — say so and
   drop it. The one whose predicted shape matches every observed detail is the next thing to
   reproduce; the rest are queued behind it.
2. **An invariant read from code is a hypothesis.** "One session can't take two erase bits in
   one burst" held for 2.5 days because every arm was read as safe alone; the hole was
   between arms — a callback flipped one verdict to another in the same stage. List the
   dimensions (the verdicts × the outcomes × the events per burst × …), then write the test
   that tries to break the claim **across the crossed states**, under ASan, on the exact
   tree; port a regression test from the fix change literally before varying it (three
   "clean" levers in a row, because my variant let a helper repair the state in place — the
   change's test removed the rule for exactly that reason).
3. **The rule the code must keep, written as one sentence** ("a session returns to the
   erase stage at most once per burst"), with every arm that returns to it listed — a
   duplicated rule is found by listing every copy, not by smelling for it.
4. **Down the stack from the crash frame**, the candidates in code order: what frees the
   object (every caller), what can hold a pointer to it past that free, what can enqueue it
   twice, what re-entered between the two events. Sub-agents for the finite questions
   (every caller of X with `path:line`; trace flow Y end to end), 15-25 steps each; their
   findings are leads, re-read before use. A sweep that "confirms" an invariant is not a
   confirmation: four agents re-derived the false one.

## Step 4 — Reproduce, in the cheapest place that keeps the shape

Order: unit harness → the real service in a lab → the customer's site. Each level is entered
only when the cheaper one cannot keep the shape.

- **Unit harness**: the crash path through the real production class (not a re-implementation),
  the object graph built by the real code, the event sequence pushed through the real entry
  points. ASan always (`b_sanitize=address`, poison on free names the exact read); unity
  build off (a 640 MB test binary links in minutes, not hours). The build recipe is written
  down once and reused — a unit proof took 25 min end to end because the recipe existed.
- **The real service in a lab**, the customer's own binary (Step 1.3): the customer's
  topology and config, the event storm from the journal's crash minute, **and the census's
  traffic** (Step 1.4) — a deny at the census's rate if the census shows a rejected path. A
  lab built from the config alone reproduces nothing: 112 rounds before the deny was
  added, then the crash in round 1 with it.
- **Soak or burst**: a soak is a run of N rounds (event → traffic → failover → check);
  each round's counters logged; every checker (aborts, resets, marker lines) proven by a
  positive control before the first round — kill a node, watch the counter move.
- The reproduction is **the crash with the Step 2 shape**: same stack, same slots, same
  object. Anything else is a different bug — written to an issues memo, not reported as the
  one asked about.

## Step 5 — Prove the fix

- The fix's diff read against the mechanism (the code-level review is `code-review`'s), then
  **the same test red → green**: the unit scenario on the unfixed tree under ASan (red),
  the same scenario with only the fix's files swapped in (green), the whole suite once (one
  such run: unfixed → `use-after-poison` at `erase ← input`; fixed → 30/30 clean).
- Then the lab lever on a binary built from the fixed tree — not only the harness (the
  harness shares the code but is not the service under the storm).
- What stays open is listed, not hidden: the trigger the customer actually hits (a detector's
  log line answers it), the paths the fix does not cover, the root cause proper (there, one
  enum for two states that the code treated as one).

## Step 6 — Report

Short, per the working rules; the detail lives in `findings.md` and `--out`. The machine
block first, then the report — the verdict the last line.

```json
{"question": "...", "builds": ["..."],
 "shape": {"thread": "...", "stack": ["..."], "stage": "...", "object": "..."},
 "routes": [{"id": "R1", "builds": ["..."], "mechanism": "...", "proof": ["unit-asan-red-green",
             "lab-customer-binary", "lab-asan-service"], "fixed_by": "...", "status": "closed|open"}],
 "open": ["..."], "artifacts": {"findings": "...", "cores": ["..."], "scripts": ["..."]},
 "verdict": "..."}
```

Then the report:

```
## Crash investigation: <question> — <builds>
**Shape:** <the Step 2 paragraph>
### Routes
- **R1** (<builds>) — mechanism in three lines. Proof: … Fixed by: … Status: …
### Open
- …
### Coverage
<what was read (tracker comments: N, the change, the census), what was not; the positive controls run>
**Verdict:** <one line>
```

## Traps (each cost an hour or more, once)

- The tracker skimmed, not read: the team's fix was the change's title; re-derived for a night.
- The fix change not re-read during the investigation: its head moved; the answer existed for 6 h.
- A cumulative counter read as a rate (a 6-day total read as "428/s"; two dumps Δt).
- `restore`/cleanup hooked on EXIT runs after **every** round, not at the end: it deleted the
  lever's address, and the lever was dead from round 2 with "0 aborts".
- An ASan exit counted as clean: `status=1/FAILURE`, no `SIGABRT` line — the checker's
  pattern must include it; the report file is the truth, not the journal.
- `docker run -d` over non-interactive ssh hangs the call: start detached from a script on
  the box (`(setsid nohup script >/dev/null 2>&1 < /dev/null &)`); a `~` inside a quoted
  `-v` mounts nothing; an Exited container keeps its name (`docker rm -f` first).
- A wrong-binary disassembly: register roles and inlined branches differ between profiles.
- Two sessions on one lab tree: the other's edit is a no-op block in your script.
- The census and the config disagree: the config is what was intended, the counters what
  happens — the census wins.
