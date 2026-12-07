"""Where a scrolled surface is: one owner for the state and the questions every scrolled surface asks,
so the conversation window and the Ctrl-O viewer stop answering them each in their own way.

The two surfaces scroll by *different rules on purpose* (the viewer's architecture sweep, 2026-12-06):
the window goes through prompt_toolkit's cursor — a wrapped Window scrolls only to keep its cursor
visible, so the window says *which line is the cursor* and the rule finds the offset — while the viewer
writes its offset outright and places the cursor to agree (`viewer._Pager`). One object cannot drive
both without breaking one. What is one:

  `Reader`      — what the last render showed, each quantity named: the window's `height` in rows, the
                  first line displayed (`first`), how many lines that is (`shown`), the rows a line takes
                  once wrapped (`rows_of`), and the offset. `WindowReader` is the one adapter over a
                  prompt_toolkit `Window` — until 2026-12-07 there were two, answering the same `rows`
                  with a count of lines in one and the row height in the other.
  `Scroll`      — `following` (at the end, new output stays in view) or `first` (the line shown at the
                  top); and the questions:
    `cursor()`      — the line the window's cursor sits on, from which the rule scrolls — the window's;
    `scroll_by(n)`  — a notch or a page: the state after moving `n` lines, the end following again —
                      the window's;
    `follow()`      — to the end; `preset()` puts the offset past it, once — the window's;
    `at_end()`      — the lines from `first` to the end fit in the window's rows — both surfaces;
    `keep_top(row)` — after a rebuild while scrolled, the row that was at the top is found again — both.
  `end_in_view` — `at_end`'s arithmetic for a top line that is not the owner's: the viewer's refresh
                  asks it of the top row it had. Until 2026-12-07 that asked `not window.vertical_scroll`,
                  false on any transcript taller than the screen — the viewer never followed a turn.

No prompt_toolkit at run time: the questions are unit-tested, and the adapter reads a `Window` by its
attributes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from prompt_toolkit.layout import Window

KEEP_TOP_SPAN = 200  # how far around the old index the top row is looked for after a rebuild


class Reader(Protocol):
    """What `Scroll` needs of the last render. A `WindowReader` reads a `Window`; the tests hand in a fake."""

    @property
    def height(self) -> int:
        """The window's rows; 0 before the first frame."""

    @property
    def shown(self) -> int:
        """The lines displayed — a wrapped line costs a row more, so never more than the rows; 0 before a frame."""

    @property
    def first(self) -> int:
        """The first line displayed."""

    def rows_of(self, lineno: int) -> int: ...  # the rows a line takes once wrapped; 1 for one the render has not seen

    @property
    def offset(self) -> int:
        """The Window's vertical scroll: the first line to show, as the last render left it."""

    @offset.setter
    def offset(self, lineno: int) -> None: ...


class WindowReader:
    """A prompt_toolkit `Window`'s last render as `Reader` sees it, read on each ask — always the last
    frame's. `offset` is the *Window*'s (`vertical_scroll`), not its render info's."""

    def __init__(self, window: Window) -> None:
        self.window = window

    @property
    def height(self) -> int:
        info = self.window.render_info
        return info.window_height if info else 0

    @property
    def shown(self) -> int:
        info = self.window.render_info
        return len(info.displayed_lines) if info else 0

    @property
    def first(self) -> int:
        info = self.window.render_info
        return info.displayed_lines[0] if info and info.displayed_lines else 0

    def rows_of(self, lineno: int) -> int:
        try:
            return max(1, self.window.render_info.get_height_for_line(lineno))
        except Exception:
            return 1  # a line the render has not seen (the rows grew since): one row

    @property
    def offset(self) -> int:
        return self.window.vertical_scroll or 0

    @offset.setter
    def offset(self, lineno: int) -> None:
        self.window.vertical_scroll = lineno


def end_in_view(first: int, total: int, reader: Reader | None) -> bool:
    """The lines from `first` to the end fit in the window's rows: a surface whose top line is `first`
    shows the document's last row. Exact where a wrapped line costs a row more — a count of lines is
    not (until 2026-12-07 the window asked `first + rows >= total`, with `rows` a count of lines; the
    viewer asked its own). Before a frame, or with no reader: nothing is at its end."""
    if reader is None or not reader.shown:
        return False
    used = 0
    for lineno in range(first, total):
        used += max(1, reader.rows_of(lineno))
        if used > reader.height:
            return False
    return True


