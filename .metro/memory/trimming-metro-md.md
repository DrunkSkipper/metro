---
name: trimming-metro-md
description: How a trim of METRO.md is done and what it can reach — measured 2026-12-12 (104k → 72k chars): the lost-rule audit by fresh readers, the tool list as the larger lever
metadata:
  type: project
---

A trim of `METRO.md` reaches the contracts' floor, not a number guessed before reading. On 2026-12-12
the stories, measurements and feature tours were 33k of 104k chars; about 70k of contracts stayed.

**Why:** the file grows by dated clauses and feature tours (46.5k → 104k chars in a week). The user's
rule is "state the rule, not the incident" — and a target quoted in a question (45k) turned out to be
below what the contracts allow.

**How to apply:**
- Measure first: `notes/scratch/instr_size.py` (by section and bullet), `story_coverage.py` (each
  dated day already has a README row?), `check_trim.py` (the prompt's parts as a session composes
  them). In `instructions.py` the `home` argument is metro's home (`~/.metro`), not the user's.
- After the rewrite, audit for lost rules with two fresh readers (`Agent`), half the old file each —
  the first pass dropped 25 rules in 104k chars — and `trim_audit.py` for the identifiers that left.
  Restore each lost rule as one clause; mechanism the code and its tests carry stays out.
- The larger lever is the tool list: `mcp.disabled` in `.metro/settings.json` (this checkout:
  codegraph, gitlab, wiki, youtrack — about 40k of about 44k tool tokens). `/context` shows the parts.
- Past the file's 75k line again: propose moving the per-subsystem contracts to a reference read on
  demand, and a `make check` guard on the size — ask first, both.
