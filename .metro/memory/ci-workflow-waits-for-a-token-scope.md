---
name: ci-workflow-waits-for-a-token-scope
description: The token that pushes this repo has no `workflow` scope — GitHub refuses a commit carrying `.github/workflows/*`; the written CI workflow waits untracked in the working tree, so never stage it by `git add -A` until the token changes
metadata:
  type: project
---

`.github/workflows/check.yml` (`make check` on ubuntu and macos, written 2026-12-12) is **untracked on disk**: the push that carried it was refused — "refusing to allow a Personal Access Token to create or update workflow … without `workflow` scope" — and the user chose to push without it.

**Why:** the credential is the user's and its scopes are theirs to change; the remote reads them at the push, so a commit can hold what a push cannot carry.

**How to apply:** while the file sits there, stage by explicit paths — the commit ritual's "stage everything" (`git add -A`) picks it up and the push is refused again. The day the token has the scope (a classic token: `workflow`; a fine-grained one: Workflows, read and write), the file is committed as it is and its first run is that push. A refused push is reported with the remote's words and a menu (`Question`), never worked around with another credential or another remote URL.
