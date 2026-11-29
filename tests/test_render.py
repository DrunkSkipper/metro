"""render.safe_text, the Printer's untrusted-text rule and its thinking buffer."""

from __future__ import annotations

import io

import pytest

from metro.render import Printer, safe_text, thinking_lines
from metro.types import (
    LoopError,
    StopReason,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    TurnStarted,
    Usage,
)

END = TurnFinished(StopReason.END_TURN, Usage(), 0.0, 1, False, 0)


def test_safe_text_strips_sequences_and_controls() -> None:
    assert safe_text("\x1b[31mred\x1b[0m") == "red"
    assert safe_text("\x1b]0;title\x07ok") == "ok"
    assert safe_text("\x1b]0;title\x1b\\ok") == "ok"
    assert safe_text("a\x07b\rc\x1bd\u009be\x7ff") == "abcdef"
    assert safe_text("a\tb\nc") == "a\tb\nc"
    assert safe_text("\x1b[") == "["  # an unterminated sequence loses only the ESC


async def test_printer_keeps_own_ansi_strips_injected() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True, thinking="expanded")  # expanded: thinking is written too
    await p.handle(ThinkingDelta("\x1b]0;pwned\x07thinking"))
    await p.handle(TextDelta("answer\x1b[35mevil"))
    await p.handle(ToolCallFinished("1", "bash", False, "\x1b[35mred\x1b[0m ok", 1.0, False))
    await p.handle(LoopError("\x07boom"))
    await p.handle(TurnFinished(StopReason.END_TURN, Usage(), 0.0, 1, False, 0))
    text = out.getvalue()
    assert "\x1b[35m" not in text and "\x1b]" not in text and "\x07" not in text
    assert "thinking" in text and "red ok" in text and "boom" in text and "answerevil" in text
    assert "\x1b[2m" in text  # metro's own styling is untouched


# --- thinking: never a partial line; collapsed = running line only -------------------------------


async def test_thinking_collapsed_writes_nothing_but_keeps_the_turn_for_the_pane() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(TurnStarted(1))
    await p.handle(ThinkingDelta("First thought, quite long\n\nsecond para"))
    assert out.getvalue() == ""  # nothing reaches the stream: patch_stdout erases partial lines
    assert p.thinking_lines(200, 10) == ["First thought, quite long", "", "second para"]
    await p.handle(ToolCallFinished("1", "bash", False, "ok", 1.0, False))
    assert p.thinking_all == "First thought, quite long\n\nsecond para"  # kept for the pane
    assert "First thought" not in out.getvalue()  # and never printed
    await p.handle(TurnStarted(2))
    assert p.thinking_all == ""  # the pane shows this turn's thinking only


def test_thinking_lines_render_markdown_markers_as_structure() -> None:
    text = (
        "### Heading\n\n- item one with `code` and *emphasis*\n- item two\n\n"
        "```python\nx = 1\n```\n\ntail\n"
    )
    assert thinking_lines(text, 40, 10) == [
        "Heading",
        "",
        "• item one with code and emphasis",
        "• item two",
        "",
        "    x = 1",
        "",
        "tail",
    ]
    tail = thinking_lines(text, 40, 3)
    assert tail[0].startswith("…") and tail[-1] == "tail"  # the last rows, marked as cut above
    # 4 wide chars per 9-column row; 30 make 8 rows, the last 5 shown, the first marked as cut
    assert thinking_lines("考" * 30, 9, 5) == [
        "…考考考考",
        "考考考考",
        "考考考考",
        "考考考考",
        "考考",
    ]
    assert thinking_lines("", 40, 5) == [] and thinking_lines("x", 40, 0) == []


async def test_thinking_expanded_writes_whole_paragraphs_only() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True, thinking="expanded")
    await p.handle(ThinkingDelta("Para one.\n\nPara two, part"))
    text = out.getvalue()
    assert "Para one." in text and "Para two" not in text
    assert text.startswith("\x1b[2m") and text.endswith("\x1b[0m\n")  # dim, one line
    await p.handle(ThinkingDelta(" two.\n\n```python\nx = 1\n\nstill code\n```\n"))
    text = out.getvalue()
    assert "Para two, part two." in text and "still code" in text  # the fence kept its blank line
    assert "\x1b[31m" not in text and "\x1b[1m" not in text  # grey: structure without colour
    await p.handle(TextDelta("answer"))
    assert "answer" not in out.getvalue()  # text is still buffered for the end of the message
    await p.handle(END)
    assert "answer" in out.getvalue()


