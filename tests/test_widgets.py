"""The effort popup's geometry (`metro.widgets`): pure text, no terminal."""

from __future__ import annotations

from prompt_toolkit.formatted_text import fragment_list_to_text, split_lines

from metro.config import EFFORT_LEVELS
from metro.status import StatusTheme
from metro.widgets import (
    HINT,
    ROWS,
    TRACK,
    WIDTH,
    answer_text,
    effort_slider,
    knob_columns,
    label_starts,
    slider_text,
)


def plain(text: object) -> list[str]:
    return ["".join(t for _, t in line) for line in split_lines(text)]  # type: ignore[arg-type]


def test_knob_columns_span_the_track_and_labels_stay_clear_of_each_other() -> None:
    assert knob_columns(5) == [0, 9, 18, 27, 36]  # TRACK - 1 = 36, nine apart
    assert knob_columns(1) == [0] and knob_columns(0) == [0]
    starts = label_starts(EFFORT_LEVELS, knob_columns(5))
    assert starts == [0, 6, 16, 25, 34]
    # inside the track, no two labels touching, each centred on its stop (±1)
    for i, (label, start, col) in enumerate(zip(EFFORT_LEVELS, starts, knob_columns(5), strict=True)):
        assert 0 <= start and start + len(label) <= TRACK
        assert abs(start + len(label) / 2 - col - 0.5) <= 1
        if i:
            assert starts[i - 1] + len(EFFORT_LEVELS[i - 1]) < start


def test_slider_text_is_a_box_with_the_knob_under_the_picked_level() -> None:
    rows = plain(slider_text(EFFORT_LEVELS, "high", StatusTheme(), title="effort"))
    assert len(rows) == ROWS and {len(r) for r in rows} == {WIDTH}
    assert rows[0] == "╭─ effort " + "─" * 30 + "╮"
    assert rows[1] == "│ low   medium    high     xhigh    max │"
    assert rows[2] == "│ " + "━" * 18 + "●" + "─" * 18 + " │"
    assert rows[3] == "╰── " + HINT + " ──╯"  # the key hint rides in the bottom border
    # the knob follows the pick: first and last stop sit at the track's ends
    assert plain(slider_text(EFFORT_LEVELS, "low", StatusTheme(), title="e"))[2] == ("│ ●" + "─" * 36 + " │")
    assert plain(slider_text(EFFORT_LEVELS, "max", StatusTheme(), title="e"))[2] == ("│ " + "━" * 36 + "● │")
    # an unknown pick (a provider off the API's set) still draws, at the first stop
    assert "●" in plain(slider_text(EFFORT_LEVELS, "ultra", StatusTheme(), title="e"))[2]
    # `pad` indents every row: how the full-width float centres the box
    padded = plain(slider_text(EFFORT_LEVELS, "high", StatusTheme(), title="e", pad=3))
    assert [len(r) for r in padded] == [WIDTH + 3] * ROWS
    assert all(r.startswith("   ") for r in padded) and padded[0].startswith("   ╭─")


def test_slider_text_styles_follow_the_theme() -> None:
    theme = StatusTheme(styles={"magenta": "#f0f", "dim": "#777"})
    text = slider_text(EFFORT_LEVELS, "max", theme, title="effort")
    # the toolbar's effort magenta, bold, for the title, the picked label and the knob; plain for
    # the filled track; dim for the box, the other labels and the rest of the track
    assert [t for s, t in text if s == "#f0f bold"] == [" effort ", "max", "●"]
    assert [t for s, t in text if s == "#f0f"] == ["━" * 36]
    assert all(s == "#777" for s, t in text if "─" in t)


def test_effort_slider_is_a_full_width_window_as_tall_as_its_rows() -> None:
    """The float spans the block; the Window fills that width (the box is centred inside it per
    render, which needs a running app) and is exactly `ROWS` tall."""
    from prompt_toolkit.layout import to_container

    widget = to_container(effort_slider(EFFORT_LEVELS, lambda: "high", StatusTheme()))
    assert widget.preferred_height(80, 20).preferred == ROWS
    assert widget.preferred_width(80).max is None or widget.preferred_width(80).max > WIDTH


