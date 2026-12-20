"""The real prompt_toolkit + patch_stdout path in a pty with an emulated terminal.

`tests/pty_harness.py` runs the REPL as a child process (ScriptedRepl writes to StringIO and
overrides `_prompt`, so it never exercises the terminal); the parent answers the cursor-position
queries, so the bottom-pinned layout appears at once.
"""

from __future__ import annotations

import re
from typing import Any

import pty_harness  # the tests' own module, beside conftest; until 2026-12-11 it was fixtures/_pty.py, loaded by path
import pytest

from metro import __version__
from metro.theme import MONOKAI


def _hex(role: str) -> str:
    """A theme role's hex as pyte names a cell (no `#`): the test reads the colour off the theme, never
    pins it — `MONOKAI.ok` in the assertion, `a6e22e` nowhere (METRO.md: no colour literal in the tests;
    2026-12-05, when a one-line theme edit broke two scenarios that had)."""
    return role.lstrip("#")


@pytest.mark.slow
def test_prompt_sits_at_the_bottom_with_rules_and_finished_bullets_recoloured() -> None:
    screen, shots = pty_harness.run_repl(80, 20)  # tall enough to keep both bullets on screen, over the turn's recap rows
    rows = [r.rstrip() for r in screen.display]
    # the block is the last five rows: rule / input / rule / toolbar / hint row; output above
    y = next(i for i, r in enumerate(rows) if r.startswith("›"))  # noqa: RUF001
    assert y == len(rows) - 4 and rows[y - 1].startswith("─") and rows[y + 1].startswith("─")
    # the lower rule carries vim's mode in vim's own words over its fill, bold; the hint row under
    # the toolbar does not (the fixture prompts in vi insert mode)
    assert rows[y + 1] == "─ -- INSERT -- " + "─" * 65 and screen.buffer[y + 1][2].bold
    assert rows[y + 2].startswith("✻") and "effort medium" in rows[y + 2]  # the default level
    assert "yolo mode" in rows[y + 3] and "Shift+Tab" in rows[y + 3] and "INSERT" not in rows[y + 3]
    assert {screen.buffer[r][79].bg for r in (y, y + 3)} == {"272822"}  # the input and hint rows sit on the ground
    assert "done" in "\n".join(rows[: y - 1]) and "api turn" in "\n".join(rows[: y - 1])
    assert shots["startup"].display[y].startswith("›")  # noqa: RUF001 — at the bottom from the start
    # the whole screen wears the theme's ground from the first frame — the banner rows, the empty
    # rows above the block (the filler, painted like the block), the block — none left to the terminal
    startup = shots["startup"]
    edges = [startup.buffer.get(r, {}).get(79) for r in range(16)]
    assert all(cell is not None and cell.bg == "272822" for cell in edges), [c and c.bg for c in edges]
    # the two scripted bash calls finished: the window is the viewer's rendering — the ● carries its
    # call's outcome, green for `echo ok` and red for `false` (the user, 2026-12-05: "tool bullet
    # should be green for successful calls, red otherwise"; until then both stayed the tool colour,
    # which in monokai is the same green as ok — and the error was marked by its `✗` row only)
    bullets = [
        (rows_cells[0].fg, "".join(c.data for c in rows_cells.values()).strip())
        for y, rows_cells in screen.buffer.items()
        if rows_cells and rows_cells[0].data == "●"
    ]
    # 24-bit in the pty (COLORTERM=truecolor): pyte names the cells by the theme's own hex
    assert [fg for fg, _ in bullets] == [_hex(MONOKAI.ok), _hex(MONOKAI.error)]
    assert bullets[0][1].endswith("(echo ok)") and bullets[1][1].endswith("(false)")
    # each result directly under its own call (the user, 2026-12-05), a blank between the pairs:
    # ● echo ok / ⎿ ok / [0.0s] / "" / ● false / ✗ / [0.0s] — never both ● then both results
    y_ok = next(i for i, r in enumerate(rows) if r.startswith("● Bash (echo ok)"))
    y_err = next(i for i, r in enumerate(rows) if r.startswith("● Bash (false)"))
    # the duration is the call's own time, any value: a loaded machine's `false` took 0.1 s in a whole-suite
    # run (2026-12-09) — what is pinned is that each result sits under its own call
    duration = r"  \[\d+\.\ds\]"
    assert rows[y_ok + 1] == "⎿ ok" and re.fullmatch(duration, rows[y_ok + 2]) and rows[y_ok + 3] == ""
    assert rows[y_err + 1] == "✗ [exit 1]" and re.fullmatch(duration, rows[y_err + 2]) and y_err == y_ok + 4
    assert not any(r.startswith(("⎿ Bash:", "✗ Bash:")) for r in rows)  # never a labelled result
    # every row sits on the theme's ground, padded to the width: the ● rows' last cells too
    assert {screen.buffer[y][79].bg for y in screen.buffer if screen.buffer[y][0].data == "●"} == {_hex(MONOKAI.bg)}


@pytest.mark.slow
def test_the_question_menu_is_rows_above_the_line_and_the_line_its_answer_field() -> None:
    """The Question tool over the real key path (`child(mode="question")`, five turns): the box is rows
    of the block right above the input — the sentence, `●` on the default, the pick in reverse video — a
    digit picks and Enter takes the option; letters typed go to the line and Enter sends them; Esc with
    nothing typed skips; `0` + Enter takes `Type something` and a digit goes to the line; a `/btw` on
    the line is a command still — and its answer's box waits for the question to be answered (a modal over
    the menu would swallow its keys). Each result sits under its call, under the options it chose between."""
    shots: dict[str, Any] = pty_harness.run_question(90, 22)

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    def box(shot: Any) -> list[str]:
        return [r.strip().strip(" │") for r in rows(shot) if r.strip().startswith(("╭─", "│", "╰"))]

    def picked(shot: Any) -> str:
        """The row with reverse-video cells, stripped of its frame."""
        return next(
            "".join(c.data for c in cells.values()).strip(" │") for cells in shot.buffer.values() if any(c.reverse for c in cells.values())
        )

    asked = box(shots["asked"])
    assert asked[0].startswith("╭─ ? ") and asked[1] == "Which design?"
    # a label on a line of its own, its explanation under it (2026-12-08: the user — "long lines in question mode
    # can't be read, variants should be able to span multiple lines, explanation of the options should be present")
    assert asked[2] == "● 1 · Unbounded" and asked[3] == "waits for the user"
    assert asked[4] == "2 · Bounded" and asked[5] == "300 s, then the default"
    assert asked[6] == "0 · Type something" and "↑/↓ or 1-9 pick · enter choose · esc skip" in asked[7]
    assert picked(shots["asked"]) == "● 1 · Unbounded"  # the pick starts on the default
    assert picked(shots["picked"]) == "2 · Bounded"  # the digit 2 moved it
    assert "› my own words" in rows(shots["typed"])  # noqa: RUF001 — the prompt glyph; the line under the box is the answer field
    assert "enter send" in box(shots["line"])[7]  # `Type something` chosen: the hint says the line is the answer
    assert "› 42" in rows(shots["typed digit"])  # noqa: RUF001 — the prompt glyph; a digit went to the line, not the pick
    side = rows(shots["side"])
    assert "btw answered — shown when the waiting ask is answered" in "\n".join(side)  # a /btw on the line ran beside the question…
    assert "side answer" not in "\n".join(side) and "esc skip" in "\n".join(side)  # …and its box waited: the question stayed answerable
    assert "esc skip" in "\n".join(rows(shots["question again"]))  # still open under the typed answer
    shown = box(shots["shown"])
    assert shown and shown[0].startswith("╭─ btw ") and "side answer" in shown  # answered: the held answer's box
    assert not box(shots["closed"])  # Esc closes it
    first = rows(shots["first"])
    call = first.index("● Question (Which design?)")
    assert first[call + 1 : call + 4] == [
        "    ● 1 · Unbounded — waits for the user",
        "      2 · Bounded — 300 s, then the default",
        "⎿ Bounded",
    ]
    for label, result in (
        ("second", "⎿ my own words"),
        ("third", "✗ the user dismissed the question"),
        ("fourth", "⎿ 42"),
        ("done", "⎿ after the side question"),
    ):  # each in its own turn's snapshot: the window holds the last turns alone
        assert result in "\n".join(rows(shots[label])), (label, result)


@pytest.mark.slow
def test_esc_is_normal_mode_at_once_and_esc_enter_accepts() -> None:
    """Regression: a binding that starts with Escape (`escape, enter` → a newline, meant for
    emacs) made prompt_toolkit hold every Esc back until the next key or its one-second prefix
    timeout — the `-- NORMAL --` words landed a key late, and Esc then Enter inserted a newline
    instead of accepting the prompt. And prompt_toolkit's input layer holds a lone ESC for its
    half-second `ttimeoutlen` before it is the Esc key at all. Both timers are Vim's and set low
    (`layout.KEY_FLUSH_TIMEOUT`, `KEY_PREFIX_TIMEOUT`); the fixture takes `escape` inside 0.4 s,
    which neither default meets."""
    r: dict[str, Any] = pty_harness.run_escape(80, 10)

    def rule(shot: Any) -> str:
        return next(row for row in shot.display if row.startswith("─ -- "))

    assert rule(r["shots"]["escape"]).startswith("─ -- NORMAL -- ")
    assert rule(r["shots"]["insert"]).startswith("─ -- INSERT -- ")
    assert rule(r["shots"]["normal_again"]).startswith("─ -- NORMAL -- ")
    assert "done" in "\n".join(r["shots"]["turn"].display)  # Enter in normal mode accepted the prompt
    assert r["code"] == 0


