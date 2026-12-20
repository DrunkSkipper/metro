---
name: pty-scenario-planting-and-patching
description: A pty scenario's setup goes through the shapes the loop itself writes and patches the name the callee resolves — a hand-built record and a caller-side patch both failed silently (H12, 2026-12-20)
metadata:
  type: project
---

A pty scenario's fixture (`tests/pty_harness.py`'s `child()`, its `mode` branch) must plant state
**the way the product writes it**, and patch **the name the callee resolves**.

**Why:** H12's session picker (2026-12-20) cost four 75-second runs on two silent faults:
- A hand-built `message` record (`store.append("message", id=…, role=…, content=…)`) carries only the
  record's ISO `ts`, and `Message.from_dict` does `float(d.get("ts"))` — a real loop record has the
  message's own float `ts` from `Message.to_dict()` overriding it. The resume died with
  `could not convert string to float` inside a task, and the box closed in silence.
- `repl_mod.build_runtime` was patched, but `resume_runtime` calls `app.build_runtime` (its own
  module's global) and passes `provider=None` **explicitly** — so the patch was never seen and a
  `setdefault` never fired. The provider key was wanted next.

**How to apply:** plant a session with `store.append("message", **Message(role=…, content=[…]).to_dict())`;
patch `metro.app.build_runtime` and replace `provider` when it is `None`, not with `setdefault`. And
when a scenario hangs with the screen unchanged: make the task's fault visible first (the product
side gained "a fault in the picked resume is said on screen" from this) — a swallowed exception in
`self._tasks` shows as a box that closed and nothing else. The pty's stderr **is** the screen: a
`print(..., file=sys.stderr)` in the child appears in the dump.
