---
name: bash-calls-start-in-cwd
description: Don't prefix every shell call with `cd <repo root>` — each bash call already starts in the working directory
metadata:
  type: feedback
---

Shell calls already start in the working directory (the repo root); no `cd /path/to/repo &&` prefix is needed unless a command must run somewhere else.

**Why:** the user asked "why do you call cd to metro dir every time, you are working from its repo root" (2026-12-01). The bash tool's "each call is independent (no persistent cwd)" means a `cd` does not carry over to the next call — not that the default directory is lost. The prefix was noise on every call.

**How to apply:** run `uv run …`, `git …`, `make …` bare from the working directory; use `cd x && …` only for another directory (a temp dir, a subproject), and never `cd` back — the next call starts over anyway.
