"""The transcript's rows: fragment lines per block (markdown by rich), their text, the pairing of a
call and its result, the kept rows. The Ctrl-O viewer's own tests are `test_viewer.py`."""

from __future__ import annotations

from dataclasses import replace

import pytest
from prompt_toolkit.formatted_text import StyleAndTextTuples, fragment_list_to_text

from metro.commands import shell_echo, shell_prompt
from metro.text import display_tool_name
from metro.theme import MONOKAI, TERMINAL, Theme, fg
from metro.transcript import (
    MAX_RESULT_LINES,
    echo_lines,
    markdown_lines,
    note_lines,
    render_transcript,
    render_transcript_lines,
    tool_outcomes,
    tool_paths,
    tool_results,
    viewer_style,
)
from metro.types import (
    Message,
    RawBlock,
    Role,
    StopReason,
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


def test_a_typed_prompt_with_a_newline_is_rows_never_a_raw_control_character() -> None:
    """The user, 2026-12-05: "^J is rendered raw instead of newline in repl" — under `scroll = metro`
    a two-line prompt sent during a turn was one pending row holding a newline, and prompt_toolkit
    draws a control character inside a row in caret notation. Now `> ` on the first line and the rest
    indented under it, the note on the last row — as `Printer.prompt` and the message list draw it;
    a dispatched `/btw` with a newline in it the same."""
    rows = echo_lines(["got another\nsecond line  (joins the running turn)"])
    assert _texts(rows) == ["> got another", "  second line  (joins the running turn)"]
    kept = note_lines([("> /btw first\nsecond", False), ("a note", True), ("plain", False)])
    assert _texts(kept) == ["> /btw first", "  second", "a note", "plain"]
    assert {f[0] for line in kept[:2] for f in line} == {"class:transcript.user"}
    assert not any("\n" in fragment_list_to_text([f]) for line in rows + kept for f in line)


def test_a_kept_call_row_is_coloured_as_a_call_in_the_window() -> None:
    """`note_lines` on a kept call row (`Printer.side_call`, kind `call` / `call-error`): its ● by the outcome and
    its name in the tool colour, as a turn's call row is. The class names are the renderer's own."""
    ok = note_lines([("● Read (a.py)", False, -1, "call")])[0]
    err = note_lines([("● Bash (x)", False, -1, "call-error")])[0]
    assert [(f[0], f[1]) for f in ok] == [("class:transcript.ok", "● "), ("class:transcript.tool", "Read"), ("", " (a.py)")]
    assert [(f[0], f[1]) for f in err] == [("class:transcript.error", "● "), ("class:transcript.tool", "Bash"), ("", " (x)")]


def _style_of(
    markdown: str, theme: Theme, *, color: str = "truecolor", needle: str = "x", tool_names: frozenset[str] = frozenset()
) -> set[str]:
    """The style strings the renderer gives `needle` in `markdown` under `theme` at `color` — the
    renderer as its own oracle: a test compares fragments with these instead of spelling a palette
    or an ANSI name (a theme's colours are the theme's; what a 16-colour terminal makes of them is
    rich's quantisation, not a fact worth pinning)."""
    lines = render_transcript_lines(
        [Message(role=Role.ASSISTANT, content=[TextBlock(markdown)])], color=color, theme=theme, tool_names=tool_names
    )
    return {f[0] for line in lines for f in line if fragment_list_to_text([f]).strip() == needle}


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
        ("class:transcript.ok", "● "),  # the bullet carries the outcome: green, a succeeded call (2026-12-05)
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


def test_a_call_s_bullet_carries_its_outcome_green_red_or_the_tool_colour() -> None:
    """The user, 2026-12-05: "tool bullet should be green for successful calls, red otherwise". The
    printed REPL recoloured a finished call's ● in place; under `scroll = metro` every ● stayed the
    tool colour, the outcome only in the `✗` row under it. Now the bullet is the outcome's class —
    `ok` green, `error` red — and the name stays `tool`; a call still running keeps the tool colour.
    The window renders per message, so a slice is handed the whole list's `tool_outcomes`."""
    call = Message(
        role=Role.ASSISTANT,
        content=[
            ToolUseBlock("a", "Bash", {"command": "make check"}),
            ToolUseBlock("b", "Bash", {"command": "false"}),
            ToolUseBlock("c", "Read", {"path": "x"}),
        ],
    )
    back = Message(
        role=Role.USER,
        content=[
            ToolResultBlock("a", "ok", False, "ok"),
            ToolResultBlock("b", "boom", True, "boom"),
        ],
    )  # c is still running: no result yet
    msgs = [user_message("go"), call, back]
    by_text = {fragment_list_to_text(line): line for line in render_transcript_lines(msgs)}
    assert by_text["● Bash (make check)"][0] == ("class:transcript.ok", "● ")  # succeeded: green
    assert by_text["● Bash (false)"][0] == ("class:transcript.error", "● ")  # failed: red
    assert by_text["● Read (x)"][0] == ("class:transcript.tool", "● ")  # running: the tool colour
    assert by_text["● Bash (make check)"][1] == ("class:transcript.tool bold", "Bash")  # the name is the tool's, whatever the outcome
    # the window's way: one message alone, the outcomes passed from the whole list
    alone = {fragment_list_to_text(line): line for line in render_transcript_lines([call], outcomes=tool_outcomes(msgs))}
    assert alone["● Bash (false)"][0] == ("class:transcript.error", "● ") and alone["● Read (x)"][0] == ("class:transcript.tool", "● ")
    assert tool_outcomes(msgs) == {"a": False, "b": True}


def test_a_result_is_rendered_directly_below_its_own_call() -> None:
    """The user, 2026-12-05: "on the latest update & bash call, diff is pinned to bash call, not update" —
    and on the first fix (a labelled ⎿): "It should not be a named ⎿, instead, the result should be
    rendered directly below its tool". A step reads `● Update`, its `⎿` with the diff box, a blank,
    `● Bash`, its `⎿`: the pairing is the position. The window renders per message and a result is in
    the message after its call, so the result blocks come in whole-list; a result whose call is not in
    the list (a slice) is drawn on its own, as before."""
    diff = "@@ -1,2 +1,2 @@\n def f():\n-    return 1\n+    return 2\n"
    call = Message(
        role=Role.ASSISTANT,
        content=[
            ToolUseBlock("u", "Update", {"path": "src/a.py", "old_string": "return 1", "new_string": "return 2"}),
            ToolUseBlock("b", "Bash", {"command": "make check"}),
        ],
    )
    back = Message(
        role=Role.USER,
        content=[
            ToolResultBlock("u", "Updated src/a.py (+1 -1)", False, "Updated src/a.py (+1 -1)", diff=diff),
            ToolResultBlock("b", "547 passed", False, "547 passed"),
        ],
    )
    msgs = [user_message("go"), call, back]
    texts = _texts(render_transcript_lines(msgs))
    assert texts[3:5] == [
        "● Update (src/a.py old_string='return 1' new_string='return 2')",
        "⎿ Updated src/a.py (+1 -1)",
    ]  # the result directly under its call
    assert texts[5].startswith("  ╭") and texts[9].startswith("  ╰") and texts[10] == ""  # its diff box, 5 rows, then the pair's blank
    assert texts[11:13] == ["● Bash (make check)", "⎿ 547 passed"]  # the next call, its result under it: the box was never the Bash's
    assert not any(t.startswith(("⎿ Update:", "⎿ Bash:")) for t in texts)  # never a labelled ⎿
    assert tool_results(msgs) == {"u": back.content[0], "b": back.content[1]}
    # one call in its step: as before, no name
    one = [
        user_message("go"),
        Message(role=Role.ASSISTANT, content=[ToolUseBlock("b", "Bash", {"command": "ls"})]),
        Message(role=Role.USER, content=[ToolResultBlock("b", "a b", False, "a b")]),
    ]
    assert _texts(render_transcript_lines(one))[-3:] == ["● Bash (ls)", "⎿ a b", ""]  # the call, its result under it, the pair's blank
    # the window's way: the results message alone — its calls are not in the list, so the results stand on their own
    alone = _texts(render_transcript_lines([back]))
    assert (
        alone[:2] == ["⎿ Updated src/a.py (+1 -1)", "  ╭───────────────────────────────────────────────────────────────────────╮"]
        or alone[0] == "⎿ Updated src/a.py (+1 -1)"
    )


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
    theme = replace(MONOKAI, accent="#ff0000", code="#0000ff", prompt_bg="#000000", dim="#909090")
    lines = render_transcript_lines(msgs, color="standard", theme=theme)
    texts = _texts(lines)
    assert texts[3:6] == ["✻ Plan", "", "  Run now, x = 1."]  # rich soft-wraps; the block indents
    assert "   • a" in texts and "   y = 2" in texts  # rich's padding, the block's 2-space indent
    assert all(not t.endswith(" ") for t in texts)  # no code-block padding to the width
    plan, run = lines[3], lines[5]
    assert plan[0] == ("class:transcript.thinking", "✻ ")
    # at 16 colours the theme's hexes are what rich makes of them, so the renderer is its own oracle
    # (`_style_of`): the thinking's plain text in the dim, bold kept; inline code as a bare one
    # renders — its colour on a ground; the heading underlined; *later* italic and in the model's
    # text colour, not the thinking's dim (the two rows differ)
    assert any("underline" in s for s in _styles(plan[1:]))
    dim16 = {s for s in _styles(run) if "bg:" not in s and "bold" not in s and "underline" not in s}  # the thinking row's plain words
    assert dim16 and any("bold" in s for s in _styles(run))  # the dim, bold in it too
    assert _style_of("`x`", theme, color="standard") & {s for s in _styles(run) if "bg:" in s}  # inline code: on a ground
    assert "italic" in _styles(lines[-1]) and _styles(lines[-1]).isdisjoint(dim16)  # *later*: italic, not the thinking's dim
    indented = next(line for line in lines if fragment_list_to_text(line).endswith("• a"))
    assert indented[0] == ("class:transcript.thinking", "  ")  # still the thinking block


def test_markdown_rules_follow_the_theme() -> None:
    """The theme dresses rich's markdown in the viewer as in the REPL (`Theme.markdown_styles`): a
    theme's accent is the headings' and links' colour, its `code` the inline code's; the base rule
    carries the text colour and the ground, the tool class the theme's tool colour. No palette value
    is spelled out here: a colour the test sets is plumbing, a built-in theme's is read off it."""
    theme = replace(MONOKAI, accent="#123456", tool="#654321", code="#0a0b0c", fg="#eeeeee", bg="#101010")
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
    assert any((s.startswith(f"{theme.code} ") and "bg:" in s) or s == theme.code for s in _styles(by_text["See docs and x."]))
    assert _style_of("`x`", theme) & _styles(by_text["See docs and x."])  # inline code: as the renderer styles a bare one
    assert by_text["● Bash ()"][1] == ("class:transcript.tool bold", "Bash")
    style = viewer_style(theme)
    assert style["transcript.tool"] == "#654321" and style[""] == "#eeeeee bg:#101010"
    assert style["transcript.ok"] == theme.ok and style["transcript.error"] == theme.error  # the bullet's outcomes: the theme's roles
    # the rules are the theme's roles, whichever the palette: the tool class is `tool`, h3 the accent bold
    assert viewer_style(MONOKAI)["transcript.tool"] == MONOKAI.tool and MONOKAI.markdown_styles()["markdown.h3"] == f"bold {MONOKAI.accent}"
    assert viewer_style(MONOKAI)["transcript.ok"] == MONOKAI.ok  # green for a succeeded call, as the printed REPL's ●
    # a result's rows, a few shades darker than the model's text (the user, 2026-12-18): the class wears the role in the
    # viewer, `result_code` in the printed REPL; a theme without one falls back to its text colour, and to none
    assert viewer_style(MONOKAI)["transcript.result"] == MONOKAI.result == "#c2c0b7" and MONOKAI.fg != MONOKAI.result
    no_role = replace(MONOKAI, result="")
    assert (
        no_role.result_code == fg(MONOKAI.fg) and no_role.result_code != TERMINAL.result_code == ""
    )  # no role: the text colour; neither: no code
    assert viewer_style(TERMINAL)["transcript.result"] == ""  # no role, no text colour: the terminal's own
    # `/` in the viewer (prompt_toolkit's top-level `search` / `incsearch` classes): a match is the
    # accent's ground with the theme's ground colour as its ink (9:1 on monokai's; its white 1.55:1, 2026-12-19);
    # under the cursor the same, bold and underlined — never `reverse` (it was cyan text on a dark row:
    # "only text is colored", the user)
    searched = viewer_style(MONOKAI)
    assert searched["search"] == searched["incsearch"] == f"noinherit {MONOKAI.bg} bg:{MONOKAI.accent}"
    assert searched["search.current"] == searched["incsearch.current"] == f"noinherit bold underline {MONOKAI.bg} bg:{MONOKAI.accent}"
    assert "reverse" not in searched["search.current"]
    # inline code — a function or a variable named in prose — is the theme's `code` (a role of its own,
    # 2026-12-03), not bold, on the prompt's ground; a theme without `code` falls back to `ok`
    assert MONOKAI.code and MONOKAI.markdown_styles()["markdown.code"] == f"{MONOKAI.code} on {MONOKAI.prompt_bg}"
    assert replace(MONOKAI, code="", prompt_bg="").markdown_styles()["markdown.code"] == MONOKAI.ok
    lines = render_transcript_lines(
        [Message(role=Role.ASSISTANT, content=[TextBlock("Call `foo()` on `path`.")])], color="truecolor", theme=MONOKAI
    )
    code_styles = {f[0] for line in lines for f in line if fragment_list_to_text([f]) in ("foo()", "path")}
    assert code_styles and all(MONOKAI.code in s and "bold" not in s for s in code_styles), code_styles
    # a tool named in prose is a tool, not a variable: its backticked name wears `markdown.tool` — the
    # theme's tool colour, bold, as the call line — only when the name is one of the registry's
    assert MONOKAI.markdown_styles()["markdown.tool"] == f"bold {MONOKAI.tool or MONOKAI.accent}"  # the rule, in rich's syntax
    tool_style = _style_of("`Bash`", MONOKAI, needle="Bash", tool_names=frozenset({"Bash"}))  # …as the renderer says it
    code_style = _style_of("`x`", MONOKAI, needle="x")
    lines = render_transcript_lines(
        [Message(role=Role.ASSISTANT, content=[TextBlock("Run `Bash` over `x`, then `get_issue`.")])],
        color="truecolor",
        theme=MONOKAI,
        tool_names=frozenset({"Bash", "get_issue"}),
    )
    by_text = {fragment_list_to_text([f]): f[0] for line in lines for f in line}
    assert by_text["Bash"] in tool_style and by_text["get_issue"] in tool_style and by_text["x"] in code_style
    assert "bold" not in by_text["x"]
    plain = render_transcript_lines([Message(role=Role.ASSISTANT, content=[TextBlock("Run `Bash`.")])], color="truecolor", theme=MONOKAI)
    plain_styles = {f[0] for line in plain for f in line if fragment_list_to_text([f]) == "Bash"}
    assert plain_styles and all(MONOKAI.code in s and "bold" not in s for s in plain_styles)  # not a known tool: plain code


def test_a_table_is_a_grid_frame_rules_and_dividers() -> None:
    """A model's table is a grid — the frame, a rule between rows, a divider between columns (the user's call,
    2026-12-12: "it needs borders & row/column separators"; rich's own is a rule under the header alone): the
    rounded frame of metro's other boxes, a cell's padding on both sides of a divider, a frame that hugs a small
    table. The frame is the theme's `markdown.table.border`, the header bold, a cell in the answer's own colour.
    A cell that wraps closes its row on every line; a table too wide for the screen keeps its frame, its cells cut
    inside their columns. No palette value is spelled out: the rule is read off the theme."""
    table = "| Lever | Saved |\n|---|---|\n| A | 27k tokens |\n| B | 50k tokens |\n"
    grid = [
        "╭───────┬────────────╮",
        "│ Lever │ Saved      │",
        "├───────┼────────────┤",
        "│ A     │ 27k tokens │",
        "├───────┼────────────┤",
        "│ B     │ 50k tokens │",
        "╰───────┴────────────╯",
    ]
    lines = render_transcript_lines([Message(role=Role.ASSISTANT, content=[TextBlock(table)])], color="truecolor", theme=MONOKAI)
    texts = _texts(lines)
    is_frame = ("╭", "│", "├", "╰")
    assert [t for t in texts if t.startswith(is_frame)] == grid and texts[-1] == grid[-1]
    assert texts[texts.index(grid[0]) - 1] == ""  # a blank row above it, as above any block
    by_text = {fragment_list_to_text(line): line for line in lines}
    assert _styles(by_text[grid[0]]) - {""} == {MONOKAI.dim}  # the frame: the theme's border rule
    header = {fragment_list_to_text([f]): f[0] for f in by_text[grid[1]]}
    assert header["│"] == MONOKAI.dim and header[" Lever "] == header[" Saved      "] == "bold"  # bold, not dim
    cells = {fragment_list_to_text([f]): f[0] for f in by_text[grid[3]]}
    assert cells["│"] == MONOKAI.dim and cells[" A     "] == cells[" 27k tokens "] == ""  # the answer's own colour


def test_a_tool_s_markdown_report_is_drawn_as_the_model_s_text_and_whole() -> None:
    """A tool says its result is prose (`ToolResultBlock.markdown`, the Agent tool's report): the window and
    the viewer draw it as the model's own text — `⎿` on its first row, the heading, the emphasis and the
    code rendered — and whole, never cut at MAX_RESULT_LINES: the report is the point, as a diff is. The
    user, 2026-12-12: "agent output is not rendered as markdown". A result that did not say so is its
    lines, cut, as before."""
    report = "## Findings\n\n**18 still missing** in `cli.py:194`.\n\n" + "\n".join(f"- item {n}" for n in range(1, 21))
    call = Message(role=Role.ASSISTANT, content=[ToolUseBlock("a1", "Agent", {"prompt": "audit"})])

    def rows(block: ToolResultBlock) -> list[str]:
        return _texts(render_transcript_lines([call, user_message(blocks=[block])], color="truecolor", theme=MONOKAI))

    drawn = rows(ToolResultBlock("a1", report, markdown=True))
    body = [t for t in drawn[next(i for i, t in enumerate(drawn) if t.startswith("⎿ ")) :] if t.strip()]
    assert body[0] == "⎿ Findings"  # the heading rendered: its markup is gone
    said = " ".join(body)
    assert "**" not in said and "`" not in said and sum("item " in t for t in body) == 20
    assert len(body) > MAX_RESULT_LINES and "more lines" not in said  # whole
    as_before = rows(ToolResultBlock("a1", report))
    assert any("## Findings" in t for t in as_before) and any("more lines" in t for t in as_before)
    wrapped = _texts(
        markdown_lines(
            "| A | B |\n|---|---|\n| x | a cell long enough to wrap inside its column |\n", color="truecolor", width=44, theme=MONOKAI
        )
    )
    body = [row for row in wrapped if row.startswith("│")]
    assert len(body) == 3 and {len(row) for row in body} == {41} and all(row.endswith("│") for row in body)  # closed on every line
    wide = _texts(
        markdown_lines(
            "| a | b | c | d | e | f | g | h |\n|" + "---|" * 8 + "\n| one | two | three | four | five | six | seven | eight |\n",
            color="truecolor",
            width=40,
            theme=MONOKAI,
        )
    )
    assert all(len(row) <= 37 for row in wide)  # rich's console: three short of the width
    assert wide[1].startswith("╭") and wide[1].endswith("╮") and wide[-1].startswith("╰") and wide[-1].endswith("╯")
    assert all(row.startswith("│") and row.endswith("│") for row in wide[2:-1] if row.startswith("│"))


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
    style = viewer_style(MONOKAI)  # the rules are the theme's roles, whichever the palette
    assert style["transcript.thinking"] == MONOKAI.accent and style["transcript.user"] == "bold"
    assert style["transcript.diff.add-mark"] == f"bold {MONOKAI.diff_add} bg:{MONOKAI.diff_add_bg}"
    assert (
        style["transcript.diff.ctx"] == f"bg:{MONOKAI.diff_ctx_bg}"
    )  # a few tones off the ground and style["transcript.help"] == "reverse"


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


def test_the_diff_s_code_is_tokenised_in_its_file_s_language(monkeypatch: pytest.MonkeyPatch) -> None:
    """A diff under an Update of a `.py` file: the code on each `+`/`-` row is tokenised by Pygments
    for the path's suffix (`text.highlight_diff`), each token a fragment on the row's ground with the
    code theme's colour on top — read from the theme, never spelled. The path is the call's own
    (paired by `tool_use_id`). A `.txt`, an unknown suffix, or a code theme that is the terminal's
    palette (`ansi_*`): one plain fragment, the row as before."""
    monkeypatch.setenv("COLUMNS", "60")
    diff = "@@ -1 +1 @@\n-def f(x):\n+def g(x):\n"
    summary = "Updated a.py (+1 -1)"
    call = ToolUseBlock("t", "Update", {"path": "a.py", "old_string": "def f(x):", "new_string": "def g(x):"})

    def rows(path: str, theme_code: str = "monokai") -> list[StyleAndTextTuples]:
        r = ToolResultBlock("t", f"{summary}\n{diff}", summary=summary, diff=diff)
        msgs = [
            Message(role=Role.ASSISTANT, content=[ToolUseBlock("t", "Update", {"path": path})] if path else call),
            user_message(blocks=[r]),
        ]
        theme = replace(MONOKAI, code_theme=theme_code)
        return render_transcript_lines(msgs, theme=theme, code_theme=theme_code)

    from pygments.styles import get_style_by_name

    style = get_style_by_name("monokai")
    kw, fn = (
        "#" + style.style_for_token(t)["color"]
        for t in (__import__("pygments").token.Token.Keyword, __import__("pygments").token.Token.Name.Function)
    )
    add_row = rows("a.py")[4]  # the `+` row
    add = "class:transcript.diff.add"
    assert add_row[:4] == [
        ("class:transcript.result", "  "),
        ("class:transcript.diff.frame", "│"),
        (add, " 1 "),
        ("class:transcript.diff.add-mark", "+"),
    ]
    body = add_row[4:-2]
    # `def` in the keyword's colour, `g` in the function's — on the add ground; the spaces and the parens unstyled
    assert (f"{add} {kw}", "def") in body and (f"{add} {fn}", "g") in body and (add, "(") in body
    assert all(f[0] == add or f[0].startswith(add + " ") for f in body)  # the ground under every piece
    assert "".join(f[1] for f in body) == " def g(x):"
    assert add_row[-2][0] == add and add_row[-1] == ("class:transcript.diff.frame", "│")
    row_text = "  │ 1 + def g(x):"  # the row's text is as it was: the frame, the number, the marker, the code, the pad
    assert (
        fragment_list_to_text(add_row).startswith(row_text)
        and fragment_list_to_text(add_row).endswith("│")
        and len(fragment_list_to_text(add_row)) == 59
    )
    plain = rows("a.txt")[4]
    assert (
        plain[4][0] == add and plain[4][1].rstrip() == " def g(x):" and plain[5][0] == "class:transcript.diff.frame"
    )  # one fragment: nothing to colour
    assert rows("a.py", theme_code="ansi_dark")[4][4][0] == add  # the terminal's palette: no tokens
    # the conversation window renders one message at a time: a result alone finds its call's file
    # only through `paths` (the whole list's `tool_paths`) — the user's "still no coloring" (2026-12-03)
    whole = [
        Message(role=Role.ASSISTANT, content=[call]),
        user_message(blocks=[ToolResultBlock("t", f"{summary}\n{diff}", summary=summary, diff=diff)]),
    ]

    def plus_row(lines: list[StyleAndTextTuples]) -> StyleAndTextTuples:
        return next(row for row in lines if any(f[1] == "+" and "add-mark" in f[0] for f in row))

    lone = plus_row(render_transcript_lines([whole[1]], theme=MONOKAI, code_theme="monokai", paths=tool_paths(whole)))
    assert (f"{add} {fn}", "g") in lone  # tokenised: the path came from the list, not the slice
    bare = plus_row(render_transcript_lines([whole[1]], theme=MONOKAI, code_theme="monokai"))
    assert bare[4][0] == add and "(" in bare[4][1] and len(bare) == 6  # without it: plain, one fragment for the code and its pad


# -- the viewer's vim motions -------------------------------------------------------------------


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


def test_the_date_note_is_the_viewers_row_never_the_prompt() -> None:
    """`prompts.DATE_NOTE` rides under a prompt as a hook's context does (N2, 2026-12-18): the window shows the
    typed words, the viewer one `⚙` row of its text — no `event hook:` prefix, it is no hook's."""
    text = (
        "ship it\n\nNote from the harness, not typed by the user:\n"
        "Today is 2026-12-18. The system prompt was composed on 2026-12-12, and its `Date:` still says so: date your "
        "work, and anything you write, by today.\n"
    )
    lines = render_transcript([user_message(text)])
    assert "> ship it" in lines and lines.count("⚙") == 1 and "⚙ Today is 2026-12-18." in lines
    assert "hook:" not in lines and "not typed by the user" not in lines
    window = "\n".join(fragment_list_to_text(line) for line in render_transcript_lines([user_message(text)], thinking=False))
    assert "> ship it" in window and "Today is" not in window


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


def test_an_mcp_tool_shows_its_display_name() -> None:
    """The wire name stays (`mcp__telegram__send_telegram`: the model sends it, the rules match on it) and the
    rows show `Telegram::send_telegram` — the call line and the `⎿` result's pairing untouched (the user:
    "haven't we renamed mcp__telegram__send_telegram?", 2026-12-05)."""
    assert display_tool_name("mcp__telegram__send_telegram") == "Telegram::send_telegram"
    assert display_tool_name("mcp__gitlab__get_issue") == "Gitlab::get_issue"
    assert display_tool_name("Bash") == "Bash" and display_tool_name("mcp__x__") == "mcp__x__"
    m = Message(
        role=Role.ASSISTANT,
        content=[TextBlock("Sending."), ToolUseBlock("t1", "mcp__telegram__send_telegram", {"text": "hi"})],
    )
    lines = render_transcript_lines([m], thinking=False)
    texts = [fragment_list_to_text(line) for line in lines]
    assert texts == ["Sending.", "", '● Telegram::send_telegram ({"text": "hi"})']  # the prose's blank, the display name on the call line


def test_the_answer_stands_apart_from_the_call_it_leads_into() -> None:
    """Prose then a tool call in one message: a blank row between them, as a results group ends with one
    (the user: "add blank line after prose output & after tool invocations" — and only after the whole
    call+result unit, never between the `●` line and its `⎿` result)."""
    m = Message(role=Role.ASSISTANT, content=[TextBlock("Looking at it now."), ToolUseBlock("t1", "Bash", {"command": "ls"})])
    texts = [fragment_list_to_text(line) for line in render_transcript_lines([m], thinking=False)]
    assert texts == ["Looking at it now.", "", "● Bash (ls)"]


def test_a_burst_that_was_cut_is_one_row() -> None:
    """A response that burst into calls and was cut at max_tokens (2026-12-05: 4,648 in one step — drawn
    one by one it is 9,296 rows): one row says how many and that none ran; its text is drawn as any."""
    burst = Message(
        role=Role.ASSISTANT,
        content=[TextBlock("Bursting."), *[ToolUseBlock(f"c{i}", "Bash", {"command": f"echo {i}"}) for i in range(17)]],
        stop_reason=StopReason.MAX_TOKENS,
    )
    back = Message(
        role=Role.USER,
        content=[ToolResultBlock(f"c{i}", "tool input truncated at max_tokens; re-issue with smaller args", True) for i in range(17)],
    )
    texts = _texts(render_transcript_lines([user_message("go"), burst, back]))
    assert "Bursting." in texts and "✂ 17 tool calls cut at max_tokens — none ran" in texts
    assert not any(t.startswith("● ") for t in texts) and not any("truncated" in t for t in texts)


def test_the_endpoint_s_own_tool_calls_wear_call_and_result_rows() -> None:
    """The provider's server-side tools (`web_search`, `web_fetch`, `web_reader`) land as `mcp_tool_use` /
    `mcp_tool_result` blocks — `RawBlock`s to metro — in one assistant message. They were drawn by no
    surface until 2026-12-07: the recorded session 20261206T030005 holds a `webReader` call and its 500
    error, on none of them (the viewer's sweep, A4; the user's choice: call and result rows). The shapes
    here are that recording's."""
    use = {"type": "mcp_tool_use", "id": "call_418", "name": "webReader", "server_name": "web_reader"}
    use["input"] = {"url": "https://docs.z.ai/guides/overview", "return_format": "text"}
    result = {"type": "mcp_tool_result", "tool_use_id": "call_418", "is_error": True}
    result["content"] = [{"type": "text", "text": "MCP error -500: 500 Internal Server Error"}]
    failed = [RawBlock("mcp_tool_use", use), RawBlock("mcp_tool_result", result), TextBlock("Could not read it.")]
    use2 = {"type": "mcp_tool_use", "id": "call_9", "name": "web_search", "server_name": "web_search"}
    use2["input"] = {"query": "z.ai glm-5.4 context window"}
    result2 = {"type": "mcp_tool_result", "tool_use_id": "call_9"}
    result2["content"] = [{"type": "text", "text": "Links: a titled list"}]
    ok = [RawBlock("mcp_tool_use", use2), RawBlock("mcp_tool_result", result2)]
    for thinking in (False, True):  # the window's rendering and the viewer's: the same rows
        lines = render_transcript_lines([Message(role=Role.ASSISTANT, content=failed)], thinking=thinking)
        texts = [fragment_list_to_text(line) for line in lines]
        assert texts[1] == "✗ MCP error -500: 500 Internal Server Error" and texts[3] == "Could not read it."
        assert texts[0].startswith("● webReader (") and "docs.z.ai/guides/overview" in texts[0]
        assert lines[0][0][0].endswith("transcript.error")  # the ●: red for a failed call, as a metro one's
        lines = render_transcript_lines([Message(role=Role.ASSISTANT, content=ok)], thinking=thinking)
        assert [fragment_list_to_text(line) for line in lines] == [
            '● web_search ({"query": "z.ai glm-5.4 context window"})',
            "⎿ Links: a titled list",
            "",
        ]
        assert lines[0][0][0].endswith("transcript.ok")
