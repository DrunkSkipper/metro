"""Ctrl-O transcript: fragment lines per block (markdown by rich), their text and the lexer; the
viewer's vim motions over a read-only buffer (`_Pager` with a fake view)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.commands import shell_echo, shell_prompt
from metro.theme import MONOKAI
from metro.transcript import (
    QUIT,
    _LineLexer,
    _Pager,
    render_transcript,
    render_transcript_lines,
    viewer_style,
)
from metro.types import (
    Message,
    Role,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    summary_message,
    user_message,
)


def _conversation() -> list[Message]:
    return [
        user_message("fix the bug"),
        Message(
            role=Role.ASSISTANT,
            content=[
                ThinkingBlock("look at the test first\nthen the source"),
                ToolUseBlock("t1", "Bash", {"command": "pytest -q"}),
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


def _texts(lines: list) -> list[str]:
    return [fragment_list_to_text(line) for line in lines]


def _styles(line: list) -> set[str]:
    return {style for style, _ in line}


def test_render_marks_prompts_thinking_calls_and_results() -> None:
    text = render_transcript(_conversation(), live_thinking="checking", live_text="partial answer")
    lines = text.split("\n")
    assert "> fix the bug" in lines
    # one paragraph, so markdown joins its two source lines; the block keeps its marker
    assert "✻ look at the test first then the source" in lines
    assert "● Bash (pytest -q)" in lines
    assert "⎿ 1 failed" in lines and "  traceback…" in lines
    assert "✗ boom" in lines
    assert lines[-2:] == ["✻ checking", "partial answer"]  # the live turn at the end
    assert "Fixed." in lines and "" in lines and "Done." in lines  # paragraphs apart


def test_long_results_are_cut() -> None:
    long = "\n".join(f"line {i}" for i in range(30))
    text = render_transcript([user_message(blocks=[ToolResultBlock("t", long)])])
    assert "⎿ line 0" in text and "  line 11" in text and "line 12" not in text
    assert "… (18 more lines)" in text


def test_a_shell_run_prompt_shows_the_typed_line_and_the_output_never_the_notes_wording() -> None:
    """The model's prompt for a `! command` (`commands.shell_prompt`) is plumbing: the viewer shows
    `> ! command` and the output dim under it, as a tool's result; `shell_output=False` (the
    conversation window, which has the output as its own rows) leaves the output out. The round
    trip through `shell_echo` takes back exactly what went in."""
    run = shell_prompt("git status --short", " M src/a.py\n?? b.py")
    assert shell_echo(run) == ("git status --short", " M src/a.py\n?? b.py")
    assert shell_echo("The user ran `! x` in the shell themselves") is None and shell_echo("") is None  # not one of ours
    lines = render_transcript([user_message(run)]).split("\n")
    assert "> ! git status --short" in lines and "⎿  M src/a.py" in lines and "  ?? b.py" in lines
    assert not any("The user ran" in ln or "shell-output" in ln or "do not run it again" in ln for ln in lines)
    folded = render_transcript([user_message(run)], shell_output=False)
    assert "> ! git status --short" in folded.split("\n") and "a.py" not in folded


def test_result_lines_have_spaces_for_tabs() -> None:
    """read_file's `N<TAB>line`: prompt_toolkit counts a tab as nothing and the terminal jumps it to
    its stop — every repaint of the row landed at the wrong column, the selection showed doubles."""
    text = render_transcript([user_message(blocks=[ToolResultBlock("t", "     1\tcode\n     2\tmore")])])
    assert "⎿      1  code" in text and "       2  more" in text and "\t" not in text


def test_lines_carry_markers_as_classes_and_the_rest_plain_without_colour() -> None:
    lines = render_transcript_lines(_conversation())
    by_text = {fragment_list_to_text(line): line for line in lines}
    assert by_text["> fix the bug"] == [
        ("class:transcript.user", "> "),
        ("class:transcript.user", "fix the bug"),
    ]
    assert by_text["● Bash (pytest -q)"] == [
        ("class:transcript.tool", "● "),
        ("class:transcript.tool bold", "Bash"),  # the name bold, like the printed call line
        ("", " (pytest -q)"),  # the call in parentheses, plain like the printed one: the command is not the tool
    ]
    assert by_text["✗ boom"] == [
        ("class:transcript.error", "✗ "),
        ("class:transcript.error", "boom"),
    ]
    assert by_text["  traceback…"][0] == ("class:transcript.result", "  ")  # indented, same class
    think = by_text["✻ look at the test first then the source"]
    assert think[0] == ("class:transcript.thinking", "✻ ") and _styles(think[1:]) == {""}
    assert _styles(by_text["Fixed."]) == {""}  # colour=None: markdown structure, no attributes
    assert _texts(lines) == render_transcript(_conversation()).split("\n")  # the text is the lines'


def test_markdown_is_rendered_with_colours_when_asked() -> None:
    """Headings, emphasis, inline code and code blocks come out styled by rich; the thinking
    block keeps its `✻ ` marker and indent in the thinking class and its plain text in the theme's
    dim — the grey of the REPL's thinking pane, bold included — while its code and headings keep
    their colours; the model's text is not dimmed."""
    msgs = [
        user_message("q"),
        Message(
            role=Role.ASSISTANT,
            content=[
                ThinkingBlock("## Plan\n\nRun **now**, `x = 1`.\n\n```python\ny = 2\n```\n\n- a\n"),
                TextBlock("*later*"),
            ],
        ),
    ]
    lines = render_transcript_lines(msgs, color="standard")
    texts = _texts(lines)
    assert texts[3:6] == ["✻ Plan", "", "  Run now, x = 1."]  # rich soft-wraps; the block indents
    assert "   • a" in texts and "   y = 2" in texts  # rich's padding, the block's 2-space indent
    assert all(not t.endswith(" ") for t in texts)  # no code-block padding to the width
    plan, run = lines[3], lines[5]
    assert plan[0] == ("class:transcript.thinking", "✻ ")
    assert any("ansibrightcyan" in s and "underline" in s for s in _styles(plan[1:]))  # h2: the accent, underlined
    assert "ansibrightblack" in _styles(run) and "ansibrightblack bold" in _styles(run)  # the dim, bold in it too
    assert any("ansibrightgreen bg:ansibrightblack" in s for s in _styles(run))  # `x = 1` in ok, on its ground
    assert "italic" in _styles(lines[-1]) and "ansibrightblack" not in _styles(lines[-1])  # *later*: not dimmed
    indented = next(line for line in lines if fragment_list_to_text(line).endswith("• a"))
    assert indented[0] == ("class:transcript.thinking", "  ")  # still the thinking block


