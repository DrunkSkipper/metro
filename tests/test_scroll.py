"""`Scroll`: where a scrolled surface is — the three questions every scrolled surface asks, answered
without a terminal (the viewer's architecture sweep, 2026-12-06: the window and the viewer stop
answering them each in its own way)."""

from __future__ import annotations

from metro.scroll import KEEP_TOP_SPAN, Scroll, end_in_view


class FakeReader:
    """The last render as `scroll.Reader` reads it: a window of `height` rows, each line one row tall
    unless `heights` says otherwise (a wrapped line is two), showing `shown` lines from `first` — by
    default the end's, as a surface that follows shows it."""

    def __init__(self, height: int, total: int = 100, heights: dict[int, int] | None = None, first: int | None = None) -> None:
        self.window_height = height
        self.total = total
        self.heights = heights or {}
        self._first = max(0, total - height) if first is None else first
        self._offset = 0

    @property
    def height(self) -> int:
        return self.window_height

    @property
    def shown(self) -> int:
        return min(self.window_height, max(0, self.total - self._first))

    @property
    def first(self) -> int:
        return self._first

    def rows_of(self, lineno: int) -> int:
        return self.heights.get(lineno, 1)

    @property
    def offset(self) -> int:
        return self._offset

    @offset.setter
    def offset(self, lineno: int) -> None:
        self._offset = lineno


def test_following_puts_the_cursor_on_the_last_line_whatever_the_rows_do() -> None:
    """While following, the cursor is the last line — the Window's rule scrolls to it, so new output
    stays in view. Without a render yet (the first frame), the end too: the rule raises the offset."""
    s = Scroll()
    assert s.following and s.cursor(100, FakeReader(10)) == 99
    assert s.cursor(100, None) == 99
    assert s.at_end(100, FakeReader(10))  # following is at the end by definition


def test_after_a_scroll_up_the_cursor_is_the_first_line_shown() -> None:
    """A notch up from the end: `following` goes, `first` is the new top, and the cursor sits on it —
    the Window's rule lowers the offset only as far as a cursor *above* it."""
    s = Scroll()
    assert s.scroll_by(-10, 100, FakeReader(10)) is False and not s.following
    assert s.first == 80 and s.cursor(100, FakeReader(10)) == 80 and not s.down
    assert not s.at_end(100, FakeReader(10))


def test_after_a_scroll_down_the_cursor_is_the_last_line_that_fits() -> None:
    """Down from `first`, the cursor lands on the last line that fits in the window below it — counted
    with the last render's heights, so a wrapped line costs a row."""
    s = Scroll()
    s.following, s.first = False, 50
    s.scroll_by(5, 100, FakeReader(4))  # 55..58: four rows of one each
    assert s.first == 55 and s.down and s.cursor(100, FakeReader(4)) == 58
    tall = FakeReader(4, heights={56: 3})  # line 56 is three rows: 55, then 56 fills the window
    assert s.cursor(100, tall) == 56
    s.first = 97  # near the end: the last lines there are, never past
    assert s.cursor(100, FakeReader(10)) == 99


def test_down_past_the_end_follows_again_and_up_never_leaves_the_top() -> None:
    """Down past the end: following again (the surface snaps to the end). Up past the top stays at 0.
    Where a move starts is the state, not the last render — three notches before a frame each move on."""
    s = Scroll()
    s.following, s.first = False, 90
    assert s.scroll_by(20, 100, FakeReader(10)) is True and s.following
    s.following, s.first = False, 3
    s.scroll_by(-20, 100, FakeReader(10))
    assert s.first == 0 and not s.following
    s.following, s.first = False, 40
    for _ in range(3):
        s.scroll_by(-3, 100, FakeReader(10))  # a batch of notches: each moves from the state
    assert s.first == 31


def test_nothing_rendered_yet_is_no_move() -> None:
    """Before the first frame there is nothing to move: `scroll_by` leaves the state and answers whether
    the surface follows; `at_end` says nothing is at its end yet."""
    s = Scroll()
    assert s.scroll_by(-5, 100, None) is True and s.following
    assert s.scroll_by(-5, 100, FakeReader(0)) is True and s.following
    assert not Scroll().at_end(100, None)


def test_at_end_counts_rows_not_lines_where_a_line_wraps() -> None:
    """`at_end` — and `end_in_view` for any top line — is exact where a wrapped line costs a row more:
    the lines from `first` to the end must fit the window's rows. Until 2026-12-07 the window asked
    `first + rows >= total` with `rows` a count of lines, and the viewer its own question."""
    tall = FakeReader(10, total=30, heights={27: 2, 28: 3})  # lines 23..29 are 4 + 2 + 3 + 1 = ten rows
    assert end_in_view(23, 30, tall) and not end_in_view(22, 30, tall)  # 22..29: eleven rows
    assert not end_in_view(23, 30, None) and not end_in_view(0, 30, FakeReader(0))  # no frame: nothing is
    s = Scroll()
    s.following, s.first = False, 23
    assert s.at_end(30, tall)
    s.first = 22
    assert not s.at_end(30, tall)


