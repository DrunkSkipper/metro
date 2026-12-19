"""`/rewind` (`metro.rewind`, the loop's two snapshots): a turn's edits put back, refused while the user changed one.

No container, no network: a scratch git repository per test, and the git plumbing itself as the oracle (`git status`
before and after). A snapshot leaves no trace in the worktree or the index; the restore goes through a temporary index.
"""

from __future__ import annotations

import asyncio
import io
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, FakeMCP, FakeProvider, FakeTool, Say, ScriptedRepl, collect, make_loop

from metro import rewind
from metro.app import Runtime, build_runtime
from metro.config import Config
from metro.session import read_records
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


# --- `/diff`: the last turn's patch, of its two trees -------------------------------------------------


def test_a_patch_is_two_trees_and_what_came_after_is_not_in_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`rewind.patch` reads the pair, never the worktree: the user's later edit of the same file is not in it,
    and the pair is not spent by reading (a `/rewind` still has it). Past its limit the tail is said."""
    repo(tmp_path, "a=1", "b=1")
    loop = make_loop(FakeProvider([Say("one")]), tmp_path)
    loop.ctx.root = tmp_path
    loop._rewind_said = False
    asyncio.run(loop._snapshot_start())
    edit(tmp_path / "a", "2")
    (tmp_path / "c").write_text("made by the turn\n")
    asyncio.run(loop._snapshot_end())
    edit(tmp_path / "a", "3 — the user, after")
    patch, paths = asyncio.run(loop.diff_last())
    assert paths == ["a", "c"] and loop.rewind is not None  # read, not spent
    assert "-1" in patch and "+2" in patch and "+made by the turn" in patch
    assert "3 — the user" not in patch and "diff --git a/a b/a" in patch and "new file mode" in patch
    assert "\x1b" not in patch  # --no-color: a file, not a screen
    cut, was_cut = rewind.patch(tmp_path, loop.rewind.start, loop.rewind.end, limit=50)
    assert was_cut and len(cut) < 200 and cut.endswith("chars of " + str(len(patch)))
    full, was_cut = rewind.patch(tmp_path, loop.rewind.start, loop.rewind.end)
    assert not was_cut and full == patch


async def test_the_command_shows_the_patch_and_keeps_a_long_one_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`/diff` in the terminal: the head names the files, the patch under it. Past `SHOW_MAX` the terminal gets
    its head and the whole patch is a file under `.metro/scratch`, its path said — scratch is unasked ground.
    A turn with no snapshot, or one that changed no file, says so."""
    from metro import repl as repl_mod

    repo(tmp_path, "a=1")

    async def edit_it() -> None:
        (tmp_path / "a").write_text("2\n")

    cfg = Config()
    cfg.no_hooks, cfg.no_mcp = True, True
    cfg.permissions = {**cfg.permissions, "allow_tools": ["edit"]}
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Call("edit", {"text": "a"}), Say("edited")]))
    rt.loop.tools.add(FakeTool("edit", on_run=edit_it))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    try:
        await repl._cmd_diff("")
        assert "nothing to diff" in out.getvalue()
        await repl._turn("edit it")
        assert rt.loop.rewind is not None
        await repl._cmd_diff("")
        text = out.getvalue()
        assert "the last turn's diff · 1 file: a" in text and "+2" in text and "-1" in text
        assert not list((tmp_path / ".metro" / "scratch").glob("diff-*.patch"))  # short: shown whole, no file
        monkeypatch.setattr(repl_mod, "SHOW_MAX", 40)
        await repl._cmd_diff("")
        text = out.getvalue()
        kept = list((tmp_path / ".metro" / "scratch").glob("diff-*.patch"))
        assert len(kept) == 1 and kept[0].read_text() == rewind.patch(tmp_path, rt.loop.rewind.start, rt.loop.rewind.end)[0]
        assert f"cut at 40 chars — the whole patch: {kept[0]}" in text
        assert rt.loop.rewind is not None  # read, not spent
    finally:
        await rt.aclose("test")