@pytest.mark.slow
def test_the_shell_page_scrolls_into_the_scrollback_at_start() -> None:
    """The start's clear is soft: the page the shell left (a prompt row on the screen before metro
    wrote anything) is in the scrollback afterwards — the terminal's own reaction to the bytes,
    on a HistoryScreen. A `\x1b[2J` in its place would erase the page and leave the history empty."""
    r: dict[str, Any] = pty_harness.run_fresh_page(80, 10)
    assert any("$ ls" in row for row in r["scrolled"]), r["scrolled"]
    assert "/help" in "\n".join(r["shots"]["startup"].display) and r["code"] == 0


@pytest.mark.slow
def test_ctrl_t_effort_slider_is_a_popup_over_the_input_block() -> None:
    """The real key path: Ctrl-T floats the box over the input block's bottom rows (input, lower
    rule, toolbar, hint row — blank flanks, nothing else moves), → moves the knob, Esc closes it
    with the level untouched, Ctrl-T + ← + Enter sets the pick."""
    shots: dict[str, Any] = pty_harness.run_slider(80, 14)

    def popup_rows(shot: Any) -> list[int]:
        """The box's screen rows; it is centred, so its lines start with padding."""
        return [i for i, r in enumerate(shot.display) if r.strip().startswith(("╭─", "│", "╰"))]

    def popup(shot: Any) -> list[str]:
        return [shot.display[i].strip() for i in popup_rows(shot)]

    def toolbar(shot: Any) -> str:
        return next(r for r in shot.display if r.startswith("✻"))

    def input_row(shot: Any) -> int:
        return next(i for i, r in enumerate(shot.display) if r.startswith("›"))  # noqa: RUF001

    rows = shots["startup"].display
    y = input_row(shots["startup"])  # the block: rule / input / rule / toolbar / hint row
    assert popup_rows(shots["startup"]) == []  # closed: nothing floats
    box = popup(shots["open"])
    assert popup_rows(shots["open"]) == list(range(y, len(rows)))  # the block's bottom four rows
    assert box[0].startswith("╭─ effort") and box[1].endswith("max │")
    assert box[2] == "│ " + "━" * 9 + "●" + "─" * 27 + " │"  # the knob under medium (stop 9 of 37)
    assert box[3] == "╰── ←/→ move · enter set · esc cancel ──╯"
    assert shots["open"].display[y - 1].startswith("─")  # the upper rule stays above the box
    assert "›" not in shots["open"].display[y] and "✻" not in "\n".join(shots["open"].display)  # noqa: RUF001
    assert "━" * 18 + "●" in popup(shots["moved"])[2]  # high
    assert popup_rows(shots["reverted"]) == [] and "effort medium" in toolbar(shots["reverted"])
    assert popup(shots["picked"])[2] == "│ " + "●" + "─" * 36 + " │"  # low, the first stop
    assert popup_rows(shots["kept"]) == [] and "effort low" in toolbar(shots["kept"])
    # nothing moved: the block is where it was, with the input back
    assert [input_row(shots[s]) for s in ("startup", "reverted", "kept")] == [y] * 3
    assert shots["kept"].display[y - 1].startswith("─")


@pytest.mark.slow
def test_slash_completion_popup_above_the_prompt_rule() -> None:
    """The real key path, on a screen the turn has filled: `/` opens the list above the input's
    upper rule — six rows, the output above gives way, the block stays — `e` narrows it to two
    rows right above the rule, Tab puts the pick into the input and marks its row, ↑ goes back to
    the typed word, Backspace widens the list, a word that completes to itself closes it and
    leaves blank rows; the second word of `/effort` completes to all five levels, Tab picks one
    and Enter runs it."""

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    def input_row(shot: Any) -> str:
        return next(r for r in rows(shot) if r.startswith("›"))  # noqa: RUF001

    def input_y(shot: Any) -> int:
        return next(i for i, r in enumerate(rows(shot)) if r.startswith("›"))  # noqa: RUF001

    def above_rule(shot: Any) -> list[str]:
        """The six rows above the upper rule: the list's rows from the bottom up, blanks above."""
        y = input_y(shot)
        assert rows(shot)[y - 1].startswith("─")
        return rows(shot)[y - 7 : y - 1]

    def toolbar(shot: Any) -> str | None:
        return next((r for r in rows(shot) if r.startswith("✻")), None)

    shots: dict[str, Any] = pty_harness.run_completion(80, 14)  # the recap's two rows sit under the usage line
    y = input_y(shots["turn"])
    assert y == len(rows(shots["turn"])) - 4  # rule / input / rule / toolbar / hint row
    window = rows(shots["turn"])[: y - 1]
    assert "done" in "\n".join(window) and "api turn" in window[y - 5]  # the usage line, the recap's three rows under it, the block
    assert window[y - 4 : y - 1] == [
        "  ↳ asked: run the two commands",
        "  ↳ 2 tool calls · 1 failed",
        "  ↳ done",
    ]  # the recap: the question, the count, then the answer's opening
    open_ = shots["open"]
    assert input_y(open_) == y and input_row(open_) == "› /"  # noqa: RUF001 — the block stays
    assert "effort medium" in (toolbar(open_) or "")
    full = [
        "  /agents           the running sub-agents: select one, see its history, pause …",
        "  /btw <question>   ask a side question outside the session, nothing kept",
        "  /clear            start a new session",
        "  /compact [focus]  summarise the transcript, optionally focusing on a topic",
        "  /context          what one request is made of: the prompt's parts, the tools …",
        "  /diff             the last turn's patch — to the chat as a file when asked … ↓",
    ]  # alphabetical, six rows, ↓ = the list continues below
    assert above_rule(open_) == full
    # the output above gave way: the recap's three rows are all of the transcript left above the list
    # (the answer and its usage line have scrolled off; the question, the count and the opening remain)
    assert (
        rows(open_)[:3]
        == [
            "  ↳ asked: run the two commands",
            "  ↳ 2 tool calls · 1 failed",
            "  ↳ done",
        ]
        and rows(open_)[3] == full[0]
    )
    narrowed = shots["narrowed"]
    assert input_row(narrowed) == "› /e"  # noqa: RUF001
    # two rows hugging the rule; the four rows above them are the window's again (under `terminal`
    # the renderer never shrank its region, so they stayed blank — the window fills back in)
    assert above_rule(narrowed)[4:] == [
        "  /effort [level]  show or set the effort level (Ctrl-T)",  # everything fits: no ↓
        "  /exit            leave the REPL",
    ]
    assert all(r in rows(shots["turn"]) for r in above_rule(narrowed)[:4] if r.strip()) and input_y(narrowed) == y
    picked = shots["picked"]
    assert input_row(picked) == "› /effort"  # Tab put the first match into the buffer  # noqa: RUF001
    marker = picked.buffer[y - 3][0]  # the selected row's marker cell (first of the two)
    assert marker.data == "▸" and marker.fg == "cyan" and marker.bold
    assert rows(picked)[y - 3].startswith("▸ /effort [level]")
    assert input_row(shots["restored"]) == "› /e"  # ↑ past the first item: the typed word again  # noqa: RUF001
    assert not any(r.startswith("▸") for r in rows(shots["restored"]))  # and no selection
    assert above_rule(shots["widened"]) == full
    closed = shots["closed"]
    assert input_row(closed) == "› /effort" and not any(r.startswith("  /") for r in above_rule(closed))  # noqa: RUF001 — the list is gone, the window's rows are back
    assert toolbar(closed) is not None and "effort medium" in toolbar(closed)  # the block is whole again
    values = shots["values"]
    assert input_row(values) == "› /effort"  # plus a trailing space the screen does not show  # noqa: RUF001
    assert above_rule(values)[1:] == ["  low", "  medium", "  high", "  xhigh", "  max"] and above_rule(values)[0].startswith(
        "  ↳ done"
    )  # the window's row above the five levels: the turn's recap, the transcript's last rows
    # every cell of the popup's rows and of the hint row sits on the theme's ground: the list's
    # Window is painted like the rest of the block, so a short row (`low`, `max`) leaves no strip of
    # the terminal's own background to the right of its text
    for shot in (open_, values):
        assert {shot.buffer[r][x].bg for r in range(y - 7, y - 1) for x in range(80)} == {"272822"}
    assert {shots["turn"].buffer[len(rows(shots["turn"])) - 1][x].bg for x in range(80)} == {"272822"}
    assert input_row(shots["value-picked"]) == "› /effort low"  # noqa: RUF001
    assert rows(shots["value-picked"])[y - 6].startswith("▸ low")
    run = shots["run"]
    assert "> /effort low" in rows(run) and "effort: low (applies from the next request)" in rows(run)
    assert toolbar(run) is not None and "effort low" in toolbar(run)
    assert not any(r.startswith(("▸", "  /")) for r in rows(run))  # accepted: the list is gone
    assert input_y(run) == y


