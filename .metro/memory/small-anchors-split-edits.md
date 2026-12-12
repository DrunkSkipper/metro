---
name: small-anchors-split-edits
description: A refused multi-line anchor is a signal to split the edit, not to retype the anchor — three refusals in a row came from one character no Read shows; anchor on one or two lines and let the body be new text; count indentation off the Read; a restart empties the read state
metadata:
  type: feedback
---

When an `Update` is refused with "old_string not found" and the tool's "closest line" quote *agrees* with the anchor's first lines, the mismatch is a character further down that neither the Read nor the retyping shows (a `…`, a `→`, a non-UTF-8 byte — `cut` refuses the line). Do not retype the anchor a second time.

**Why:** on 2026-12-05 the same 14-line anchor was refused three times in a row; each retyping reproduced the error, and the tool's own advice ("copy the exact text as Read shows it") could not be followed by memory — the file held bytes the terminal could not print. The time went to the anchor, not the change.

**How to apply:** make the anchor **one or two lines** — the first line of the block to replace and the last one — as two edits in one call (bottom-up: last first), with the lines between them carried in the `new_string` of the first edit as *new* text. An old block of N lines then costs two anchors of one line each, and every line is either verbatim from the Read (the anchors) or written fresh (the body). If even a one-line anchor is refused, `sed -n 'N,Mp' file | od -c | head` shows the bytes; never `cat -A` on macOS (it is `-v`, `-e`, `-t`).

**When the block must match whole** (2026-12-09, three refusals in one turn): find the differing line mechanically — `Write` the anchor as you sent it to `notes/scratch/anchor.txt`, then `diff <(sed -n 'A,Bp' file) notes/scratch/anchor.txt`. Each time it was a line retyped from memory: a docstring wrap I had joined, a comment's wording, a block one line longer than the Read's `limit`. And never rewrite the file by line range through a heredoc instead (did once that day: no tool diff, no read-before-write check) — a refused anchor is a reason to anchor smaller, never to leave the file tools.

**An anchor must start on text, never on newlines** (2026-12-08 and 12-09, the same slip twice): to append a table row I anchored on `"\n\n## Home …"` and both newlines were dropped — the new row landed glued to the previous one (`… | | 2026-12-09 | …`). Anchor on the heading line alone (`## Home (`~/.metro`)`) and carry the row and its blank line *before* it in the `new_string`; to add a paragraph after a list item, anchor on that item's last line and start the `new_string` with it.

**A continuation line's indentation is counted off the Read, never off the nesting one assumes** (2026-12-11, three refusals of one block in a turn): a method body inside a class sits at 8 spaces, its `try:` at 20 — each retyped anchor was four short, and the tool's "closest line" quote carried the true column the whole time. After the second miss of one anchor, stop retyping: take the single line that is certainly right as the anchor (`out["input"] = {"_raw": joined}`) and carry the rest as new text.

**A restart empties the file tools' read state** (2026-12-11): after the auto-restart a turn that changed the sources brings, the next turn's first `Update` of any file is refused with "has not been read in this session" — three edits of one batch went that way. A new turn after a self-change opens with the Reads of every file it will touch, the docs included.
