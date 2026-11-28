"""File tools against a tmp working directory: numbering, limits, confinement, read-before-edit."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from metro.tools import ToolContext
from metro.tools.files import EditFile, ListDir, ReadFile, WriteFile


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


async def test_write_file_confined_to_roots(ctx: ToolContext, tmp_path: Path) -> None:
    out = await WriteFile().run({"path": "sub/new/c.txt", "content": "hi\n"}, ctx)
    assert not out.is_error and (tmp_path / "sub" / "new" / "c.txt").read_text() == "hi\n"
    out = await WriteFile().run({"path": "../escape.txt", "content": "x"}, ctx)
    assert out.is_error and "escapes" in out.content
    out = await WriteFile().run({"path": str(tmp_path.parent / "abs.txt"), "content": "x"}, ctx)
    assert out.is_error and "escapes" in out.content
    out = await WriteFile().run({"path": "mem/notes.md", "content": "ok"}, ctx)
    assert not out.is_error and (tmp_path / "mem" / "notes.md").read_text() == "ok"


async def test_write_file_requires_read_for_existing(ctx: ToolContext) -> None:
    out = await WriteFile().run({"path": "a.txt", "content": "replaced\n"}, ctx)
    assert out.is_error and "not been read" in out.content
    await ReadFile().run({"path": "a.txt"}, ctx)
    out = await WriteFile().run({"path": "a.txt", "content": "replaced\n"}, ctx)
    assert not out.is_error and "1 lines" in out.content


async def test_edit_file_semantics(ctx: ToolContext) -> None:
    out = await EditFile().run({"path": "a.txt", "old_string": "two", "new_string": "2"}, ctx)
    assert out.is_error and "not been read" in out.content
    await ReadFile().run({"path": "a.txt"}, ctx)
    out = await EditFile().run({"path": "a.txt", "old_string": "zzz", "new_string": "2"}, ctx)
    assert out.is_error and "not found" in out.content
    out = await EditFile().run({"path": "a.txt", "old_string": "two", "new_string": "two"}, ctx)
    assert out.is_error and "identical" in out.content
    out = await EditFile().run({"path": "a.txt", "old_string": "two", "new_string": "TWO"}, ctx)
    assert (
        not out.is_error and "replaced 1 occurrence" in out.content and "     2\tTWO" in out.content
    )
    assert (ctx.root / "a.txt").read_text() == "one\nTWO\nthree\n"
    # ambiguous match needs replace_all or more context
    (ctx.root / "c.txt").write_text("a\na\n")
    await ReadFile().run({"path": "c.txt"}, ctx)
    out = await EditFile().run({"path": "c.txt", "old_string": "a", "new_string": "b"}, ctx)
    assert out.is_error and "found 2 matches" in out.content
    out = await EditFile().run(
        {"path": "c.txt", "old_string": "a", "new_string": "b", "replace_all": True}, ctx
    )
    assert not out.is_error and (ctx.root / "c.txt").read_text() == "b\nb\n"


async def test_edit_file_detects_staleness(ctx: ToolContext) -> None:
    await ReadFile().run({"path": "a.txt"}, ctx)
    later = ctx.read_files[(ctx.root / "a.txt").resolve()] + 10
    os.utime(ctx.root / "a.txt", (later, later))
    out = await EditFile().run({"path": "a.txt", "old_string": "one", "new_string": "1"}, ctx)
    assert out.is_error and "modified since" in out.content
    assert (
        "Cannot edit"
        in (
            await EditFile().run({"path": "../x", "old_string": "a", "new_string": "b"}, ctx)
        ).content
    )


async def test_list_dir(ctx: ToolContext) -> None:
    out = await ListDir().run({}, ctx)
    assert out.content.splitlines() == ["a.txt", "bin.dat", "sub/"]
    assert ".git" not in out.content
    out = await ListDir().run({"path": "sub"}, ctx)
    assert "b.txt" in out.content
    assert "not a directory" in (await ListDir().run({"path": "a.txt"}, ctx)).content
