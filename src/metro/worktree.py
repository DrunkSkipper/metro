"""A session's own git worktree — `metro --worktree[=NAME]`, `/worktree [NAME]` (2026-12-08, the user's choice).

The rest of the session runs on a branch of its own (`metro/<name>`, from HEAD) in a checkout under metro's home
(`<METRO_DIR>/worktrees/<slug>/<name>`): the user's tree stays as it is until the work is merged. A session option,
not a per-turn mechanism — everything metro does is keyed on the working directory (the file tools, the shell,
`Git`, the hooks, the MCP specs, the project's METRO.md, the status line's branch), so the session's directory
*is* the worktree and no tool learns a new rule. It starts from HEAD: the uncommitted work of the main tree stays
there, which is the isolation. Trust and memory follow the repository (`config.repo_home`).

Nothing is merged or destroyed without a word: `/exit` asks (`Repl._worktree_menu`), and `/worktree end
keep|merge|drop` does one of them on a word. Merge is a fast-forward of the main tree's branch, only when that
tree is on it and clean; drop removes the worktree and deletes its branch — what was unmerged in it is lost.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from metro.config import metro_dir, project_slug, repo_home

BRANCH = "metro/"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")


class WorktreeError(Exception):
    """Why a worktree could not be made, merged or dropped — in the user's words, git's stderr shortened."""


@dataclass(slots=True)
class Worktree:
    path: Path  # the worktree: the session's working directory
    repo: Path  # the working tree it started from

    @property
    def branch(self) -> str:
        return _git(self.path, "rev-parse", "--abbrev-ref", "HEAD")

    @property
    def main_branch(self) -> str:
        """What the main tree has checked out — the branch a merge fast-forwards."""
        return _git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")


def linked(path: Path) -> bool:
    """Is `path` a linked git worktree (its `.git` a file pointing at the main tree's)?"""
    return (path / ".git").is_file()


def _git(where: Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True, timeout=300, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        raise WorktreeError(f"git {args[0]}: {type(e).__name__}") from None
    if out.returncode:
        raise WorktreeError(" ".join((out.stderr or out.stdout).split())[:200] or f"git {args[0]} failed")
    return out.stdout.strip()


def _ok(where: Path, *args: str) -> bool:
    try:
        return subprocess.run(["git", "-C", str(where), *args], capture_output=True, check=False, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def create(cwd: Path, name: str | None = None, *, root: Path | None = None) -> Worktree:
    """A worktree of `cwd`'s repository on a branch of its own, or the one `cwd` already is (a restart's
    successor, a shell `cd`'d into one): adopted as it stands, nothing made. A branch of the name already there
    is checked out again — a kept worktree taken up by its name."""
    repo = Path(_git(cwd, "rev-parse", "--show-toplevel")).resolve()
    if linked(repo):
        return Worktree(repo, repo_home(repo))
    name = name or dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    if not _NAME.match(name):
        raise WorktreeError(f"a worktree's name is letters, digits, dots, dashes and underscores, under 48 of them (got {name!r})")
    branch = BRANCH + name
    path = (root or metro_dir()) / "worktrees" / project_slug(repo) / name
    if path.exists():
        if linked(path) and _ok(path, "rev-parse", "--verify", f"refs/heads/{branch}"):
            return Worktree(path, repo)  # there already: taken up again
        raise WorktreeError(f"{path} exists and is not this worktree")
    path.parent.mkdir(parents=True, exist_ok=True)
    if _ok(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"):
        _git(repo, "worktree", "add", str(path), branch)
    else:
        _git(repo, "worktree", "add", "-b", branch, str(path), "HEAD")
    return Worktree(path, repo)


def status(wt: Worktree) -> str:
    """What the worktree holds over the main tree's branch: `3 commits ahead of main, 2 files changed`,
    `nothing new on main`."""
    ahead = int(_git(wt.path, "rev-list", "--count", f"{wt.main_branch}..HEAD") or 0)
    changed = len([line for line in _git(wt.path, "status", "--porcelain").splitlines() if line.strip()])
    main = wt.main_branch
    head = f"{ahead} commit{'s' if ahead != 1 else ''} ahead of {main}" if ahead else f"nothing new on {main}"
    return f"{head}, {changed} file{'s' if changed != 1 else ''} changed" if changed else head


def merge(wt: Worktree) -> str:
    """Fast-forward the main tree's branch to the worktree's, then remove the worktree and delete its branch —
    only when the main tree is on that branch and clean (it would not be a fast-forward the user can trust
    otherwise)."""
    main, branch = wt.main_branch, wt.branch  # named before the worktree goes: it is its own to ask
    if _git(wt.repo, "status", "--porcelain").strip():
        raise WorktreeError(f"{wt.repo} has uncommitted changes: commit or stash them there first")
    _git(wt.repo, "merge", "--ff-only", branch)
    _git(wt.repo, "worktree", "remove", str(wt.path))
    _git(wt.repo, "branch", "-d", branch)
    return f"merged {branch} into {main} (a fast-forward) · the worktree is gone"


def drop(wt: Worktree) -> str:
    """Remove the worktree — its uncommitted changes with it — and delete its branch: what was unmerged in it is
    lost. The user's word, `Drop`."""
    branch = wt.branch
    _git(wt.repo, "worktree", "remove", "--force", str(wt.path))
    _git(wt.repo, "branch", "-D", branch)
    return f"dropped {branch} and its worktree"
