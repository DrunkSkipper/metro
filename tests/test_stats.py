"""`metro stats` over the records' tool names (`stats.norm`): the renames, and one row for what is no tool."""

from __future__ import annotations

import json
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
    """`stats.TOOLS` is a list by hand: a tool added to the runtime and not here would fold into `(not a tool)`.
    With every conditional tool switched on — `Diagnostics` rides only where a project declares the command —
    so a tool that is not always registered is held here too (N8 was the first such, 2026-12-19)."""
    (tmp_path / ".metro").mkdir(exist_ok=True)
    (tmp_path / ".metro" / "settings.json").write_text(json.dumps({"diagnostics": "true {file}"}))
    rt = build_runtime(Config(no_mcp=True), tmp_path, provider=FakeProvider([]), trusted=True)
    try:
        from metro.stats import TOOLS

        assert {name for name in rt.loop.tools.names() if not name.startswith("mcp__")} <= TOOLS
    finally:
        await rt.aclose("test")


async def test_unchecked_edits_are_counted_only_where_the_session_names_a_check(tmp_path: Path) -> None:
    """N3's number, over the records: the live row's fold (`recap.edit_unchecked`) — of the turns that edited, those
    whose last edit no passed check followed, and only in sessions that declare a check."""
    from conftest import Call, FakeTool, Say, collect, make_loop

    from metro.prompts import environment_block
    from metro.stats import summary

    named = environment_block(tmp_path, check="make check")  # the prompt is the witness: the header has no key for it
    unchecked = make_loop(FakeProvider([Call("Update", {"text": "a"}), Say("done")]), tmp_path, tools=[FakeTool("Update")])
    await collect(unchecked, "edit")
    unchecked.session.append("prompt", system_prompt=named, check="make check")  # as `/trust` records it

    class Check(FakeTool):  # named for the rule (`Bash` is what a check is read by), its schema the command's
        def __init__(self) -> None:
            super().__init__("Bash", output="ok")
            self.input_schema = {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}

    checked = make_loop(
        FakeProvider([Call("Update", {"text": "a"}), Call("Bash", {"command": "make check"}), Say("done")]),
        tmp_path,
        tools=[FakeTool("Update"), Check()],
    )
    await collect(checked, "edit and check")
    checked.session.append("prompt", system_prompt=named, check="make check")
    quiet = make_loop(FakeProvider([Call("Update", {"text": "a"}), Say("done")]), tmp_path, tools=[FakeTool("Update")])
    await collect(quiet, "edit")  # no check named: not counted
    for loop in (unchecked, checked, quiet):
        loop.session.close()  # the transcript is flushed by its close
    text = summary()  # over the test's own METRO_DIR
    assert "edits unchecked: 1 of 2 turns that edited ended with the last edit unchecked" in text
    assert "agents unchecked · prompt)" in summary(verbose=True)
