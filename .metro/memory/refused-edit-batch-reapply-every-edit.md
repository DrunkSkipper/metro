---
name: refused-edit-batch-reapply-every-edit
description: After any refused multi-edit Update and its retry, read the file's diff before the first check — a hand-retyped batch dropped a wiring edit once and only an end-to-end test saw it (a no-op pair no longer refuses: skipped and named since 2026-12-09; a missed anchor still refuses the whole call)
metadata:
  type: feedback
---

A multi-edit `Update` refused whole (a missed anchor — "all anchors located first so one miss writes
nothing") is re-sent by hand, and the retyped list is not the original list. On 2026-12-09 such a retry
left `Runtime.connect_mcp`'s body untouched while adding the method it was meant to call, so a normal
session never registered the MCP resource tools (only `/mcp reload` did). The unit tests passed — they
called the new method directly; the end-to-end test found it once it was made hang-proof.

**Why:** a refused batch's edits are retyped from the conversation, not from a list; one that was a pure
replacement (old body → new call) came back as an insertion of the new method alone.

**How to apply:** after any refused multi-edit and its retry, before the first check, read the diff of each
file of that batch (`git diff -- <file>`) or check the edit tool's own summary — it lists a hunk per edit,
so a missing hunk is a missing edit. Prefer a test through the public entry (`connect_mcp`, not
`_register_mcp`): it is what catches a dropped wiring edit. The no-op pair (`old_string == new_string`)
no longer refuses a batch: `Update` skips it and names it since 2026-12-09, on the user's word — still
never paste a pair that changes nothing. And a test that starts an MCP manager closes it in a **fixture's
 teardown** (as `test_telegram_ui`'s `_stop_every_harness`), or at least in `try/finally: aclose()` — run
 2026-12-11: unclosed, pytest-asyncio's `_cancel_all_tasks` waits forever on the SDK's stdio `stdout_reader`
 and the server stays alive, so a failed assert shows as a hang with no output. Five bare closes remained in
 `test_mcp.py` after that day's sweep (`notes/reviews/tests-architecture-2026-12-11.md`, A2).
