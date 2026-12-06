"""Where a scrolled surface is: one owner for the state and the three questions every scrolled
surface asks, so the conversation window and the Ctrl-O viewer stop answering them each in its
own way.

The two surfaces scroll by *different rules on purpose* (the viewer's architecture sweep,
2026-12-06): the window goes through prompt_toolkit's cursor — a wrapped Window scrolls only to
keep its cursor visible, so the window says *which line is the cursor* and the rule finds the
offset — while the viewer owns its offset outright (`viewer._Pager`). One object cannot drive
both without breaking one. What can be one is the state and the questions:

  `Scroll` — `following` (at the end, new output stays in view) or `first` (the line shown at the
  top); and, over a `Reader` (the last render's facts: the height in rows, the rows a line takes,
  the first visible line), three questions:
    `cursor()`      — the line the window's cursor sits on, from which the rule scrolls;
    `scroll_by(n)`  — a notch or a page: the state after moving `n` lines, the end following again;
    `keep_top(row)` — after a rebuild while scrolled, the row that was at the top is found again.

The window applies `cursor()` through its Window's cursor; the viewer's `_Pager` moves `first`
itself. Neither imports the other. `Reader` is the shape `viewer._View` already had — the pager
takes it unchanged.

Pure state and arithmetic: no prompt_toolkit, no terminal — the questions are unit-tested.
"""

from __future__ import annotations

from typing import Protocol

KEEP_TOP_SPAN = 200  # how far around the old index the top row is looked for after a rebuild


class Reader(Protocol):
    """What `Scroll` needs of the last render: the window's height in screen rows, the rows a document
    line takes once wrapped, the first visible line, and the scroll offset — the first line to show.
    `viewer._WindowView` reads a `Window`; the REPL's window answers the same four through a small
    adapter; the tests hand in a fake."""

    @property
    def rows(self) -> int: ...

    def rows_of(self, lineno: int) -> int: ...

    @property
    def first(self) -> int: ...

    @property
    def scroll(self) -> int: ...

    @scroll.setter
    def scroll(self, lineno: int) -> None: ...


class Scroll:
    """Where a scrolled surface is. `following`: at the end, the cursor is the last line whatever the
    rows do. `first`: scrolled — the line to show at the top. `down`: the last move was down, and
    the cursor lands on the last line that fits *below* `first`; after a scroll up, on `first`
    itself (the Window's rule is one-directional per cursor line, `Repl._conversation_cursor`)."""

    def __init__(self) -> None:
        self.following = True
        self.first = 0
        self.down = False

    # -- the questions ---------------------------------------------------------------------------

    def cursor(self, total: int, reader: Reader | None) -> int:
        """The cursor's line for the window as the surface wants it: the last line while following;
        `first` after a scroll up; after a scroll down, the last line that fits in the window below
        `first` — counted with the last render's heights (a wrapped line is two rows), the row count
        when a line is not known. Without a render yet, the end (the rule raises the offset itself
        from the cursor)."""
        if self.following or reader is None:
            return max(0, total - 1)
        first = min(self.first, max(0, total - 1))
        if not self.down:
            return first
        used, last = 0, first
        for lineno in range(first, total):
            height = max(1, reader.rows_of(lineno))
            if used + height > reader.rows:
                break
            used += height
            last = lineno
        return last

    def scroll_by(self, lines: int, total: int, reader: Reader | None) -> bool:
        """A notch (or a page): up (`lines` negative) or down from where the surface is — the end's
        first line while following, else `first`. Where it is comes from the state, not the last
        render: notches arrive in batches, and each would otherwise move from the same stale frame.
        Down past the end follows again. Returns whether the surface is at the end after the move.
        Counted in lines, not screen rows: a wrapped one costs a row more, and the next notch takes
        up the difference. Nothing rendered yet: no move."""
        if reader is None or not reader.rows:
            return self.following
        current = max(0, total - reader.rows) if self.following else self.first
        new = max(0, current + lines)
        if new + reader.rows >= total:
            self.follow()
            return True
        self.following = False
        self.down = lines > 0
        self.first = new
        return False

    def follow(self) -> None:
        """To the end, and following from here on: the cursor line is the last one, whatever the rows
        do. The offset's *preset* — `reader.scroll` past the end, which the next render clamps — is
        the caller's, once per follow and never per frame (a preset on every invalidation fought the
        cursor rule as the wrapped heights settled between frames, 2026-12-04)."""
        self.following = True
        self.down = False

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
        """The surface shows the document's last row: nothing to scroll down to. A document that fits
        is at its end from its first row; before a render (no rows) nothing is."""
        if reader is None or not reader.rows:
            return False
        return self.following or self.first + reader.rows >= total
