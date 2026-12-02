"""glob/Grep: caps, skipped dirs, rg vs pure-Python fallback, the tool names."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from metro.tools import ToolContext
from metro.tools.search import Glob, Grep


def test_tool_names() -> None:
    """`Grep` in Claude Code's casing (hook matchers, habits); `glob` as before."""
    assert Grep.name == "Grep" and Glob.name == "glob"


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
    out = await Glob().run({"pattern": "/absolute"}, ctx)
    assert out.is_error and "Invalid glob" in out.content
    for i in range(250):
        (ctx.root / f"f{i:03}.txt").write_text("")
    out = await Glob().run({"pattern": "f*.txt"}, ctx)
    assert out.content.count("\n") == 200 and "50 more" in out.content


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


async def test_grep_respects_max_results(ctx: ToolContext) -> None:
    (ctx.root / "many.txt").write_text("\n".join(f"line {i} hit" for i in range(50)))
    out = await Grep().run({"pattern": "hit", "glob": "many.txt", "max_results": 5}, ctx)
    assert out.content.count(":") >= 5 and "showing 5 matches" in out.content