def test_the_ends_first_line_is_the_last_render_s_over_wrapped_rows() -> None:
    """A notch up from the end starts from the end's first line as the last render showed it — the
    truth, where a wrapped line costs a row more — and a notch back down returns to following in one
    notch. Until 2026-12-07 the window took `total - rows`, a count of lines: over wrapped rows the
    first notch jumped high and the last one did not land."""
    end = FakeReader(10, total=30, heights={27: 2, 28: 3}, first=23)  # following: line 23 is the end's first
    s = Scroll()
    assert s.scroll_by(-3, 30, end) is False and s.first == 20  # three lines up from the end's first line
    assert s.scroll_by(3, 30, end) is True and s.following  # back: the end's rows fit again


def test_a_batch_of_notches_down_ends_following_whatever_the_stale_frame_says() -> None:
    """Ten notches arrive before any frame. One of them reaches the end; the next must not start again
    from the frame the batch began with — the window then sat at the end saying `↑ scrolled`
    (2026-12-07, the first cut of the one owner). While following the start is the end's first line
    as the last render that showed the end had it."""
    end = FakeReader(9, total=20, first=11)  # following: the end starts at line 11
    s = Scroll()
    for _ in range(6):
        s.scroll_by(-3, 20, end)  # a batch up: 11 -> 8 -> 5 -> 2 -> 0
    assert s.first == 0 and not s.following
    scrolled = FakeReader(9, total=20, first=3)  # the frame after one notch down
    s.scroll_by(3, 20, scrolled)
    assert s.first == 3 and s.down
    for _ in range(10):
        s.scroll_by(3, 20, scrolled)  # a batch down: it reaches the end, and must stay following
    assert s.following


def test_follow_presets_the_offset_once_through_the_reader() -> None:
    """`follow(reader, total)` also puts the offset past the end (`total`), which the next render clamps —
    once per follow, never per frame. Without a frame nothing is set: the rule raises the offset itself."""
    s = Scroll()
    r = FakeReader(10)
    s.following, s.first = False, 50
    s.follow(r, 100)
    assert s.following and not s.down and r.offset == 100
    bare = FakeReader(0)
    s.following, s.first = False, 50
    s.follow(bare, 100)
    assert s.following and bare.offset == 0


def test_keep_top_finds_the_row_that_was_at_the_top_after_a_rebuild() -> None:
    """A rebuild while scrolled: the rows above grew, so at the old index the new list shows a *later*
    row — the top row's text, read before the rebuild, is found again around it. Not found, or a
    blank: the index as it was. While following: nothing."""
    rows = [f"row {i}" for i in range(60)]
    s = Scroll()
    s.following, s.first = False, 20
    top = rows[20]  # what the window showed at the top, read before the rebuild
    same = list(rows)  # a rebuild that moved nothing
    s.keep_top(top, 20, len(same), same.__getitem__)
    assert s.first == 20
    grown = [*rows[:15], "new", *rows[15:]]  # a usage line inserted *above* the viewport
    assert grown[20] == "row 19"  # the old index already shows a later row: the text must come from before
    s.keep_top(top, 20, len(grown), grown.__getitem__)
    assert s.first == 21  # "row 20" moved one down
    shrunk = [*rows[:10], *rows[17:]]  # seven rows gone above it
    s.keep_top(top, 20, len(shrunk), shrunk.__getitem__)
    assert s.first == 13  # "row 20" moved up by the seven: 20 - 7
    s.first = 300  # scrolled out of the list: the index as it was
    s.keep_top(top, 300, len(grown), grown.__getitem__)
    assert s.first == 300
    s.first, s.down = 5, False
    s.keep_top("   ", 5, 60, lambda i: "x")  # a blank top: nothing to find
    assert s.first == 5
    s.follow()
    s.keep_top(top, 20, len(grown), grown.__getitem__)
    assert s.following and s.first == 5  # untouched while following


def test_keep_top_looks_only_span_around_the_old_index() -> None:
    """A row's text that recurs farther than `KEEP_TOP_SPAN` away is not chased — the search is bounded,
    so a long transcript's rebuild never walks it whole."""
    rows = ["same"] * (2 * KEEP_TOP_SPAN + 400)
    s = Scroll()
    s.following, s.first = False, 10
    s.keep_top("same", 10, len(rows), rows.__getitem__)
    assert s.first == 10  # the nearest match: the old index itself, not a far duplicate
