---
name: paraphrased-errors-find-the-real-row
description: An error the user reports in their own words is a paraphrase — get the literal message first (re-run the command, read the previous transcript's advice) before theorizing on the source
metadata:
  type: feedback
---

When the user reports an error in their own words ("got invalid session name"), do not grep the
source for those words and conclude "no such message exists": get the literal row — re-run the
command they describe (`metro sessions <id>`), and read the previous transcript's last answer for
what it told them to run.

**Why:** 2026-12-06, "resume session names are invalid": "invalid session" is in no source file;
the real row was `metro: no session matches 'ea475601'`, caused by the previous turn's own advice
(`metro --resume ea475601` — the id's random half, which only a prefix match refused). Three source
greps came first; one re-run would have named it.

**How to apply:** the report's noun → the read-only command that prints it → run it. "The previous
transcript" is the session before this one: `~/.metro/sessions/<second-newest>.jsonl`, its last
assistant text. A compact dump: `uv run python notes/tools/dump_session.py <id-prefix> [--width N]
[--grep RE] [--all]` (tracked).
