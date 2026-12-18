"""File tools against a tmp working directory: numbering, limits, confinement, read-before-edit."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from metro.tools import ToolContext
from metro.tools.files import ListDir, ReadFile, UpdateFile, WriteFile, builtin_tools, seed_read_files
from metro.types import Message, Role, ToolResultBlock, ToolUseBlock, user_message


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n")
    (tmp_path / "sub" / "b.txt").write_text("x\n")
    (tmp_path / "bin.dat").write_bytes(b"abc\x00def")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref\n")
    return ToolContext(root=tmp_path, write_roots=[tmp_path, tmp_path / "mem"])


async def test_read_file_numbering_and_offset_limit(ctx: ToolContext) -> None:
    out = await ReadFile().run({"path": "a.txt"}, ctx)
    assert out.content == "     1\tone\n     2\ttwo\n     3\tthree\n" and not out.is_error
    out = await ReadFile().run({"path": "a.txt", "offset": 2, "limit": 1}, ctx)
    assert out.content.startswith("     2\ttwo\n") and "continue with offset=3" in out.content
    out = await ReadFile().run({"path": "sub/b.txt"}, ctx)
    assert out.content == "     1\tx\n"


async def test_read_file_errors(ctx: ToolContext, tmp_path: Path) -> None:
    assert "does not exist" in (await ReadFile().run({"path": "nope"}, ctx)).content
    assert "is a directory" in (await ReadFile().run({"path": "sub"}, ctx)).content
    assert "binary" in (await ReadFile().run({"path": "bin.dat"}, ctx)).content
    assert "beyond the end" in (await ReadFile().run({"path": "a.txt", "offset": 99}, ctx)).content
    assert "integer" in (await ReadFile().run({"path": "a.txt", "offset": 0}, ctx)).content
    (tmp_path / "empty").write_text("")
    assert (await ReadFile().run({"path": "empty"}, ctx)).content == "(empty file)"
    # reads outside the working directory are allowed, and record the mtime
    assert "one" in (await ReadFile().run({"path": str(tmp_path / "a.txt")}, ctx)).content
    assert (tmp_path / "a.txt").resolve() in ctx.read_files


def test_tool_names() -> None:
    """The file tools in Claude Code's casing (hook matchers, habits): Read, Write, Update, list_dir."""
    assert [t.name for t in builtin_tools()] == ["Read", "Write", "Update", "List_dir"]


async def test_write_confined_to_roots(ctx: ToolContext, tmp_path: Path) -> None:
    out = await WriteFile().run({"path": "sub/new/c.txt", "content": "hi\n"}, ctx)
    assert not out.is_error and (tmp_path / "sub" / "new" / "c.txt").read_text() == "hi\n"
    assert out.content == "Created sub/new/c.txt (1 line)"  # a new file: nothing to diff
    out = await WriteFile().run({"path": "../escape.txt", "content": "x"}, ctx)
    assert out.is_error and "escapes" in out.content
    out = await WriteFile().run({"path": str(tmp_path.parent / "abs.txt"), "content": "x"}, ctx)
    assert out.is_error and "escapes" in out.content
    assert str(tmp_path / "mem") in out.content  # the roots are named: a refusal alone could not say where to write
    out = await WriteFile().run({"path": "mem/notes.md", "content": "ok"}, ctx)
    assert not out.is_error and (tmp_path / "mem" / "notes.md").read_text() == "ok"


