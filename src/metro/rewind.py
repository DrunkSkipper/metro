"""`/rewind`: a turn's edits put back, from a snapshot that leaves no trace.

At each `turn_start` in a git tree, and at each turn's end, a snapshot: a tree hash made through a temporary index
(`GIT_INDEX_FILE=<a file under .git/> git add -A && git write-tree`) — nothing staged, `git status` the same before and
after, ignored files left out and said once. `/rewind` restores the start tree through a temporary index (the user's
index and HEAD untouched) and **refuses while a path it would touch has changed since the turn ended** (the user's
choice, 2026-12-12).

Every question is asked of two trees (`git diff --name-only A B`), never of a tree against the worktree: `git diff
<T>` compares the tree to the *index*, where an untracked file reads as deleted — so a file the turn created counted
as "changed since" on the first cut of this rule. "Now" is a third snapshot; what the turn touched is `start → end`,
what changed since is `end → now`, and the rewind is refused while the two overlap.

Outside a git tree nothing is snapshotted, said once. A snapshot costs a `git add -A` over the worktree: tens of
milliseconds on this repository, off-thread (`asyncio.to_thread`).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

SAID_NO_GIT = "rewind: not a git tree — a turn's edits cannot be put back here (/rewind)"
SAID_IGNORED = "rewind: snapshots keep what git tracks and what it would add; ignored files are not put back"
# metro's own files under the tree are never "the turn's edits": a task's log, the scratch ground, and — when a
# session's home is inside the tree (a test's, a `METRO_DIR` of one's own) — its transcripts and settings, which
# grow while the turn runs and would make every rewind refuse (2026-12-12, found by a test: `metro/sessions/…`).
# The suite's isolated home is `<tmp>/metro`; `~/.metro` is outside any tree and needs nothing here.
OWN_PATHS = (".metro/tasks", ".metro/scratch", "metro")
PATCH_MAX = 400_000  # a diff over the wire to the chat as one file: Telegram takes 50 MB, this is plenty and bounded
SHOW_MAX = 30_000  # what `/diff` shows in the terminal: beyond it the patch is kept whole and its path said


def own_excludes(root: Path) -> list[str]:
    """The pathspecs that leave metro's own files out of a snapshot: each of `OWN_PATHS`, relative to the
    repository's top directory (git reads a pathspec from the repository's root)."""
    return [f":(exclude){name}" for name in OWN_PATHS] + [f":(exclude){name}/**" for name in OWN_PATHS]


@dataclass(slots=True)
class Snapshots:
    """The two trees of a turn: the worktree at its start and at its end. `end` is None while the turn runs;
    `turn` is the turn's own number (a `rewind` record names it, N5) — 0 for a pair made before the field."""

    start: str
    end: str | None = None
    turn: int = 0


def _git(root: Path, *args: str, index: Path | None = None) -> str:
    env = {**os.environ, **({"GIT_INDEX_FILE": str(index)} if index is not None else {})}
    proc = subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {proc.stderr.strip()[:200]}")
    return proc.stdout


_GIT_DIRS: dict[Path, Path] = {}  # `cwd` → its git dir, kept for the process once found (2026-12-19, the review's A6:
# a `rev-parse` subprocess at every turn's start and end, 2.4 ms warm on the loop's thread — the tree never moves under a cwd;
# None is not kept, so a tree made later in the session is found)


def git_dir(cwd: Path) -> Path | None:
    """The repository's `.git` directory from `cwd` (a worktree's own), None outside one."""
    try:
        return _GIT_DIRS[cwd]
    except KeyError:
        pass
    try:
        proc = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=cwd, capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None
    if found is not None:
        _GIT_DIRS[cwd] = found
    return found


def take(root: Path, gitdir: Path, name: str) -> str:
    """One snapshot: a fresh index from HEAD (nothing of the user's staging rides along), `add -A` with metro's own
    files left out, the tree."""
    index = gitdir / f"metro-rewind-{name}.index"
    _git(root, "read-tree", "HEAD", index=index)
    _git(root, "add", "-A", "--", ".", *own_excludes(root), index=index)
    return _git(root, "write-tree", index=index).strip()


async def take_async(root: Path, gitdir: Path, name: str) -> str:
    return await asyncio.to_thread(take, root, gitdir, name)


def _paths(root: Path, *args: str) -> set[str]:
    return {line for line in _git(root, *args).splitlines() if line}


def between(root: Path, a: str, b: str) -> set[str]:
    """The paths that differ between two trees — the only question this module asks of git."""
    return _paths(root, "diff", "--name-only", a, b)


def patch(root: Path, a: str, b: str, *, limit: int = PATCH_MAX) -> tuple[str, bool]:
    """`git diff` of two trees as a patch, cut at `limit` chars with its tail said (True returned) — the whole
    text, never a path the caller must clean up. A tree pair is not the worktree: what changed after the
    turn is not in it, and a later turn's edits do not move it (`/diff`, 2026-12-12)."""
    try:
        text = _git(root, "diff", "--no-color", "--no-ext-diff", a, b)
    except RuntimeError as e:
        return f"(no diff: {e})", False
    if len(text) > limit:
        return text[:limit] + f"\n… cut at {limit} chars of {len(text)}", True
    return text, False


def conflict(root: Path, start: str, end: str, now: str) -> set[str]:
    """The paths a rewind to `start` would overwrite though they changed after the turn: the turn's own
    changes (`start → end`) that differ again since (`end → now`). Empty: the rewind is clean."""
    return between(root, start, end) & between(root, end, now)


def restore(root: Path, gitdir: Path, start: str, end: str, only: set[str] | None = None) -> list[str]:
    """The turn's paths back to `start` — and no others: the files the turn touched, written through a temporary
    index (`checkout-index -- <paths>`, the user's index untouched), a path the start tree does not hold removed.
    `only`: the named paths of the turn alone (a partial rewind, N5) — one the turn did not touch is not written.
    Returns the paths it touched. Whole-tree would be simpler and wrong: `checkout-index -a` writes every file of
    the start tree, overwriting the user's later edits of files the turn never went near (the first test caught it)."""
    paths = sorted(between(root, start, end))
    if only is not None:
        paths = [p for p in paths if p in only]
    if not paths:
        return []
    index = gitdir / "metro-rewind-restore.index"
    held = _paths(root, "ls-tree", "-r", "--name-only", start)
    _git(root, "read-tree", start, index=index)
    _git(
        root, "checkout-index", "-f", "--", *[p for p in paths if p in held], index=index
    )  # the start's alone: one it lacks refuses the call
    wrote: list[str] = []
    for path in paths:
        target = root / path
        if path not in held and target.exists():
            if target.is_dir() and not target.is_symlink():
                continue  # a directory git does not track (ignored content inside, or empty): left alone
            target.unlink()
        wrote.append(path)
    return wrote


def clean(gitdir: Path) -> None:
    """The snapshot indexes removed: they are this repository's own, under its `.git` (a few hundred KB a turn)."""
    for index in gitdir.glob("metro-rewind-*.index"):
        try:
            index.unlink()
        except OSError:
            pass
