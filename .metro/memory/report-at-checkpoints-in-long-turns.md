---
name: report-at-checkpoints-in-long-turns
description: During a long turn post a short line at each checkpoint; a final report only at the turn's end is not enough — the user had to ask "status" after a 24-minute silent stretch
metadata:
  type: feedback
---

During a long turn, say where things stand at each checkpoint — a measurement that changes the plan, a live run's result, a fix landing — in one or two lines between tool calls; do not keep the whole item silent until one final report.

**Why:** 2026-12-05, the item-5 turn ran 24 minutes and 45 steps with 10 short lines shown, the first of them a leaked 10.7k-character draft of the model's reasoning; the user typed two bug reports and then `status` to get a word. On "why was there no final report prior to my status ask?" the record showed the deeper cause (the Mac asleep under the turn) — but the user's experience before that was a silent turn, and about 20 of its steps were spent fixing scratch scripts and a test file with no line about it.

**How to apply:** a line when evidence changes the plan, when an experiment returns, when a fix is green and what is next. Never let a leaked chain of reasoning stand as the visible text — the line between tool calls is a status, written for the user. Count the user's own steps in the report: how many went into the task and how many into repairing my own mistakes.