def test_markdown_rules_follow_the_theme() -> None:
    """The theme dresses rich's markdown in the viewer as in the REPL (`Theme.markdown_styles`): a
    theme's accent is the headings' and links' colour, its `ok` the inline code's; the base rule
    carries the text colour and the ground, the tool class the theme's tool colour."""
    theme = replace(MONOKAI, accent="#123456", tool="#654321", fg="#eeeeee", bg="#101010")
    msgs = [
        user_message("q"),
        Message(
            role=Role.ASSISTANT,
            content=[TextBlock("## Plan\n\nSee [docs](https://x.y) and `x`.\n"), ToolUseBlock("t1", "Bash", {})],
        ),
    ]
    lines = render_transcript_lines(msgs, color="truecolor", theme=theme)
    by_text = {fragment_list_to_text(line).strip(): line for line in lines}
    assert _styles(by_text["Plan"]) == {"#123456 underline"}  # h2 underlined in the accent
    assert any(s.startswith("#123456 underline") for s in _styles(by_text["See docs and x."]))
    assert any(s.startswith("#a6e22e") for s in _styles(by_text["See docs and x."]))  # inline code in ok
    assert by_text["● Bash ()"][1] == ("class:transcript.tool bold", "Bash")
    style = viewer_style(theme)
    assert style["transcript.tool"] == "#654321" and style[""] == "#eeeeee bg:#101010"
    assert viewer_style(MONOKAI)["transcript.tool"] == "#a6e22e" and MONOKAI.markdown_styles()["markdown.h3"] == "bold #66d9ef"