class Scroll:
    """Where a scrolled surface is. `following`: at the end, the cursor is the last line whatever the
    rows do. `first`: scrolled — the line to show at the top. `down`: the last move was down, and
    the cursor lands on the last line that fits *below* `first`; after a scroll up, on `first`
    itself (the Window's rule is one-directional per cursor line, `Repl._conversation_cursor`)."""

    def __init__(self) -> None:
        self.following = True
        self.first = 0
        self.down = False
        self.end_first = 0  # where the end starts: the first line of the last render that showed it (`scroll_by`)

    # -- the questions ---------------------------------------------------------------------------

    def cursor(self, total: int, reader: Reader | None) -> int:
        """The cursor's line for the window as the surface wants it: the last line while following;
        `first` after a scroll up; after a scroll down, the last line that fits in the window below
        `first` — counted with the last render's heights (a wrapped line is two rows) against its
        `height` in rows. Without a render yet, the end (the rule raises the offset itself from the
        cursor)."""
        if self.following or reader is None:
            return max(0, total - 1)
        first = min(self.first, max(0, total - 1))
        if not self.down:
            return first
        used, last = 0, first
        for lineno in range(first, total):
            height = max(1, reader.rows_of(lineno))
            if used + height > reader.height:
                break
            used += height
            last = lineno
        return last

    def scroll_by(self, lines: int, total: int, reader: Reader | None) -> bool:
        """A notch (or a page): up (`lines` negative) or down from where the surface is — while
        following, the end's first line as the last render that showed the end had it (`end_first`:
        exact where a wrapped line costs a row more); else `first`. Where it is comes from the state,
        not the last render: notches arrive in batches, and each would otherwise move from the same
        stale frame — the end's first line included, once a notch of the batch has reached the end.
        Down past the end follows again (`at_end`). Returns whether the surface is at the end after
        the move. Counted in lines: a wrapped one costs a row more, and the next notch takes up the
        difference. Nothing rendered yet: no move."""
        if reader is None or not reader.shown:
            return self.following
        if end_in_view(reader.first, total, reader):
            self.end_first = reader.first  # the last render showed the end: this is where it starts
        current = self.end_first if self.following else self.first
        self.following, self.down = False, lines > 0
        self.first = max(0, current + lines)
        if self.at_end(total, reader):
            self.follow()
            return True
        return False

    def follow(self, reader: Reader | None = None, total: int = 0) -> None:
        """To the end, and following from here on: the cursor line is the last one, whatever the rows
        do. Given a reader and the line count, the offset is preset too (`preset`)."""
        self.following = True
        self.down = False
        self.preset(reader, total)

    def preset(self, reader: Reader | None, total: int) -> None:
        """The window at the end by its offset: past it (`total`, the line count), which the next render
        clamps to the exact end. Once per follow, never per frame — a preset on every invalidation
        fought the cursor rule as the wrapped heights settled between frames, and the window crept a
        row at a time while idle, and `G` never landed (the user, 2026-12-04). Without a frame (the
        first one) nothing is set: the rule raises the offset itself from the cursor line."""
        if reader is not None and reader.shown:
            reader.offset = total

    def keep_top(self, top: str, old_first: int, total: int, text_of) -> None:
        """After a rebuild while scrolled: the row that was at the top is found again. `top` is its text
        *from before the rebuild* — the caller reads it first, because at `old_first` the new list
        already holds a later row (a message's usage line when its turn closed, a note filed before
        the viewport, a `!` output), so the same index showed a later row and the text crept under
        the reader (the user, 2026-12-03). The nearest match wins, searched outward from `old_first`:
        a rebuild that moved nothing moves nothing. Not found (scrolled out), or a blank: the index
        as it was. `text_of(line)` is a row's plain text. While following: nothing to keep."""
        if self.following or not 0 <= old_first < total or not top.strip():
            return
        for away in range(KEEP_TOP_SPAN):
            for i in (old_first + away, old_first - away):
                if 0 <= i < total and text_of(i) == top:
                    self.first = i
                    return

    def at_end(self, total: int, reader: Reader | None) -> bool:
        """The surface shows the document's last row: nothing to scroll down to. While following, by
        definition; else the lines from `first` to the end fit in the window's rows (`end_in_view`).
        A document that fits is at its end from its first row; before a frame nothing is."""
        if reader is None or not reader.shown:
            return False
        return self.following or end_in_view(self.first, total, reader)
