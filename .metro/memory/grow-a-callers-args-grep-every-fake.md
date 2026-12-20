---
name: grow-a-callers-args-grep-every-fake
description: Before growing a callee's arguments, grep every fake of it across the whole test tree — the one in the file being edited is never the only one (H28, 2026-12-20: five fakes in three files, the first full run found three)
metadata:
  type: feedback
---

Before changing what a function passes to a callee that tests stub (`_play`, `play`, `spawn`, a
recorder), grep the whole of `tests/` for its fakes — by the fake's *shape* (`async def x(name: str)
-> None:`), not by the file being edited — and give each `**kw` in the same change.

**Why:** H28 (2026-12-20) grew `_play(name)` to `_play(name, notify, event, title, body)`. I fixed
the two fakes I had read (`conftest.silent_cues`, the pty child) and the narrow runs were green;
the first full `make check` failed three REPL tests whose own recorders (`cues`' `record`,
`slow_glass`) took one positional argument. METRO.md's rule ("a fake's signature is `**kw`") was
known and still missed them, because I searched where I was editing, not where the callee was
faked. A fake reached through a monkeypatch is invisible to the import graph.

**How to apply:** `rg -n "async def \w+\(name: str\) -> None:" tests/` (the callee's first
parameter's name) before the edit; the narrow test file green proves nothing about the others —
the full suite **once**, before the commit, is the check that catches it, and a failing run there
is read by name (`FAILED tests/…`), not re-run blind.
