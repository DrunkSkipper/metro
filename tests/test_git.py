"""The Git tool against a real repository: every operation is a vetted argv, the read side is free,
and nothing the model writes reaches git as an option."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any

from metro.config import Config
from metro.permissions import PermissionPolicy
from metro.tools import ReadOnlyView, ToolContext, local_call, read_only_call
from metro.tools.git import Git
from metro.types import Allow, Ask, Deny, ToolCall


def repo(tmp_path: Path) -> tuple[Git, ToolContext]:
    """A repository with one commit and one uncommitted change; git needs an identity to commit."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("one\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "first"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("one\ntwo\n")
    return Git(), ToolContext(root=tmp_path, write_roots=[tmp_path])


def run(git: Git, ctx: ToolContext, **args: Any):
    return asyncio.run(git.run(args, ctx))


def test_reads_are_free_local_changes_run_unasked_and_the_upstream_asks(tmp_path: Path) -> None:
    """The measured point of the tool: `git status --short` was the most frequent shell command in a
    week (4,346 calls, 2026-12-06) and every one asked. The read operations are read-only per call —
    unasked, and parallel-safe. The local changes run unasked too (the user, 2026-12-09: "Worktree can
    be changed w/o ask") and are not reads: read-only and plan modes deny them, a sub-agent's view
    refuses them. What reaches the upstream asks in every mode (the user: "Only git actions that can
    affect branch or upstream should be asked")."""
    git, ctx = repo(tmp_path)
    policy = PermissionPolicy()
    for op in ("status", "diff", "log", "show"):
        call = ToolCall("c", "Git", {"operation": op})
        assert read_only_call(git, call.input) and isinstance(policy.decide(call, git, ctx), Allow)
    assert read_only_call(git, {"operation": "branch"})  # the list is a read
    assert not read_only_call(git, {"operation": "branch", "branch": "x"})  # a branch made is a change
    local = [("add", {}), ("commit", {"message": "m"}), ("checkout", {"branch": "x"}), ("stash", {}), ("branch", {"branch": "x"})]
    for op, extra in local:
        call = ToolCall("c", "Git", {"operation": op, **extra})
        assert local_call(git, call.input), op
        decision = policy.decide(call, git, ctx)
        assert isinstance(decision, Allow) and decision.source == "local", op
    for mode in ("read-only", "plan"):
        denied = PermissionPolicy(mode=mode).decide(ToolCall("c", "Git", {"operation": "commit", "message": "m"}), git, ctx)
        assert isinstance(denied, Deny), mode
    asked = PermissionPolicy(ask_tools=["Git"]).decide(ToolCall("c", "Git", {"operation": "commit", "message": "m"}), git, ctx)
    assert isinstance(asked, Ask)  # the user's own rule stands over the class default
    for op in ("fetch", "pull", "push"):
        call = ToolCall("c", "Git", {"operation": op})
        assert not read_only_call(git, call.input) and not local_call(git, call.input), op
        assert isinstance(PermissionPolicy().decide(call, git, ctx), Ask), op
        assert isinstance(PermissionPolicy(mode="yolo").decide(call, git, ctx), Ask), op
    assert isinstance(PermissionPolicy(mode="read-only").decide(ToolCall("c", "Git", {"operation": "push"}), git, ctx), Deny)
    assert isinstance(PermissionPolicy(mode="read-only").decide(ToolCall("c", "Git", {"operation": "status"}), git, ctx), Allow)


def test_checkout_switches_branches_and_never_restores_paths(tmp_path: Path) -> None:
    """`checkout` runs unasked since 2026-12-09, so its argument can no longer be a pathspec: `git
    checkout a.txt` restores the file from the index — an uncommitted change gone, with nobody asked —
    and `_REF` is a revision, a branch *or a path*. `git switch` takes a branch and nothing else: a
    path is refused by git itself, and the change stays."""
    git, ctx = repo(tmp_path)
    assert git.build("checkout", {"branch": "feature"}) == (["switch", "feature"], "git switch <branch>")
    before = (tmp_path / "a.txt").read_text()
    out = run(git, ctx, operation="checkout", branch="a.txt")  # a tracked path
    assert out.is_error and (tmp_path / "a.txt").read_text() == before, out.content
    out = run(git, ctx, operation="checkout", branch=".")  # the pathspec for everything
    assert out.is_error and (tmp_path / "a.txt").read_text() == before, out.content
    out = run(git, ctx, operation="branch", branch="feature")
    assert not out.is_error
    out = run(git, ctx, operation="checkout", branch="feature")
    assert not out.is_error and "feature" in run(git, ctx, operation="branch").content


