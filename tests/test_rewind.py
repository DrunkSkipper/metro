"""`/rewind` (`metro.rewind`, the loop's two snapshots): a turn's edits put back, refused while the user changed one.

No container, no network: a scratch git repository per test, and the git plumbing itself as the oracle (`git status`
before and after). A snapshot leaves no trace in the worktree or the index; the restore goes through a temporary index.
"""

from __future__ import annotations

import asyncio
import io
import subprocess
from pathlib import Path

import pytest
from conftest import Call, FakeProvider, FakeTool, Say, ScriptedRepl, collect, make_loop

from metro import rewind
from metro.app import build_runtime
from metro.config import Config
from metro.types import HookNotice, Role


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def repo(root: Path, *files: str) -> None:
    """A committed base with the named files (`name=content`), each with a line of its own."""
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@x")
    git(root, "config", "user.name", "t")
    (root / ".gitignore").write_text("ignored/\n")
    for f in files:
        name, _, content = f.partition("=")
        (root / name).write_text(content + "\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")


def status(root: Path) -> str:
    return git(root, "status", "--porcelain", "--untracked-files=all")


def edit(path: Path, text: str) -> None:
    path.write_text(text + "\n")


async def test_a_snapshot_leaves_no_trace_and_a_rewind_puts_the_turn_back(tmp_path: Path) -> None:
    """The accepted case (the gaps note's G5): after a turn that edited, made and deleted files, `/rewind` leaves
    `git status` as it was before the turn — the user's index untouched, ignored files never in it, HEAD the same."""
    repo(tmp_path, "edit.txt=before", "gone.txt=here")
    before = status(tmp_path)
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "junk").write_text("junk\n")
    tool = FakeTool("edit")
    fake = FakeProvider([Call("edit", {"path": "edit.txt"}), Say("done")])
    loop = make_loop(fake, tmp_path, tools=[tool])
    loop.ctx.root = tmp_path
    await loop._snapshot_start()
    assert status(tmp_path) == before and not list((tmp_path / ".git").glob("index.lock"))
    edit(tmp_path / "edit.txt", "after the turn")
    edit(tmp_path / "new.txt", "made by the turn")
    (tmp_path / "gone.txt").unlink()
    await loop._snapshot_end()
    assert loop.rewind is not None and loop.rewind.start != loop.rewind.end
    user_index = (tmp_path / ".git" / "index").read_bytes()
    done, text = await loop.rewind_last()
    assert done and text.startswith("rewound the last turn: 3 paths put back")
    assert (tmp_path / "edit.txt").read_text() == "before\n" and (tmp_path / "gone.txt").exists() and not (tmp_path / "new.txt").exists()
    assert (tmp_path / "ignored" / "junk").exists()  # ignored: never snapshotted, never removed
    assert (tmp_path / ".git" / "index").read_bytes() == user_index and status(tmp_path) == before
    assert git(tmp_path, "log", "--oneline", "-1").endswith("base")  # HEAD untouched: the transcript keeps the rest
    assert loop.rewind is None and not list((tmp_path / ".git").glob("metro-rewind-*.index"))
    done, text = await loop.rewind_last()
    assert not done and text.startswith("nothing to rewind")


async def test_a_rewind_is_refused_while_the_user_changed_one_of_its_files(tmp_path: Path) -> None:
    """The user's rule (2026-12-12): a file changed after the turn blocks the rewind and is named; an unrelated
    file of the user's does not; the turn's own new file is not "the user's"; and once the user puts the file back
    as the turn left it, the rewind is clean again. A refused rewind changes nothing."""
    repo(tmp_path, "edit.txt=before", "other.txt=o")
    loop = make_loop(FakeProvider([Say("x")]), tmp_path)
    loop.ctx.root = tmp_path
    await loop._snapshot_start()
    edit(tmp_path / "edit.txt", "the turn's edit")
    edit(tmp_path / "new.txt", "the turn's new file")
    await loop._snapshot_end()
    pair = loop.rewind
    edit(tmp_path / "other.txt", "the user's own edit")
    assert not rewind.conflict(tmp_path, pair.start, pair.end, rewind.take(tmp_path, tmp_path / ".git", "now"))
    edit(tmp_path / "edit.txt", "the user edited the turn's file")
    now = rewind.take(tmp_path, tmp_path / ".git", "now")
    assert rewind.conflict(tmp_path, pair.start, pair.end, now) == {"edit.txt"}
    done, text = await loop.rewind_last()
    assert not done and text == "cannot rewind: changed since that turn ended — edit.txt. Put them back, or commit them and rewind by hand"
    assert (tmp_path / "edit.txt").read_text() == "the user edited the turn's file\n" and loop.rewind is pair  # untouched, still offered
    edit(tmp_path / "edit.txt", "the turn's edit")
    done, text = await loop.rewind_last()
    assert done and (tmp_path / "edit.txt").read_text() == "before\n" and (tmp_path / "other.txt").read_text() == "the user's own edit\n"


async def test_a_rewind_names_many_changed_files_and_cuts_the_list(tmp_path: Path) -> None:
    repo(tmp_path, *(f"f{i}=v" for i in range(11)))
    loop = make_loop(FakeProvider([Say("x")]), tmp_path)
    loop.ctx.root = tmp_path
    await loop._snapshot_start()
    for i in range(11):
        edit(tmp_path / f"f{i}", "the turn")
    await loop._snapshot_end()
    for i in range(11):
        edit(tmp_path / f"f{i}", "the user")
    done, text = await loop.rewind_last()
    assert not done and text.count("f") == 8 and "and 3 more" in text


async def test_outside_a_git_tree_nothing_is_snapshotted_and_it_is_said_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not a repository: nothing is said unasked (the row would show on every session's first turn), never a
    prompt for the model; `/rewind` says why when it is asked, and answers without touching git."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))  # no repository above to be found
    loop = make_loop(FakeProvider([Say("one")]), tmp_path)
    loop.ctx.root = tmp_path
    events = await collect(loop, "one")
    assert not [e for e in events if isinstance(e, HookNotice)] and loop._rewind_said  # silent: said when asked
    assert all(not (m.role is Role.USER and "rewind" in m.text) for m in loop.messages)  # never a prompt for the model
    monkeypatch.setattr(rewind, "git_dir", lambda cwd: (_ for _ in ()).throw(AssertionError("asked again")))
    done, text = await loop.rewind_last()
    assert not done and text == rewind.SAID_NO_GIT  # the reason, from the first look: no second ask


async def test_the_snapshots_ride_the_turn_and_the_command_reports(tmp_path: Path) -> None:
    """Through `run_turn` the pair is taken without a step noticing: the turn's tool makes the edit, the end
    snapshot sees it, and `/rewind` as a command puts it back and reports. The edit tool is a static allow
    (`allow_tools`): a fake is not read-only, and the classifier would otherwise be asked for it."""
    repo(tmp_path, "a=1")

    async def edit_it() -> None:
        (tmp_path / "a").write_text("2\n")

    cfg = Config()
    cfg.no_hooks = True
    cfg.no_mcp = True
    cfg.permissions = {**cfg.permissions, "allow_tools": ["edit"]}
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Call("edit", {"text": "a"}), Say("edited")]))
    rt.loop.tools.add(FakeTool("edit", on_run=edit_it))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["edit it"], runtime=rt, out=out, history=None)
    await asyncio.wait_for(repl.run(), 20)
    assert rt.loop.rewind is not None and (tmp_path / "a").read_text() == "2\n"
    await repl._cmd_rewind("")
    assert "rewound the last turn: 1 path put back" in out.getvalue() and (tmp_path / "a").read_text() == "1\n"
