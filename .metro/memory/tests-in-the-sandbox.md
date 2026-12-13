---
name: tests-in-the-sandbox
description: metro's suite runs in the Bash sandbox since 2026-12-10 (`make check` there, no `!host` and no question: ~50 s, 927 tests on 2026-12-12; `make fast` 13 s); only the Docker tests need the host; a test that passes on one side and fails on the other is a world leak — the rule belongs in conftest; a round leaves 18 MB in pytest's tmp on a 64 MB /dev/shm
metadata:
  type: project
---

Since 2026-12-10 `make fast` / `make check` run in the sandbox like any other command — no `!host`, no question (792 green in 41 s there; the host's own run ~27 s). The plan's env carries `UV_NO_SYNC=1` and `PYTHONPATH=<repo>/src`; `tests/conftest.py` keeps the suite's world off the machine: pytest's tmp on `/dev/shm` where the system tmp is the policy's scratch ground, files for the default cues, a key that opens no door, `config.SHELL` (zsh on a Mac, bash on the image).

**Why:** the user's "fix 1" (2026-12-10) — until then every check was a `!host` tap, because the suite leaned on the Mac: `/tmp` as scratch ground, `/bin/zsh`, `/System/Library/Sounds`, the developer's own `~/.zai_key`.

**How to apply:** iterate with `make fast` and run `make check` once before done, both sandboxed. Only `tests/test_sandbox.py` needs the host (the Docker tests, skipped elsewhere): `!host uv run pytest tests/test_sandbox.py -m slow` after a change to `sandbox.py`'s plan or the image. A test green on the host and red in the sandbox (or the reverse) is a world leak: add the rule to `conftest`, never a `!host` around the check.

**pytest's tmp there is small** (2026-12-12): `/dev/shm` is 64 MB in the container (fresh for each Bash call), one round of the suite leaves 18 MB in `pytest-of-<user>/pytest-N`, and pytest keeps three rounds — so six sessions inside one call filled it (360 red with "No space left on device", while a single run was green). A probe that repeats the suite in one call gives each round its own `--basetemp` and removes it after (`notes/scratch/sweep_probes.sh`); the fill-up shows as failures in unrelated tests, never as a message about tmp.

**A path's length differs between the worlds too** (2026-12-12): pytest's tmp is under `/dev/shm` in the sandbox (the system tmp there: 16 characters) and `/private/var/folders/…/pytest-of-<user>/…` on the Mac (152), so `test_sandbox_venv.py` was green here and red there — `sandbox.rehome` writes the `sh` trampoline past a shebang's 127. A test that depends on a path's length asserts against the function of the length, or takes the system tmp's own directory (`tempfile.TemporaryDirectory()`) for its short case; and a change that touches paths, interpreters or venvs is checked on the host once before it is called done — the sandbox cannot see this difference.
