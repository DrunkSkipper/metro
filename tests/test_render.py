"""The Printer: untrusted text, the thinking buffer, the ground, the ● recolour, result rows."""

from __future__ import annotations

import io
import re
from dataclasses import replace

import pytest

from metro.render import Printer
from metro.text import ANSI
from metro.theme import MONOKAI, TERMINAL
from metro.types import (
    HookNotice,
    LoopError,
    Message,
    Prices,
    Role,
    StopReason,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    ToolResultBlock,
    ToolUseBlock,
    TurnFinished,
    TurnStarted,
    TurnStep,
    Usage,
    summary_message,
    user_message,
)

END = TurnFinished(StopReason.END_TURN, Usage(), 0.0, 1, False, 0)
ACCENT, OK, ERR, DIM = MONOKAI.accent_code, MONOKAI.ok_code, MONOKAI.error_code, MONOKAI.dim_code
TOOL = MONOKAI.tool_code  # a call's name: the theme's function colour, not the accent
RESULT = MONOKAI.result_code  # a result's rows: the theme's text a few shades darker (2026-12-18)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _sgr_params(text: str) -> set[int]:
    """SGR parameters used: 0 reset, 1 bold, 2 dim, 3 italic, 4 underline; 30+ are colours."""
    return {int(p) for seq in re.findall(r"\x1b\[([0-9;]*)m", text) for p in seq.split(";") if p}


async def test_a_kept_call_row_shows_the_calls_arguments_under_one_bullet() -> None:
    """`Printer.side_call` — a call of a loop whose messages are not the session's (`/init`'s reader): `● name
    (args)`, the result's rows, the duration. With colour on, as a real terminal has it: the row read `●● Read
    (1  <the file's first line>` in pt-ngfw (the user, 2026-12-11) — the bullet coloured twice, the result's
    preview passed for the call's — and no test saw it: colour off drops the stray bullet, and a substring
    match finds one ● in two. The whole row is compared here."""
    from metro.types import ToolCallFinished

    call = ToolCallFinished("c1", "Read", False, "1  a = 1\n2  b = 2", 1234.0, False)
    out = io.StringIO()
    p = Printer(out=out, color=True)
    p.side_call(call, "src/one.py")
    rows = [_ANSI.sub("", r) for r in out.getvalue().split("\n")]
    assert rows[:4] == ["● Read (src/one.py)", "  ⎿ 1  a = 1", "    2  b = 2", "    1.2s"]
    # the window: kept rows, plain, the call row's kind saying its outcome — `note_lines` colours it as a call's
    p = Printer(out=io.StringIO(), color=True, silent=True)
    p.side_call(replace(call, is_error=True, preview="Path does not exist"), "src/gone.py")
    assert [tuple(r) for r in p.lines] == [
        ("● Read (src/gone.py)", False, -1, "call-error"),
        ("  ✗ Path does not exist", False, -1, "error"),
        ("    1.2s", True, -1, ""),
    ]


async def test_streamed_deltas_keep_their_tabs_for_rich() -> None:
    """A delta expanded on its own would count its tab from column 0 (`"ab"`, `"\\t"`, `"c"` → six
    columns, not two): the deltas keep their tabs for rich, the rows get spaces (`safe_text`)."""
    p = Printer(out=io.StringIO(), color=False)
    for t in ("ab", "\t", "c\n\x1b[31m", "x"):
        await p.handle(TextDelta(t))
    assert p.live_text == "ab\tc\nx"  # the escape goes, the tab stays


async def test_printer_keeps_own_ansi_strips_injected() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True, thinking="expanded")  # expanded: thinking is written too
    await p.handle(ThinkingDelta("\x1b]0;pwned\x07thinking"))
    await p.handle(TextDelta("answer\x1b[35mevil"))
    await p.handle(ToolCallFinished("1", "Bash", False, "\x1b[35mred\x1b[0m ok", 1.0, False))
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
    await p.handle(ToolCallFinished("1", "Bash", False, "ok", 1.0, False))
    assert p.thinking_all == "First thought, quite long\n\nsecond para"  # kept for the pane
    assert "First thought" not in out.getvalue()  # and never printed
    await p.handle(TurnStarted(2))
    assert p.thinking_all == ""  # the pane shows this turn's thinking only


async def test_thinking_expanded_writes_whole_paragraphs_only() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True, thinking="expanded")
    await p.handle(ThinkingDelta("Para one.\n\nPara two, part"))
    text = out.getvalue()
    assert text == ACCENT + "✻ \x1b[0mPara one.\n\n"  # the marker, rich, then a blank line
    assert "Para two" not in text
    await p.handle(ThinkingDelta(" two.\n\n```python\nx = 1\n\nstill code\n```\n"))
    text = out.getvalue()
    assert "✻ \x1b[0mPara two, part two." in text and "still code" in text  # the fence kept its blank line
    await p.handle(TextDelta("answer"))
    assert "answer" not in out.getvalue()  # text is still buffered for the end of the message
    await p.handle(END)
    assert "answer" in out.getvalue()


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