def test_the_operations_on_a_real_repository(tmp_path: Path) -> None:
    git, ctx = repo(tmp_path)
    out = run(git, ctx, operation="status")
    assert "## main" in out.content or ("## master" in out.content and " M a.txt" in out.content and not out.is_error)
    out = run(git, ctx, operation="diff")
    assert "+two" in out.content and not out.is_error
    out = run(git, ctx, operation="log", limit=5)
    assert "first" in out.content and not out.is_error
    out = run(git, ctx, operation="add")
    assert not out.is_error
    out = run(git, ctx, operation="commit", message="second: the message is one argument")
    assert not out.is_error, out.content
    out = run(git, ctx, operation="log", limit=1)
    assert "second: the message is one argument" in out.content
    out = run(git, ctx, operation="branch", branch="feature")
    assert not out.is_error
    out = run(git, ctx, operation="checkout", branch="feature")
    assert not out.is_error
    out = run(git, ctx, operation="branch")
    assert "feature" in out.content
    out = run(git, ctx, operation="show")
    assert "second" in out.content


def test_a_remote_tracking_ref_is_deleted_unasked_a_local_branch_is_not(tmp_path: Path) -> None:
    """`git fetch origin refs/merge-requests/3407/head:refs/remotes/origin/mr-3407-head` — how a merged MR's
    head is read once its branch is gone — leaves a remote-tracking ref nothing prunes, and removing it was
    a shell line that asked (pt-ngfw, 2026-12-11). A remote-tracking ref is the server's state as cached
    here: deleted unasked, as a branch made is. A local branch can hold unpushed commits — not this tool's."""
    git, ctx = repo(tmp_path)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/mr-3407-head", head.stdout.strip()], cwd=tmp_path, check=True)
    call = {"operation": "branch", "branch": "origin/mr-3407-head", "args": {"action": "delete"}}
    assert not read_only_call(git, call) and local_call(git, call)
    assert isinstance(PermissionPolicy().decide(ToolCall("c", "Git", call), git, ctx), Allow)
    out = run(git, ctx, **call)
    assert not out.is_error, out.content
    gone = subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/remotes/origin/mr-3407-head"], cwd=tmp_path)
    assert gone.returncode != 0
    assert "first" in run(git, ctx, operation="log", limit=1).content  # the commit itself stays
    assert run(git, ctx, operation="branch", branch="feature").is_error is False
    for bad in ("feature", "origin", "../origin/x", "-origin/x"):
        out = run(git, ctx, operation="branch", branch=bad, args={"action": "delete"})
        assert out.is_error, bad
    assert "feature" in run(git, ctx, operation="branch").content  # a local branch refused above is still there
    out = run(git, ctx, operation="branch", branch="origin/x", args={"action": "rebase"})
    assert out.is_error and "must be delete" in out.content


def test_a_diff_too_long_for_one_result_is_paged_never_cut(tmp_path: Path) -> None:
    """A diff over the 10k cap is shown by windows, each ending in the next offset — never head + tail
    with the middle dropped, which is what a review reads (2026-12-07: ten recorded reviewers, and a
    sub-agent's `Git` had no way back to a cut diff's middle)."""
    git, ctx = repo(tmp_path)
    assert "continue with" not in run(git, ctx, operation="diff").content  # a small one is whole, as before
    (tmp_path / "a.txt").write_text("".join(f"line {i:03d} {'x' * 56}\n" for i in range(400)))
    pages, offset = [], None
    while True:
        out = run(git, ctx, operation="diff", **({"offset": offset} if offset else {}))
        assert not out.is_error and "chars truncated" not in out.content and len(out.content) <= 10_000, out.content
        pages.append(out.content)
        nxt = re.search(r"continue with offset=(\d+)", out.content)
        if not nxt:
            break
        assert int(nxt.group(1)) > (offset or 1), out.content
        offset = int(nxt.group(1))
    assert len(pages) >= 3
    whole = "\n".join(pages)
    assert all(f"+line {i:03d}" in whole for i in range(400)) and "-one" in whole
    out = run(git, ctx, operation="diff", offset=10_000)
    assert "past its end" in out.content


