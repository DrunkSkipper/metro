---
name: long-context-burst-compact-first
description: A tool-call burst (1,134 calls in one response, 2026-12-10) came at a ~305k-token context after 45 tool-only responses; since that day the burst cap cuts at the (cap + 1)-th call's start and a `tool_burst` record keeps `distinct` and a sample
metadata:
  type: feedback
---

On 2026-12-10 glm-5.4 burst in session `20261209T174001-29bd1e6b`, turn 34 of a 21-hour session: 1,134 tool calls in one response, no text, after a `Read`. The context at that request was ~305k tokens (cache read 304,384); 45 of the turn's 50 responses were tool calls with no text, and the three long turns before it were 51, 117 and 45 such responses. The burst cap (`max_tool_calls` = 32) ended the turn — 8 minutes and ~65k output tokens later, because the count was then compared on the finished response (`loop.py`, `ToolBurst`).

**Why:** the transcript keeps a burst's count and nothing of its calls (`_keep_burst` keeps text only; there was none) — so "which calls" cannot be read afterwards, and the model itself has no memory of the response. Only the conditions are on record.

**How to apply:** in a long session (30+ turns, a context past ~250k, long stretches of tool-only steps) propose `/compact` before the next long stretch — it is the user's command, so say so at a checkpoint rather than working on. After a burst, read `turn_error` for the count and the turn's usage for the cost (`turn_end`'s output tokens against the sum of the turn's recorded responses'); for bursts before 2026-12-10 the calls are not recorded — do not guess their content. Since 2026-12-10 (the user's "Guard, then the gate") the cap cuts at the (cap + 1)-th call's start, the stream is closed there, and a `tool_burst` record keeps the count, `cut`, `distinct` (1 = the same call over and over) and a sample of five.
