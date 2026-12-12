---
name: tmp-writes-always-allowed
description: Throwaway scripts go in the repo's notes/scratch/ (gitignored), never /tmp — the auto-mode classifier can read them there; Write the file, run it plainly, no heredocs or sed -i; rm/mv inside it never ask (2026-12-08)
metadata:
  type: feedback
---

Throwaway scripts and outputs go under `notes/scratch/` in the repository (gitignored), not in `/tmp` — the user said so on 2026-12-03 ("stop writing scripts in /tmp directory, so auto classifier can inspect them"), superseding the earlier "/tmp always allowed".

**Why:** metro's auto-mode classifier may only read inside the working directory; a `/tmp/x.py` is a black box to it, so running one gets declined ("Script path outside working directory (/tmp); effect not visible, should ask") or approved blind. A script in the repo is inspectable: the classifier sees what it runs. `notes/` is metro's own source (`config.OWN_SOURCE`), so the file tools never ask there either.

**How to apply:** `Write` the script to `notes/scratch/<name>.py` and run it with a plain `uv run python notes/scratch/<name>.py` — no heredoc, no redirect, no `sed -i`, no `python3 - <<EOF`/`-c` patching of files (those slipped three times on 2026-12-03; they are exactly what the classifier cannot see). Edit scratch files with `Update`. Scripts under `notes/scratch/` are never committed (the dir is in `.gitignore`); `ruff` does not lint it. The keeper scripts (`notes/turn-stats.py`) live one level up and are kept.

**Deleting is unasked since 2026-12-08** (`scratch_paths`, `permissions.scratch_write_targets`; the user: "add explicit permission to modify notes/scratch w/o user permission" — after auto mode had refused the `rm` of a scratch script as *destructive* in three sessions running, and the user cleared the directory by hand): `rm`, `rm -rf`, a glob, a `mv` — anything whose every path resolves inside `notes/scratch/` runs without a question, in auto mode too. So a task ends with its scratch files removed, not reported as left behind. Still asks: a path outside it, `..`, a symlink, a redirect (`> notes/scratch/out.txt`), a `cp` or `touch`.
