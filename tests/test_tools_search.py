"""glob/Grep: caps, skipped dirs, rg vs pure-Python fallback, the tool names."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from metro.tools import ToolContext
from metro.tools.search import MAX_CONTEXT, Glob, Grep


def test_tool_names() -> None:
    """`Grep` in Claude Code's casing (hook matchers, habits); `Glob` since 2026-12-11 — a tool's name starts
    with a capital (`List_dir` too; the user's rule), where `glob` was lowercase until then."""
    assert Grep.name == "Grep" and Glob.name == "Glob"


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    src = tmp_path / "src"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "a.py").write_text("def foo():\n    return 'Alpha'\n")
    (src / "b.py").write_text("alpha = 1\nbeta = 2\n")
    (src / "big.dat").write_bytes(b"x" * (1024 * 1024 + 10))
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)
    (tmp_path / "node_modules" / "dep" / "a.js").write_text("alpha\n")
    (tmp_path / "notes.md").write_text("no match here\n")
    return ToolContext(root=tmp_path, write_roots=[tmp_path])


async def test_glob_sorted_capped_and_skipping(ctx: ToolContext) -> None:
    out = await Glob().run({"pattern": "**/*.py"}, ctx)
    assert out.content.splitlines() == ["src/b.py", "src/pkg/a.py"]
    out = await Glob().run({"pattern": "**/*"}, ctx)
    assert "node_modules" not in out.content and "big.dat" in out.content
    out = await Glob().run({"pattern": "*.py"}, ctx)
    assert out.content.startswith("No files match")
    for i in range(250):
        (ctx.root / f"f{i:03}.txt").write_text("")
    out = await Glob().run({"pattern": "f*.txt"}, ctx)
    assert out.content.count("\n") == 200 and "50 more" in out.content


async def test_an_absolute_pattern_is_searched_from_where_it_points(ctx: ToolContext) -> None:
    """Until 2026-12-11 an absolute pattern got pathlib's "Non-relative patterns are unsupported" — while
    `Read`, `Grep` and `List_dir` take an absolute path, so a memory directory outside the working one
    could be listed by none of them (pt-ngfw, that day). The matches come back as the pattern spelled
    them: absolute."""
    out = await Glob().run({"pattern": f"{ctx.root}/src/**/*.py"}, ctx)
    assert out.content.splitlines() == [str(ctx.root / "src" / "b.py"), str(ctx.root / "src" / "pkg" / "a.py")]
    out = await Glob().run({"pattern": f"{ctx.root}/src/b*.py"}, ctx)  # a name that begins in its last component
    assert out.content == str(ctx.root / "src" / "b.py")
    out = await Glob().run({"pattern": f"{ctx.root}/notes.md"}, ctx)  # no wildcard: the one file it names
    assert out.content == str(ctx.root / "notes.md")
    out = await Glob().run({"pattern": f"{ctx.root}/nope/*.py"}, ctx)
    assert out.is_error and "Not a directory" in out.content
    out = await Glob().run({"pattern": "/absolute"}, ctx)  # nothing there: no match, and no error
    assert not out.is_error and out.content.startswith("No files match")
    out = await Glob().run({"pattern": ""}, ctx)
    assert out.is_error and "Invalid glob" in out.content


@pytest.mark.parametrize("use_rg", [True, False])
async def test_grep_content_and_files_modes(ctx: ToolContext, monkeypatch: pytest.MonkeyPatch, use_rg: bool) -> None:
    real = shutil.which("rg")
    if use_rg and not real:
        pytest.skip("rg not installed")
    if not use_rg:
        monkeypatch.setattr("shutil.which", lambda name: None if name == "rg" else shutil.which(name))
    out = await Grep().run({"pattern": "alpha"}, ctx)
    assert not out.is_error
    assert "src/b.py:1:alpha = 1" in out.content
    assert "node_modules" not in out.content and "return 'Alpha'" not in out.content
    out = await Grep().run({"pattern": "alpha", "ignore_case": True, "glob": "*.py"}, ctx)
    assert "src/pkg/a.py:2:    return 'Alpha'" in out.content
    out = await Grep().run({"pattern": "alpha", "output_mode": "files_with_matches"}, ctx)
    assert out.content.splitlines() == ["src/b.py"]
    out = await Grep().run({"pattern": "alpha", "path": "src/b.py"}, ctx)
    assert "1:alpha = 1" in out.content
    out = await Grep().run({"pattern": "nothing-matches-this"}, ctx)
    assert out.content.startswith("No matches")
    out = await Grep().run({"pattern": "("}, ctx)
    assert out.is_error and "Invalid regular expression" in out.content
    out = await Grep().run({"pattern": "x", "max_results": 0}, ctx)
    assert out.is_error


@pytest.mark.parametrize("use_rg", [True, False])
async def test_grep_context_lines_the_same_on_rg_and_the_fallback(ctx: ToolContext, monkeypatch: pytest.MonkeyPatch, use_rg: bool) -> None:
    """`context` adds that many lines before and after each match, a '-' before a context line's text —
    the lines around a hit without another read (`sed -n X,Yp file | rg` was 112 shell calls with
    -A/-B/-C in four days). One contract for both paths: rg's JSON events interleave match and
    context in file order; the fallback builds the same rows."""
    real = shutil.which("rg")
    if use_rg and not real:
        pytest.skip("rg not installed")
    if not use_rg:
        monkeypatch.setattr("shutil.which", lambda name: None if name == "rg" else shutil.which(name))
    (ctx.root / "ctx.py").write_text("a\nb\nKEY\nc\nd\nKEY2\ne\n")
    out = await Grep().run({"pattern": "KEY", "path": "ctx.py", "context": 1}, ctx)
    rows = out.content.splitlines()
    assert [r.split(":", 2)[1:] for r in rows] == [
        ["2", "-b"],
        ["3", "KEY"],
        ["4", "-c"],
        ["5", "-d"],
        ["6", "KEY2"],
        ["7", "-e"],
    ]
    out = await Grep().run({"pattern": "KEY", "path": "ctx.py", "context": 0}, ctx)
    assert out.content.splitlines() == ["ctx.py:3:KEY", "ctx.py:6:KEY2"]  # none asked, none shown
    out = await Grep().run({"pattern": "KEY", "path": "ctx.py", "context": MAX_CONTEXT + 1}, ctx)
    assert out.is_error and "context must be" in out.content


async def test_grep_respects_max_results(ctx: ToolContext) -> None:
    (ctx.root / "many.txt").write_text("\n".join(f"line {i} hit" for i in range(50)))
    out = await Grep().run({"pattern": "hit", "glob": "many.txt", "max_results": 5}, ctx)
    assert out.content.count(":") >= 5 and "showing 5 matches" in out.content