@pytest.mark.slow
def test_ctrl_o_viewer_renders_markdown_in_colour() -> None:
    """The real key path: Ctrl-O opens the viewer on the turn just finished — the prompt bold,
    the thinking block behind a cyan `✻` with rich's bullets (bold `then`), the call with a bold
    cyan name, the answer with bold `good` and the code block — each once (the live copy goes
    once the message is in the list); `gg` shows the top, q returns to the prompt. The footer is
    two rows: the title with the quit hint, then the vim keys."""
    shots: dict[str, Any] = pty_harness.run_transcript(80, 18)  # the whole turn with its blank lines

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    def find(shot: Any, text: str) -> int:
        return next(i for i, r in enumerate(rows(shot)) if text in r)

    top = shots["top"]
    assert rows(top)[0] == "" and rows(top)[1] == "> run the command"
    assert top.buffer[1][0].bold  # the prompt block is bold
    assert top.buffer[0][79].bg == _hex(MONOKAI.bg) and top.buffer[0][0].fg == _hex(MONOKAI.fg)  # the theme's ground and text
    y = find(top, "✻ Plan first.")
    assert top.buffer[y][0].data == "✻" and top.buffer[y][0].fg == _hex(MONOKAI.accent)  # the accent, whole (24-bit)
    assert rows(top)[y + 2] == "   • check pytest" and rows(top)[y + 3] == "   • then run"
    assert top.buffer[y + 3][5].bold  # **then**
    call = find(top, "● Bash (echo ok)")
    name = top.buffer[call][2]
    assert name.data == "B" and name.fg == _hex(MONOKAI.tool) and name.bold  # as printed: the tool colour
    assert top.buffer[find(top, "All good.")][4].bold  # **good**
    assert "x = 1" in rows(top)[find(top, "x = 1")] and "⎿ ok" in rows(top)
    assert sum("Plan first" in r for r in rows(top)) == 1  # no live copy next to the message's
    assert "q / Ctrl-O closes" in rows(top)[-1]  # the one footer row: title and quit hint, no keys
    opened = shots["open"]
    assert "x = 1" in "\n".join(rows(opened)) and "closes" in rows(opened)[-1]  # opened at the end
    closed = shots["closed"]
    assert any(r.startswith("✻ work") for r in rows(closed))  # the toolbar is back
    assert any(r.startswith("›") for r in rows(closed))  # noqa: RUF001 — and the input


@pytest.mark.slow
def test_transcript_viewer_moves_with_vim_keys() -> None:
    """The real key path, twenty lines in an eleven-row window (twelve less the one footer row): sixteen
    of the script and, under the answer, the turn's usage line and its recap (2026-12-07). `gg` the top
    with the cursor on line 0; Ctrl-D scrolls half a page — the view starts at line 5 and the cursor
    follows to the new top line's first non-blank; `2j` two lines down (the view stays); `zz` centres the
    cursor's line (the view from line 2, the cursor on row 5); `{` the blank line above (row 2); `G` the
    end, at its first non-blank; `10G` line ten by count — `⎿ ok`, the top row of the view that keeps the
    end in sight; q leaves."""
    shots: dict[str, Any] = pty_harness.run_vim_keys(80, 12)

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    def cursor(shot: Any) -> tuple[int, int]:
        return shot.cursor.y, shot.cursor.x

    opened = shots["open"]
    assert rows(opened)[0] == "⎿ ok" and rows(opened)[6] == " x = 1" and rows(opened)[10] == "  ↳ All **good**."  # lines 9-19
    assert cursor(opened) == (10, 17)  # the end of the text
    top = shots["top"]
    assert rows(top)[1] == "> run the command" and rows(top)[9] == "⎿ ok" and cursor(top) == (0, 0)
    half = shots["half"]
    assert rows(half)[0] == "   • check pytest" and rows(half)[7] == "All good." and rows(half)[10] == " x = 1"  # lines 5-15
    assert cursor(half) == (0, 3)  # the cursor followed to the new top line
    assert rows(shots["count"]) == rows(half) and cursor(shots["count"]) == (2, 0)  # cursor only
    center = shots["center"]
    assert rows(center)[1] == "✻ Plan first." and rows(center)[7] == "⎿ ok"  # lines 2-12
    assert cursor(center) == (5, 0)  # line 7, centred
    assert rows(shots["paragraph"]) == rows(center) and cursor(shots["paragraph"]) == (2, 0)
    end = shots["end"]
    assert rows(end)[6] == " x = 1" and rows(end)[10] == "  ↳ All **good**." and cursor(end) == (10, 2)  # the first non-blank
    assert rows(shots["goto"]) == rows(end) and cursor(shots["goto"]) == (
        0,
        0,
    )  # line 10, `⎿ ok`: the view's top row, the end still in sight


@pytest.mark.slow
def test_the_viewer_searches_with_slash_as_in_vim() -> None:
    """The real key path. `/Plan`: the match is previewed while the pattern is typed — the view leaves
    the end for the thinking row, the pattern in a row of its own above the footer, the cursor on its
    first character; Enter keeps it and paints it, the accent's ground with the theme's ink on it —
    under the cursor reversed and bold; `G` the end, `n` wraps back to the match; a `q` typed into a
    pattern is a letter (the motions are off while one is typed) and a pattern nothing matches moves
    nothing; Esc leaves the search with the cursor where `/` was typed, the viewer still open."""
    shots: dict[str, Any] = pty_harness.run_search(80, 12)

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    def cursor(shot: Any) -> tuple[int, int]:
        return shot.cursor.y, shot.cursor.x

    def paint(shot: Any, x: int) -> tuple[str, str, bool, bool]:
        cell = shot.buffer[0][x]  # the row `✻ Plan first.`: the match is at columns 2-5
        return cell.fg, cell.bg, bool(cell.bold), bool(cell.underscore)  # the current match: bold and underlined (N12), never reverse

    assert rows(shots["open"])[10] == "  ↳ All **good**." and cursor(shots["open"]) == (
        10,
        17,
    )  # at the end: the answer, its usage line, its recap (2026-12-07)
    search = shots["search"]
    assert rows(search)[0] == "✻ Plan first." and "x = 1" not in rows(search)  # the view jumped to the match
    assert rows(search)[10] == "/Plan" and "closes" in rows(search)[11]  # the pattern in its own row, the footer under it
    assert cursor(search) == (10, 5)  # the field's own, after `/Plan`: the preview's cursor is in the paint alone
    accepted = shots["accepted"]
    assert rows(accepted)[:10] == rows(search)[:10] and "/Plan" not in rows(accepted) and cursor(accepted) == (0, 2)
    on_cursor = (_hex(MONOKAI.bg), _hex(MONOKAI.accent), True, True)
    assert {paint(search, x) for x in range(2, 6)} == {on_cursor}  # previewed: the match under the cursor, bold and underlined
    assert {paint(accepted, x) for x in range(2, 6)} == {on_cursor}
    below = shots["below"]
    assert cursor(below) == (1, 0) and {paint(below, x) for x in range(2, 6)} == {(_hex(MONOKAI.bg), _hex(MONOKAI.accent), False, False)}
    assert rows(shots["end"])[10] == "  ↳ All **good**." and cursor(shots["end"]) == (
        10,
        2,
    )  # `G`: the end, now the recap's last row under the answer (2026-12-07)
    assert rows(shots["next"]) == rows(below) and cursor(shots["next"]) == (0, 2)  # `n` wrapped round the ends
    miss = shots["miss"]
    assert rows(miss)[:10] == rows(accepted)[:10] and rows(miss)[10] == "/query" and "closes" in rows(miss)[11]
    assert cursor(miss) == (10, 6) and paint(miss, 2) == on_cursor  # the field's cursor; the kept search's paint, the cursor still on it
    assert rows(shots["aborted"]) == rows(accepted) and cursor(shots["aborted"]) == (
        0,
        2,
    )  # Esc: back where `/` was typed — at the match, after `n`


@pytest.mark.slow
def test_the_wheel_is_the_terminals_and_the_viewers_once_open() -> None:
    """The prompt never asks the terminal for mouse reporting (a notch is the terminal's to scroll its
    own scrollback; text selects without a bypass modifier). Ctrl-O opens the viewer, which asks and
    takes the packets a multiplexer forwards (SGR): a notch up moves the window three rows (lines
    9-19 at the end, then 6-16, then 3-13 — the turn's usage line and its recap stand under the answer
    in the viewer now, 2026-12-07), a notch down brings the answer's code back, one more the end, and
    one more, already at the end, closes it (the prompt's hint row is back)."""
    r: dict[str, Any] = pty_harness.run_wheel(80, 12)
    assert r["mouse_asked"]  # the viewer's ask, seen once it opened — the prompt's frames never did
    shots = r["shots"]

    def rows(shot: Any) -> list[str]:
        return [row.rstrip() for row in shot.display]

    opened = shots["open"]
    assert rows(opened)[0] == "⎿ ok" and rows(opened)[6] == " x = 1" and rows(opened)[10] == "  ↳ All **good**."  # lines 9-19: the end
    assert "closes" in rows(opened)[-1]
    assert rows(shots["one notch"])[0] == "   • then run" and " x = 1" in rows(
        shots["one notch"]
    )  # lines 6-16: three rows, the code still in sight
    scrolled = shots["scrolled"]
    assert rows(scrolled)[0] == "✻ Plan first." and "x = 1" not in rows(scrolled)  # lines 3-13: six rows up, the code off the screen
    assert "closes" in rows(scrolled)[-1]  # scrolled, not closed
    back = shots["back"]
    assert rows(back)[0] == "   • then run" and " x = 1" in rows(back)  # three rows down: the code back
    assert (
        rows(shots["end again"])[0] == "⎿ ok" and rows(shots["end again"])[10] == "  ↳ All **good**."
    )  # the end again: the view it opened with
    closed = shots["closed"]
    assert "closes" not in rows(closed)[-1] and "Shift+Tab" in rows(closed)[-1]  # the viewer is gone


