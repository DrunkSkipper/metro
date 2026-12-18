---
name: ui-a-picker-over-a-one-liner
description: Asked how to edit queued prompts, the user chose a picker in the terminal over a command-line form (2026-12-14) — for an edit/choose feature over live items, offer the picker built on the existing popup machinery, the command as its scriptable twin
metadata:
  type: feedback
---

For "edit queued prompt messages" the menu was: a one-line `/queue edit <n> <text>` (with a pre-filled prompt line), a picker, or the bare one-liner. The user chose **the picker** — "about twice the work" was in its description.

**Why:** at the terminal the user reads a list and moves a cursor; numbers typed against a list that shifts underneath are the weaker tool.

**How to apply:** when a feature edits or chooses among live items, offer the picker and expect it to be picked — built on the machinery that exists (`Popups`' one state, a `list_menu` float over the input block, keys bound under the popup's own condition with a swallow-all, a pty scenario), with the text input done on the prompt line rather than a second box. Keep the command form beside it for scripts and the chat. Close such a picker when its list empties and before a waiting ask (2026-12-14: one that stayed open swallowed keys invisibly).
