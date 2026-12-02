"""File tools against a tmp working directory: numbering, limits, confinement, read-before-edit."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from metro.tools import ToolContext
from metro.tools.files import ListDir, ReadFile, UpdateFile, WriteFile, builtin_tools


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
    assert [t.name for t in builtin_tools()] == ["Read", "Write", "Update", "list_dir"]


async def test_write_confined_to_roots(ctx: ToolContext, tmp_path: Path) -> None:
    out = await WriteFile().run({"path": "sub/new/c.txt", "content": "hi\n"}, ctx)
    assert not out.is_error and (tmp_path / "sub" / "new" / "c.txt").read_text() == "hi\n"
    assert out.content == "Created sub/new/c.txt (1 line)"  # a new file: nothing to diff
    out = await WriteFile().run({"path": "../escape.txt", "content": "x"}, ctx)
    assert out.is_error and "escapes" in out.content
    out = await WriteFile().run({"path": str(tmp_path.parent / "abs.txt"), "content": "x"}, ctx)
    assert out.is_error and "escapes" in out.content
    out = await WriteFile().run({"path": "mem/notes.md", "content": "ok"}, ctx)
    assert not out.is_error and (tmp_path / "mem" / "notes.md").read_text() == "ok"


async def test_write_requires_read_for_existing(ctx: ToolContext) -> None:
    out = await WriteFile().run({"path": "a.txt", "content": "replaced\n"}, ctx)
    assert out.is_error and "not been read" in out.content
    assert "Write creates it" in (await UpdateFile().run({"path": "missing.txt", "old_string": "a", "new_string": "b"}, ctx)).content
    await ReadFile().run({"path": "a.txt"}, ctx)
    out = await WriteFile().run({"path": "a.txt", "content": "replaced\n"}, ctx)
    # replacing a file answers with the summary line and the diff against what was there
    assert not out.is_error and out.content.startswith("Updated a.txt (+1 -3)\n@@ -1,3 +1 @@\n")
    assert "-two" in out.content and "+replaced" in out.content


async def test_update_file_semantics(ctx: ToolContext) -> None:
    out = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "2"}, ctx)
    assert out.is_error and "not been read" in out.content
    await ReadFile().run({"path": "a.txt"}, ctx)
    out = await UpdateFile().run({"path": "a.txt", "old_string": "zzz", "new_string": "2"}, ctx)
    assert out.is_error and "not found" in out.content
    out = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "two"}, ctx)
    assert out.is_error and "identical" in out.content
    out = await UpdateFile().run({"path": "a.txt", "old_string": "two", "new_string": "TWO"}, ctx)
    # the summary, then the hunk with its context lines — what changed, not the new text
    assert not out.is_error and out.content == ("Updated a.txt (1 replacement, +1 -1)\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three")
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
    lines = out.content.splitlines()
    assert lines[0] == "Updated big.txt (400 replacements, +400 -400)"  # the totals are whole
    assert out.truncated and len(lines) == 102 and lines[-1].endswith("more lines)")


async def test_update_file_detects_staleness(ctx: ToolContext) -> None:
    await ReadFile().run({"path": "a.txt"}, ctx)
    later = ctx.read_files[(ctx.root / "a.txt").resolve()] + 10
    os.utime(ctx.root / "a.txt", (later, later))
    out = await UpdateFile().run({"path": "a.txt", "old_string": "one", "new_string": "1"}, ctx)
    assert out.is_error and "modified since" in out.content
    assert "Cannot update" in (await UpdateFile().run({"path": "../x", "old_string": "a", "new_string": "b"}, ctx)).content


async def test_list_dir(ctx: ToolContext) -> None:
    out = await ListDir().run({}, ctx)
    assert out.content.splitlines() == ["a.txt", "bin.dat", "sub/"]
    assert ".git" not in out.content
    out = await ListDir().run({"path": "sub"}, ctx)
    assert "b.txt" in out.content
    assert "not a directory" in (await ListDir().run({"path": "a.txt"}, ctx)).content