async def test_to_the_chat_the_patch_is_one_document(tmp_path: Path) -> None:
    """Asked from the chat, or with the mirror on: the whole patch as one `send_file` — never text (a hunk's `**`
    is Markdown's, and a diff in parts is unreadable on a phone). Typed in the terminal with the mirror off,
    nothing is sent. A daemon without the tool (one built before it) gets the head as text and a note; an
    error from it the same."""

    async def edit_it(root: Path) -> None:
        (root / "a").write_text("2\n")

    miss = "the diff was not sent"
    for mode, sent, note in (
        ("terminal", 0, ""),
        ("telegram", 1, ""),
        ("mirror", 1, ""),
        ("old-daemon", 0, miss),
        ("old-daemon-raises", 0, miss),  # the same daemon, its error raised instead of returned
    ):
        root = tmp_path / mode  # a repository of its own: one edited twice in a row has nothing left to change
        root.mkdir()
        repo(root, "a=1", "b=1")
        cfg = Config()
        cfg.no_hooks, cfg.no_mcp = True, True
        cfg.permissions = {**cfg.permissions, "allow_tools": ["edit"]}
        rt = build_runtime(cfg, root, provider=FakeProvider([Call("edit", {"text": "a"}), Say("edited")]))
        rt.loop.tools.add(FakeTool("edit", on_run=partial(edit_it, root)))

        class Chat(FakeMCP):
            """The daemon's client as a fake. `how` is bound per instance: a closure over the loop's `mode`
            would read the last one for every run (ruff's B023)."""

            dead = False

            def __init__(self, how: str = "") -> None:
                super().__init__()
                self.calls: list[tuple[str, dict]] = []
                self.how = how

            async def call(self, server: str, name: str, args: dict) -> Any:
                from metro.types import ToolOutput

                self.calls.append((name, args))
                if name == "send_file" and self.how == "raise":  # a daemon built before the tool: the error raised
                    raise RuntimeError("Unknown tool: send_file")
                if name == "send_file" and self.how == "error":  # the same daemon: an error result instead
                    return ToolOutput("Unknown tool: send_file", True)
                return ToolOutput("sent")

            async def aclose(self) -> None:
                return None

        rt.mcp = Chat({"old-daemon": "error", "old-daemon-raises": "raise"}.get(mode, ""))  # type: ignore[assignment]
        out = io.StringIO()
        repl = ScriptedRepl(cfg, root, script=[], runtime=rt, out=out, history=None)
        try:
            await repl._turn("edit it")
            assert rt.loop.rewind is not None
            if mode.startswith(("telegram", "old-daemon")):
                repl.turn_origin = "telegram"  # what `/diff` taken from the chat runs under
            elif mode == "mirror":
                repl.tg_mirror = True
            await repl._cmd_diff("")
        finally:
            await rt.aclose("test")
        files = [a for n, a in rt.mcp.calls if n == "send_file"]
        texts = [a for n, a in rt.mcp.calls if n == "send_telegram"]
        whole = rewind.patch(root, rt.loop.rewind.start, rt.loop.rewind.end)[0]  # the repo of this run
        # `send_file` is asked for whenever the chat is the reply's: what differs is whether it got through — a
        # daemon without it answers with the head as text (and a note here), never with a second try at the file
        assert len(files) == (1 if sent or note else 0) and len(texts) == (1 if note else 0), (mode, [n for n, _ in rt.mcp.calls])
        if sent:
            assert files[0]["text"] == whole and files[0]["name"].startswith("metro-diff-") and files[0]["name"].endswith(".patch")
            assert "the diff sent as" in out.getvalue() and "+2" in out.getvalue()  # said here; the terminal has it too
        elif note:
            assert "1 file: a" in texts[0]["text"] and note in out.getvalue()  # the head as text, the miss said


def test_git_dir_is_asked_once_per_cwd_and_a_tree_made_later_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`git_dir` is a subprocess at every turn's start and end; a directory's git dir never moves under it, so
    it is kept for the process once found (2026-12-19). None is not kept: a tree made later is found."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    calls: list[list[str]] = []
    real = rewind.subprocess.run

    def counting(argv, **kw):
        calls.append(argv)
        return real(argv, **kw)

    monkeypatch.setattr(rewind.subprocess, "run", counting)
    monkeypatch.chdir(tmp_path)
    bare = tmp_path / "bare"
    bare.mkdir()
    rev_parses = lambda: [c for c in calls if c[1:2] == ["rev-parse"]]  # noqa: E731 — `repo()` runs git too
    assert rewind.git_dir(bare) is None and rewind.git_dir(bare) is None and len(rev_parses()) == 2  # asked again
    repo(bare, "a=1")
    assert rewind.git_dir(bare) == (bare / ".git").resolve() and len(rev_parses()) == 3
    assert rewind.git_dir(bare) == (bare / ".git").resolve() and len(rev_parses()) == 3  # kept: no third subprocess


