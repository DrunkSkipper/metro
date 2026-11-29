"""Ctrl-O transcript: render_transcript (markers per block) and the marker lexer."""

from __future__ import annotations

from metro.transcript import _MarkerLexer, render_transcript
from metro.types import (
    Message,
    Role,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    user_message,
)


def _conversation() -> list[Message]:
    return [
        user_message("fix the bug"),
        Message(
            role=Role.ASSISTANT,
            content=[
                ThinkingBlock("look at the test first\nthen the source"),
                ToolUseBlock("t1", "bash", {"command": "pytest -q"}),
            ],
        ),
        user_message(
            blocks=[
                ToolResultBlock("t1", "1 failed\ntraceback…\nmore"),
                TextBlock(""),
            ]
        ),
        Message(
            role=Role.ASSISTANT,
            content=[TextBlock("Fixed.\n\nDone.")],
        ),
        user_message(blocks=[ToolResultBlock("t2", "boom", True)]),
    ]


def test_render_marks_prompts_thinking_calls_and_results() -> None:
    text = render_transcript(_conversation(), live_thinking="checking", live_text="partial answer")
    lines = text.split("\n")
    assert "> fix the bug" in lines
    assert "✻ look at the test first" in lines and "  then the source" in lines
    assert "● bash pytest -q" in lines
    assert "⎿ 1 failed" in lines and "  traceback…" in lines
    assert "✗ boom" in lines
    assert lines[-2:] == ["✻ checking", "partial answer"]  # the live turn at the end
    assert "Fixed." in lines and "Done." in lines


def test_long_results_are_cut() -> None:
    long = "\n".join(f"line {i}" for i in range(30))
    text = render_transcript([user_message(blocks=[ToolResultBlock("t", long)])])
    assert "⎿ line 0" in text and "  line 11" in text and "line 12" not in text
    assert "… (18 more lines)" in text


def test_marker_lexes_styles_by_marker_and_inherits_on_indented_lines() -> None:
    from prompt_toolkit.document import Document

    lex = _MarkerLexer().lex_document(
        Document("> prompt\n✻ think\n  more\nplain\n● bash x\n⎿ ok\n✗ bad")
    )
    assert [lex(i)[0][0] for i in range(7)] == [
        "class:transcript.user",
        "class:transcript.thinking",
        "class:transcript.thinking",
        "",
        "class:transcript.tool",
        "class:transcript.result",
        "class:transcript.error",
    ]