def test_the_project_s_scratch_stays_out_of_commits(tmp_path: Path) -> None:
    """`.metro/scratch/` is throwaway scripts and `.metro/memory/` the project's to commit. A first write
    under the scratch adds `/.metro/scratch/` to this checkout's `.git/info/exclude`: nothing tracked
    changes, and `git add -A` leaves the scripts alone (2026-12-11: both came out untracked together)."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    async def writes() -> list[str]:
        ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
        paths = (".metro/scratch/probe.py", ".metro/scratch/another.py", ".metro/memory/MEMORY.md")
        return [(await WriteFile().run({"path": p, "content": "x\n"}, ctx)).content for p in paths]

    first, again, memory = asyncio.run(writes())
    assert "info/exclude" in first and "info/exclude" not in again  # said once
    assert "info/exclude" not in memory  # the memory is the project's to commit, and stays visible
    assert (tmp_path / ".git" / "info" / "exclude").read_text().splitlines()[-1:] == ["/.metro/scratch/"]
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert status.stdout.splitlines() == ["?? .metro/memory/MEMORY.md"]


async def test_write_requires_read_for_existing(ctx: ToolContext) -> None:
    out = await WriteFile().run({"path": "a.txt", "content": "replaced\n"}, ctx)
    assert out.is_error and "not been read" in out.content
    assert "Write creates it" in (await UpdateFile().run({"path": "missing.txt", "old_string": "a", "new_string": "b"}, ctx)).content
    await ReadFile().run({"path": "a.txt"}, ctx)
    out = await WriteFile().run({"path": "a.txt", "content": "replaced\n"}, ctx)
    # replacing a file answers with the summary line and where it landed; the hunks are the frontends'
    assert not out.is_error and out.content == "Updated a.txt (+1 -3)\n@@ -1,3 +1 @@"
    assert out.diff == "@@ -1,3 +1 @@\n-one\n-two\n-three\n+replaced"


async def test_update_file_semantics(ctx: ToolContext) -> None:
    out = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "2"}, ctx)
    assert out.is_error and "not been read" in out.content
    await ReadFile().run({"path": "a.txt"}, ctx)
    out = await UpdateFile().run({"path": "a.txt", "old_string": "zzz", "new_string": "2"}, ctx)
    assert out.is_error and "not found" in out.content
    out = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "two"}, ctx)
    assert out.is_error and "identical" in out.content
    out = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "TWO"}, ctx)
    # the summary and the hunk's range on the wire — where it landed, not the new text the model
    # just wrote — the hunk with its context lines for the frontends
    assert not out.is_error and out.content == "Updated a.txt (1 replacement, +1 -1)\n@@ -1,3 +1,3 @@"
    assert out.diff == "@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three"
    assert (ctx.root / "a.txt").read_text() == "one\nTWO\nthree\n"
    assert "does not exist" in (await UpdateFile().run({"path": "new.txt", "old_string": "a", "new_string": "b"}, ctx)).content
    # ambiguous match needs replace_all or more context
    (ctx.root / "c.txt").write_text("a\na\n")
    await ReadFile().run({"path": "c.txt"}, ctx)
    out = await UpdateFile().run({"path": "c.txt", "old_string": "a", "new_string": "b"}, ctx)
    assert out.is_error and "found 2 matches" in out.content
    out = await UpdateFile().run({"path": "c.txt", "old_string": "a", "new_string": "b", "replace_all": True}, ctx)
    assert not out.is_error and (ctx.root / "c.txt").read_text() == "b\nb\n"
    assert out.content.startswith("Updated c.txt (2 replacements, +2 -2)\n")


async def test_update_file_diff_is_cut_but_counts_everything(ctx: ToolContext) -> None:
    (ctx.root / "big.txt").write_text("".join(f"l{i}\n" for i in range(400)))
    await ReadFile().run({"path": "big.txt"}, ctx)
    out = await UpdateFile().run({"path": "big.txt", "old_string": "l", "new_string": "L"}, ctx)
    assert out.is_error  # 400 matches: replace_all is required, nothing was written
    out = await UpdateFile().run({"path": "big.txt", "old_string": "l", "new_string": "L", "replace_all": True}, ctx)
    lines = out.diff.splitlines()
    assert out.content.startswith("Updated big.txt (400 replacements, +400 -400)\n@@ ")  # the totals, then the ranges
    assert out.truncated and len(lines) == 101 and lines[-1].endswith("more lines)")  # the header and 100 cut hunks lines


async def test_update_file_detects_staleness(ctx: ToolContext) -> None:
    await ReadFile().run({"path": "a.txt"}, ctx)
    later = ctx.read_files[(ctx.root / "a.txt").resolve()] + 10
    os.utime(ctx.root / "a.txt", (later, later))
    out = await UpdateFile().run({"path": "a.txt", "old_string": "one", "new_string": "1"}, ctx)
    assert out.is_error and "modified since" in out.content
    assert "Cannot update" in (await UpdateFile().run({"path": "../x", "old_string": "a", "new_string": "b"}, ctx)).content


async def test_the_staleness_refusal_says_what_changed(ctx: ToolContext) -> None:
    """The mtime says when, not what; the usual cause is a formatter run between the Read and the
    Update. The refusal names the change: whitespace only (the words are the same — a formatter?), the
    first line that differs (so the re-read can start there), a grown or shrunk file (+N lines). The
    text as read is what it is compared with (`ToolContext.read_texts`)."""
    (ctx.root / "b.txt").write_text("def f(x):\n    return g(x, 1)\n")
    await ReadFile().run({"path": "b.txt"}, ctx)
    later = ctx.read_files[(ctx.root / "b.txt").resolve()] + 10
    # a formatter: the same words, another shape (re-indented, a line split at an operator)
    (ctx.root / "b.txt").write_text("def f(x):\n\treturn g(x,\n	       1)\n")
    os.utime(ctx.root / "b.txt", (later, later))
    out = await UpdateFile().run({"path": "b.txt", "old_string": "return g", "new_string": "return h"}, ctx)
    assert out.is_error and "whitespace only" in out.content and "formatter" in out.content
    # a real change: the first differing line, both ways
    (ctx.root / "b.txt").write_text("def f(x):\n    return g(x, 2)\n")
    os.utime(ctx.root / "b.txt", (later, later))
    out = await UpdateFile().run({"path": "b.txt", "old_string": "return g", "new_string": "return h"}, ctx)
    assert (
        out.is_error and "(line 2: '    return g(x, 1)' → '    return g(x, 2)')" in out.content
    )  # against the text as Read, not the last refusal
    # grown: the count (a pure append — the lines as read are still the file's first ones)
    (ctx.root / "b.txt").write_text("def f(x):\n    return g(x, 1)\n\n\ng = f\n")
    os.utime(ctx.root / "b.txt", (later, later))
    out = await UpdateFile().run({"path": "b.txt", "old_string": "return g", "new_string": "return h"}, ctx)
    assert out.is_error and "(+3 lines)" in out.content
    # a Write counts as a read of what it wrote: a later refusal describes from there
    (ctx.root / "c.txt").write_text("old\n")
    await ReadFile().run({"path": "c.txt"}, ctx)
    await WriteFile().run({"path": "c.txt", "content": "written\n"}, ctx)
    assert ctx.read_texts[(ctx.root / "c.txt").resolve()] == "written\n"


async def test_update_file_edits_apply_in_one_pass(ctx: ToolContext) -> None:
    (ctx.root / "d.txt").write_text("one\ntwo\nthree\nfour\n")
    await ReadFile().run({"path": "d.txt"}, ctx)
    edits = [{"old_string": "one", "new_string": "1"}, {"old_string": "four", "new_string": "4"}]
    out = await UpdateFile().run({"path": "d.txt", "edits": edits}, ctx)
    assert not out.is_error and out.content == "Updated d.txt (2 edits, +2 -2)\n@@ -1,4 +1,4 @@"
    assert "-one" in out.diff and "+4" in out.diff and (ctx.root / "d.txt").read_text() == "1\ntwo\nthree\n4\n"
    # one miss writes nothing: the error names the edit and shows the nearest lines — no Read for the retry
    edits = [{"old_string": "two", "new_string": "2"}, {"old_string": "thrae", "new_string": "3"}]
    out = await UpdateFile().run({"path": "d.txt", "edits": edits}, ctx)
    assert out.is_error and out.content.startswith("edits[1] old_string not found in d.txt; the closest line is 3")
    assert "     2\ttwo\n     3\tthree\n" in out.content and (ctx.root / "d.txt").read_text() == "1\ntwo\nthree\n4\n"
    out = await UpdateFile().run({"path": "d.txt", "edits": []}, ctx)
    assert out.is_error and "edits" in out.content
    out = await UpdateFile().run({"path": "d.txt", "old_string": "1", "new_string": "one", "edits": edits}, ctx)
    assert out.is_error and "not both" in out.content
    # the single form has the same error, with the nearest lines
    out = await UpdateFile().run({"path": "d.txt", "old_string": "too", "new_string": "2"}, ctx)
    assert out.is_error and "not found in d.txt; the closest line is 2" in out.content
    # an ambiguous anchor names its lines; overlapping edits are refused
    (ctx.root / "e.txt").write_text("a\nb\na\n")
    await ReadFile().run({"path": "e.txt"}, ctx)
    out = await UpdateFile().run({"path": "e.txt", "old_string": "a", "new_string": "x"}, ctx)
    assert out.is_error and "found 2 matches of old_string (lines 1, 3)" in out.content
    edits = [{"old_string": "a\nb", "new_string": "x"}, {"old_string": "b", "new_string": "y"}]
    out = await UpdateFile().run({"path": "e.txt", "edits": edits}, ctx)
    assert out.is_error and "overlap" in out.content and (ctx.root / "e.txt").read_text() == "a\nb\na\n"


async def test_a_missing_anchor_is_shown_where_it_stops_matching_the_file(ctx: ToolContext) -> None:
    """N4 of the gap list, by its experiment (2026-12-18, `notes/tools/edit_anchor_experiment.py`): of 172 recorded
    near-misses the anchor's first line was in the file for 106, and what differed was a later line — 43 within the
    three an excerpt could show, a long anchor's tail in the replay; only 17 had the first line's indentation off.
    The refusal centres its excerpt on the first line that differs and quotes the anchor's own; a first line off by
    indentation alone says so; a misspelt first line keeps the file's closest line."""
    text = "def f(x):\n    total = 0\n    for i in range(x):\n        total += i\n    return total\n"
    (ctx.root / "g.txt").write_text(text)
    await ReadFile().run({"path": "g.txt"}, ctx)

    async def miss(old: str) -> str:
        out = await UpdateFile().run({"path": "g.txt", "old_string": old, "new_string": "x"}, ctx)
        assert out.is_error and (ctx.root / "g.txt").read_text() == text  # one miss writes nothing
        return out.content

    tail = await miss("def f(x):\n    total = 0\n    for i in range(x):\n        total = total + x\n")
    assert tail.startswith(
        "old_string not found in g.txt; the anchor's first 3 lines are at 1-3; its next line differs from the file's 4 "
        "— the anchor says 'total = total + x' — copy the exact text (as Read shows it, whole lines):\n"
        "     2\t    total = 0\n     3\t    for i in range(x):\n     4\t        total += i\n     5\t    return total\n"
    )
    indent = await miss("  def f(x):\n    total = 0")
    assert indent.startswith("old_string not found in g.txt; the anchor's first line is line 1 with another indentation — copy")
    blank = await miss("def f(x):\n\n    total = 0")
    assert "; the anchor's first line is at 1; its next line differs from the file's 2 — the anchor's is blank — copy" in blank
    leading = await miss("\ndef f(x):\n    total = 0")
    assert leading.startswith(
        "old_string not found in g.txt; the anchor's lines are at 1-2; only the 1 blank line(s) it starts with are not "
        "the file's, drop them:\n     1\tdef f(x):\n     2\t    total = 0\n"
    )


