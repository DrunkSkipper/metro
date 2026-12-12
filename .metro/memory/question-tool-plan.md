---
name: question-tool-plan
description: Phase 2 item 3 "a fork in the work is a menu" — the Question tool — is BUILT (all seven stages, 2026-12-07) and live-checked from the phone; the agreed design choices the code does not spell out, and what was still uncommitted
metadata:
  type: project
---

**Phase 2, item 3 — the `Question` tool: built on 2026-12-07, all seven stages, and checked live
from the phone both ways (a tap on the keyboard, a typed reply to `Type something`).** The contract
is METRO.md's (`tools/question.py`, `Repl._ask_question`, `TelegramFrontend._question`, the
README's log row); the stage-by-stage plan is history.

The design choices, as agreed with the user (the "why" where the code shows only the "what"):
- Who may ask: the model, at a fork the user's taste decides — never a sub-agent (not offered the
  tool; a fork it meets is a finding it hands back to the caller, `SUBAGENT_PROMPT`).
- Unbounded wait, no timeout (the user's pick, over a bounded one with a stated default): the menu
  holds until answered, skipped, or the turn is cancelled. An optional `[tools] question_timeout`
  was left open and not built.
- One question at a time, before anything else of the step runs: a step's siblings may depend on
  the answer.
- The answer's three shapes: a label or the typed text (a result); `None` = the user dismissed it
  (an error: the model decides and says so); `""` = nobody could be asked (the default, else an
  error). Who can be asked where: the terminal REPL, a Telegram chat (both menus at once in the
  REPL, first answer wins), a one-shot's stdin; a pipe — nobody.
- No cap on options; "Type something" after every list (the user's two requirements).

State: all seven stages with the kept-rows fix are committed and pushed — `99cceed` (stages 1-5)
and `cfac8c6` (stages 6-7), one commit each, by the user's word. Nothing of the feature is open.