# -- a partial rewind: the named paths of the last turn, the rest kept (N5, 2026-12-19)


async def _turn_that_edits(tmp_path: Path, files: dict[str, str]) -> Runtime:
    """A real turn over `files` (path → what the turn writes): the pair is taken by the loop itself, the record's
    `turn` a real one. The edit tool is a static allow, as the snapshot test above."""
    cfg = Config()
    cfg.no_hooks = True
    cfg.no_mcp = True
    cfg.permissions = {**cfg.permissions, "allow_tools": ["edit"]}

    async def edit_it() -> None:
        for path, text in files.items():
            (tmp_path / path).write_text(text)

    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Call("edit", {"text": "a"}), Say("edited")]))
    rt.loop.tools.add(FakeTool("edit", on_run=edit_it))
    await collect(rt.loop, "edit it")
    return rt


async def test_named_paths_go_back_alone_and_the_pair_stays_while_paths_remain(tmp_path: Path) -> None:
    """`/rewind a.txt`: that path back to the turn's start, the turn's other edits kept; the pair is spent only
    when the last path of the turn is back, so the bare form still has the rest. Each path is a record."""
    repo(tmp_path, "a=1", "b=1")
    loop = (await _turn_that_edits(tmp_path, {"a": "the turn\n", "b": "the turn\n", "new": "the turn's new file\n"})).loop
    pair = loop.rewind
    done, text, wrote = await loop.rewind_paths(["a", "nope"])
    assert done and wrote == ["a"] and (tmp_path / "a").read_text() == "1\n" and (tmp_path / "b").read_text() == "the turn\n"
    assert "rewound 1 path: a · the last turn did not change: nope" == text and loop.rewind is pair  # the rest is still offered
    rec = [r for r in read_records(loop.session.path) if r["type"] == "rewind"]
    assert [(r["path"], r["turn"]) for r in rec] == [("a", 1)]  # additive, its path and turn named
    done, text, wrote = await loop.rewind_paths(["b", "new"])
    assert done and sorted(wrote) == ["b", "new"] and (tmp_path / "b").read_text() == "1\n" and not (tmp_path / "new").exists()
    assert loop.rewind is None  # every path of the turn is back: spent


async def test_a_partial_rewind_is_refused_on_its_path_alone_and_names_it(tmp_path: Path) -> None:
    """The clash guard on the named paths only: the user's later edit of another path of the turn does not block
    the one asked for; the named one's own does, by name, and nothing is written."""
    repo(tmp_path, "a=1", "b=1")
    rt = await _turn_that_edits(tmp_path, {"a": "the turn\n", "b": "the turn\n"})
    loop = rt.loop
    edit(tmp_path / "b", "the user")
    done, text, wrote = await loop.rewind_paths(["a"])
    assert done and wrote == ["a"] and (tmp_path / "b").read_text() == "the user\n"  # the other path's clash is not this one's
    edit(tmp_path / "a", "the turn again, then the user")
    done, text, wrote = await loop.rewind_paths(["a"])
    assert not done and text.startswith("cannot rewind: changed since that turn ended — a") and wrote == []
    assert (tmp_path / "a").read_text() == "the turn again, then the user\n"  # refused: nothing written


async def test_the_command_forks_one_path_at_once_and_several_to_the_picker(tmp_path: Path) -> None:
    """`/rewind` bare: one changed path is put back at once, as ever; several open the picker over them, the
    first picked. `x` puts the picked path back and its row goes; `a` the rest, and the box closes with the list."""
    repo(tmp_path, "a=1", "b=1")
    rt = await _turn_that_edits(tmp_path, {"a": "the turn\n", "b": "the turn\n"})
    loop = rt.loop
    out = io.StringIO()
    repl = ScriptedRepl(rt.cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    await repl._cmd_rewind("")
    assert repl.rewind_pick == 0 and repl.rewind_paths == ["a", "b"] and (tmp_path / "a").read_text() == "the turn\n"
    await repl._rewind_put_back(picked=True)
    assert repl.rewind_pick == 0 and repl.rewind_paths == ["b"] and (tmp_path / "a").read_text() == "1\n"  # the row gone, the box stays
    await repl._rewind_put_back(all=True)
    assert repl.rewind_pick is None and (tmp_path / "b").read_text() == "1\n" and loop.rewind is None
