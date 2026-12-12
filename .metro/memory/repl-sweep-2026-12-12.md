---
name: repl-sweep-2026-12-12
description: The REPL's architecture sweep (2026-12-12) and what became of it — fixed: _bind_runtime, the notice watcher, the stopped tasks' rows, the chat's session_start, TurnFacts (one reader of a run's closing facts), RestartCarry (metro/restart.py); NOT done: the Telegram presence does not extract (measured: 22 shared attributes, 12 host calls, 51 reverse references) — never by name, always by data flow; a fire-and-forget task's exception blanks a prompt_toolkit screen
metadata:
  type: project
---

The report: `notes/reviews/repl-architecture-2026-12-12.md` (findings R1–R7, an "Outcome" section).

**State:** R1–R4, R6, R7 fixed; R5's `RestartCarry` done (`metro/restart.py`); R5's extraction of the Telegram presence
**measured and refused** (the user's choice, 2026-12-12: stop and record). Open and narrow: an explicit seam for the
presence (the 12 host calls and 17 shared attributes as a documented contract, about an hour, no test changes); a pty
scenario for a `/clear` stopping a task.

**Why the presence stays:** the sweep's touch matrix (`notes/scratch/concerns.py`) grouped attributes *by name pattern*
and said "the Telegram presence first: 17 attributes, 18 outsiders, 11 reading one handle". Following the data
(`notes/scratch/tg_presence.py`): all 22 attributes its 24 methods touch are shared with the class; the methods call
12 host methods (`_invalidate`, `_running`, `_say_now`, `_echo`, `_set_model`…); and 23 host methods reach into 17 of
their attributes from 51 places (`run`, `_turn`, `_ask`, `_ask_question`, `_footer`, `_spawn_turn`, `_restart`,
`_cmd_model`, `_compact`…). A separate object would relocate 373 lines with every dependency intact, as
back-references, and rewrite the ~165 phone-turn tests in `test_repl.py` (forbidden: coding recommendations, rule 4).

**How to apply:**
- Before any extraction, close over the data: the state a group reads or writes, the methods it calls, and — the
  direction the matrix missed — the outside methods that touch its state. Count the seam. The restart carry's was
  about zero and it left in an hour; the presence's was 63 edges and it stayed.
- `RestartCarry`: a new carried value is one field, one line in `to_env`, one in `from_env` — never a new
  `RESTART_*_ENV` written in `_restart` and read in `__init__`. The names are re-exported from `metro.repl` with
  `from metro.restart import N as N` (a plain import with `# noqa: F401` gets them removed by ruff's fixer, and
  `test_repl.py` reads `repl_mod.RESTART_*` in about twenty places).
- `TurnFacts` is how a front-end learns how a run ended: `facts.see(ev)` on every event, then `.failure`,
  `.exit_code`, `.cue`. A new front-end loop does not re-derive them.
- A fire-and-forget task's exception is not silent under prompt_toolkit: its handler blanks the screen ("Unhandled
  exception in event loop … Press ENTER to continue…"). A defect in the terminal's loop is proven in a pty, and a
  regression test is trusted once seen red on the old tree (`git archive HEAD | tar -x -C /dev/shm/<dir>` with the new
  tests copied in — in one Bash call: each call has its own `/dev/shm`).
