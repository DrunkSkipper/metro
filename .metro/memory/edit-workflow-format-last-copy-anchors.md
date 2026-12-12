---
name: edit-workflow-format-last-copy-anchors
description: The Read→Update race — format once after all edits, never between a read and its edit; copy old_string anchors verbatim from the read, never retype them
metadata:
  type: feedback
---

When editing metro's sources (or any tree with a formatter): run `make format` **once, after all
edits to a file** — never between a `Read` and the `Update` that depends on it. And copy every
`old_string` from the lines the `Read` returned; never retype an anchor from memory.

**Why:** `make format` between a read and its edit reflows the file, and the `Update` tool's
read-before-write check refuses (correctly) — five such refusals in one turn on 2026-12-03, each
costing a round trip; a retyped anchor drifted twice (a mangled `($(`, a wrong docstring wrap).
The user's call, after asking "is there something to improve here?": option 1 — the refusal names
the cause (now in `tools/files.py:_since_read`) — plus this process rule. The tool-side half
declined: auto-applying against text I have not seen.

**How to apply:** read → edit → edit → … → `make format` → `make check`. If a refusal says
"modified since it was read", re-read and copy the anchor verbatim; do not retry the same string.
An anchor must match blank lines and indentation exactly — count them in the read (2026-12-04: two
batches refused whole for one blank line and for 12 spaces where an `if` made 16). **A line over
~100 characters can wrap differently in the Read's display and in the copy** (2026-12-07: two refusals
on a six-line docstring whose line breaks had moved by one word, the file unchanged): keep each anchor
to lines under ~100 characters — two short lines top and bottom, the body carried as new text — never
a multi-line docstring or a long `assert`. Across files, the
one that *defines* a new symbol goes first and its importers last: `Update` is all-or-nothing per
file, not per batch, and the live REPL can restart into the tree between two files.