def test_menu_box_frames_its_rows_with_the_title_and_the_hint() -> None:
    """The sub-agent menu: a rounded box as wide as its widest row, the title in the top border,
    the keys in the bottom one, every row the same width; no rows — said in the box."""
    from metro.widgets import AGENTS_HINT, agents_menu, menu_box

    box = menu_box("sub-agents · 2 in flight", [[("", " ▸ 1  survey")], [("", " ⏸ 2  check")]], AGENTS_HINT, "")
    rows = fragment_list_to_text(box).split("\n")
    assert rows[0].startswith("╭─ sub-agents · 2 in flight ─") and rows[0].endswith("╮")
    assert rows[1].startswith("│  ▸ 1  survey ") and rows[1].endswith(" │")
    assert rows[2].startswith("│  ⏸ 2  check ") and rows[2].endswith(" │")
    assert rows[3].startswith("╰") and AGENTS_HINT.strip() in rows[3] and rows[3].endswith("╯")
    assert len({len(r) for r in rows}) == 1 and len(rows) == 4
    empty = agents_menu(lambda: [], "")
    assert "(none in flight)" in fragment_list_to_text(empty.content.text())


def test_the_answer_box_is_as_tall_as_its_height_says() -> None:
    """Half the screen where the REPL sizes it (`Repl._btw_rows`; the user, 2026-12-10: a fixed twelve rows
    was a slit on a tall terminal): the box shows `height` answer rows, the last a `…` while more remain —
    and a caller that names no height keeps `ANSWER_ROWS`."""
    from metro.widgets import ANSWER_ROWS, answer_box

    rows = [[("", f"row {i}")] for i in range(30)]

    def body(text: str) -> list[str]:
        return [line.strip(" │") for line in text.split("\n")[1:-1]]

    half = body(fragment_list_to_text(answer_text(rows, 0, "", height=6)))
    assert len(half) == 6 and half[0] == "row 0" and half[-1] == "…" and "row 5" not in half
    assert body(fragment_list_to_text(answer_box(lambda: rows, lambda: 0, "", height=lambda: 6).content.text())) == half
    assert len(body(fragment_list_to_text(answer_box(lambda: rows, lambda: 0, "").content.text()))) == ANSWER_ROWS


def test_the_answer_box_is_titled_by_the_question_s_kind() -> None:
    """`/btw` and `/status` share the answer box: the title is the question's kind, `⏹` before it on an answer
    Ctrl-C cut (2026-12-19)."""
    from metro.widgets import answer_box

    rows = [[("", "the status: all done")]]
    first = lambda *a, **kw: fragment_list_to_text(answer_text(rows, 0, "", *a, **kw)).split("\n")[0]  # noqa: E731
    assert first().startswith("╭─ btw ") and first(title="status").startswith("╭─ status ")
    assert first(cancelled=True, title="status").startswith("╭─ ⏹ status ")
    box = fragment_list_to_text(answer_box(lambda: rows, lambda: 0, "", title=lambda: "status").content.text())
    assert box.split("\n")[0].startswith("╭─ status ")


def test_answer_box_shows_a_window_of_the_rows_with_dots_where_they_are_cut() -> None:
    """The /btw box: at most `ANSWER_ROWS` rows of the answer at a time — `…` below while more
    remain, `…` above once scrolled; a short answer is the whole of it; the title is `⏹ btw` for
    an answer Ctrl-C cut."""
    from metro.widgets import ANSWER_HINT, ANSWER_ROWS

    def plain(first: int, n: int, *, cancelled: bool = False) -> list[str]:
        return fragment_list_to_text(answer_text([[("", f"row {i}")] for i in range(n)], first, "", cancelled=cancelled)).split("\n")

    short = plain(0, 3)
    assert [r.strip(" │") for r in short[1:-1]] == ["row 0", "row 1", "row 2"] and short[0].startswith("╭─ btw ")
    assert len({len(r) for r in short}) == 1 and ANSWER_HINT.strip() in short[-1]
    long = plain(0, 30)
    body = [r.strip(" │") for r in long[1:-1]]
    assert len(body) == ANSWER_ROWS and body[0] == "row 0" and body[-1] == "…" and "row 10" in body  # a window, more below
    middle = plain(10, 30)
    body = [r.strip(" │") for r in middle[1:-1]]
    assert body[0] == "…" and body[1] == "row 10" and body[-1] == "…" and len(body) == ANSWER_ROWS  # cut on both sides
    end = plain(29, 30)
    body = [r.strip(" │") for r in end[1:-1]]
    assert body[0] == "…" and body[-1] == "row 29" and "…" not in body[1:]  # the last page: nothing more below
    assert plain(10**6, 30)[1].strip(" │") == "…" and plain(10**6, 30)[-2].strip(" │") == "row 29"  # a scroll past the end clamps
    assert plain(0, 3, cancelled=True)[0].startswith("╭─ ⏹ btw ")
