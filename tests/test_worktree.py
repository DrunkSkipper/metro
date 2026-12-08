"""A session's own git worktree (`metro --worktree`, `/worktree`, 2026-12-08): a branch of its own under metro's home,
adopted when already in one; trust and memory follow the repository; merge is a fast-forward of a clean main tree,
drop loses the rest. The REPL's side is in `test_repl.py`."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from metro.cli import build_parser
from metro.config import cwd_trusted, metro_dir, project_slug, trust_file
from metro.instructions import memory_dir
from metro.worktree import BRANCH, WorktreeError, create, drop, linked, merge, status


def git(where: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@x", *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one commit — on whatever branch git init names."""
    repo = (
        tmp_path / "repo"
    )  # a directory of its own: metro's home in the tests is tmp_path/metro, and a worktree under it must not land inside the repository
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "one")
    return repo


def test_a_worktree_is_a_branch_of_its_own_under_metro_s_home(repo: Path) -> None:
    """From HEAD: the main tree's uncommitted work stays in it. Already in one (a restart's successor, a `cd`), or
    asked for by a name that is there: adopted, nothing made twice."""
    (repo / "b.txt").write_text("uncommitted in the main tree\n")
    wt = create(repo, "feat")
    assert wt.branch == f"{BRANCH}feat" and wt.repo == repo and linked(wt.path)
    assert wt.path == (metro_dir() / "worktrees" / project_slug(repo) / "feat").resolve()
    assert (wt.path / "a.txt").is_file() and not (wt.path / "b.txt").exists()
    assert status(wt) == f"nothing new on {wt.main_branch}"
    assert create(wt.path) == wt and create(repo, "feat") == wt
    with pytest.raises(WorktreeError, match="letters, digits"):
        create(repo, "../elsewhere")
    taken = metro_dir() / "worktrees" / project_slug(repo) / "taken"
    taken.mkdir(parents=True)
    with pytest.raises(WorktreeError, match="exists and is not this worktree"):
        create(repo, "taken")


def test_trust_and_memory_follow_the_repository_not_the_checkout(repo: Path) -> None:
    """A worktree of a trusted checkout is trusted, and shares its memory: the marker and the slug are the
    repository's (`config.repo_home`). A directory of the main tree keeps a slug of its own."""
    wt = create(repo, "t")
    assert not cwd_trusted(wt.path)
    trust_file(repo).parent.mkdir(parents=True, exist_ok=True)
    trust_file(repo).write_text(f"{repo}\n")
    assert cwd_trusted(wt.path) and trust_file(wt.path) == trust_file(repo)
    assert memory_dir(wt.path) == memory_dir(repo) and project_slug(wt.path) == project_slug(repo)
    (sub := repo / "sub").mkdir()
    assert project_slug(sub) != project_slug(repo)


def test_merge_is_a_fast_forward_of_a_clean_main_tree_and_drop_loses_the_rest(repo: Path) -> None:
    wt = create(repo, "work")
    (wt.path / "a.txt").write_text("two\n")
    git(wt.path, "commit", "-q", "-am", "two")
    assert status(wt) == f"1 commit ahead of {wt.main_branch}"
    (repo / "c.txt").write_text("dirty\n")
    with pytest.raises(WorktreeError, match="uncommitted changes"):
        merge(wt)
    (repo / "c.txt").unlink()
    assert "fast-forward" in merge(wt)
    assert not wt.path.exists() and (repo / "a.txt").read_text() == "two\n"
    assert f"refs/heads/{BRANCH}work" not in git(repo, "show-ref")  # the branch went with it
    gone = create(repo, "scratch")
    (gone.path / "a.txt").write_text("three\n")
    git(gone.path, "commit", "-q", "-am", "three")
    assert status(gone).startswith("1 commit ahead")
    assert "dropped" in drop(gone)
    assert not gone.path.exists() and (repo / "a.txt").read_text() == "two\n"  # what was unmerged there is lost


def test_the_flag_takes_an_optional_name() -> None:
    assert build_parser().parse_args(["--worktree"]).worktree == ""
    assert build_parser().parse_args(["--worktree", "feat"]).worktree == "feat"
    assert build_parser().parse_args([]).worktree is None
