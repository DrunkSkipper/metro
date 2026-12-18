---
name: coding-recommendations-for-changes
description: How to make changes in metro — measure first, event handshakes over wall-clock, inventories before refactors, public test entries, isolation and config/record hygiene
metadata:
  type: feedback
---

Recommendations for my own future changes in metro (the user asked for them on 2026-12-03, after the
architecture-review fixes). Read before the first edit of a change set.

1. Measure before moving a test, a mark or a threshold: `uv run python -m pytest <files> -n 0 --durations=10` first; a wall-clock bound that can flake under xdist load becomes an event handshake (`asyncio.Event` + `wait_for`), never a wider number.
2. Run tests as `uv run python -m pytest …` — `uv run pytest` has no script to spawn; `make fast` after each batch of edits, `make check` once before reporting.
3. Inventories before refactors: the sub-agents here are read-only — use them to list every call site and every test touching a name, then re-read the leads in the files before editing; a survey's line numbers never go into an edit unchecked. **An extraction is measured by data flow before it is begun** (2026-12-12: a sweep's touch matrix, grouping attributes by name, sent an extraction of the Telegram presence; closed over the data it was 22 shared attributes, 12 host calls and 51 reverse references — stopped at the first measurement, nothing moved). Count the seam: the outside methods that touch the state, and the host methods the members call.
4. Drive behaviour in tests through the public entries (`ScriptedRepl.run()`, `collect(loop, …)`, the `ReplDriver` in conftest); when a change moves a private the tests poke, port those tests in the same change — no mass rewrite of `test_repl.py`.
5. A new environment read goes into `tests/conftest.py::isolated_dirs` and the pty child's env (`tests/pty_harness.py` `child()`, `fixtures/_pty.py` until 2026-12-11) in the same change; a config location is an env var (`XDG_CONFIG_HOME`), never a hardcoded `~/.config`.
6. Session records are additive: a new record `type` is fine, an existing record's shape never changes — older transcripts must replay; the `session.dump` branch lands beside the record.
7. A config knob is wired end to end or not added: the parser, the consumer, a test, a `CHANGELOG.md` decisions row, the CLAUDE.md line; a table rejects unknown keys (the `[tools] read_roots` lesson: parsed for five days, enforced nowhere).
8. Changes near prompt_toolkit's private renderer (`app._redraw`, `renderer._last_screen`, `layout.container.children[i]`) need a pty scenario and stay under the `<3.1` pin.
9. A behaviour change carries its `CHANGELOG.md` decisions row and its CLAUDE.md line in the same change (the row lived in the README until 2026-12-18); one learning-log entry per work session (`notes/00-learning-log.md`: did / learned / broke / next).
10. A rule that guards against a failure (a detector, a threshold, a heuristic) is built on a recorded sample of that failure, never on a description of one — and it ships off until the sample exists. When the description is corrected, the rule is switched off in the same sitting, not left on the retracted premise (2026-12-06: the repetition guard).

**Why:** each point was learned the hard way in one session — a 40 ms margin in a concurrency test, `uv run pytest` failing to spawn, a dead `read_roots` knob, the user's real config one env var away from every test, 35 tests pinned to `Repl` privates.

**How to apply:** steps = inventory (sub-agents) → read the exact regions → one `Update` per file → `make fast` → tests through the public entries → `make check` → the two docs → the log entry. **Read this note before a sweep's fixes too** (2026-12-11: an architecture review's remedy for `ReplDriver` was "adopt it", and the adoption was one 165-line `replace_all` over `test_repl.py` — rule 4, done before the note was read; put back the same turn). A `replace_all` over a test file is a mass rewrite whatever its intent.
