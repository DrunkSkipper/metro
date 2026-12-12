---
name: choices-are-a-menu-one-per-step
description: When work meets a fork — several choices where the user's preference decides — ask through an interactive menu, one choice per step; never a block of questions answered at once
metadata:
  type: feedback
---

When work meets a fork — several options where the user's preference decides — bring it as an
interactive menu and choose one per step: one question, its options (a default marked), the next
question only after that answer. Not a list of questions answered together in one reply.

**Why:** the user, 2026-12-06, while `/model` was being designed around three open choices: "if
there are multiple choices along the way to be made - go with interactive menu to choose one each
step - like claude does" — Claude Code's `AskUserQuestion`. They read and answer point by point
(`plans-as-lists-one-point-per-line`); a menu per step is that, one decision at a time.

**How to apply:** the tool is `Question` (`tools/question.py`) — call it at every such fork; it is
built everywhere (2026-12-07): a menu over the input block in the terminal REPL, an inline keyboard
with `⌨ Type something` in a Telegram chat (in `metro telegram`, and in the REPL with both menus at
once), a stdin menu in a one-shot. The reply's numbered menu is retired — a question in prose is not
a menu. A sub-agent cannot ask: it hands the fork back as a finding, and the caller asks. What is
mine to decide — an implementation detail with one sensible answer — is stated, not asked. The
design's choices: `question-tool-plan`.
