---
name: degenerate-guard-text-runaway
description: Two recorded degenerate turns, one per channel — 2026-12-07 a 240k-char runaway in the answer TEXT; 2026-12-05 a 4,648-call burst in TOOL CALLS — measured, then BUILT on 2026-12-08 (the guard on by default with the vocabulary rule; a cut step one stand-in pair on the wire; `max_tool_calls`); the false positives over the record
metadata:
  type: project
---

On 2026-12-07 metro's model looped in the **answer text**: session `62f66774`, turn 4's last message —
one text block of 240,019 chars (18,720 lines, 538 distinct), cut by `max_tokens` (64,000 output tokens,
11 min 40 s after the last tool result). The first 60,177 chars are sound design reasoning; the rest is a
rotating cycle drawing on about a dozen short lines (41 words a cycle: `Go.` x2,352, `Final.` x2,246,
`End.` x1,675, `Enough` x837; 2,360 `。` from char 104,684 on). It begins at the pivot from planning a
write to doing it — "Let me write it." → "Now go." → `Go.` — and every later line announces the write.

Measured (`notes/tools/loop_analysis.py` … `loop_analysis5.py`, tracked, re-runnable over `~/.metro/sessions`):
1. `repeating_unit` as written does not end it: no three identical lines in a row, and a 41-word cycle
   against the 12-word phrase cap — all 240,019 chars pass.
2. Over the newest 5 sessions' other blocks the guard's test fires 0 times in 679 text blocks and 7
   times in 216 thoughts — all seven in `ea475601` (2026-12-06), on quoted fixtures: `"I must stop\nI
   must stop…"`, `[INFO] heartbeat x5`, the `had had had` sentence. That is the session that wrote the
   guard's tests.
3. A line-vocabulary rule separates this sample: the fewest distinct lines among any 200 consecutive
   non-blank lines — the runaway 14; the eleven recorded blocks with that many lines, 106-153. At 40
   lines the margin is thin (11 against 15). "The last 200 lines draw on under 40 distinct lines" fires
   22,101 chars into the loop (about 4 minutes in), leaving about 42,000 of the 64,000 tokens unwritten.
   One sample, eleven controls: a candidate, not a proof.
4. The cost persists: `prune.py` trims old thinking and old big tool results, never assistant text
   (`prune.py:81-85`), so the block rides in full on every request of that session until a compaction.

**Why:** a repetition failure the guard cannot see, in the channel the user reads. It invented no fact —
each line was true or a promise — so it is not a hallucination; it is the prompt's "past a few dozen
lines of tracing, run the experiment" rule broken at the pivot to writing.

**How to apply:** built on these samples on 2026-12-08, on the user's "go with all": the guard is **on by default**
(`degenerate_guard`: off | text | both — the user chose both channels), `thin_vocabulary` beside
`repeating_unit` over the text alone (the sample's channel); a cut step is one stand-in pair on the wire
(`prune._collapse_cut_steps`); `max_tool_calls` (32) ends a burst as degenerate, none run. Measured over the
whole record first (`notes/scratch/vocab_fp.py`'s recipe is in `measurement-recipes`): the vocabulary rule
fires on the runaway alone, the phrase rules on one real text loop and seven thoughts of the session that
quoted fixtures. A new sample (a loop neither rule sees) is measured the same way before a rule is added.

**The second sample, in tool calls** (read from the record 2026-12-08): session `6676dbe3`, turn 8, step
204 (2026-12-05) — one response of 4,648 tool calls (mostly `Bash`, 68 with garbled names), 988 chars of
text, stop `max_tokens`, 64,000 output tokens. The next step was sane (1 call, 15 tokens), so the loop's
breaker (`two consecutive responses hit max_tokens`, `loop.py:589`) never fired: it counts responses, not
calls. The cost is the transcript: metro answered every call with `tool input truncated at max_tokens`, the
context went 230k → 359k at the next step, nothing compacted (700k by turn 24), and the session's next 815
steps each carried the ~128k tokens — about 100M tokens of context for one response. `prune.py` never
touches a cut step's calls (results under 500 chars stay whole, tool_use blocks always do).

**Built (2026-12-08):** a cut step collapses on the wire to one stand-in pair (the transcript keeps
everything, drawn as one row); a response with more calls than `max_tool_calls` (32; the record's largest
legitimate response holds 12) ends the turn as degenerate, its text kept, none run (`ToolBurst`). Measured
with `notes/scratch/burst.py` and `runaways.py` (scratch is swept; the recipe is in `measurement-recipes`).
