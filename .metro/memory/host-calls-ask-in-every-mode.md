---
name: host-calls-ask-in-every-mode
description: a `host: true` Bash call asks the user in every mode, yolo included — batch the host-only facts into one call; and it is the parameter alone, never also a `!host ` prefix on the command text
metadata:
  type: feedback
---

A Bash call that leaves the sandbox (`host: true`) is an `always_asks` call: it asks in every permission mode, yolo included, as `Git`'s `fetch`/`pull`/`push` do. Make no more of them than the facts need.

**Why:** 2026-12-11, in yolo, four separate `host: true` calls in one stretch (each reading the real `~/.metro`, which the sandbox cannot see — its home is its own) asked four times; the user: "why are you asking me in yolo mode?". The session record showed `permission: yolo` on every sandboxed call and `asked` on exactly those.

**How to apply:** stay in the sandbox unless the fact lives on the host alone; when several do, collect them into one call; say in a line why a host call is needed. "Why are you asking" is answered from the record's `permission` fields (`notes/scratch/session_around.py`), never from a guess. And leave the sandbox by the parameter alone — `host: true` — never with a `!host ` prefix on the command text as well (2026-12-12, the `v0.2.1` cut: one call carried both; `tools/bash.py` strips the prefix and asks on either spelling, so it ran the same, but the call line read `!host zsh -c …` and the user asked why). `!host …` is the form typed at the prompt, not the model's.

**A look that precedes a host action is part of that action's call** (2026-12-18, yolo, two asks — the user: "you have asked me two times in yolo mode"): a look before a daemon rebuild (`docker inspect`, `docker logs`, a config grep, `lsof`) ran as one host call and the rebuild as the next. The sandbox's docker gate answers `inspect`, `logs`, `images` and `ps` unasked, and `~/.metro` is mounted read-only there — only `lsof` on the host's sockets needed the host, and it belonged inside the rebuild's own call, before and after the swap.
