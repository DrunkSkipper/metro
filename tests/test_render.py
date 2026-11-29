"""render.safe_text, the Printer's untrusted-text rule and its thinking buffer."""

from __future__ import annotations

import io

from metro.render import Printer, safe_text
from metro.types import (
    LoopError,
    StopReason,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    TurnFinished,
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


async def test_thinking_collapsed_writes_nothing_but_keeps_a_tail() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ThinkingDelta("First thought, quite long\n\nsecond para"))
    assert out.getvalue() == ""  # nothing reaches the stream: patch_stdout erases partial lines
    flat = "First thought, quite long second para"
    assert p.thinking_line(200) == flat
    assert p.thinking_line(20) == "…" + flat[-19:]
    assert p.thinking_line(1) == "…"  # a 1-char width never returns the whole text
    await p.handle(ToolCallFinished("1", "bash", False, "ok", 1.0, False))
    assert p.thinking_line(200) == ""  # the block ended: the running line goes away
    assert "First thought" not in out.getvalue()  # and collapsed thinking is never printed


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
    assert p.thinking_line(200) == ""  # flushed, not carried into the collapsed view


async def test_thinking_hidden_entirely_when_disabled() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True, show_thinking=False, thinking="expanded")
    await p.handle(ThinkingDelta("secret reasoning"))
    await p.handle(END)
    assert "secret" not in out.getvalue() and p.thinking_line(200) == ""
