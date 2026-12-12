---
name: a-sandbox-protects-the-host-from-its-own-tools
description: A sandbox for a model's commands must protect the host from the tools it invites in — the first proof's `uv run` in the container deleted the repo's `.venv` (host-bound interpreter); expose nothing of the project's own environment, give HOME its own path, prove by a suite test over the real argv, not a shell line
metadata:
  type: feedback
---

Building the Bash sandbox (2026-12-09), the proof script's own `uv run` inside the container **deleted the
repo's `.venv`** — it binds the host's (macOS) interpreter, which the container cannot see, so uv removed
it and made a Linux one. On the host `uv` noticed at the next call and rebuilt it; nothing was lost, but
that is exactly the accident a sandbox exists to prevent, pointing the *other way*: the container
damaging the host's project through a tool that is "just running a command".

**Why:** the threat model of a sandbox is not only "the model's command reaches the home directory"; it is
every tool in the image reorganising what is mounted — a package manager, a formatter, a build system.
Confinement of *writes* (read-only root, the repo mounted) is not confinement of *effects*.

**How to apply:**
- Never expose the project's own environment to the container: mount the sandbox's venv *over* `.venv`
  read-only; `HOME` inside is its own path (`/home/metro`), never the user's — `~/.ssh` and the rest are
  not so much as named. The docker socket is never the command's: since 2026-12-10 it is mounted only behind
  the gate (`docker/sandbox/relay.py`: root for one act, the command at the user's uid, reads only) — a raw
  socket would undo the sandbox.
- Prove a sandbox by **a test in the suite that runs the real argv** (`tests/test_sandbox.py`), not by a
  shell line from the host: the auto-mode classifier judges the *command typed* — it kept declining my
  proof scripts for naming secret paths and host writes, rightly, since it cannot see the sandbox behind
  the line. Also keep the whole suite off Docker with an inherited env switch (`METRO_NO_SANDBOX=1`,
  conftest autouse, lifted only in the sandbox's tests) — the pty scenarios broke 8 ways when the child's
  first Bash printed the fallback note into transcripts.
- Measure before designing: a census of real traffic (11,078 calls: seven binaries did 99 %, 1 % the
  network) sized the image; one throwaway container costs 0.15 s, so "sandbox by default" is affordable.
- **A false alarm read too fast**: "the write escaped to the host!" — the file was not on the host; it had
  landed on the tmpfs over `$HOME` and gone with the container. One `ls` settles it; take it before
  declaring a hole.
- **Stop patching a script by string-replacement**: four patches of one proof script drifted (a check regex
  `/venv` matching inside `/venvs` lied); the version written whole from what was true worked.