async def test_update_file_skips_a_pair_that_changes_nothing(ctx: ToolContext) -> None:
    """A pair whose old_string and new_string are identical is left out and named, and the rest apply: until
    2026-12-09 it refused the whole call, and the batch retyped by hand was where an edit went missing. With
    nothing left to apply it is an error, as the single pair's always was."""
    (ctx.root / "f.txt").write_text("one\ntwo\nthree\n")
    await ReadFile().run({"path": "f.txt"}, ctx)
    edits = [
        {"old_string": "one", "new_string": "1"},
        {"old_string": "two", "new_string": "two"},
        {"old_string": "three", "new_string": "3"},
    ]
    out = await UpdateFile().run({"path": "f.txt", "edits": edits}, ctx)
    assert not out.is_error and (ctx.root / "f.txt").read_text() == "1\ntwo\n3\n"
    assert out.content == (
        "Updated f.txt (2 edits, +2 -2)\n@@ -1,3 +1,3 @@\n(edits[1] not applied: old_string and new_string are identical)"
    )
    assert out.summary == "Updated f.txt (2 edits, +2 -2) · edits[1] skipped (identical strings)"
    out = await UpdateFile().run({"path": "f.txt", "edits": [{"old_string": "two", "new_string": "two"}]}, ctx)
    assert out.is_error and "edits[0]: old_string and new_string are identical" in out.content
    assert (ctx.root / "f.txt").read_text() == "1\ntwo\n3\n"


