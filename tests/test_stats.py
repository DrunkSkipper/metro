"""`metro stats` over the records' tool names (`stats.norm`): the renames, and one row for what is no tool."""

from __future__ import annotations

from pathlib import Path

from conftest import FakeProvider

from metro.app import build_runtime
from metro.config import Config
from metro.stats import NOT_A_TOOL, norm


def test_the_old_spellings_are_theirs_and_what_is_no_tool_is_one_row() -> None:
    """`glob` and `list_dir` were rows beside `Glob` and `List_dir`; a degenerate response's leftovers
    (`Bashashort`, `B Russia`) were dozens — each its own tool, with its own count (2026-12-12)."""
    assert norm("glob") == "Glob" and norm("list_dir") == "List_dir" and norm("bash") == "Bash"
    assert norm("Bash") == "Bash" and norm("mcp__gitlab__get_merge_request") == "mcp__gitlab__get_merge_request"
    assert norm("Bashashort") == norm("B Russia") == norm("Bash血的") == norm(None) == NOT_A_TOOL


async def test_the_known_tools_are_the_runtime_s(tmp_path: Path) -> None:
    """`stats.TOOLS` is a list by hand: a tool added to the runtime and not here would fold into `(not a tool)`."""
    rt = build_runtime(Config(no_mcp=True), tmp_path, provider=FakeProvider([]))
    try:
        from metro.stats import TOOLS

        assert {name for name in rt.loop.tools.names() if not name.startswith("mcp__")} <= TOOLS
    finally:
        await rt.aclose("test")