async def test_ctrl_o_toggle_prints_what_arrived_in_the_other_mode() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ThinkingDelta("hidden so far"))
    p.set_thinking_expanded(True)
    assert p.thinking_expanded and "hidden so far" in out.getvalue()
    await p.handle(ThinkingDelta(" and streamed"))
    p.set_thinking_expanded(False)
    final = out.getvalue()
    assert "and streamed" in final and not p.thinking_expanded
    assert p.thinking_lines(200, 5) == []  # printed, not carried into the pane


async def test_thinking_hidden_entirely_when_disabled() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True, show_thinking=False, thinking="expanded")
    await p.handle(ThinkingDelta("secret reasoning"))
    await p.handle(END)
    assert "secret" not in out.getvalue() and p.thinking_lines(200, 5) == []


async def test_markdown_code_blocks_use_the_configured_theme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import metro.render as render_mod

    seen: list[str] = []

    class Recorder:
        def __init__(self, text: str, *, code_theme: str) -> None:
            seen.append(code_theme)

    monkeypatch.setattr(render_mod, "Markdown", Recorder)
    p = Printer(out=io.StringIO(), color=True)
    p.code_theme = "dracula"
    await p.handle(TextDelta("```python\nx = 1\n```\n"))
    await p.handle(END)
    assert seen == ["dracula"]


# --- finished calls: the ● is recoloured where it was printed ------------------------------------

WHITE_BULLET = "\x1b[1m●\x1b[0m \x1b[36mbash\x1b[0m  true\n"
GREEN_BULLET = "\x1b[32m●\x1b[0m \x1b[36mbash\x1b[0m  true\n"


async def test_finished_call_recolors_its_bullet_one_row_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")  # the row count is derived from the width
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "bash", {"command": "true"}, "true"))
    await p.handle(ToolCallFinished("1", "bash", False, "ok", 1.0, False))
    text = out.getvalue()
    assert text.startswith(WHITE_BULLET)
    # one row up, erase to the end of the screen, the same line in green, then the result line
    assert text[len(WHITE_BULLET) :].startswith("\x1b[1A\r\x1b[J" + GREEN_BULLET)
    assert "⎿" in text and "ok" in text and "\x1b[31m" not in text


async def test_recolor_reprints_the_sibling_bullets_below_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "bash", {}, "true"))
    await p.handle(ToolCallStarted("2", "bash", {}, "false"))
    await p.handle(ToolCallFinished("1", "bash", False, "", 1.0, False))
    text = out.getvalue()
    second = "\x1b[1m●\x1b[0m \x1b[36mbash\x1b[0m  false\n"
    # two rows up (the cursor sits below both ● lines), then the sibling reprinted as it was
    assert text.count("\x1b[2A\r\x1b[J" + GREEN_BULLET + second) == 1
    await p.handle(ToolCallFinished("2", "bash", True, "exit 1", 1.0, False))
    text = out.getvalue()
    # the second rewrite starts at its own row: the green ● above is neither erased nor reprinted
    assert "\x1b[2A\r\x1b[J\x1b[31m●\x1b[0m " in text and text.count(GREEN_BULLET) == 1
    assert "✗" in text and "exit 1" in text


async def test_recolor_is_skipped_after_a_resize_or_for_an_unknown_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "bash", {}, "true"))
    await p.handle(ToolCallStarted("2", "bash", {}, "false"))
    monkeypatch.setenv("COLUMNS", "100")  # the ● lines would wrap differently now
    await p.handle(ToolCallFinished("1", "bash", False, "", 1.0, False))
    await p.handle(ToolCallFinished("nope", "bash", True, "", 1.0, False))
    text = out.getvalue()
    assert "A\r\x1b[J" not in text and text.count("⎿") == 1  # only the result lines were printed


async def test_auto_allows_are_silent_and_auto_denials_show() -> None:
    from metro.types import PermissionDecided

    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(PermissionDecided("c1", True, "auto", "read-only git log"))
    await p.handle(PermissionDecided("c2", False, "auto", "destructive"))
    text = out.getvalue()
    assert "auto-allowed" not in text  # noise: the call line follows anyway
    assert "⚡ auto-denied: destructive" in text  # news
