---
name: splitting-commits-by-content
description: Splitting uncommitted work into per-change commits in metro — stage by content (never a hand-filtered zero-context patch), and verify the index's tree with PYTHONPATH or it imports the working tree's metro; only on an explicit ask — "commit, push" is one commit
metadata:
  type: feedback
---

To split one working tree into per-change commits: the index version of a shared file is the
working file with the later hunks reverted, each located by its own `git diff -U0 HEAD` position
(assert the new lines are where the diff says they are). Verify a staged tree by exporting it
(`git archive $(git write-tree)`) and running the suite there with `PYTHONPATH=<tree>/src`, after
printing `metro.__file__` — the venv's `metro` is an editable install pointing at the real tree.

**Why:** 2026-12-06, five commits out of one tree. `git apply --cached --recount` on a
hand-filtered `-U0` patch misplaced a hunk (15 lines off — a test without its first line, a red
commit in the making), and an exported tree run without `PYTHONPATH` said "601 passed" about the
*working tree's* sources; the first honest run failed on an import that proved it.

**How to apply:** whole files with `git update-index --add`, shared ones by content; each commit's
tree exported, linted and tested before `Git commit`; docs that carry several entries as their own
commit last ("Docs: …", the repo's habit). The tools, tracked under `notes/tools/` (they were
scratch until 2026-12-07): `revert_hunks.py`, `stage.py`, `verify_index.sh` (which still writes its
export tree and logs to `notes/scratch/`).

**Only when the user asks for a split** (2026-12-07): "commit, push" means one commit of the tree.
A 1,750-line tree was split in four on my own reading of this note — about fifteen steps, each
staged tree exported and tested — and the user asked "this was a single commit, push, why so many
steps?". Offer a split in a line if the tree holds unrelated changes; never infer it from the
convention or the size. The one thing the extra verification did catch that day: a method block built
with `textwrap.dedent` lost its four spaces and ended the class silently (the exported tree's import
said so) — a constructed blob is checked by importing it, not by reading it.