async def test_list_dir(ctx: ToolContext) -> None:
    out = await ListDir().run({}, ctx)
    assert out.content.splitlines() == ["a.txt", "bin.dat", "sub/"]
    assert ".git" not in out.content
    out = await ListDir().run({"path": "sub"}, ctx)
    assert "b.txt" in out.content
    assert "not a directory" in (await ListDir().run({"path": "a.txt"}, ctx)).content


async def test_seed_read_files_registers_what_the_transcript_read_while_it_matches(ctx: ToolContext) -> None:
    """A resumed session's read-before-write guard starts empty; the transcript's Read and Write
    results refill it for the files that still hold what the model saw — a whole read, the region of
    a partial one, a Write's content — and skip the rest (a changed file, an error, a truncated read)."""
    (ctx.root / "sub" / "b.txt").write_text("x\ny\n")  # two lines, so a one-line read is partial
    whole = await ReadFile().run({"path": "a.txt"}, ctx)
    partial = await ReadFile().run({"path": "sub/b.txt", "offset": 1, "limit": 1}, ctx)
    assert "[Read: showing lines 1-1 of 2" in partial.content  # the note names its tool: never the next block's header
    written = await WriteFile().run({"path": "w.txt", "content": "new\n"}, ctx)
    assert not written.is_error
    messages = [
        Message(
            role=Role.ASSISTANT,
            content=[
                ToolUseBlock("r1", "Read", {"path": "a.txt"}),
                ToolUseBlock("r2", "read_file", {"path": str(ctx.root / "sub" / "b.txt"), "offset": 1, "limit": 1}),
                ToolUseBlock("w1", "Write", {"path": "w.txt", "content": "new\n"}),
                ToolUseBlock("e1", "Read", {"path": "a.txt"}),
            ],
        ),
        user_message(
            blocks=[
                ToolResultBlock("r1", whole.content),
                ToolResultBlock("r2", partial.content),
                ToolResultBlock("w1", written.content),
                ToolResultBlock("e1", "File does not exist: a.txt", True),
            ]
        ),
    ]
    fresh = ToolContext(root=ctx.root, write_roots=ctx.write_roots)
    assert fresh.read_files == {}
    assert seed_read_files(fresh, messages) == 3
    a, b, w = (ctx.root / "a.txt").resolve(), (ctx.root / "sub" / "b.txt").resolve(), (ctx.root / "w.txt").resolve()
    assert set(fresh.read_files) == {a, b, w} and fresh.read_files[a] == a.stat().st_mtime
    # the seeded guard is the live one: an Update goes through, and a change after the seeding trips it
    out = await UpdateFile().run({"path": "w.txt", "old_string": "new", "new_string": "newer"}, fresh)
    assert not out.is_error and w.read_text() == "newer\n"
    later = fresh.read_files[a] + 10
    os.utime(a, (later, later))
    out = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "2"}, fresh)
    assert out.is_error and "modified since" in out.content
    # a file that no longer holds what the transcript read is not registered at all: a.txt changed
    # on disk, w.txt was edited through the tool since — only b.txt's region still matches
    (ctx.root / "a.txt").write_text("changed\n")
    again = ToolContext(root=ctx.root, write_roots=ctx.write_roots)
    assert seed_read_files(again, messages) == 1 and set(again.read_files) == {b}
    out = await UpdateFile().run({"path": "a.txt", "old_string": "changed", "new_string": "x"}, again)
    assert out.is_error and "not been read" in out.content
    out = await UpdateFile().run({"path": "sub/b.txt", "old_string": "y", "new_string": "Y"}, again)
    assert not out.is_error and b.read_text() == "x\nY\n"
    # a region stops counting once the file grew past the line count Read reported
    b.write_text("x\nY\nz\n")
    grown = ToolContext(root=ctx.root, write_roots=ctx.write_roots)
    assert seed_read_files(grown, messages) == 0 and grown.read_files == {}


