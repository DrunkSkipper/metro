---
name: transcript-pairs-result-under-call
description: In the transcript window a tool result is rendered directly below its own call (position is the pairing) — never a labelled `⎿ Bash:`, never all calls then all results; a result orphaned by a slice still renders alone
metadata:
  type: feedback
---

The conversation window and the Ctrl-O viewer render a step as **each call with its own result directly beneath it**: `● Update` / `⎿ … + diff box` / `● Bash` / `⎿ …`. Never "all the calls, then all the results", and never a result labelled with its call's name.

**Why:** the user, 2026-12-05 — "on the latest update & bash call, diff is pinned to bash call, not update": with calls together and results together, a four-row diff box under `● Bash` read as the Bash call's. A first fix named each `⎿` (`⎿ Update: …`); the user's answer was the real rule: "It should not be a named ⎿, instead, the result should be rendered directly below its tool." The printed REPL's reason for interleaving-avoidance (a `●` recoloured in place under `patch_stdout`) does not apply to the window, whose rows are redrawn whole.

**How to apply:** the window renders one message at a time (`render_transcript_lines([m])`), and a result lives in the message *after* its call — so the result blocks are passed in whole-list (`tool_results(messages)`, as `tool_outcomes` and `tool_paths` are), drawn under the call, and the results message draws only the ones whose call is not in the list (a slice's orphans). A viewer cache entry whose call is not answered yet is shown as running and not cached, so it is re-rendered when its result lands.
