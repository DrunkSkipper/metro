"""The queue picker (`/queue`): what waits behind the turn — a prompt handed to it and not yet shown to the
model, or an input queued for after it — listed, edited in place, dropped, cleared. The real key path is
`test_pty.py`'s; these drive the picker's methods through the driver."""

from __future__ import annotations

import io
from pathlib import Path

from conftest import ScriptedRepl, driver

from metro.config import Config
from metro.types import ToolOutput


def _repl(tmp_path: Path) -> tuple[ScriptedRepl, io.StringIO]:
    out = io.StringIO()
    repl = ScriptedRepl(Config(no_mcp=True), tmp_path, script=[""], out=out, history=None)
    repl.rt.loop.inject("first thought")  # handed to the turn: item 1
    repl._injected_raw["first thought"] = "first thought"
    for text in ("/usage", "two"):  # queued for after it: items 2 and 3
        repl._enqueue(text)
    return repl, out


async def test_the_picker_lists_edits_in_place_and_drops(tmp_path: Path) -> None:
    """The user, 2026-12-12: "add a feature to edit queued prompt messages" — and chose a picker. `/queue` opens
    it on the first item; enter puts the picked one on the prompt line as `/queue edit <n> <text>` (the line is
    the editor); the command, sent, changes the item in its place and opens the list again on it. The picker's x
    drops the picked item — either kind — and the toolbar's count follows the queue."""
    repl, out = _repl(tmp_path)
    d = driver(repl)
    assert await d.run_input("/queue") is False and repl.queue_pick == 0
    assert repl._queue_items() == [("in", 0, "first thought"), ("q", 0, "/usage"), ("q", 1, "two")]  # the kinds by name (N10)
    d.queue_move(1)
    assert repl.queue_pick == 1
    d.queue_enter()
    assert repl.queue_pick is None and repl.pt.default_buffer.text == "/queue edit 2 /usage"
    repl.pt.default_buffer.reset()  # the line is the editor: what it holds when sent is the command
    assert await d.run_input("/queue edit 2 /usage --verbose") is False
    assert list(repl.queue) == ["/usage --verbose", "two"] and repl.queue_pick == 1  # in its place; the list again on it
    assert "queue: item 2 → /usage --verbose" in out.getvalue()
    d.queue_drop()
    assert list(repl.queue) == ["two"] and repl.queue_pick == 0 and repl.model.queued == 1
    d.queue_drop()  # the first kind: taken back before the model reads it
    assert repl.rt.loop.pending_injections == [] and repl._injected_raw == {} and list(repl.queue) == ["two"]
    d.queue_close()
    assert repl.queue_pick is None


async def test_the_commands_without_the_picker(tmp_path: Path) -> None:
    """`edit <n> <text>`, `drop <n>`, `list` and `clear` are the picker's acts on the command line; a number
    that names nothing is said, never a silence."""
    repl, out = _repl(tmp_path)
    d = driver(repl)
    assert await d.run_input("/queue list") is False
    listed = [ln for ln in out.getvalue().splitlines() if ln[:1].isdigit()]
    assert [ln.split("  (")[0] for ln in listed] == ["1. first thought", "2. /usage", "3. two"]
    assert "(" in listed[0] and ")" in listed[0] and "(" not in listed[1]  # the first kind carries its note, as the bare form once did
    assert await d.run_input("/queue edit 1 a second thought") is False
    assert repl.rt.loop.pending_injections == ["a second thought"] and repl._injected_raw == {"a second thought": "a second thought"}
    assert await d.run_input("/queue edit 9 nowhere") is False and "no item 9" in out.getvalue()
    assert await d.run_input("/queue edit 3") is False and "usage: /queue edit" in out.getvalue()
    assert await d.run_input("/queue drop 3") is False and list(repl.queue) == ["/usage"] and repl.model.queued == 1
    assert await d.run_input("/queue drop x") is False and "usage: /queue" in out.getvalue()
    assert await d.run_input("/queue clear") is False and list(repl.queue) == [] and repl.rt.loop.pending_injections == []
    out.seek(0)
    out.truncate()
    assert await d.run_input("/queue") is False and repl.queue_pick is None and "queue is empty" in out.getvalue()


def test_the_picker_s_rows_mark_the_pick_and_the_menu_says_when_nothing_waits(tmp_path: Path) -> None:
    """A row an item, cut to the box's width, the picked one in reverse video; an empty list is a box that says
    so — and the keys, bound under the picker's own condition, swallow nothing once it is closed."""
    from prompt_toolkit.formatted_text import fragment_list_to_text

    from metro.widgets import queue_menu

    repl, _ = _repl(tmp_path)
    rows = repl._queue_menu_rows()
    assert [fragment_list_to_text(r).strip() for r in rows] == ["1. first thought", "2. /usage", "3. two"]
    assert {style for style, _ in rows[0]} == {"reverse"} and {style for style, _ in rows[1]} == {repl.printer.theme.fg}
    box = queue_menu(repl._queue_menu_rows, "dim")
    text = fragment_list_to_text(box.content.text())  # the control's rows, as the window draws them
    assert "queue · 3 waiting" in text and "enter edit" in text
    repl.queue_pick = 0
    repl._queue_clear_all()
    assert repl._queue_menu_rows() == [] and repl.queue_pick is None


async def test_from_the_chat_the_bare_form_is_the_list_sent_back(tmp_path: Path) -> None:
    """Typed in the chat, `/queue` has no picker to show: the numbered rows are sent back there, as a code block
    (a queued prompt may hold Markdown's own characters), and none opens here. Found re-reading the feature
    before its commit (2026-12-12)."""

    class Chat:
        """The daemon's client as the tests fake it: every call recorded."""

        dead = False

        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> ToolOutput:
            self.calls.append((name, args))
            return ToolOutput("[]")

        async def aclose(self) -> None:
            return None

    repl, out = _repl(tmp_path)
    rt = repl.rt
    rt.mcp = Chat()  # type: ignore[assignment]
    repl.turn_origin = "telegram"  # what a command taken from the chat runs under
    try:
        assert await driver(repl).run_input("/queue") is False
        assert repl.queue_pick is None and "1. first thought" in out.getvalue()
        sent = [a for n, a in rt.mcp.calls if n == "send_telegram"]
        assert len(sent) == 1 and "2. /usage" in sent[0]["text"] and "3. two" in sent[0]["text"]
        assert sent[0]["text"].startswith("```\n")  # a code block: `/usage` and a prompt's own characters are safe in it
        repl._queue_clear_all()
        assert await driver(repl).run_input("/queue") is False
        sent = [a for n, a in rt.mcp.calls if n == "send_telegram"]
        assert len(sent) == 2 and sent[1]["text"] == "queue is empty"
    finally:
        await rt.aclose("test")