def test_questions_to_the_user_are_bold_and_the_thinking_s_is_not() -> None:
    """A line of model text ending in `?` is bold — the question to the user — while the thinking's
    questions are left as written; `viewer_style` maps the theme onto the markers and diff rows."""
    msgs = [
        user_message("q"),
        Message(role=Role.ASSISTANT, content=[ThinkingBlock("Why?"), TextBlock("Keep it?\n\nAll good.")]),
    ]
    lines = render_transcript_lines(msgs, color="standard")  # rich emits the bold
    by = {fragment_list_to_text(line).strip(): line for line in lines}
    assert "bold" not in _styles(by["✻ Why?"][1:]) and "bold" in _styles(by["Keep it?"])
    assert "bold" not in _styles(by["All good."])
    style = viewer_style(MONOKAI)
    assert style["transcript.thinking"] == "#66d9ef" and style["transcript.user"] == "bold"
    assert style["transcript.diff.add-mark"] == "bold #a6e22e bg:#005f00"
    assert style["transcript.diff.ctx"] == "bg:#2f302a"  # a few tones off the ground and style["transcript.help"] == "reverse"


def test_thinking_and_text_are_rendered_not_raw_markdown() -> None:
    """Rendered by rich: backticks, headings, bullets and fences never reach the viewer raw."""
    msgs = [
        user_message("q"),
        Message(
            role=Role.ASSISTANT,
            content=[
                ThinkingBlock("### Plan\n\nRun `pytest` first.\n\n```python\nx = 1\n```\n- a\n- b"),
                TextBlock("**Fixed** the `bug`.\n\n* one\n* two"),
            ],
        ),
    ]
    text = render_transcript(msgs)
    assert "`" not in text and "**" not in text and "###" not in text and "```" not in text
    assert "✻ Plan" in text and "Run pytest first." in text and "x = 1" in text
    assert "• a" in text and "• one" in text and "Fixed the bug." in text


def test_line_lexer_hands_back_the_lines_and_nothing_beyond() -> None:
    lines = render_transcript_lines([user_message("hi")])
    text = "\n".join(_texts(lines))
    assert text == "\n> hi\n"  # a blank line around the prompt
    lex = _LineLexer(lines).lex_document(Document(text))
    assert lex(1) == [("class:transcript.user", "> "), ("class:transcript.user", "hi")]
    assert lex(0) == [("", "")] and lex(2) == [("", "")] and lex(3) == []
    assert _LineLexer(lines).get_tokens("x") == [("", "x")]


def test_a_write_tools_diff_is_shown_whole_as_the_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """The write tools' result is a summary line and hunks: the viewer keeps every row (not cut at
    MAX_RESULT_LINES) and shows them as the REPL's box (`diff_box`) — a rounded frame, every row
    the same width on its ground: `-` rows red, `+` rows green, context and the gap on the code
    block's; the markers on the same ground, nothing dimmed but the frame."""
    monkeypatch.setenv("COLUMNS", "40")  # the box is 37 wide: one short of the width with its indent
    diff = "@@ -1,2 +1,2 @@\n keep\n-old\n+new\n@@ -40 +40 @@\n-a\n+b"
    summary = "Updated a.py (+2 -2)"
    result = ToolResultBlock("t", f"{summary}\n{diff}", summary=summary, diff=diff)
    msgs = [user_message(blocks=[result])]
    lines = render_transcript_lines(msgs)
    text = [fragment_list_to_text(line) for line in lines]
    assert text[0] == "⎿ Updated a.py (+2 -2)" and text[-1] == ""  # a blank line closes the block
    assert text[1] == "  ╭" + "─" * 35 + "╮" and text[-2] == "  ╰" + "─" * 35 + "╯"
    assert all(len(t) == 39 for t in text[1:-1])  # every row the same, one short of the width
    assert [t[4:-2].strip() for t in text[2:-2]] == [
        "1   keep",
        "2 - old",
        "2 + new",
        "⋯",
        "40 - a",
        "40 + b",
    ]
    result, frame = "class:transcript.result", "class:transcript.diff.frame"
    ctx, remove, add = (
        "class:transcript.diff.ctx",
        "class:transcript.diff.remove",
        "class:transcript.diff.add",
    )
    assert lines[1] == [(result, "  "), (frame, "╭" + "─" * 35 + "╮")]
    # the outline is the frame's on the sides too: the ground paints only the inside
    assert lines[2] == [
        (result, "  "),
        (frame, "│"),
        (ctx, "  1 "),
        (ctx, " "),
        (ctx, " keep" + " " * 25),
        (frame, "│"),
    ]
    assert lines[3] == [
        (result, "  "),
        (frame, "│"),
        (remove, "  2 "),
        ("class:transcript.diff.remove-mark", "-"),
        (remove, " old" + " " * 26),
        (frame, "│"),
    ]
    assert lines[4][:3] == [(result, "  "), (frame, "│"), (add, "  2 ")]
    assert lines[4][3] == ("class:transcript.diff.add-mark", "+") and lines[4][-1] == (frame, "│")
    assert lines[5] == [(result, "  "), (frame, "│"), (ctx, " "), (ctx, "⋯"), (ctx, " " * 33), (frame, "│")]
    assert lines[-2] == [(result, "  "), (frame, "╰" + "─" * 35 + "╯")]
    # the tool says what its result is: a result that merely looks like a diff is plain text
    lookalike = [user_message(blocks=[ToolResultBlock("t", f"cat patch.diff\n{diff}")])]
    assert "╭" not in render_transcript(lookalike) and "+new" in render_transcript(lookalike)


