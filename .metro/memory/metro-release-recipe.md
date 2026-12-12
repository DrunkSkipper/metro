---
name: metro-release-recipe
description: How a metro release is cut — the three version places, what runs on the host and not in the sandbox, what the tests read
metadata:
  type: reference
---

A metro release (first done by the agent 2026-12-11, `v0.2.0`): the version lives in three places — `src/metro/__init__.py`'s `__version__`, `pyproject.toml`'s `version`, and `uv.lock`'s one `version =` line under `name = "metro"`. The tests read `metro.__version__` (since `v0.2.0`), so they need no edit. `notes/tools/verify_index.sh` (the staged tree exported and tested on its own sources) and the annotated tag (`git tag -a vX.Y.Z -F <msg file>`) run on the host: the sandbox image has no zsh, cannot re-lock (`uv lock --offline` lacks packages — edit the lock's one line by hand), and the signing config that signed `v0.1.0` is in the user's global git config, invisible in the sandbox. Commit identity is repo-local, so `git commit` and `--amend` work in the sandbox. The `Git` tool's `push` takes a tag name as its `branch`.

**Why:** the first cut of `v0.2.0` broke four pty scenarios (the fixture under `tests/fixtures/` still waited for `metro 0.1.0`; the grep covered `tests/*.py` alone) and left the lock at 0.1.0; the commit message said "two weeks since v0.1.0" for a tag three days old, and was amended before the push.

**How to apply:** bump the three places; `rg '0\.X\.Y' src tests pyproject.toml uv.lock` (fixtures included) must show nothing of the old version; `make check`; stage all; `verify_index.sh` on the host; commit; tag on the host; push the branch, then the tag. Read `git show -s --format=%cs <last tag>` before writing "since", and name in the tag only what the decisions log dates after it.

**The exported-tree check tests the working tree unless it asserts the import** (2026-12-12, `v0.3.0`): metro is installed in the venv as an *editable* package pointing at the checkout's `src`, and that entry wins over `PYTHONPATH=<exported>/src` under `python -m pytest` — the run printed `metro imported from /Users/…/metro/src/metro/session.py`, the working tree's. Safe that day only because the tree was identical to `HEAD` (committed and clean). The check is only a check when it stops: `python -c "import metro.session as s, sys; sys.exit(0 if s.__file__.startswith(EXPORT) else 1)"` before the tests, and run it before the commit (the recipe's order), so a staged tree is what is tested.