def _rows(shot: Any) -> list[str]:
    return [row.rstrip() for row in shot.display]


def _frame_rows(rows: list[str]) -> int:
    """How many rows a box's frame spans on a snapshot: its sides and borders (`│`, `╭`, `╰`)."""
    return sum(1 for row in rows if "│" in row or "╭" in row or "╰" in row)


def _text(rows: list[str], width: int = 80) -> str:
    """The rows as one line, a soft wrap undone: a row that reaches the screen's last column ran into the
    next one. A terminal splits words at the column, and the sandbox's shorter `/tmp` path split `session`
    as `sess|ion` where a Mac's wrapped between words (2026-12-10)."""
    out: list[str] = []
    for row in rows:
        if out and len(out[-1]) >= width:
            out[-1] += row  # the row before ran to the last column: this one is its continuation
        else:
            out.append(row)
    return " ".join(" ".join(out).split())


@pytest.mark.slow
def test_under_scroll_metro_the_conversation_is_a_window_and_metro_scrolls_it() -> None:
    """`scroll = metro` over the real path: the prompt asks for mouse reporting, the turn renders in the
    conversation window above the block (the viewer's rows, no thinking) and nothing reaches the
    terminal's scrollback; three notches up bring the banner back with `↑ scrolled · q to follow` in
    the footer, notches down past the end follow again; Ctrl-O still has the thinking. One scenario a test:
    the resume and the restart beside it were this function's too — 18 s under load, and so `make
    check`'s floor (2026-12-07)."""
    r: dict[str, Any] = pty_harness.run_metro(80, 14)  # a 9-row window: three lines of scroll room past a notch, over the recap
    assert r["mouse_asked"] and not any(row.strip() for row in r["scrolled_rows"])

    turn = _rows(r["shots"]["turn"])
    assert turn[-1].startswith("  ⏵ yolo mode") and turn[-4] == "›"  # noqa: RUF001 — the prompt glyph; the block at the bottom: rule, input, rule, toolbar, footer
    assert " x = 1" in turn and "in 300" in "\n".join(turn) and "⎿ ok" not in turn  # the end, following
    scrolled = _rows(r["shots"]["scrolled"])
    assert (
        scrolled[0].startswith(f"metro {__version__}") and "↑ scrolled · q to follow" in scrolled[-1]
    )  # three notches up: the banner is back
    assert "> run the command" in scrolled and any(
        row.startswith("● Bash (echo ok") for row in scrolled
    )  # the call line, by its head: its sleep is the fixture's to tune
    down = _rows(r["shots"]["down"])  # one notch down: three lines down, still scrolled
    assert (
        not any(row.startswith(f"metro {__version__}") for row in down)
        and "> run the command" in down
        and "↑ scrolled · q to follow" in down[-1]
    )
    followed = _rows(r["shots"]["followed"])
    assert followed[:-1] == turn[:-1] and "scrolled" not in followed[-1]  # the end again, the hint gone
    assert " x = 1" in followed
    assert "Plan first." in "\n".join(r["shots"]["thinking"].display) and "q / Ctrl-O closes" in "\n".join(r["shots"]["viewer"].display)


@pytest.mark.slow
def test_trust_loads_the_project_s_config_and_keeps_the_turn_on_screen() -> None:
    """`/trust` over the real path: the turn before is still in the window after it, whole — the command
    loads the project's config into the running session; until 2026-12-08 it swapped in a new one, and the
    conversation left the screen (the user: "trust command should not clear the session"). Its own rows
    stand under the turn: the echoed command, what was loaded (the settings file's hooks, the check); the
    startup's "not trusted" note is gone, and a second `/trust` says `already trusted`."""
    shots = pty_harness.run_metro_trust(80, 18)
    turn, trusted, again = (_rows(shots[name]) for name in ("turn", "trusted", "again"))

    def block(rows: list[str]) -> list[str]:
        return rows[rows.index("> run the two commands") :][:4]

    assert block(turn)[1:3] == ["", "kept on screen"] and "1 api turn" in block(turn)[3]
    assert block(trusted) == block(turn) == block(again)  # the prompt, the answer, the usage line: where they were
    said = _text(trusted[trusted.index("> /trust") + 1 :])
    assert said.startswith("trusted ") and " · the project's config is live in this session" in said
    assert "hooks: loaded " in said and "/.metro/settings.json" in said and "check: true" in said
    assert "not trusted" not in " ".join(again) and "already trusted: " in " ".join(again)


@pytest.mark.slow
def test_init_reads_writes_at_once_and_shows_its_draft_in_a_half_screen_box() -> None:
    """`/init` typed at the prompt (`child(mode="init")`: a read, then the draft): the work is the turn task, so
    the prompt stays live — until 2026-12-10 the handler awaited the model inside itself and the REPL froze
    (the user). The reader's step is a row with its result under it, kept for the window (the reader's
    messages are not the session's): one bullet, the call's arguments. The file is written at once (the
    user, 2026-12-11: no confirm menu) and the draft opens in the `/btw` box, as tall as the block reserved
    for it: on 40 rows the frame spans 19 — until that day a float could not leave the block, and every box
    was cut to its five rows (measured; the user: "it is 3 lines box")."""
    shots, written = pty_harness.run_init(80, 40)
    read, box, said = (" ".join(_rows(shots[name])) for name in ("read", "box", "written"))
    assert "● Read (README.md)" in read and "⎿ 1  # work" in read and "●●" not in read  # the reader's step
    assert " btw " in box and "A project with one command" in box  # the whole draft, in its box
    assert _frame_rows(_rows(shots["box"])) == 19  # half the screen, frame included
    assert "wrote METRO.md" in said and written.startswith("# work\n") and "## Layout" in written


@pytest.mark.slow
def test_a_folder_new_to_metro_is_offered_init_and_trust_on_its_first_prompt() -> None:
    """Startup in a folder with no instructions file and no trust (`child(mode="offer")`): the menu sits on the
    first prompt (the user, 2026-12-10: "add prompt to init & trust folder, if run from new project"). Enter
    takes `Init + trust`: `/trust`'s marker, `/init`'s read, the file written at once (2026-12-11) and its draft
    in the `/btw` box. Every other scenario starts in a fresh folder too, with the offer off."""
    shots, written, trusted = pty_harness.run_offer(80, 24)
    menu, box, said = (" ".join(_rows(shots[name])) for name in ("menu", "box", "written"))
    assert "new to metro" in menu and "Init + trust" in menu and "Trust only" in menu and "Not now" in menu
    assert trusted and " btw " in box and "A project with one command" in box  # `/trust` wrote its marker; `/init` wrote the file
    assert "wrote METRO.md" in said and written.startswith("# work\n")


@pytest.mark.slow
def test_a_finished_turn_folds_its_tool_rows_into_one_line() -> None:
    """A turn with calls under the live default (`child(mode="collapse")`): while it runs the call's row and its
    result are in the window; when the answer lands the turn's tool rows fold (the user, 2026-12-11: "after
    the answer is complete, collapse all tool outputs in repl to single line with files read, tools used")
    and the count row under the usage line says what they were."""
    shots = pty_harness.run_collapse(80, 22)
    live, folded = (" ".join(_rows(shots[name])) for name in ("live", "folded"))
    assert "● Bash (sleep 0.6)" in live  # the rows are live while the turn runs
    assert "2 tool calls · Bash 1 · Read 1 (README.md)" in folded and "done here" in folded  # the answer, its one line
    assert "● Bash (" not in folded and "● Read (" not in folded and "⎿" not in folded  # folded


@pytest.mark.slow
def test_a_background_task_answers_at_once_and_its_end_is_a_row() -> None:
    """A background task from the prompt (`child(mode="task")`): `Bash(background: true)` answers at once with
    `started task 1`, the turn's answer lands while the task still runs, and when the task ends — after the
    turn — its notice is a kept row (`⏹ background ✓ task 1 · exit 0`), never a turn of its own (the design:
    `notes/reviews/background-tasks-2026-12-11.md`)."""
    shots = pty_harness.run_task(80, 24)
    started, answer, row = (" ".join(_rows(shots[name])) for name in ("started", "answer", "row"))
    assert "started task 1 · sleep 2; echo built" in started  # the call's result: at once, not after 2 s
    assert "⏳ task 1 · running" in answer and "runs in the background" in answer  # Task(list) read it running
    assert "background ✓ task 1 · exit 0" in row  # ended after the turn: a row between prompts