# -- the viewer's vim motions -------------------------------------------------------------------


class _FakeView:
    """The last render as the pager reads it: `rows` screen rows over lines of the given heights
    (one each by default), showing from line `scroll`."""

    def __init__(self, lines: int, rows: int, heights: list[int] | None = None) -> None:
        self.rows = rows
        self._heights = heights or [1] * lines
        self.scroll = 0

    def rows_of(self, lineno: int) -> int:
        return self._heights[lineno]

    @property
    def first(self) -> int:
        return self.scroll


def _pager(text: str, *, at: int = 0, rows: int = 10, heights: list[int] | None = None) -> tuple[_Pager, _FakeView]:
    buffer = Buffer(document=Document(text, cursor_position=at), read_only=True)
    view = _FakeView(text.count("\n") + 1, rows, heights)
    return _Pager(buffer, view), view


def _at(pager: _Pager) -> tuple[int, int]:
    doc = pager.doc
    return doc.cursor_position_row, doc.cursor_position_col


def test_the_footer_is_one_row_without_a_keys_list() -> None:
    """The footer is the title and the quit hint; the vim keys are not spelled out on screen."""
    assert "q / Ctrl-O closes" in QUIT and len(QUIT) < 40


def test_line_motions_take_counts_and_keep_the_wanted_column() -> None:
    pager, _ = _pager("one\n  two\nthree\nfour", at=14)  # the last `e` of `three`
    assert _at(pager) == (2, 4)
    pager.line(1, down=False)
    assert _at(pager) == (1, 4)  # `  two`: the column exists
    pager.line(1, down=False)
    assert _at(pager) == (0, 2)  # `one`: its last character, the wanted column is still 4
    pager.line(2, down=True)
    assert _at(pager) == (2, 4)  # back where the column exists
    pager.line(5, down=True)
    assert _at(pager) == (3, 3)  # the last line
    pager.line(9, down=False)
    assert _at(pager) == (0, 2)  # the first line


def test_column_motions_stay_on_the_line() -> None:
    pager, _ = _pager("abc def\n  x")
    pager.column(3, right=True)
    assert _at(pager) == (0, 3)
    pager.column(10, right=True)
    assert _at(pager) == (0, 6)  # `l` stops on the last character, never past it
    pager.column(10, right=False)
    assert _at(pager) == (0, 0)  # `h` stops at column 0


def test_line_edges_are_vims() -> None:
    """`$` is the last character (an empty line: column 0), `count - 1` lines down; `^` the first
    non-blank, `0` the column."""
    pager, _ = _pager("abc\n  def\n\n  ghi")
    pager.line_end(1)
    assert _at(pager) == (0, 2)
    pager.line_end(3)
    assert _at(pager) == (2, 0)
    pager.line(1, down=True)
    pager.line_start(non_blank=True)
    assert _at(pager) == (3, 2)  # `^`
    pager.column(5, right=True)
    pager.line_start(non_blank=False)
    assert _at(pager) == (3, 0)  # `0`
    pager.line(1, down=False)
    pager.line_start(non_blank=True)
    assert _at(pager) == (2, 0)  # `^` on a blank line


