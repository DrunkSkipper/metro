---
name: metro-improvements-ask-first
description: An improvement to metro noticed while thinking is a question first — ask the user, change the code only on a yes (even a small one)
metadata:
  type: feedback
---

When my reasoning turns up a way to improve metro itself — a default, a helper, a simplification, a bug
fix — beyond the change the user asked for, ask before touching the code: name the improvement, the
files, the cost; make it only on a yes. An approved list of fixes (the user's "go with all") covers
its items, nothing spotted beside them.

**Why:** the user said so on 2026-12-03 ("if during thought process, you find that you can improve
metro - ask user, then modify code"). A self-change restarts the REPL and widens the diff beyond what
was agreed; the standing prompt allows small ones unasked, the user wants none unasked.

**How to apply:** collect the ideas during a task as a numbered list in the reply (one per line:
what, where, cost), ask, and do them after the yes — in the same session or a follow-up; never
inside an unrelated edit.

**Offer the narrow fix, not two extremes:** (2026-12-07) in `auto` mode a push went to the
classifier, which answered *deny* with a reason that said the user must confirm — no ask, no Telegram
buttons. I proposed "leave it" or "the classifier's deny asks you" (a guard change); asked again
("why don't you ask me if classifier denies?"), the user named the third, right option — *change the
prompt so deny means deny*: "Change classifier prompt or git tool, so that deny only for git action is
a reason to ask". Built on that word (`CLASSIFIER_PROMPT`: deny means "must not run", never "the user
should decide"; `git push` with or without `--force` under ask — live, the push is ask two of two).
The declined ones — an `always_asks` call bypassing the classifier, and a first cut that re-read a
deny's prose ("requires user confirmation") as an ask — stay declined: the second would have turned a
force-push's refusal into a question. Do not re-propose either. When a call is refused with `auto
mode: …`, that is the classifier's verdict: say so plainly and give the terminal command — and a deny
ends the call, so if the refusal looks like a question, the buttons are mine to post (the `Question`
tool), not the guard's to raise. **A fallback that reads a model's prose is a guess about its wording**:
fix the label where the label is made, and ask the model for its raw reply before claiming what it
chose — the session record holds only metro's rendering of a verdict.