@pytest.mark.slow
def test_a_task_ending_under_a_later_turn_keeps_the_next_end_a_row_of_its_own() -> None:
    """A background task that ends under a later turn (`child(mode="task-under-turn")`): its notice rides the
    turn's tool results, and the notice watcher — which ends an idle prompt so a task's end is a row at once —
    lives on. Until 2026-12-12 it died on such a notice (`self._idle`, never defined), and every later end
    waited for the next typed prompt: the third turn's task would have ended in silence."""
    shots = pty_harness.run_task_under_turn(80, 24)
    first, second, row = (" ".join(_rows(shots[name])) for name in ("first", "second", "row"))
    assert "started task 1" in first and "First task started." in first
    assert "The slow call is over." in second  # the second turn ended: the first task's end was carried by its results
    assert "background ✓ task 2" in row  # ended at the idle prompt, after the watcher saw a notice under a turn


@pytest.mark.slow
def test_an_ask_arriving_under_the_btw_box_closes_it_and_y_answers() -> None:
    """A permission ask arriving under an open `/btw` box (`child(mode="btw-ask")`: the turn's first call is
    slow and read-only, its second asks). The box is modal — its swallow-all is the last of a key's
    matches — so until 2026-12-09 it ate the `y`/`n`/`a` and the turn stalled until it was closed (the
    `/btw` sweep, A1). Now the ask closes it: the question row shows with no frame over the block, and
    `y` answers (`done`)."""
    shots = pty_harness.run_btw_ask(80, 18)

    def frame(shot: Any) -> list[str]:
        return [r.strip() for r in _rows(shot) if r.strip().startswith(("╭─", "│", "╰"))]

    opened = frame(shots["box"])
    assert opened and opened[0].startswith("╭─ btw ") and any("side answer" in r for r in opened)  # open by itself
    assert not frame(shots["asked"])  # closed for the ask
    assert any("Allow? [y]es [n]o" in r for r in _rows(shots["asked"]))
    done = _rows(shots["done"])
    assert "turn done" in done and any(r.startswith("⎿ ok") for r in done)  # `y` answered: the call ran


@pytest.mark.slow
def test_ctrl_g_is_the_telegram_mirror_s_key() -> None:
    """Ctrl-G is `/tg`'s key (Ctrl-T stays the effort slider's; the user's choice, 2026-12-08), over the real
    key path, vim mode included. In the suite's world of no daemon the row says there is no inbox to mirror
    into — and the footer, which names the switch only with an inbox, keeps its keys as they were."""
    rows = _rows(pty_harness.run_metro_tg()["said"])
    assert any("tg: no Telegram inbox in this session" in row for row in rows)
    footer = next(row for row in rows if "Shift+Tab cycles · Ctrl-O transcript" in row)  # the hint row
    assert "Ctrl-G" not in footer  # no inbox: the switch is not named there


@pytest.mark.slow
def test_under_scroll_metro_resume_shows_the_loaded_transcript_the_same_way() -> None:
    """`--resume` under `scroll = metro`: the loaded transcript is the conversation window's — nothing
    replayed into the terminal's scrollback, the model never asked."""
    resumed: dict[str, Any] = pty_harness.run_metro_resume(
        80, 21
    )  # the transcript, its recap (three rows), the resumed line after it, the block
    rows_ = _rows(resumed["shots"]["resumed"])
    assert "> run the command" in rows_ and "⎿ ok" in rows_ and " x = 1" in rows_ and "2 api turns" in "\n".join(rows_)


@pytest.mark.slow
def test_under_scroll_metro_a_restart_s_successor_shows_the_transcript_and_the_restarted_line() -> None:
    """A restart under the default: the successor is a fresh screen whose window has the transcript, the
    `restarted` note under it, nothing in the scrollback."""
    restarted: dict[str, Any] = pty_harness.run_metro_restart(
        80, 18
    )  # the echo, the call, its result, the answer, the usage line, the recap's three rows, the line
    assert not any(row.strip() for row in restarted["scrolled_rows"])
    again = _rows(restarted["shots"]["restarted"])
    assert "> edit the sources" in again and "● Bash (mkdir" in "\n".join(again)
    assert any(row.startswith(f"restarted metro {__version__} · session ") for row in again) and "the sources changed" not in "\n".join(
        again
    )
    # the line is after the resumed transcript — the last row before the prompt block, where the eye
    # lands; as a head note it scrolled away above it (the user, 2026-12-03)
    at = next(i for i, row in enumerate(again) if row.startswith(f"restarted metro {__version__} · session "))
    assert (
        again[at - 4].startswith("in 300")
        and again[at - 3 : at] == ["  ↳ asked: edit the sources", "  ↳ 1 tool call", "  ↳ done"]  # the question, the count, the opening
        and again[at + 1].startswith("─")
        and "1 turns · 4 messages" in again[at]
    )


@pytest.mark.slow
def test_prompts_typed_while_a_restart_is_under_way_run_in_the_successor() -> None:
    """A restart's exit has no prompt up, and it holds the terminal: prompts typed then wait in its buffer
    with Enter kept an Enter (`Repl._hold_terminal`), and the successor's first prompt reads them — each
    a turn of its own. Without the hold, cooked mode turned Enter into a newline and they sat in the
    successor's line as one unsubmitted draft (`run_restart_typed`; the README item of 12-05)."""
    r: dict[str, Any] = pty_harness.run_restart_typed(80, 40)
    rows_ = _rows(r["shots"]["carried"])
    joined = "\n".join(rows_)
    assert "> first after" in rows_ and "> second after" in rows_
    assert "first after the restart" in joined and "second after the restart" in joined
    assert joined.index(f"restarted metro {__version__} · session ") < joined.index(
        "> first after"
    )  # the successor's own turns, under its line
    assert not any(row.strip() for row in r["scrolled_rows"])


@pytest.mark.slow
def test_under_scroll_metro_the_usage_line_reaches_a_window_redrawn_under_a_stop_hook() -> None:
    """A Stop hook slower than the 0.25 s ticker — the machine's takes 0.28 s — has the window redrawn
    while it runs, the turn still open and its closing usage line withheld from that frame. The line
    still reaches the window when the turn ends (the viewer's sweep, A1: until 2026-12-07 the memo key
    did not say `running`, and no usage line showed after a turn on the machine)."""
    r: dict[str, Any] = pty_harness.run_metro_stop_hook(80, 14)
    rows_ = _rows(r["shots"]["settled"])
    assert any(row.startswith("in ") for row in rows_)  # the usage line, after the hook, the prompt back
    assert any("⏵ yolo mode" in row for row in rows_)


@pytest.mark.slow
def test_under_scroll_metro_a_streaming_thought_reaches_neither_the_block_nor_the_window() -> None:
    """The block shows completed text only (2026-12-03, the user's call) and the conversation window
    never renders thinking: a thought streamed over real seconds leaves no row while it streams —
    the activity row is the block's, `All good.` the window's once the message lands. The user's
    report of `✻` thought rows in the window was a REPL still on the tree before the tail's removal
    (a deferred restart); this pins the current tree. The thought is Ctrl-O's."""
    r: dict[str, Any] = pty_harness.run_thinking(80, 12)
    mid = [row.rstrip() for row in r["shots"]["mid"].display]
    done = [row.rstrip() for row in r["shots"]["done"].display]
    assert r["code"] == 0
    assert not any("piece" in row or "First piece" in row for row in mid + done)  # never a thought, on either snapshot
    assert not any(row.startswith("✻ ") and "work" not in row for row in mid)
    assert any("thinking" in row or "⏵" in row for row in mid) or any(row.startswith("›") for row in mid)  # noqa: RUF001 — the block, mid-stream
    assert "All good." in done and any("1 api turn" in row for row in done)


@pytest.mark.slow
def test_under_scroll_metro_the_exit_prints_the_conversation_into_the_scrollback() -> None:
    """Quitting under the default: the conversation window's rows go into the terminal's scrollback
    as the `terminal` mode's did (`Printer.to_scrollback`: every row, padded under the theme's
    ground, no raw escape as text), the `resume:` line is last, and the screen's last rows are the
    transcript's — not the window's stale frame beside a copy. The exit frames are fed to the screen
    by this scenario; `close` drains them for the others."""
    r: dict[str, Any] = pty_harness.run_metro_exit(80, 12)
    scrolled = [row.rstrip() for row in r["scrolled"]]
    every = "\n".join([*scrolled, *r["shots"]["exit"].display])
    assert r["code"] == 0 and "?[38;2;" not in every and "?[48;2;" not in every  # the escapes were real, not text
    assert "> run the two commands" in every and "● Bash (echo ok)" in every and "done" in every and "2 api turns" in every
    assert (
        every.count("> run the two commands") == 1 and every.count("● Bash (echo ok)") == 1
    )  # the window's frame did not stay as a duplicate
    assert "> /exit" in every and every.rstrip().split("\n")[-2].startswith("resume: metro --resume")  # the exit line is last
    assert not any("›" in row for row in scrolled)  # noqa: RUF001 — the block (input, rules, toolbar) is not in the scrollback
    exit_rows = [row.rstrip() for row in r["shots"]["exit"].display]
    assert "resume: metro --resume" in "\n".join(exit_rows) and not any("›" in row for row in exit_rows)  # noqa: RUF001 — the line is last, the block gone
    screen = r["shots"]["exit"].buffer
    first = next(y for y, row in enumerate(exit_rows) if row.startswith("resume:"))
    transcript_rows = range(first)  # above the resume line: the transcript, which wraps nothing of itself
    assert {screen[y][79].bg for y in transcript_rows} == {
        "272822"
    }  # every row padded to the width under the theme's ground, at the app's depth
    assert all(
        screen[y][79].data == " " for y in transcript_rows if exit_rows[y].strip() == ""
    )  # a blank row too: the terminal's own background never shows