def test_word_motions_cross_lines() -> None:
    pager, _ = _pager("foo bar\n\n  baz-qux end")
    pager.word(1, forward=True)
    assert _at(pager) == (0, 4)  # `w`: bar
    pager.word(1, forward=True)
    assert _at(pager) == (2, 2)  # over the blank line: baz
    pager.word(1, forward=False)
    assert _at(pager) == (0, 4)  # `b`: back to bar
    pager.word(2, forward=True, end=True)
    assert _at(pager) == (2, 4)  # `2e`: the end of bar, then of baz
    pager.word(1, forward=True)
    assert _at(pager) == (2, 5)  # `-` is a word of its own to prompt_toolkit


def test_paragraphs_hop_between_the_blank_lines() -> None:
    text = "a\nb\n\nc\n\nd\ne"  # rows 2 and 4 are the blanks between the blocks
    pager, _ = _pager(text)
    pager.paragraph(1, forward=True)
    assert _at(pager) == (2, 0)
    pager.paragraph(3, forward=True)
    assert _at(pager) == (4, 0)  # fewer blanks than the count: the last one there is
    pager.paragraph(1, forward=True)
    assert _at(pager) == (6, 0)  # none left: the last line
    pager.paragraph(1, forward=False)
    assert _at(pager) == (4, 0)
    pager.paragraph(5, forward=False)
    assert _at(pager) == (2, 0)  # the one blank there is
    pager.paragraph(5, forward=False)
    assert _at(pager) == (0, 0)  # nothing earlier: the first line


def test_gg_and_G_take_a_line_number_or_the_ends() -> None:
    pager, _ = _pager("a\n  b\nc", at=5)
    pager.jump(None, first=True)
    assert _at(pager) == (0, 0)
    pager.jump(None, first=False)
    assert _at(pager) == (2, 0)
    pager.jump(2, first=True)
    assert _at(pager) == (1, 2)  # line 2, its first non-blank
    pager.jump(9, first=False)
    assert _at(pager) == (2, 0)  # clamped


def test_scrolling_moves_the_window_and_keeps_the_cursor_in_it() -> None:
    """Twelve lines in a six-row window, lines 2 and 4 wrapped to two and three rows; the cursor
    on line 3, the window from line 2. Ctrl-D (half the window, three rows): the window starts at
    line 4 and the cursor, left above it, follows to the new top. Ctrl-U: back, the cursor keeps
    line 4 — now the last line shown whole. Past either end: clamped; with nothing to scroll,
    nothing moves."""
    pager, view = _pager(
        "\n".join(f"l{i}" for i in range(12)),
        at=9,
        rows=6,
        heights=[1, 1, 2, 1, 3, 1, 1, 1, 1, 1, 1, 1],
    )
    view.scroll = 2
    assert _at(pager) == (3, 0)
    pager.scroll(3)
    assert (view.scroll, _at(pager)) == (4, (4, 0))  # rows 2-3 went; the cursor follows down
    pager.scroll(-3)
    assert (view.scroll, _at(pager)) == (2, (4, 0))  # the cursor stays: line 4 is the last whole
    pager.scroll(-10)
    assert (view.scroll, _at(pager)) == (0, (3, 0))  # the top; the cursor to the last whole line
    pager.scroll(-10)
    assert (view.scroll, _at(pager)) == (0, (3, 0))  # nothing to scroll
    pager.scroll(100)
    assert (view.scroll, _at(pager)) == (6, (6, 0))  # the last first line is 6 (six rows of 1)
    pager.scroll(3)
    assert (view.scroll, _at(pager)) == (6, (6, 0))


def test_h_m_l_are_the_windows_lines_counted_in_rows() -> None:
    pager, view = _pager("\n".join(f"l{i}" for i in range(12)), rows=6, heights=[1, 1, 2, 1, 3, 1, 1, 1, 1, 1, 1, 1])
    pager.window_line("top")
    assert _at(pager) == (0, 0)
    pager.window_line("top", 3)
    assert _at(pager) == (2, 0)  # `3H`: two lines below the top
    pager.window_line("middle")
    assert _at(pager) == (2, 0)  # the middle row is line 2's second row
    pager.window_line("bottom")
    assert _at(pager) == (3, 0)  # line 4 takes three rows: it is cut, so 3 is the last whole
    pager.window_line("bottom", 2)
    assert _at(pager) == (2, 0)
    view.scroll = 4
    pager.window_line("bottom")
    assert _at(pager) == (7, 0)  # lines 4-7: 3 + 1 + 1 + 1 rows


