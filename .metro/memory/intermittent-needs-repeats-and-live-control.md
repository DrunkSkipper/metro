---
name: intermittent-needs-repeats-and-live-control
description: A probe of something intermittent must count over repeats and say its limits, with the live traffic as the control — two single-shot probes of z.ai's cache were confidently wrong in opposite directions ("ignored" for ten days, then "no cache"); and a green test slow in one world and quick in another is a race to read, never padding to cut
metadata:
  type: feedback
---

Two `doctor` probes of z.ai's prompt cache were each sure and each wrong. The first (2026-11-29) sent
two one-shots a second apart, read 0 once, and warned "cache_control ignored" for ten days. Its
replacement (2026-12-09) waited 12 s, read 0 once, and said "serves no prompt cache". The truth: the
cache is automatic, the marker is irrelevant (hits and misses alike with and without it), and a small
prompt sent a handful of times hits at random — while the live session read **15 of 15** requests from
cache, 340k+ tokens each. The probe now sends one prompt five times and reports `1 of 5`, `0 of 5`… as
`info`, never a verdict.

**Why:** a single observation of an intermittent thing carries no information about the mechanism; a
probe that must return a verdict will invent one. And a synthetic probe is a worse witness than the
system's own traffic, which was there the whole time.

**How to apply:** before probing a behaviour, read the system's real records for it (here: the session's
`usage` per request — `cache_read_input_tokens` on every one). A probe of anything intermittent: repeat
N times, report the count with its limits, never `warn`/`fail` from a miss; make the control explicit
(live traffic beside the probe). When two probes disagree, run one fixed sequence and log every call
whole before theorising — `cache_probe2.py`'s hit/miss/hit/miss ended the guessing in one run. And
**a refused edit is not a re-run**: twice the old probe ran under a heading saying "the new probe, live";
read what the output *says* against what the edit *wrote* before believing a label.

**A green test's duration is the same kind of witness** (2026-12-11, the sweep over tests). One unit test took
30.04 s in the sandbox — alone, twice — where its twin took 0.31 s, and under a later `make fast` it took the
fast path; it passed every time. The gap was the mechanism: the Telegram inbox parks after an empty poll and a
typed turn's start did not wake it (up to a pulse, 30 s) — a product race, read by stamping the run
(`asyncio.Event.wait` patched to print the waiting task's name and the clock: park at 0.048 s, turn at 0.049 s,
heartbeat at 30.050 s). A test slow in one world and quick in another is a race to read, never padding to cut;
"it passed" says nothing about the path it took.
