---
name: multi-edit-bottom-up
description: Several edits to one file in a single Update call go bottom-up — the highest line number first — so no edit shifts the anchors of the ones after it
metadata:
  type: feedback
---

When one `Update` call carries several edits to the same file, order them by line number **descending**: the edit lowest in the file first, the one at the top last.

**Why:** the `edits` list is applied in order, and an edit that adds or removes lines moves everything below it. Applied top-down, the second edit's anchor lands on shifted text — it is refused ("old_string not found") or, worse, matches the wrong place. On 2026-12-05 a five-edit batch to `test_repl.py` was refused whole for this, and a batch to `transcript.py` failed twice in a row; the user named the rule after the third. Bottom-up, every anchor is above the edits still to come, so nothing moves under them.

**How to apply:** read the whole region once, sort the changes by their line, then write `edits` from the last change up. The same holds for a batch across call sites in one file — the import at the top goes last. When an anchor is refused, re-read that exact region: the refusal's "closest line" names where the text is, and a retyped 14-line anchor is more likely to carry a typo than a re-read one (copy the lines from the Read, never from memory).