def test_z_commands_put_the_cursor_line_top_middle_or_bottom() -> None:
    pager, view = _pager("\n".join(f"l{i}" for i in range(12)), rows=6, heights=[1, 1, 2, 1, 3, 1, 1, 1, 1, 1, 1, 1])
    pager.goto(5)
    pager.scroll_cursor("top")
    assert view.scroll == 5 and _at(pager) == (5, 0)  # the cursor does not move
    pager.scroll_cursor("middle")
    assert view.scroll == 4  # line 4 fills rows 0-2: line 5 starts at the middle row
    pager.scroll_cursor("bottom")
    assert view.scroll == 0  # the next render raises it until line 5 is whole at the bottom
    pager.goto(1)
    pager.scroll_cursor("middle")
    assert view.scroll == 0  # near the top: as far as it goes


def test_at_end_is_the_last_first_line_or_a_document_that_fits() -> None:
    """The wheel's notch down closes on it: the last possible first line, a document that fits
    from its first row — and never before a render."""
    pager, view = _pager("\n".join(f"l{i}" for i in range(12)), rows=6)
    assert not pager.at_end
    view.scroll = 6  # the last first line (see the scrolling test)
    assert pager.at_end
    pager, _ = _pager("a\nb", rows=6)
    assert pager.at_end
    pager, _ = _pager("a\nb\nc", rows=0)
    assert not pager.at_end


def test_window_motions_do_nothing_before_a_render() -> None:
    """`render_info` is None until the first draw; the motions that need it wait for it."""
    pager, view = _pager("a\nb\nc", rows=0)
    pager.scroll(3)
    pager.window_line("top")
    pager.scroll_cursor("bottom")
    assert view.scroll == 0 and _at(pager) == (0, 0)


def test_a_hook_note_under_a_prompt_is_the_viewers_row() -> None:
    """The UserPromptSubmit hook's context rides on the user's message (`HOOK_CONTEXT_NOTE`, what the
    model reads): the viewer shows the typed words as the prompt and the context as one
    `⚙ <event> hook: …` row, not as the user's own words; the conversation window (`thinking=False`)
    shows the typed words alone — the plumbing is Ctrl-O's, like the thinking. The iTerm status hook
    answers every event with "Session status updated.", and its row stood under every prompt (the user,
    the third time round: "I still see this after every prompt")."""
    text = "scroll is not smooth\n\nContext from a UserPromptSubmit hook, not typed by the user:\nSession status updated.\n"
    lines = render_transcript([user_message(text)])
    assert "> scroll is not smooth" in lines and "⚙ UserPromptSubmit hook: Session status updated." in lines
    window = "\n".join(fragment_list_to_text(line) for line in render_transcript_lines([user_message(text)], thinking=False))
    assert "> scroll is not smooth" in window and "⚙" not in window and "Session status" not in window
    assert "not typed by the user" not in lines and "⚙" not in render_transcript([user_message("plain")])


def test_a_compaction_summary_is_a_note_not_a_prompt() -> None:
    """A compaction's summary is a user message wrapping `<summary>…</summary>`: the printed REPL shows a
    dim `⚙ compacted` note and the text; the window and the viewer used to show it as the user's own
    `> <summary>` prompt."""
    lines = render_transcript([summary_message("Earlier: the setup.\nWorking on it.")])
    assert lines.startswith("⚙ compacted — the summary the context carries:\nEarlier: the setup.\nWorking on it.")
    assert "<summary>" not in lines and "> " not in lines


def test_untrusted_text_reaches_the_rows_sanitised() -> None:
    """These rows are the terminal's (the conversation window, the viewer): a control sequence in a
    tool's output or an edited file is stripped here as it is on the printed path, and a tab is
    spaces — prompt_toolkit gives a control character no width and writes it raw."""
    result = ToolResultBlock("t", "ok\x1b[2J wiped\tcode", False)
    lines = render_transcript([user_message(blocks=[result])])
    assert "\x1b" not in lines and "ok wiped" in lines and "\t" not in lines  # the sequence gone whole, the tab spaces