def test_the_diff_is_git_s_own_whatever_the_config_maps(tmp_path: Path) -> None:
    """`diff.external` and textconv drivers are the user's mapping, for their eyes: a diff the model
    reads is git's own — `--no-ext-diff --no-textconv` on `diff` and `show`."""
    git, ctx = repo(tmp_path)
    subprocess.run(["git", "config", "diff.external", "/bin/echo"], cwd=tmp_path, check=True)
    out = run(git, ctx, operation="diff")
    assert out.content.lstrip().startswith("diff --git") and "+two" in out.content, out.content
    assert git.build("show", {})[0][:3] == ["show", "--no-ext-diff", "--no-textconv"]


def test_nothing_the_model_writes_reaches_git_as_an_option(tmp_path: Path) -> None:
    """No shell, and no argument that starts a new option: `-`-leading paths, branches, revisions,
    remotes and unknown extras are refused before git runs (a ValueError, never a git error)."""
    git, ctx = repo(tmp_path)
    for args in (
        {"operation": "checkout", "branch": "--force"},
        {"operation": "add", "paths": ["--all"]},
        {"operation": "show", "rev": "--output=x"},
        {"operation": "push", "args": {"remote": "--exec=sh"}},
        {"operation": "log", "limit": 0},
        {"operation": "diff", "offset": 0},
        {"operation": "status", "args": {"unexpected": 1}},
        {"operation": "commit", "message": "   "},
        {"operation": "checkout"},
        {"operation": "nope"},
    ):
        out = run(git, ctx, **args)
        assert out.is_error and "Git:" in out.content, args
        assert "[exit" not in out.content, f"{args}: git ran when it should have been refused"


def test_commit_message_with_a_quote_and_a_dollar_is_one_argument(tmp_path: Path) -> None:
    """The reason `commit` is a parameter and never a shell line: whatever the message holds, it is
    one argv element — no quote to balance, no `$HOME` to expand."""
    git, ctx = repo(tmp_path)
    (tmp_path / "b.txt").write_text("b\n")
    run(git, ctx, operation="add")
    message = 'fix "the" $HOME `thing`; rm -rf nothing'
    out = run(git, ctx, operation="commit", message=message)
    assert not out.is_error
    subject = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=tmp_path, capture_output=True, text=True, check=True).stdout.strip()
    assert subject == message
    assert (tmp_path / "b.txt").exists()


def test_a_sub_agent_sees_the_read_operations_alone(tmp_path: Path) -> None:
    """A sub-agent gets read-only tools only: the mixed tool comes as a view that runs `status` and
    refuses `push` before it reaches git — never a `git push` through a sub-agent."""
    git, ctx = repo(tmp_path)
    view = ReadOnlyView(git)
    assert view.name == "Git" and read_only_call(view, {"operation": "status"})
    out = asyncio.run(view.run({"operation": "status"}, ctx))
    assert not out.is_error
    before = subprocess.run(["git", "log", "--format=%s"], cwd=tmp_path, capture_output=True, text=True).stdout
    out = asyncio.run(view.run({"operation": "commit", "message": "never"}, ctx))
    after = subprocess.run(["git", "log", "--format=%s"], cwd=tmp_path, capture_output=True, text=True).stdout
    assert out.is_error and "not a read-only operation" in out.content and before == after


def test_git_is_registered_with_the_other_tools(tmp_path: Path) -> None:
    """In the registry beside `Bash`, and sorted by name with the rest: the cached prefix holds."""
    from metro.app import build_tools
    from metro.skills import SkillRegistry

    registry = build_tools(Config(), tmp_path, ToolContext(root=tmp_path), SkillRegistry([]))
    assert "Git" in registry.names() and registry.names() == sorted(registry.names())
    assert registry.get("Git").name == "Git"  # Claude Code's casing, so hook matchers apply