async def test_thinking_expanded_renders_markdown_in_colour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a terminal the thinking paragraphs render like the answer — the theme's markdown rules
    on rich (an underlined heading in the accent colour, a dim bullet), bold and italic emphasis —
    after the `✻ ` marker; without colour the same text plain."""
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    out = _Tty()
    from metro.theme import xterm256

    p = Printer(out=out, color=True, thinking="expanded")
    await p.handle(ThinkingDelta("## Plan\n\nRun **now**, *really*.\n\n- a\n\n> note\n\n"))
    text = out.getvalue()
    assert text.startswith(ACCENT + "✻ \x1b[0m")
    plan = f"\x1b[4;38;5;{xterm256(MONOKAI.accent)}mPlan\x1b[0m"  # h2: underlined, the accent as its nearest 256-colour entry
    assert plan + "\n\nRun \x1b[1mnow\x1b[0m, \x1b[3mreally\x1b[0m." in text
    assert "\x1b[1;38;5;241m • \x1b[0ma" in text and "▌ " in text and "note" in text  # the bullet dim, bold
    assert "38;5;241m▌" in text  # the quote in the comment colour
    plain = Printer(out=io.StringIO(), color=False, thinking="expanded")
    await plain.handle(ThinkingDelta("## Plan\n\nRun **now**.\n\n"))
    assert plain.out.getvalue() == "✻ Plan\n\nRun now.\n\n"  # a blank after the thought entry


async def test_uncommitted_thinking_is_what_the_message_list_lacks() -> None:
    """The viewer adds live thinking only until the loop appends the message (`TurnStep`): before
    it, the finished blocks plus the streaming one; after it nothing — while the pane's
    `thinking_all` keeps the whole turn."""
    p = Printer(out=io.StringIO(), color=True)
    await p.handle(TurnStarted(1))
    await p.handle(ThinkingDelta("first\n\n"))
    await p.handle(ToolCallFinished("1", "Bash", False, "ok", 1.0, False))  # ends the block
    await p.handle(ThinkingDelta("second"))
    assert p.uncommitted_thinking == "first\n\nsecond" == p.thinking_all
    await p.handle(TurnStep(2))  # the response before it is in the message list now
    assert p.uncommitted_thinking == "" and p.thinking_all == "first\n\nsecond"
    await p.handle(ThinkingDelta("third"))
    assert p.uncommitted_thinking == "third"


async def test_the_pane_is_the_running_turn_s() -> None:
    """While the turn runs the pane shows its last thought; `TurnFinished` clears it — the
    thought is in the message list (Ctrl-O's), and a `✻ …` row left above the idle prompt reads
    like a new thought starting."""
    p = Printer(out=io.StringIO(), color=True)
    await p.handle(TurnStarted(1))
    await p.handle(ThinkingDelta("Let me run make check."))
    await p.handle(TextDelta("Live on the next metro start."))
    assert p.thinking_lines(80, 1) == ["Let me run make check."]  # the tail line while it runs
    await p.handle(END)
    assert p.thinking_lines(80, 1) == [] and p.thinking_all == "" and p.uncommitted_thinking == ""


async def test_uncommitted_thinking_ends_when_the_calls_start() -> None:
    """The loop appends the message (thinking included) before it runs the call: from the first
    `ToolCallStarted` the block is the message list's, not `uncommitted_thinking`'s — until the
    next `TurnStep` Ctrl-O would otherwise show the last thought twice, for as long as the tool
    runs."""
    p = Printer(out=io.StringIO(), color=True)
    await p.handle(TurnStarted(1))
    await p.handle(TurnStep(1))
    await p.handle(ThinkingDelta("I will run ls"))
    await p.handle(TextDelta("Running it."))  # ends the thinking block
    assert p.uncommitted_thinking == "I will run ls"  # not in the list yet
    await p.handle(ToolCallStarted("1", "Bash", {}, "ls"))
    assert p.uncommitted_thinking == "" and p.thinking_all == "I will run ls"  # the pane keeps it


async def test_thinking_hidden_entirely_when_disabled() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True, show_thinking=False, thinking="expanded")
    await p.handle(ThinkingDelta("secret reasoning"))
    await p.handle(END)
    assert "secret" not in out.getvalue() and p.thinking_lines(200, 5) == []


async def test_markdown_code_blocks_use_the_configured_theme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import metro.text as text_mod

    seen: list[str] = []

    class Recorder:
        def __init__(self, text: str, *, code_theme: str) -> None:
            seen.append(code_theme)
            self.parsed = []  # what model_markdown reads

    monkeypatch.setattr(text_mod, "Markdown", Recorder)  # model_markdown lives in text
    p = Printer(out=io.StringIO(), color=True)
    p.code_theme = "dracula"
    await p.handle(TextDelta("```python\nx = 1\n```\n"))
    await p.handle(END)
    assert seen == ["dracula"]


async def test_a_table_is_a_grid_in_the_printed_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model's table prints as the grid the transcript window draws (`test_transcript`): the frame, a rule
    between rows, a divider between columns (the user's call, 2026-12-12: "it needs borders & row/column
    separators"); the frame in one colour — the theme's border rule as rich reads it at 256 colours, its exact
    colour the window test's — the header bold, a cell in the answer's own colour; and the same rows without
    colour."""
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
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
    out = _Tty()
    p = Printer(out=out, color=True)
    await p.handle(TextDelta(table))
    await p.handle(END)
    text = out.getvalue()
    is_frame = ("╭", "│", "├", "╰")
    assert [row for row in (ANSI.sub("", line) for line in text.split("\n")) if row.startswith(is_frame)] == grid
    frame = re.search(rf"(\x1b\[38;5;\d+m){grid[0]}\x1b\[0m\n\1│\x1b\[0m", text)
    assert frame  # the frame in one colour: rich's reading of the theme's border rule
    assert "\x1b[1mLever\x1b[0m" in text  # the header bold
    assert "\x1b[0m A     \x1b[38;5;" in text[frame.end() :]  # a cell: no style of its own between two frame pieces
    plain = Printer(out=io.StringIO(), color=False)
    await plain.handle(TextDelta(table))
    await plain.handle(END)
    assert "\n".join(grid) in plain.out.getvalue()


# --- questions to the user: bold ------------------------------------------------------------------


async def test_questions_to_the_user_are_bold(monkeypatch: pytest.MonkeyPatch) -> None:
    """A line of the answer ending in `?` — a paragraph, a list item — is set bold, so the question
    stands out; statements, fenced code and the thinking are left as written."""
    monkeypatch.setenv("TERM", "xterm-256color")  # rich's own styles need a terminal
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    out = _Tty()
    p = Printer(out=out, color=True, thinking="expanded")
    await p.handle(ThinkingDelta("Why this?\n\n"))
    await p.handle(TextDelta("Added it.\n\n- Keep it?\n- Drop it.\n\n```sh\necho hi?\n```\n\nWant more?"))
    await p.handle(END)
    text = out.getvalue()
    assert "\x1b[1mWant more?\x1b[0m" in text and "\x1b[1mKeep it?\x1b[0m" in text
    assert "Added it." in text and "\x1b[1mAdded it.\x1b[0m" not in text
    assert "Drop it." in text and "\x1b[1mDrop it.\x1b[0m" not in text
    assert "\x1b[1mecho hi?\x1b[0m" not in text and "\x1b[1mWhy this?\x1b[0m" not in text


async def test_only_the_last_line_of_a_hard_wrapped_paragraph_is_bold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paragraph wrapped over several source lines (rich shows the breaks as spaces): the line
    ending in `?` is bold, the lines before it in the same paragraph are not."""
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    out = _Tty()
    p = Printer(out=out, color=True)
    await p.handle(TextDelta("Added the spec.\nWant a formula too?\n\nSecond para\nnot a question"))
    await p.handle(END)
    text = out.getvalue()
    assert "\x1b[1mWant a formula too?\x1b[0m" in text and "\x1b[1mAdded" not in text
    assert "\x1b[1mSecond para" not in text and "\x1b[1mnot a question" not in text


def test_prompt_bar_pads_to_the_width_only_with_colour(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dispatched prompt is bold on the theme's prompt ground, every row padded to the terminal
    width; without colour, or with a theme that has no ground, it is the bare line — no blanks."""
    monkeypatch.setenv("COLUMNS", "40")
    out = io.StringIO()
    p = Printer(out=out, color=True)
    p.prompt("go\nsecond line")
    bar = p.theme.prompt_code
    rows_ = out.getvalue().split("\n")[:2]
    assert all(r.startswith(bar) and r.endswith("\x1b[0m") for r in rows_)
    assert [len(_ANSI.sub("", r)) for r in rows_] == [40, 40]
    plain = io.StringIO()
    Printer(out=plain, color=False).prompt("go")
    assert plain.getvalue() == "> go\n"
    bare = io.StringIO()
    Printer(out=bare, color=True, theme=replace(MONOKAI, prompt_bg="")).prompt("go")
    assert bare.getvalue() == "\x1b[1m> go\x1b[0m\n"


def test_the_ground_puts_the_theme_under_every_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ground=True` (the real frontends): every row opens with the theme's text colour and ground,
    is re-based after each reset inside it — a coloured fragment's `␛[0m` would drop the ground for
    the plain text after it — padded to the terminal width and closed with a reset; a write's last
    row without a newline is left for the next write to continue. Without the flag, or with a theme
    that has neither colour, the bare line."""
    monkeypatch.setenv("COLUMNS", "20")
    base, reset = MONOKAI.base_code, "\x1b[0m"
    out = io.StringIO()
    p = Printer(out=out, color=True, ground=True)
    p._line(p._c(DIM, "dim") + " after")
    p._write("partial")
    p._write(" more\n")
    rows_ = out.getvalue().split("\n")
    assert rows_[0] == base + DIM + "dim" + reset + base + " after" + " " * 11 + reset  # 9 visible, padded to 20
    assert rows_[1] == base + "partial" + base + " more" + " " * 8 + reset  # 7 + 5 visible
    assert rows_[2] == ""
    plain = io.StringIO()
    Printer(out=plain, color=True).message("x")
    Printer(out=plain, color=True, ground=True, theme=replace(MONOKAI, fg="", bg="")).message("y")
    assert plain.getvalue() == "x\ny\n"


def test_the_ground_covers_a_blank_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row that shows nothing — the blank rows between an answer's paragraphs, the one after a
    call — is the whole width of ground, not `base ␛[0m` alone: `width % width` is 0, so the modulo
    that grounds a wrapped row's last screen row left every blank row to the terminal's background."""
    monkeypatch.setenv("COLUMNS", "20")
    base, reset = MONOKAI.base_code, "\x1b[0m"
    out = io.StringIO()
    p = Printer(out=out, color=True, ground=True)
    p.block("one\n\ntwo")
    p._line("")
    rows_ = out.getvalue().split("\n")
    assert rows_[0] == base + "one" + " " * 17 + reset
    assert rows_[1] == base + " " * 20 + reset
    assert rows_[2] == base + "two" + " " * 17 + reset
    assert rows_[3] == base + " " * 20 + reset  # the blank that closes a call's result


async def test_the_ground_survives_the_recolour(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ● recoloured in place reprints its row through the same sink: the base precedes the cursor
    motion (so the erase fills with the ground), the row is whole again."""
    monkeypatch.setenv("COLUMNS", "40")
    base = MONOKAI.base_code
    out = io.StringIO()
    p = Printer(out=out, color=True, ground=True)
    await p.handle(ToolCallStarted("1", "Bash", {"command": "true"}, "true"))
    await p.handle(ToolCallFinished("1", "Bash", False, "ok", 1.0, False))
    text = out.getvalue()
    assert text.count(base + "\x1b[1A\r\x1b[J" + OK + "●\x1b[0m" + base + " " + TOOL) == 1  # the green ● row
    assert all(len(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", r.replace("\r", ""))) <= 40 for r in text.split("\n"))  # rows fit


# --- finished calls: the ● is recoloured where it was printed ------------------------------------

WHITE_BULLET = f"\x1b[1m●\x1b[0m {TOOL}Bash\x1b[0m (true)\n"
GREEN_BULLET = f"{OK}●\x1b[0m {TOOL}Bash\x1b[0m (true)\n"


async def test_finished_call_recolors_its_bullet_one_row_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")  # the row count is derived from the width
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "Bash", {"command": "true"}, "true"))
    await p.handle(ToolCallFinished("1", "Bash", False, "ok", 1.0, False))
    text = out.getvalue()
    assert text.startswith(WHITE_BULLET)
    # one row up, erase to the end of the screen, the same line in green, then the result line
    assert text[len(WHITE_BULLET) :].startswith("\x1b[1A\r\x1b[J" + GREEN_BULLET)
    assert "⎿" in text and "ok" in text and ERR not in text


async def test_a_grounded_recolor_pads_the_call_line_by_its_visible_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """On the theme's ground every row is padded to the terminal width, the recolour's row too —
    and that row opens with `␛[NA␍`: `wcswidth` is -1 for a row holding a control character, which
    must not read as width 0, or a call line longer than the terminal takes the full width in
    padding and wraps under the row ledger (`_count`), and the next recolour lands short."""
    monkeypatch.setenv("COLUMNS", "80")
    ansi = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    for preview, pad in (("x" * 150, 1), ("true", 67)):  # a line past the width, to its last row's edge; one of 12 cells
        out = io.StringIO()
        p = Printer(out=out, color=True, ground=True)
        await p.handle(ToolCallStarted("1", "Bash", {}, preview))
        await p.handle(ToolCallFinished("1", "Bash", False, "", 1.0, False))
        plain = ansi.sub("", out.getvalue())
        row = plain[plain.index("\r") + 1 :].split("\n", 1)[0]  # the recolour's write: `␍` then its row
        assert row == f"● Bash ({preview})" + " " * pad


async def test_a_grounded_result_row_with_a_tab_is_one_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read's `N<TAB>line` preview: a tab measured as nothing (wcswidth is -1 for it) padded
    the row to the full width on top of its text, and the terminal wrapped it — a blank row under
    every such result, the row ledger off, the next recolour misplaced. Spaces for tabs."""
    monkeypatch.setenv("COLUMNS", "80")
    ansi = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    out = io.StringIO()
    p = Printer(out=out, color=True, ground=True)
    await p.handle(ToolCallStarted("1", "Read", {}, "a.py"))
    await p.handle(ToolCallFinished("1", "Read", False, "1\tcode\n2\tmore", 1.0, False))
    rows = [r for r in ansi.sub("", out.getvalue()).split("\n") if "code" in r or "more" in r]
    assert [len(r) for r in rows] == [80, 80] and rows[0].startswith("  ⎿ 1   code") and rows[1].startswith("    2   more")


async def test_recolor_reprints_the_sibling_bullets_below_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "Bash", {}, "true"))
    await p.handle(ToolCallStarted("2", "Bash", {}, "false"))
    await p.handle(ToolCallFinished("1", "Bash", False, "", 1.0, False))
    text = out.getvalue()
    second = f"\x1b[1m●\x1b[0m {TOOL}Bash\x1b[0m (false)\n"
    # two rows up (the cursor sits below both ● lines), then the sibling reprinted as it was
    assert text.count("\x1b[2A\r\x1b[J" + GREEN_BULLET + second) == 1
    await p.handle(ToolCallFinished("2", "Bash", True, "exit 1", 1.0, False))
    text = out.getvalue()
    # the second rewrite starts at its own row (three up: the sibling, the result and its time —
    # no blank yet, the step is still open): the green ● above is neither erased nor reprinted
    assert f"\x1b[3A\r\x1b[J{ERR}●\x1b[0m " in text and text.count(GREEN_BULLET) == 1
    assert f"{ERR}✗\x1b[0m exit 1\n" in text and f"{DIM}    0.0s\x1b[0m\n\n" in text  # the blank closes the step
    assert text.count("\n\n") == 1  # one blank for the whole step, after its last result


async def test_recolor_is_skipped_after_a_resize_or_for_an_unknown_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "Bash", {}, "true"))
    await p.handle(ToolCallStarted("2", "Bash", {}, "false"))
    monkeypatch.setenv("COLUMNS", "100")  # the ● lines would wrap differently now
    await p.handle(ToolCallFinished("1", "Bash", False, "", 1.0, False))
    await p.handle(ToolCallFinished("nope", "Bash", True, "", 1.0, False))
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


async def test_finished_call_prints_its_duration_on_its_own_line() -> None:
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "Bash", {}, "sleep 1"))
    await p.handle(ToolCallFinished("1", "Bash", False, "", 1234.0, True))
    assert out.getvalue().endswith(
        f"  {RESULT}⎿\x1b[0m{DIM} · truncated\x1b[0m\n{DIM}    1.2s\x1b[0m\n\n"  # result, time, blank
    )


async def test_a_result_is_a_few_shades_darker_than_the_model_s_text() -> None:
    """The user, 2026-12-18: "tool call results should use color a few shades darker than model response".
    The rows wear the theme's `result` colour and its `⎿` with them; the notes stay dim; an error stays the
    error colour, its mark included; a theme with no `result` wears its text colour."""
    out = io.StringIO()
    p = Printer(out=out, color=True)
    await p.handle(ToolCallStarted("1", "Bash", {}, "echo a; echo b"))
    await p.handle(ToolCallFinished("1", "Bash", False, "a\nb", 20.0, False))
    rows = out.getvalue().split("\n")
    first = next(i for i, r in enumerate(rows) if "⎿" in r)  # the ● row above carries the redraw's cursor codes
    assert rows[first].endswith(f"  {RESULT}⎿\x1b[0m {RESULT}a\x1b[0m") and rows[first + 1] == f"{RESULT}    b\x1b[0m"
    await p.handle(ToolCallStarted("2", "Bash", {}, "false"))
    await p.handle(ToolCallFinished("2", "Bash", True, "nope", 20.0, False))
    assert out.getvalue().split("\n")[-4] == f"  {ERR}✗\x1b[0m nope"  # an error: the mark alone, the text plain
    plain = Printer(out=io.StringIO(), color=True, theme=TERMINAL)
    await plain.handle(ToolCallStarted("3", "Bash", {}, "true"))
    await plain.handle(ToolCallFinished("3", "Bash", False, "done", 20.0, False))
    last = plain.out.getvalue().split("\n")[-4:-1]  # `\n\n` ends the blank row and leaves one empty tail after it
    assert last[0] == "  ⎿ done" and last[2] == ""  # no `result`, no `fg`: no code at all on the result's row


async def test_a_two_line_summary_is_two_rows_then_the_time() -> None:
    """A summary that keeps its lines apart (`tools.summary_of`): the `⎿` row, the next line at
    the time's column, the truncation note on the last of them."""
    out = io.StringIO()
    p = Printer(out=out, color=False)
    await p.handle(ToolCallFinished("1", "Bash", True, "out\n[stderr]", 300.0, True))
    assert out.getvalue() == "  ✗ out\n    [stderr] · truncated\n    0.3s\n\n"


def test_shell_result_is_a_whole_result_block() -> None:
    """`! command`'s output (`shell_body`: no timing line): a finished call's rows with every line
    — the notes kept, a `\\r`-redrawn progress line at its last frame — then the duration's own row;
    no output says so."""
    out = io.StringIO()
    Printer(out=out, color=False).shell_result("a\tb\n\nc\n[exit 2]", is_error=True, duration_ms=300.0, truncated=False)
    assert out.getvalue() == "  ✗ a   b\n\n    c\n    [exit 2]\n    0.3s\n\n"  # the tab as spaces, a blank row kept
    out = io.StringIO()
    Printer(out=out, color=False).shell_result("10%\r20%\r30% done\n", is_error=False, duration_ms=10.0, truncated=True)
    assert out.getvalue() == "  ⎿ 30% done · truncated\n    0.0s\n\n"  # the last frame only
    out = io.StringIO()
    Printer(out=out, color=False).shell_result("", is_error=False, duration_ms=10.0, truncated=True)
    assert out.getvalue() == "  ⎿ (no output) · truncated\n    0.0s\n\n"


def test_replay_draws_a_loaded_transcript_as_the_live_repl_did(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Printer.replay` — `metro --resume` into a fresh screen: each prompt its `> ` line, each message
    its text, its calls as finished `●` lines (green or red at once, never bold: nothing to recolour),
    the results under them with their duration rows and diffs, the usage line summing the turn's steps
    and timed by the timestamps; no thinking. A result without a duration (a denial, a record from
    before the field) has no time row; a compaction's summary is a `⚙` note and its text; a hook's
    context under a prompt is not the prompt's (the typed words alone, as the live REPL echoed them)."""
    monkeypatch.setenv("COLUMNS", "60")
    t0 = 1_000.0

    def at(m: Message, ts: float) -> Message:
        m.ts = ts
        return m

    def said(blocks: list, ts: float, used: Usage, turn: int) -> Message:
        return Message(Role.ASSISTANT, blocks, ts=ts, usage=used, api_turn=turn)

    u1 = at(user_message("first"), t0)
    a1 = said(
        [
            ThinkingBlock("a plan"),
            TextBlock("Working on it."),
            ToolUseBlock("a", "Bash", {"command": "echo ok"}),
            ToolUseBlock("b", "Bash", {"command": "false"}),
        ],
        t0 + 2,
        Usage(input_tokens=100, output_tokens=5),
        1,
    )
    u2 = at(
        user_message(
            blocks=[
                ToolResultBlock("a", "ok", False, "ok", duration_ms=1200.0),
                ToolResultBlock("b", "Permission denied: nope", True),
            ]
        ),
        t0 + 3,
    )
    a2 = said([TextBlock("All done.")], t0 + 12, Usage(input_tokens=50, output_tokens=10), 2)
    u3 = at(user_message("second\n\nContext from a UserPromptSubmit hook, not typed by the user:\nSession status updated.\n"), t0 + 20)
    a3 = said([ToolUseBlock("c", "Write", {"file_path": "f"})], t0 + 21, Usage(input_tokens=10, output_tokens=2), 1)
    u4 = at(
        user_message(blocks=[ToolResultBlock("c", "Created f\n+hello", False, "Created f (1 line)", "@@ -0,0 +1 @@\n+hello\n", 5.0)]),
        t0 + 22,
    )
    a4 = said([TextBlock("Written.")], t0 + 25, Usage(input_tokens=10, output_tokens=3), 2)
    out = io.StringIO()
    Printer(out=out, color=True).replay(
        [summary_message("Earlier: the setup."), u1, a1, u2, a2, u3, a3, u4, a4], prices=Prices(input=1_000_000.0)
    )
    text = out.getvalue()
    plain = "\n".join(r.rstrip() for r in _ANSI.sub("", text).split("\n"))  # the prompt bar pads its rows
    assert plain.startswith("⚙ compacted — the summary the context carries:\nEarlier: the setup.\n> first\nWorking on it.\n")
    assert f"{OK}●" in text and f"{ERR}●" in text and "\x1b[1m●" not in text  # finished at once, never bold
    assert "● Bash (echo ok)\n● Bash (false)\n  ⎿ ok\n    1.2s\n  ✗ Permission denied: nope\n\n" in plain
    # each turn closes with its usage line and its recap: the question asked, the count of its tool
    # calls (a failed one is the one fact the count alone hides), then the answer's own opening —
    # under the receipt
    assert (
        "All done.\nin 150  · out 15  · ctx 60/1.0M  · 2 api turns  · 12.0s  · $150.0000\n"
        "  ↳ asked: first\n  ↳ 2 tool calls · 1 failed\n  ↳ All done.\n> second\n" in plain
    )
    rows = plain[plain.index("● Write (") :].split("\n")
    assert rows[1] == "  ⎿ Created f (1 line)" and rows[2].startswith("  ╭") and "│" in rows[3]  # the diff as its box
    # the turn closes with its usage line, the question, the count, the answer's opening
    assert plain.endswith(
        "in 20  · out 5  · ctx 13/1.0M  · 2 api turns  · 5.0s  · $20.0000\n  ↳ asked: second\n  ↳ 1 tool call\n  ↳ Written.\n"
    )
    assert "a plan" not in plain  # the thinking is Ctrl-O's
    assert "Session status" not in plain and "not typed by the user" not in plain  # the hook's context too


async def test_write_tool_results_show_their_diff_as_a_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """The write tools' result: the summary line, then the diff as a box (`diff_box`) — a dim
    rounded frame, every row the full width on its ground: `-` dark red, `+` dark green, context
    and the gap on the code block's, the markers bold in their colour, the text never dimmed —
    then the duration as for any call. The diff is tool output: an injected escape sequence is
    stripped like everywhere else."""
    monkeypatch.setenv("COLUMNS", "60")  # the box is 58 wide, two cells in
    out = io.StringIO()
    p = Printer(out=out, color=True)
    diff = "@@ -3,2 +3,2 @@\n keep\n-\x1b[35mold\n+new\n@@ -20 +20 @@\n-a\n+b"
    await p.handle(ToolCallStarted("1", "Update", {}, "a.py"))
    await p.handle(ToolCallFinished("1", "Update", False, "Updated a.py (2 replacements, +2 -2)", 5.0, False, diff=diff))
    text = out.getvalue()
    lines = text.split("\n")
    at = next(i for i, r in enumerate(lines) if _ANSI.sub("", r).startswith("  ⎿"))  # the ⎿ wears the result colour now
    rows = lines[at:]
    plain = [_ANSI.sub("", r) for r in rows]
    assert plain[0] == "  ⎿ Updated a.py (2 replacements, +2 -2)"
    box = plain[1:9]
    assert box[0] == "  ╭" + "─" * 56 + "╮" and box[-1] == "  ╰" + "─" * 56 + "╯"
    assert all(len(r) == 60 for r in box)  # every row is one counted terminal line
    assert [r[4:-2].strip() for r in box[1:-1]] == [
        "3   keep",
        "4 - old",
        "4 + new",
        "⋯",
        "20 - a",
        "20 + b",
    ]
    assert MONOKAI.diff_ctx_bg_code in rows[2] and MONOKAI.diff_remove_bg_code in rows[3] and MONOKAI.diff_add_bg_code in rows[4]
    assert MONOKAI.diff_remove_mark_code + "-\x1b[0m" in rows[3] and MONOKAI.diff_add_mark_code + "+\x1b[0m" in rows[4]
    # the frame only, no dimmed line: the two borders and the side cells of the six rows
    assert sum(r.count("\x1b[2m") for r in rows[1:9]) == 14
    assert "\x1b[35m" not in text and "old" in text
    assert rows[9] == DIM + "    0.0s\x1b[0m" and rows[10] == ""
    out = io.StringIO()
    p = Printer(out=out, color=False)  # without colour the box is still the layout, in plain text
    await p.handle(ToolCallFinished("1", "Update", False, "Created a.py (1 line)", 5.0, False, diff=""))
    assert out.getvalue() == "  ⎿ Created a.py (1 line)\n    0.0s\n\n"  # no hunks: no box
    await p.handle(
        ToolCallFinished(
            "2",
            "Update",
            False,
            "Updated a.py (+1 -1)",
            5.0,
            False,
            diff="@@ -1 +1 @@\n-a\n+b",
        )
    )
    assert out.getvalue().endswith(
        "  ⎿ Updated a.py (+1 -1)\n  ╭" + "─" * 56 + "╮\n  │ 1 - a" + " " * 49 + " │\n"
        "  │ 1 + b" + " " * 49 + " │\n  ╰" + "─" * 56 + "╯\n    0.0s\n\n"
    )


async def test_clear_screen_scrolls_the_page_into_the_scrollback_and_restarts_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cursor to the bottom row, a newline per screen row (the page scrolls up whole, no blank
    padding, nothing dropped as `\x1b[2J` would), then home; the ledger and any open ● restart.
    With a ground the theme's background is current, so the scrolled-in rows take it (BCE). A
    pipe is left alone; behind the viewer the page waits, and its replay is as written — not through
    the ground, though a blank row now pads: a pad after the cursor's move would erase the bottom
    row before it scrolled."""
    monkeypatch.setattr("metro.render.terminal_size", lambda: (80, 4))
    out = _Tty()
    p = Printer(out=out, color=True)
    await p.handle(TurnStarted(1))
    await p.handle(ToolCallStarted("1", "Bash", {}, "ls"))  # an open ● on the ledger
    assert p.calls_in_flight and p._rows == 1
    p.clear_screen()
    assert out.getvalue().endswith("\x1b[4;1H" + "\n" * 4 + "\x1b[H")
    assert p._rows == 0 and not p.calls_in_flight
    grounded = Printer(out=_Tty(), color=True, ground=True, theme=MONOKAI)
    grounded.clear_screen()
    assert grounded.out.getvalue() == "\x1b[4;1H" + MONOKAI.base_code + "\n" * 4 + "\x1b[0m\x1b[H"
    pipe = io.StringIO()
    Printer(out=pipe, color=False).clear_screen()
    assert pipe.getvalue() == ""
    held = Printer(out=_Tty(), color=True, ground=True, theme=MONOKAI)
    held.suspend()  # the viewer owns the terminal: the page waits behind it
    held.clear_screen()
    held.message("after")
    assert held.out.getvalue() == ""
    held.resume()
    text = held.out.getvalue()
    head = text[: text.index("\n")]
    assert "\x1b[4;1H" in head and " " not in head
    assert text.count("\n") == 5 and "after" in text


# --- `silent`: the conversation window renders, `lines` keeps what the list does not hold ------------------


async def test_a_silent_printer_writes_nothing_and_keeps_metro_s_own_rows() -> None:
    """`scroll = metro`: the turn's rows — the prompt echo, a call, its result, the answer — are the
    conversation window's to render from the message list: nothing reaches the stream and none of
    them is kept. The banner, a note, a hook notice and a `! command`'s output are
    not in the list: kept in `lines`, plainly (no SGR), in order, a note dim."""
    out = io.StringIO()
    p = Printer(out=out, color=True, silent=True)
    p.message("metro 0.1.0 · glm")
    p.note("resumed session abc")
    await p.handle(TurnStarted(1))
    await p.handle(TextDelta("the answer"))
    assert p.live_text == "the answer"  # the window renders it while the message is not in the list yet
    await p.handle(ToolCallStarted("1", "Bash", {"command": "echo ok"}, "echo ok"))
    await p.handle(ToolCallFinished("1", "Bash", False, "ok", 1.0, False))
    await p.handle(TurnFinished(StopReason.END_TURN, Usage(input_tokens=10, output_tokens=2), 0.0, 1, False, 12))
    await p.handle(HookNotice("hook says hi"))
    p.shell_result("first\nsecond\n", is_error=False, duration_ms=12.0, truncated=False)
    assert out.getvalue() == "" and p.live_text == ""  # the turn's end hands the text to the message list
    assert [(row[0], row[1]) for row in p.lines[:6]] == [  # a Printer alone has no `at`: every row is -1, a head or tail note
        ("metro 0.1.0 · glm", False),
        ("resumed session abc", True),
        ("  ⚠ hook says hi", False),
        ("  ⎿ first", False),
        ("    second", False),
        ("    0.0s", True),
    ]
    assert p.lines[2][3] == "warn" and p.lines[0][3] == ""  # the hook row keeps its kind: the window paints it warn; the banner has none
    # not silent: the same rows go to the stream, nothing is kept
    plain = Printer(out=out, color=False)
    plain.note("a note")
    assert "a note" in out.getvalue() and plain.lines == []


def test_turn_usage_lines_close_each_turn_by_its_last_message() -> None:
    """The usage line of each turn — its steps summed — by the index of its last assistant message; a
    turn whose last message carries no usage has none."""
    p = Printer(out=io.StringIO(), color=False)
    a1 = Message(Role.ASSISTANT, [TextBlock("one")], usage=Usage(input_tokens=10, output_tokens=1))
    a2 = Message(Role.ASSISTANT, [TextBlock("two")], usage=Usage(input_tokens=20, output_tokens=2))
    lines = p.turn_usage_lines([user_message("first"), a1, user_message("second"), a2])
    assert list(lines) == [1, 3] and lines[1].startswith("in 10") and lines[3].startswith("in 20")
    assert p.turn_usage_lines([user_message("first"), Message(Role.ASSISTANT, [TextBlock("x")])]) == {}


def test_a_message_that_never_finished_gets_its_usage_line_marked_cancelled() -> None:
    """A cancelled turn's kept text carries `interrupted` as its stop reason (`AgentLoop._keep_cut_text`):
    the window's usage line says `[cancelled]`, as the live one does — live and again on resume, from
    the list alone (2026-12-06). A finished message's line never does."""
    p = Printer(out=io.StringIO(), color=False)
    cut = Message(Role.ASSISTANT, [TextBlock("I must stop")], stop_reason=StopReason.INTERRUPTED, usage=Usage())
    (line,) = p.turn_usage_lines([user_message("go"), cut]).values()
    assert line.endswith("[cancelled]")
    whole = Message(Role.ASSISTANT, [TextBlock("done")], stop_reason=StopReason.END_TURN, usage=Usage())
    (line,) = p.turn_usage_lines([user_message("go"), whole]).values()
    assert "[cancelled]" not in line


def test_a_turn_ending_on_a_tool_step_puts_its_usage_line_under_the_results() -> None:
    """The window draws a step as its calls, then its results — so a turn whose last assistant message
    carries tool uses (a Ctrl-C, `max_tokens`) has its `⎿` rows AFTER that message. The usage line keyed
    to the assistant message landed between the `●`s and the `⎿`s, splitting the step (the user:
    "diff is not in correct place", 2026-12-05): it goes under the results message instead."""
    p = Printer(out=io.StringIO(), color=False)
    a = Message(Role.ASSISTANT, [ToolUseBlock("t1", "Bash", {"command": "ls"})], usage=Usage(input_tokens=10, output_tokens=1))
    results = Message(Role.USER, [ToolResultBlock("t1", "[cancelled]", is_error=True)])
    assert list(p.turn_usage_lines([user_message("go"), a, results])) == [2]  # the results, not the assistant message
    assert list(p.turn_usage_lines([user_message("go"), a])) == [1]  # no results followed: the assistant, as before
    assert list(p.turn_usage_lines([user_message("go"), a, results, user_message("next")])) == [2]


async def test_a_retry_drops_the_failed_attempt_s_thought() -> None:
    """Thinking alone was streamed and the attempt failed: retried (`AgentLoop._stream`, 2026-12-05).
    The failed attempt's thought is nobody's — the retry thinks anew — so the viewer's live thinking
    must not carry it into the next message."""
    from metro.types import RetryScheduled

    p = Printer(out=io.StringIO(), color=False)
    await p.handle(ThinkingDelta("first try…"))
    assert p.uncommitted_thinking == "first try…"
    await p.handle(RetryScheduled(1, 1.0, "ReadTimeout: "))
    assert p.uncommitted_thinking == ""
    await p.handle(ThinkingDelta("second try"))
    assert p.uncommitted_thinking == "second try"