@pytest.mark.slow
def test_resume_draws_the_transcript_into_the_scrollback() -> None:
    """`metro --resume` over the real path (the fixture records a session first, then resumes it in a
    fresh process): the banner names the session, then the turn is in the scrollback as the live REPL
    drew it — the `> ` prompt, `● Bash (echo ok)` green at once, `⎿ ok` with its duration row, the
    answer with its code block, the usage line — and not the thinking (Ctrl-O has it: `viewer`). The
    fake provider's only line is "never asked": the resume asked nothing."""
    shots: dict[str, Any] = pty_harness.run_resume(80, 24)["shots"]
    screen = shots["replayed"]
    rows = [r.rstrip() for r in screen.display]
    y = next(i for i, r in enumerate(rows) if r == "> run the command")
    assert "resumed session" in rows[y - 1]
    assert rows[y + 1 : y + 5] == ["● Bash (echo ok)", "  ⎿ ok", "    0.0s", ""]
    assert screen.buffer[y + 1][0].fg == _hex(MONOKAI.ok)  # the ● finished (ok), never bold
    text = "\n".join(rows)
    assert "All good." in text and "x = 1" in text and "2 api turns" in text
    assert "Plan first." not in text and "never asked" not in text
    assert "Plan first." in "\n".join(shots["viewer"].display)


@pytest.mark.slow
def test_a_turn_that_changed_the_sources_restarts_the_repl_keeping_the_session() -> None:
    """`auto_restart` over the real path: a turn whose Bash call touched "metro's sources" (the
    fixture's stand-in dir) ends on `restarting metro (the sources changed) · session …`, the process
    `os.execve`s itself away, and the successor keeps the predecessor's screen — nothing is cleared
    or redrawn, the turn's rows are the context — and says `restarted metro <version> · session …` under
    the note: the prompt is in the scrollback never and on screen once; `/exit` leaves it."""
    r: dict[str, Any] = pty_harness.run_restart(80, 24)
    every = "\n".join([*r["scrolled"], *r["shots"]["restarted"].display])
    assert "restarting metro (the sources changed) · session" in every and "done" in every
    rows = [row.rstrip() for row in r["shots"]["restarted"].display]
    assert any(row.startswith(f"restarted metro {__version__} · session ") and "1 turns · 4 messages" in row for row in rows)
    assert "> edit the sources" in rows and "● Bash (mkdir" in "\n".join(rows)  # the predecessor's page, kept on screen
    assert (
        "> edit the sources" not in "\n".join(r["scrolled"]) and every.count(f"metro {__version__} · glm") == 1
    )  # no clear, no second banner
    assert "resumed session" not in every and every.count("> edit the sources") == 1


@pytest.mark.slow
def test_a_prompt_typed_during_a_turn_joins_it() -> None:
    """The real key path: Enter on a plain prompt during a turn echoes it at once with
    "(joins the running turn)" — nothing is queued, the toolbar does not count it — and the
    model's answer after the call is the turn's own, with the addition."""
    shots: dict[str, Any] = pty_harness.run_inject(80, 14)

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    joined = rows(shots["joined"])
    call = next(i for i, r in enumerate(joined) if r.startswith("● Bash") and "sleep 4" in r)
    echo = next(i for i, r in enumerate(joined) if r.startswith("> and the tests too"))
    assert call < echo and "(joins the running turn)" in joined[echo]  # the window's pending row: the note on the row itself
    # the window renders the list: the call is open, no answer under the echo yet (its result rows
    # come with the step's end, and the printed REPL's "no ⎿ at all" is not the window's shape)
    assert not any(r.startswith("● Bash") and not r.startswith("● Bash (sleep 4)") for r in joined)
    assert not any("first with the addition" in r for r in joined)
    assert not any("queued" in r for r in joined)  # it joined, it did not queue
    done = rows(shots["done"])
    assert "first with the addition" in done and not any("queued" in r for r in done)
    # the pending echo went, the message is in the list: its row is the typed words alone (the
    # "user sent this while you were working" note is the API call's, never the window's — 2026-12-03)
    assert sum(1 for r in done if r == "> and the tests too") == 1 and not any("while you were working" in r for r in done)


@pytest.mark.slow
def test_a_multiline_prompt_typed_during_a_turn_is_echoed_as_rows() -> None:
    """The user, 2026-12-05: "^J is rendered raw instead of newline in repl" — a prompt typed with
    Ctrl-J during a turn was echoed as one pending row, `> got another^Jsecond line`: the newline
    reached prompt_toolkit as a control character inside a row. Now `> ` on the first line and the
    rest indented under it, the note on the last row (the input line and the message list were right)."""
    shots: dict[str, Any] = pty_harness.run_inject_multiline(80, 16)
    joined = [r.rstrip() for r in shots["joined"].display]
    echo = next(i for i, r in enumerate(joined) if r.startswith("> got another"))
    assert joined[echo] == "> got another" and joined[echo + 1] == "  second line  (joins the running turn)"
    assert not any("^J" in r for r in joined)
    done = [r.rstrip() for r in shots["done"].display]
    assert "first with the addition" in done and not any("^J" in r or "joins the running turn" in r for r in done)
    assert sum(1 for r in done if r == "> got another") == 1 and "  second line" in done  # the message's own rows


@pytest.mark.slow
def test_status_during_a_turn_shows_the_session_s_answer_in_its_own_box() -> None:
    """The real key path: `/status` typed while a call runs (2026-12-19, the user — "sent out-of-band, like
    btw, but has access to current transcript") is echoed at once, under the open ● (`asked`), sent beside
    the turn with the session as its context, and its answer opens as a box of its own title over the input
    block (`box`: `╭─ status`, the turn's call line still in place); Esc closes it (`closed`), and the
    turn's answer (`done`) is where it would be."""
    shots: dict[str, Any] = pty_harness.run_status(80, 26)

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    asked = rows(shots["asked"])
    call = next(i for i, r in enumerate(asked) if r.startswith("● Bash") and "sleep 2" in r)
    assert any(r == "> /status" for r in asked[call:])  # the kept row, under the open call
    box = [r.strip() for r in rows(shots["box"]) if r.strip().startswith(("╭─", "│", "╰"))]
    assert box and box[0].startswith("╭─ status ") and any("a Bash call is open" in r for r in box)
    assert rows(shots["box"])[call].startswith("● Bash") and "sleep 2" in rows(shots["box"])[call]  # the window did not move
    assert not [r for r in rows(shots["closed"]) if "╭─ status" in r]
    assert any("turn done" in r for r in rows(shots["done"]))


@pytest.mark.slow
def test_btw_during_a_turn_goes_out_beside_it() -> None:
    """The real key path: `/btw` typed while a call runs is echoed at once, under the open ●
    (`asked`) — sent beside the turn, not queued — and its answer opens as a box over the input
    block (`box`: the `╭─ btw` frame, `side answer` inside, the turn's call line still in place —
    the conversation never moved), `j` on a one-row answer changes nothing, Esc closes it
    (`closed`), the question's `> ` row and its usage line kept in sequence, and the turn's calls
    and answer are intact around it (`done`)."""
    shots: dict[str, Any] = pty_harness.run_btw(80, 26)

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    asked = rows(shots["asked"])
    call = next(i for i, r in enumerate(asked) if r.startswith("● Bash") and "sleep 2" in r)
    echo = next(i for i, r in enumerate(asked) if r == "> /btw quick one")
    assert call < echo  # under the open ●, before the turn's answer (`done` has the whole order)

    def frame(shot: Any) -> list[str]:
        return [r.strip() for r in rows(shot) if r.strip().startswith(("╭─", "│", "╰"))]

    box = frame(shots["box"])
    assert box and box[0].startswith("╭─ btw ") and box[-1].endswith("╯") and "j/k scroll" in box[-1]
    assert any("side answer" in r for r in box) and len(box) == 3  # the title, the one-row answer, the hint
    assert rows(shots["box"])[call].startswith("● Bash") and "sleep 2" in rows(shots["box"])[call]  # the window did not move
    assert frame(shots["scrolled"]) == box  # a one-row answer: j scrolls nothing
    assert not frame(shots["closed"])  # Esc closes it
    done = rows(shots["done"])
    assert not frame(shots["done"]) and any("echo second" in r for r in done) and "turn done" in done
    assert sum(1 for r in done if r.startswith("> /btw")) == 1  # once: the kept row, in sequence before its usage line
    assert next(i for i, r in enumerate(done) if r == "> /btw quick one") < next(
        i for i, r in enumerate(done) if r.startswith("  btw · in ")
    )


