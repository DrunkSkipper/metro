---
name: claude-md-is-a-snapshot-not-a-mirror
description: Never `cp METRO.md CLAUDE.md` after editing METRO.md — CLAUDE.md is a deliberately refreshed snapshot for Claude Code, not a mirror
metadata:
  type: feedback
---

Do not copy `METRO.md` over `CLAUDE.md` after editing METRO.md (in the metro repo).

**Why:** METRO.md's "a frozen copy for Claude Code" reads like "keep equal", but the repo's history shows
it is a snapshot refreshed deliberately — in the committed tree it lagged METRO.md by five commits and
~70 lines. metro never reads CLAUDE.md when METRO.md exists; only Claude Code does. A copy done by
memory is the worst of both worlds: sometimes in sync, sometimes stale, and it adds noise to every
diff. The user chose "nothing" over a make target or a `make check` guard (2026-12-05).

**How to apply:** edit METRO.md only. If Claude Code needs the current text, the user copies it (or asks
for it). Say so if a METRO.md edit is large enough that the snapshot is now badly stale — don't act on it.
