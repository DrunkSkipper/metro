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
