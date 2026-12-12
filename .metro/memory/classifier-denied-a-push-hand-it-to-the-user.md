---
name: classifier-denied-a-push-hand-it-to-the-user
description: The `Git` tool's `fetch`/`pull`/`push` are never the classifier's (always a question, 2026-12-08/10) and its local changes run unasked (2026-12-10); a classifier deny of anything else the user explicitly asked for is handed to the user, never worked around
metadata:
  type: feedback
---

Since 2026-12-08 a `Git` `push` is **never classified**: `PermissionPolicy.decide_async` sends the static rule's question to the user as it is — never denied, never allowed, no classifier reason on it (the user: "go with git push never denied, but asks", after the classifier had denied a push they had just asked for). A force-push (`force_with_lease`) is the same question. Live, the real classifier attached: both `Ask`, no request made. Since 2026-12-10 `fetch` and `pull` ask the same way, and the tool's local changes — `add`, `commit`, `checkout`, `stash`, a branch made — **run unasked** (the user: "Only git actions that can affect branch or upstream should be asked. Worktree can be changed w/o ask"): `Git.is_local_call`, `Allow("local")`; never a sub-agent's, denied in read-only and plan modes.

**Why:** `always_asks` means "the user's call, every time" — and to send that question on to the classifier was to let a deny end what the rule had asked. The 12-07 rule still stands for everything else: a deny is a deny, whatever its reason says.

**How to apply:** for a commit-and-push request — stage, `zsh notes/tools/verify_index.sh`, commit in the repo's message style (the changes with their evidence, "The index was checked as a tree of its own before this commit: N green"), `git tag -a` locally, then `Git push`: it comes to the user as a y/n question (in Telegram as the Allow / Deny keyboard). If any *other* thing the user explicitly asked for is denied by the classifier, do not retry it and do not route around it (not by shell, not by switching the mode): prepare everything that needs no push, then `Question` — "I'll push it myself" (`! git push …`), "Switch to ask mode" (the user presses Shift+Tab), "Leave it local". When a `!` push's output arrives, verify with `git ls-remote origin refs/heads/main refs/tags/<tag>`.

**Git only through the `Git` tool, never a `git` command in `Bash` — and `!host git …` least of all** (the user, 2026-12-09:
"This is not a git tool, but a git command", after `!host git add -A && git commit`). The tool's `fetch`/`pull`/`push` *ask*, always; its local changes run unasked — so there is no question left
to route around, and a raw `git` in a shell command is simply the wrong tool: it reaches the classifier at
most, and a `!host` one is a question to the user every time (since 2026-12-09, `Bash.always_asks`),
where the tool's `commit` would have run. `Git checkout` is `git switch`: a branch, never a pathspec.
The same for `git mv`/`rm` of tracked files: the shell tool is for what the `Git` tool has no operation for
(`ls-remote`, `worktree` plumbing), read-only by preference. A declined `!host git …` is the rule working:
leave the change in the working tree, say so, and redo it through the tool.