def test_seed_read_files_skips_truncated_and_foreign_results(ctx: ToolContext) -> None:
    rows = "\n".join(f"{i:>6}\tline {i}" for i in range(1, 4))
    cut = f"{rows}\n… [1000 chars truncated] …\n   900\tline 900\n[Read: output truncated; continue with offset=2]"
    messages = [
        Message(role=Role.ASSISTANT, content=[ToolUseBlock("t", "Read", {"path": "a.txt"})]),
        user_message(blocks=[ToolResultBlock("t", cut, truncated=True)]),
        Message(role=Role.ASSISTANT, content=[ToolUseBlock("g", "Grep", {"pattern": "one"})]),
        user_message(blocks=[ToolResultBlock("g", "     1\tone")]),
    ]
    assert seed_read_files(ToolContext(root=ctx.root), messages) == 0


async def test_seed_read_files_follows_the_sessions_edits(ctx: ToolContext) -> None:
    """The restart case: Read, Update, (the process restarts), Update again. The replay applies the
    transcript's own edits to the lines the Read showed, so the file counts as read while the disk
    holds that result. A file changed on disk since is left out; so is an edit after a partial read,
    whose unseen lines no one can vouch for."""
    read = await ReadFile().run({"path": "a.txt"}, ctx)
    edits = [{"old_string": "one", "new_string": "1"}]
    first = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "2"}, ctx)
    second = await UpdateFile().run({"path": "a.txt", "edits": edits}, ctx)
    assert not first.is_error and not second.is_error and (ctx.root / "a.txt").read_text() == "1\n2\nthree\n"
    messages = [
        Message(
            role=Role.ASSISTANT,
            content=[
                ToolUseBlock("r", "Read", {"path": "a.txt"}),
                ToolUseBlock("u1", "Update", {"path": "a.txt", "old_string": "two", "new_string": "2"}),
                ToolUseBlock("u2", "Update", {"path": "a.txt", "edits": edits}),
            ],
        ),
        user_message(
            blocks=[ToolResultBlock("r", read.content), ToolResultBlock("u1", first.content), ToolResultBlock("u2", second.content)]
        ),
    ]
    fresh = ToolContext(root=ctx.root, write_roots=ctx.write_roots)
    assert seed_read_files(fresh, messages) == 1
    out = await UpdateFile().run({"path": "a.txt", "old_string": "three", "new_string": "3"}, fresh)
    assert not out.is_error and (ctx.root / "a.txt").read_text() == "1\n2\n3\n"
    # changed on disk since (a formatter, an append): not registered, the Read is due
    (ctx.root / "a.txt").write_text("1\n2\n3\n")
    again = ToolContext(root=ctx.root, write_roots=ctx.write_roots)
    assert seed_read_files(again, messages) == 0 and again.read_files == {}
    out = await UpdateFile().run({"path": "a.txt", "old_string": "2", "new_string": "two"}, again)
    assert out.is_error and "not been read" in out.content
    # an edit after a partial read: the lines the read did not show are unknown. The region alone,
    # with the file unchanged since, does count
    (ctx.root / "p.txt").write_text("a\nb\nc\nd\n")
    part = await ReadFile().run({"path": "p.txt", "offset": 1, "limit": 2}, ctx)
    assert "of 4" in part.content
    read_call = Message(role=Role.ASSISTANT, content=[ToolUseBlock("pr", "Read", {"path": "p.txt", "offset": 1, "limit": 2})])
    region = [read_call, user_message(blocks=[ToolResultBlock("pr", part.content)])]
    assert seed_read_files(ToolContext(root=ctx.root), region) == 1
    upd = await UpdateFile().run({"path": "p.txt", "old_string": "b", "new_string": "B"}, ctx)
    assert not upd.is_error
    partial = [
        Message(
            role=Role.ASSISTANT,
            content=[*read_call.content, ToolUseBlock("pu", "Update", {"path": "p.txt", "old_string": "b", "new_string": "B"})],
        ),
        user_message(blocks=[ToolResultBlock("pr", part.content), ToolResultBlock("pu", upd.content)]),
    ]
    assert seed_read_files(ToolContext(root=ctx.root), partial) == 0


