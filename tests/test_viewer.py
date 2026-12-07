"""The Ctrl-O viewer: its vim motions over a read-only buffer (`_Pager` with a fake view), its lexer,
its footer. The cache's tests are `test_viewer_cache.py`; the rows' are `test_transcript.py`."""

from __future__ import annotations

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.scroll import end_in_view
from metro.transcript import render_transcript_lines
from metro.types import user_message
from metro.viewer import QUIT, _LineLexer, _Pager


def _texts(lines: list) -> list[str]:
    return [fragment_list_to_text(line) for line in lines]


class _FakeView:
    """The last render as the pager reads it (`scroll.Reader`): `height` screen rows over lines of the
    given heights (one each by default), showing `shown` lines from `first`."""

    def __init__(self, lines: int, rows: int, heights: list[int] | None = None) -> None:
        self.height = rows
        self._heights = heights or [1] * lines
        self.offset = 0
        self.shown = min(rows, lines)

    def rows_of(self, lineno: int) -> int:
        return self._heights[lineno]

    @property
    def first(self) -> int:
        return self.offset


def test_line_lexer_hands_back_the_lines_and_nothing_beyond() -> None:
    lines = render_transcript_lines([user_message("hi")])
    text = "\n".join(_texts(lines))
    assert text == "\n> hi\n"  # a blank line around the prompt
    lex = _LineLexer(lines).lex_document(Document(text))
    assert lex(1) == [("class:transcript.user", "> "), ("class:transcript.user", "hi")]
    assert lex(0) == [("", "")] and lex(2) == [("", "")] and lex(3) == []
    assert _LineLexer(lines).get_tokens("x") == [("", "x")]


def test_the_footer_is_one_row_without_a_keys_list() -> None:
    """The footer is the title and the quit hint; the vim keys are not spelled out on screen."""
    assert "q / Ctrl-O closes" in QUIT and len(QUIT) < 40


def _pager(text: str, *, at: int = 0, rows: int = 10, heights: list[int] | None = None) -> tuple[_Pager, _FakeView]:
    buffer = Buffer(document=Document(text, cursor_position=at), read_only=True)
    view = _FakeView(text.count("\n") + 1, rows, heights)
    return _Pager(buffer, view), view


def _at(pager: _Pager) -> tuple[int, int]:
    doc = pager.doc
    return doc.cursor_position_row, doc.cursor_position_col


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
    view.offset = 2
    assert _at(pager) == (3, 0)
    pager.scroll(3)
    assert (view.offset, _at(pager)) == (4, (4, 0))  # rows 2-3 went; the cursor follows down
    pager.scroll(-3)
    assert (view.offset, _at(pager)) == (2, (4, 0))  # the cursor stays: line 4 is the last whole
    pager.scroll(-10)
    assert (view.offset, _at(pager)) == (0, (3, 0))  # the top; the cursor to the last whole line
    pager.scroll(-10)
    assert (view.offset, _at(pager)) == (0, (3, 0))  # nothing to scroll
    pager.scroll(100)
    assert (view.offset, _at(pager)) == (6, (6, 0))  # the last first line is 6 (six rows of 1)
    pager.scroll(3)
    assert (view.offset, _at(pager)) == (6, (6, 0))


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
    view.offset = 4
    pager.window_line("bottom")
    assert _at(pager) == (7, 0)  # lines 4-7: 3 + 1 + 1 + 1 rows


def test_z_commands_put_the_cursor_line_top_middle_or_bottom() -> None:
    pager, view = _pager("\n".join(f"l{i}" for i in range(12)), rows=6, heights=[1, 1, 2, 1, 3, 1, 1, 1, 1, 1, 1, 1])
    pager.goto(5)
    pager.scroll_cursor("top")
    assert view.offset == 5 and _at(pager) == (5, 0)  # the cursor does not move
    pager.scroll_cursor("middle")
    assert view.offset == 4  # line 4 fills rows 0-2: line 5 starts at the middle row
    pager.scroll_cursor("bottom")
    assert view.offset == 0  # the next render raises it until line 5 is whole at the bottom
    pager.goto(1)
    pager.scroll_cursor("middle")
    assert view.offset == 0  # near the top: as far as it goes


def _at_end(pager: _Pager) -> bool:
    """The surface shows the document's last row: `end_in_view` over the pager's own view — the question
    both surfaces ask of `scroll.py` (the viewer's wheel closes on it, its refresh follows on it)."""
    return end_in_view(pager.view.first, pager.doc.line_count, pager.view)


def test_at_end_is_the_last_first_line_or_a_document_that_fits() -> None:
    """The lines from the first one shown to the end fit the window: the last possible first line, a
    document that fits from its first row — and never before a render."""
    pager, view = _pager("\n".join(f"l{i}" for i in range(12)), rows=6)
    assert not _at_end(pager)
    view.offset = 6  # the last first line (see the scrolling test)
    assert _at_end(pager)
    pager, _ = _pager("a\nb", rows=6)
    assert _at_end(pager)
    pager, _ = _pager("a\nb\nc", rows=0)
    assert not _at_end(pager)


def test_window_motions_do_nothing_before_a_render() -> None:
    """`render_info` is None until the first draw; the motions that need it wait for it."""
    pager, view = _pager("a\nb\nc", rows=0)
    pager.scroll(3)
    pager.window_line("top")
    pager.scroll_cursor("bottom")
    assert view.offset == 0 and _at(pager) == (0, 0)