@pytest.mark.slow
def test_ctrl_c_clears_the_line_and_warns_before_it_quits() -> None:
    """The real key path: Ctrl-C with text clears it (metro stays); the Ctrl-C right after, the
    usual double tap, finds an empty prompt and must only warn; the third press quits with 0.
    It used to quit on the second press without a word."""
    r: dict[str, Any] = pty_harness.run_ctrl_c(80, 10)
    typed = "\n".join(r["shots"]["typed"].display)
    assert "half a prompt" in typed and "/help" in typed
    cleared = "\n".join(r["shots"]["cleared"].display)
    assert "half a prompt" not in cleared and "/help" in cleared and "again" not in cleared
    assert "press Ctrl-C again to quit" in "\n".join(r["shots"]["warned"].display)
    assert r["code"] == 0


@pytest.mark.slow
def test_ctrl_d_warns_before_it_quits() -> None:
    """The real key path: one Ctrl-D on the empty prompt prints the warning and the prompt stays;
    the second press within the window exits with 0."""
    r: dict[str, Any] = pty_harness.run_ctrl_d(80, 10)
    warned = [row.rstrip() for row in r["shots"]["warned"].display]
    assert "press Ctrl-D again to quit" in warned and "›" in warned  # noqa: RUF001 — the prompt stays
    assert r["code"] == 0


@pytest.mark.slow
def test_ctrl_o_while_a_turn_runs_shows_it_live_and_keeps_the_repl_clean() -> None:
    """Ctrl-O during a turn: the viewer opens on the call in flight, the answer appears in it
    live when the turn ends, and the rows the REPL wrote meanwhile reach the screen only after
    q — the answer once, nothing of the viewer left on the prompt's screen."""
    shots = pty_harness.run_live_transcript(80, 16)
    opened = "\n".join(shots["open"].display)
    assert "sleep 4" in opened and "late" not in opened  # the call in flight, no answer yet
    live = "\n".join(shots["live"].display)
    assert "late" in live and "closes" in live  # refreshed inside the viewer, its footer still there
    closed = "\n".join(shots["closed"].display)
    assert (
        closed.count("late") == 2 and "closes" not in closed
    )  # the answer once, its opening quoted once more by the recap; no viewer remnant
    assert "  ↳ the **late** answer" in closed and closed.count("↳") == 3  # the question, the count, then the answer's own words
    assert "⎿" in closed  # the result the REPL held while the viewer was open


@pytest.mark.slow
def test_ctrl_o_while_a_turn_runs_follows_it_on_a_transcript_taller_than_the_viewer() -> None:
    """The same, on a transcript already taller than the viewer — every real session: the viewer is at
    the end with a non-zero offset, and still follows the answer as it lands. Until 2026-12-07 it read
    "at the end" off that offset and never followed (the viewer's architecture sweep, A10)."""
    shots = pty_harness.run_live_transcript_tall(80, 16)
    opened = "\n".join(shots["open"].display)
    assert "sleep 4" in opened and "late" not in opened and "> run the command" not in opened  # scrolled: taller than the viewer
    live = "\n".join(shots["live"].display)
    assert "the late answer" in live and "⎿" in live and "closes" in live  # it followed: the result, the answer, the footer


@pytest.mark.slow
def test_ctrl_o_closes_when_the_turn_behind_it_asks_a_question() -> None:
    """Ctrl-O during a turn, and the turn asks: the viewer closes on its own and the question's menu is in
    the prompt block; the answer goes on and the turn ends. Until 2026-12-07 the viewer stayed open and
    the turn waited on a question nobody could see (the viewer's sweep, A3; the user's choice)."""
    shots = pty_harness.run_question_behind_viewer(80, 16)
    assert "closes" in "\n".join(shots["open"].display)  # the viewer was up on the call in flight
    asked = [str(row) for row in shots["asked"].display]
    assert any("Which design?" in row for row in asked) and not any("closes" in row for row in asked)
    assert any("Unbounded" in row for row in asked)  # the menu, in the prompt block
    assert "the late answer" in "\n".join(str(row) for row in shots["done"].display)


@pytest.mark.slow
def test_the_window_scrolls_over_wrapped_rows_and_follows_again() -> None:
    """Rows that wrap cost two and three screen rows: the wheel still lands where it says — six notches
    up reach the banner, ten down follow again with the usage line in view — `Scroll`'s notch and
    at-end counted in rows over the last render (until 2026-12-07 in lines)."""
    shots = pty_harness.run_wide_scroll(80, 14)
    assert any(row.startswith(f"metro {__version__}") for row in shots["scrolled"].display)
    assert "scrolled · q to follow" not in "\n".join(str(row) for row in shots["followed"].display)


@pytest.mark.slow
def test_the_shell_input_line_is_pink() -> None:
    """The real key path: the input row is the theme's text colour for a prompt and turns the
    theme's `shell` pink from the glyph to the last typed char the moment the line is a `!`
    shell command — the dispatch's own test — on the theme's ground throughout; Ctrl-C clears
    the line and the colour with it."""

    def input_cells(shot: Any) -> dict[int, Any]:
        """The cells of the input row — the one that starts with the glyph."""
        y = next(i for i, r in enumerate(shot.display) if r.startswith("›"))  # noqa: RUF001
        return shot.buffer[y]

    shots = pty_harness.run_shell_pink(60, 10)
    plain = input_cells(shots["plain"])
    assert "".join(c.data for c in plain.values()).startswith("› echo hi")  # noqa: RUF001 — the prompt glyph
    assert {plain[i].fg for i in range(9)} == {_hex(MONOKAI.fg)}  # the theme's text colour
    shell = input_cells(shots["shell"])
    assert "".join(c.data for c in shell.values()).startswith("› !echo hi")  # noqa: RUF001 — the prompt glyph
    assert {shell[i].fg for i in range(10)} == {_hex(MONOKAI.shell)}  # the shell colour: glyph, space, every char
    assert {cells[i].bg for cells in (plain, shell) for i in range(60)} == {_hex(MONOKAI.bg)}  # the ground stays
    cleared = input_cells(shots["cleared"])
    assert "".join(c.data for c in cleared.values()).strip() == "›"  # noqa: RUF001 — the prompt glyph
    assert cleared[0].fg == _hex(MONOKAI.fg)  # the colour went with the line


@pytest.mark.slow
def test_down_opens_the_agents_menu_and_up_on_the_top_row_closes_it() -> None:
    """The real key path while a sub-agent is in flight: ↓ on the empty prompt opens its menu — one
    row per sub-agent in a box as wide as the terminal, the picked row in reverse video; ↑ on
    that top row closes it and the prompt is back; ↓ again and x cancels the sub-agent, the bar
    goes with it and the turn ends."""

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    shots = pty_harness.run_agents_keys(80, 12)
    flight = rows(shots["flight"])
    y = next(i for i, r in enumerate(flight) if "manage" in r)  # the bar, under the hint row
    assert "▸ 1 hold the line" in flight[y] and "↓ or Ctrl-A manage" in flight[y] and "sub-agents ·" not in "\n".join(flight)
    opened = rows(shots["open"])
    frame = [i for i, r in enumerate(opened) if r[:1] and r[:1] in "╭│╰"]  # a blank row's "" is in any string
    assert len(frame) == 3 and opened[frame[0]].startswith("╭─ sub-agents · 1 in flight")  # one sub-agent, one row
    body = shots["open"].buffer[frame[1]]
    assert "".join(c.data for c in body.values()).startswith("│  ▸ 1  hold the line  ")  # the frame's space, then the row
    assert {c.reverse for i, c in body.items() if 2 <= i <= 22} == {True}  # the picked row in reverse video (the frame's own space is not)
    assert shots["open"].buffer[frame[1]][79].data == "│" and shots["open"].buffer[frame[0]][79].data == "╮"  # fits: no wrap
    closed = rows(shots["closed"])
    assert not any(r[:1] and r[:1] in "╭│╰" for r in closed) and any(r.startswith("›") for r in closed)  # noqa: RUF001 — the prompt glyph
    assert "hold the line" in "\n".join(closed)  # the bar is still there: the sub-agent is still in flight
    done = "\n".join(rows(shots["done"]))
    assert "turn done" in done and "Ctrl-A manage" not in done and "[sub-agent cancelled by the user]" in done