async def test_update_file_keeps_every_hunk_range_past_the_cut(ctx: ToolContext) -> None:
    """Forty scattered edits make more hunk lines than the frontends' diff shows; the model's ranges
    are read before that cut, so every one of them is named."""
    (ctx.root / "many.txt").write_text("".join(f"x{i:02d} {k}\n" for i in range(40) for k in range(8)) + "end\n")
    await ReadFile().run({"path": "many.txt"}, ctx)
    edits = [{"old_string": f"x{i:02d} 7", "new_string": f"set {i:02d}"} for i in range(40)]
    out = await UpdateFile().run({"path": "many.txt", "edits": edits}, ctx)
    headers = out.content.split("\n")[1:]
    assert not out.is_error and len(headers) == 40 and all(h.startswith("@@") for h in headers)
    assert out.truncated and len(out.diff.splitlines()) == 101 and out.diff.endswith("more lines)")
    assert out.diff.count("\n@@") + 1 == 12  # the cut copy keeps only the first hunks (9 lines a replacement)


async def test_read_cuts_a_long_line_and_says_so(ctx: ToolContext) -> None:
    """A quarter of the shell's range prints piped the range into `cut` (2026-12-05): a 3,000-char
    line is a wall of `x` in a 140-column file. `Read` cuts at `width` and marks the cut with `…` —
    never silently, an anchor must be copied whole; a cut line is not an anchor."""
    (ctx.root / "long.py").write_text("ok\n" + "x" * 3000 + "\n")
    out = await ReadFile().run({"path": "long.py"}, ctx)
    rows = out.content.split("\n")
    assert len(rows[1]) == 2000 + len("     2\t") + 1 and rows[1].endswith("…") and rows[0].endswith("ok")
    out = await ReadFile().run({"path": "long.py", "width": 40}, ctx)
    assert out.content.split("\n")[1].endswith("x" * 31 + "…") and len(out.content.split("\n")[1]) == 40 + len("     2\t") + 1
    out = await ReadFile().run({"path": "long.py", "width": 3}, ctx)
    assert out.is_error and "width must be at least 8" in out.content