@pytest.mark.slow
def test_queue_opens_a_picker_and_enter_puts_the_item_on_the_line() -> None:
    """The real key path under a turn (the user, 2026-12-12: "add a feature to edit queued prompt messages",
    and chose a picker): `/usage` typed during the call queues; `/queue` opens the picker — one row in a box
    as wide as the terminal, the picked row in reverse video; enter puts the item on the prompt line as
    `/queue edit 1 /usage` and the picker closes; Enter sends it, the row says what changed and the list opens
    again; x drops the item, the box goes with the queue, and the turn ends."""

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    shots = pty_harness.run_queue_picker(80, 16)
    queued = "\n".join(rows(shots["queued"]))
    assert "1 queued" in queued and "> /usage" not in queued  # the toolbar counts it, nothing is echoed yet
    assert "(queued #1: /usage — waits for the turn)" in queued  # and its row says the Enter was taken (2026-12-18)
    opened = rows(shots["open"])
    frame = [i for i, r in enumerate(opened) if r[:1] and r[:1] in "╭│╰"]
    assert len(frame) == 3 and opened[frame[0]].startswith("╭─ queue · 1 waiting")  # one item, one row
    assert "1. /usage" in opened[frame[1]] and "enter edit" in opened[frame[2]]
    body = shots["open"].buffer[frame[1]]
    assert {c.reverse for i, c in body.items() if 2 <= i <= 12} == {True}  # the picked row in reverse video
    editing = rows(shots["editing"])
    assert not any(r[:1] and r[:1] in "╭│╰" for r in editing)  # the picker closed: the line is the editor
    assert any(r.endswith("/queue edit 1 /usage") for r in editing)
    reopened = "\n".join(rows(shots["reopened"]))
    assert "queue: item 1 → /usage" in reopened and any(r.startswith("╭─ queue · 1 waiting") for r in reopened.splitlines())
    dropped = "\n".join(rows(shots["dropped"]))
    # the picker is gone and the toolbar no longer counts it; the row that said it was queued stays in the transcript
    assert not any(r[:1] and r[:1] in "╭│╰" for r in dropped.splitlines()) and "1 queued" not in dropped
    done = "\n".join(rows(shots["done"]))
    assert "first with the addition" in done and "\n> /usage" not in done  # the turn answered; the dropped command was never dispatched


def test_rewind_opens_a_picker_x_puts_one_path_back_and_esc_keeps_the_rest() -> None:
    """The real key path (N5, 2026-12-19): `/rewind` over a turn that changed two paths opens the picker — a row
    a path, the first in reverse video; x puts the picked path back and its row goes, the box stays over the
    other; esc keeps the rest and the box goes. The files say it: `a.txt` back to `before`, `b.txt` the turn's."""

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    shots = pty_harness.run_rewind_picker(80, 16)
    opened = rows(shots["open"])
    frame = [i for i, r in enumerate(opened) if r[:1] and r[:1] in "╭│╰"]
    assert len(frame) == 4 and opened[frame[0]].startswith("╭─ rewind · 2 paths of the last turn")  # two rows
    assert "1. a.txt" in opened[frame[1]] and "2. b.txt" in opened[frame[2]] and "x put back" in opened[frame[3]]
    body = shots["open"].buffer[frame[1]]
    assert {c.reverse for i, c in body.items() if 2 <= i <= 9} == {True}  # the picked row in reverse video
    one = rows(shots["one"])
    frame1 = [i for i, r in enumerate(one) if r[:1] and r[:1] in "╭│╰"]
    assert len(frame1) == 3 and one[frame1[0]].startswith("╭─ rewind · 1 path of the last turn")
    assert "b.txt" in one[frame1[1]] and "a.txt" not in "\n".join(one[i] for i in frame1)  # its row gone, the other's kept
    kept = "\n".join(rows(shots["kept"]))
    assert not any(r[:1] and r[:1] in "╭│╰" for r in kept.splitlines())  # the box is gone


def test_n_on_an_ask_takes_the_reason_on_the_line_and_enter_denies_with_it() -> None:
    """The real key path (N9, 2026-12-19): `n` opens the reason line, the words typed land on it, Enter denies
    with them; the transcript's result under the call carries them and the tool never ran. Until then a no was
    a fixed text and the reason rode nowhere."""
    shots = pty_harness.run_deny_why(80, 14)
    rows = lambda shot: [r.rstrip() for r in shot.display]  # noqa: E731
    assert any("why not?" in r for r in rows(shots["why"]))
    assert any("enter deny with the line" in r for r in rows(shots["typed"]))
    assert any("not this one" in r for r in rows(shots["typed"]))  # the words on the line
    assert any("by the user: not this one" in r for r in rows(shots["result"]))
    assert not any("Noisy" in r and "ran" in r for r in rows(shots["result"]))  # never run


@pytest.mark.slow
def test_the_picker_lists_a_chat_command_waiting_for_the_turn_after() -> None:
    """N10 (2026-12-19): a `/command` from the chat taken under a turn waited in `_telegram_taken`, seen nowhere.
    The picker over the real prompt shows it as its second row beside the queued input; j and Enter put
    `/queue edit 2 /effort low` on the line, sent as it stands the row says item 2 changed; Esc closes, the turn
    ends with the chat's command still waiting (the toolbar counts inputs alone)."""

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    shots = pty_harness.run_queue_tg(80, 16)
    opened = rows(shots["open"])
    frame = [i for i, r in enumerate(opened) if r[:1] and r[:1] in "╭│╰"]  # a blank row is "in" any string
    assert len(frame) == 4 and opened[frame[0]].startswith("╭─ queue · 2 waiting")  # two items, two rows
    assert "1. /usage" in opened[frame[1]] and "2. /effort low" in opened[frame[2]]  # the chat's command is listed
    body = shots["picked"].buffer[frame[2]]
    assert {c.reverse for i, c in body.items() if 2 <= i <= 12} == {True}  # j picked it: in reverse video
    assert {c.reverse for i, c in shots["picked"].buffer[frame[1]].items() if 2 <= i <= 12} == {False}  # and row 1 not
    assert "/queue edit 2 /effort low" in "\n".join(rows(shots["editing"]))
    reopened = "\n".join(rows(shots["reopened"]))
    assert "queue: item 2 → /effort low" in reopened and "2. /effort low" in reopened
    done = "\n".join(rows(shots["done"]))
    assert "first with the addition" in done and "effort: low (applied" not in done  # still waiting: the next turn's


@pytest.mark.slow
def test_the_viewers_search_paints_every_match_and_the_current_one_as_a_block() -> None:
    """N12 (2026-12-19): a kept `/` search paints every match on the accent's ground — the thinking's white rows
    and the result's grey ones alike — and the one under the cursor is the same block, bold and underlined, never
    `reverse` (the user: "only text is colored" on white thought text — `n` had landed on each match in turn)."""

    def rows(shot: Any) -> list[str]:
        return [r.rstrip() for r in shot.display]

    painted = pty_harness.run_search_paint(100, 14)
    for kind in ("thinking", "result"):
        on, off = painted[kind]["on"], painted[kind]["off"]
        assert on and off, kind  # the match is on screen both times
        assert {c[:2] for c in on} == {("272822", "66d9ef")} and on[0][2:], kind  # under the cursor: bold, underlined
        assert {c[:2] for c in off} == {("272822", "66d9ef")} and not off[0][3] and not off[0][2], kind  # off it: plain
    del rows


@pytest.mark.slow
def test_a_plain_chat_message_under_a_turn_joins_it() -> None:
    """2026-12-19, the user: "why does this message not being added to running queue, like it does from repl?"
    The daemon's busy heartbeat hands a plain message to the session now, and the REPL injects it as a typed
    prompt: the row says `(joins the running turn)` while the call is open, nothing is queued, and the turn's
    answer follows in the same turn — no second turn, nothing waiting for the one after."""

    def text(shot: Any) -> str:
        return "\n".join(r.rstrip() for r in shot.display)

    shots = pty_harness.run_inject_tg(80, 14)
    joined = text(shots["joined"])
    assert "> and from the phone too" in joined and "(joins the running turn)" in joined  # echoed at once
    assert "● Bash (sleep 8)" in joined and "queued" not in joined  # the call still open; nothing queued
    done = text(shots["done"])
    assert "first with the addition" in done


def test_a_bare_resume_opens_the_session_picker_and_enter_resumes_the_picked_one() -> None:
    """The real key path (H12, 2026-12-20): `/resume` with no argument — a picker over this directory's other
    sessions, a row a session (its first prompt), the first in reverse video; j moves the pick; enter resumes it,
    the box gone and the resumed line naming the session. Until then the bare command took the latest blind."""
    shots = pty_harness.run_resume_picker(80, 16)
    rows = [r.rstrip() for r in shots["open"].display]
    frame = [i for i, r in enumerate(rows) if r[:1] and r[:1] in "╭│╰"]
    assert len(frame) == 4 and rows[frame[0]].startswith("╭─ resume · 2 sessions of this directory")  # two rows
    assert "newer session's prompt" in rows[frame[1]] and "older session's prompt" in rows[frame[2]]  # newest first
    assert "enter resume" in rows[frame[3]]
    assert {c.reverse for i, c in shots["open"].buffer[frame[1]].items() if 2 <= i <= 9} == {True}  # the pick on the first
    moved = [r.rstrip() for r in shots["moved"].display]
    frame_m = [i for i, r in enumerate(moved) if r[:1] and r[:1] in "╭│╰"]
    assert {c.reverse for i, c in shots["moved"].buffer[frame_m[2]].items() if 2 <= i <= 9} == {True}  # j: the pick on the second
    assert {c.reverse for i, c in shots["moved"].buffer[frame_m[1]].items() if 2 <= i <= 9} == {False}
    resumed = "\n".join(r.rstrip() for r in shots["resumed"].display)
    assert not any(r[:1] and r[:1] in "╭│╰" for r in resumed.splitlines())  # the box is gone
    assert "resumed 2026" in resumed