async def test_read_greps_within_the_range_in_place(ctx: ToolContext) -> None:
    """`sed -n 400,460p f.py | rg -n x` was 88 shell calls: a search inside one file. `grep` keeps
    the matching lines of the range, their numbers the file's — so the hit is an anchor's address."""
    (ctx.root / "f.py").write_text(
        "".join(f"line {i}\n" for i in range(1, 1001))
        + """def wanted():
    return 4
"""
    )
    out = await ReadFile().run({"path": "f.py", "offset": 100, "limit": 420, "grep": r"^def "}, ctx)
    assert out.content == "No lines 100-519 of f.py match '^def '" and not out.is_error  # the range named, so the next range is obvious
    out = await ReadFile().run({"path": "f.py", "offset": 400, "limit": 602, "grep": r"^def "}, ctx)
    assert out.content.startswith("  1001\tdef wanted():\n") and "line 400" not in out.content  # the match alone, its number the file's
    assert "[Read: searched lines 400-1001 of 1002; continue with offset=1002]" in out.content  # the range searched, not the matches
    out = await ReadFile().run({"path": "f.py", "offset": 400, "limit": 620, "grep": r"^def "}, ctx)
    assert out.content == "  1001\tdef wanted():\n"  # a range through the file's end has nothing to continue
    out = await ReadFile().run({"path": "f.py", "grep": "return 4"}, ctx)
    assert out.content == "  1002\t    return 4\n"  # the match alone, its number the file's, its indentation verbatim
    out = await ReadFile().run({"path": "f.py", "offset": 1, "limit": 10, "grep": "wanted"}, ctx)
    assert not out.is_error and out.content == "No lines 1-10 of f.py match 'wanted'"
    out = await ReadFile().run({"path": "f.py", "grep": "("}, ctx)
    assert out.is_error and "Invalid regular expression" in out.content


async def test_read_bytes_shows_the_exact_bytes_and_a_sha256(ctx: ToolContext) -> None:
    """19 % of the shell's file prints were fingerprints and byte views (`md5`, `od -c`, `cat -A`):
    trailing whitespace, tabs against spaces, a file's identity. `bytes` is the hex view with its
    offsets, and the summary carries the sha256 of the whole file; a binary is readable this way."""
    data = b"a  b\t\xc3\xa9\n \n" + b"\x00\x01"
    (ctx.root / "w.txt").write_bytes(data)
    out = await ReadFile().run({"path": "w.txt"}, ctx)
    assert out.is_error and "binary" in out.content  # the text view refuses a NUL, as before
    out = await ReadFile().run({"path": "w.txt", "bytes": True}, ctx)
    import hashlib

    assert (
        not out.is_error
        and out.summary.startswith("w.txt: 12 bytes, sha256 ")
        and out.summary[24:40] == hashlib.sha256(data).hexdigest()[:16]
    )
    rows = out.content.split("\n")
    assert (
        rows[0] == "00000000  61 20 20 62 09 c3 a9 0a 20 0a 00 01              |a  b···· ···|"
    )  # the offset, 16 in hex, the printable: a tab is 09, é is c3 a9, NUL and 01 are ·
