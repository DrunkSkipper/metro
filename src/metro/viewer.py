"""The Ctrl-O viewer: its row cache, its pager, and the screen.

Three pieces over `transcript`'s rows (that module renders a message list to fragment lines; this
one keeps them and scrolls them): `ViewerCache` — the rows per message, rendered in the background
newest first, the last `VIEWER_TAIL` while closed; `_Pager` and its views — vim normal mode over a
read-only buffer, the wheel a notch `mouse.WHEEL_ROWS`; `show_transcript` — the prompt_toolkit
application on the alternate screen, its 0.4 s poll a key compare, `/` an incremental search.

Split out of `transcript.py` on 2026-12-06 (the viewer's architecture sweep): one file held the
style, the row renderer, the cache and the app — four reasons to change, 1,258 lines.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import Any

from prompt_toolkit import search
from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, has_arg, is_searching
from prompt_toolkit.formatted_text import StyleAndTextTuples, fragment_list_to_text
from prompt_toolkit.key_binding import DynamicKeyBindings, KeyBindings, merge_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, SearchBufferControl
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.styles import Style

from metro.layout import KEY_FLUSH_TIMEOUT, KEY_PREFIX_TIMEOUT
from metro.mouse import WHEEL_ROWS, dispatch, wheel
from metro.scroll import Reader, Scroll, WindowReader, end_in_view
from metro.theme import Theme, default_theme
from metro.transcript import (
    QUIT,
    USER,
    _class,
    note_lines,
    render_transcript_lines,
    rich_color_system,
    tool_outcomes,
    tool_results,
    ui_color_depth,
    viewer_style,
)
from metro.types import Message, ToolResultBlock, ToolUseBlock

VIEWER_TAIL = 40  # messages whose viewer rows (thinking included) stay rendered: the end it opens at, a few screens past it


def _running(m: Message, outcomes: dict[str, bool]) -> bool:
    """A call of this message has no result yet: not final — never cached, drawn again on each ask until
    its result lands."""
    return any(isinstance(b, ToolUseBlock) and b.id not in outcomes for b in m.content)


class ViewerCache:
    """The Ctrl-O viewer's rows, per message: `done` keeps (message, lines) by index — rendered in
    the background newest first (`warm`), only the last VIEWER_TAIL while the viewer is closed —
    and `lines()` joins them under the live turn, memoised on the key and the cache's size. The
    callbacks lend the message list (the loop's, read as it is), the Printer (the live text, the
    thinking, the themes), the stopping flag and `closing` — the usage line and the recap rows that close
    each turn, by message index (the window's own two builders in the REPL). A turn's usage line and its
    `↳` recap stand under its answer here as in the window (the user's choice, 2026-12-07; until then the
    viewer had none of metro's own rows — the sweep's A8); the kept rows (denials, `!` outputs) and the
    resumed line stay the window's.

    A cold open rendered every thinking block through rich at once — 1.3 s on a 777-message session: the
    first frame joins the warmed tail, the rest renders while the viewer is open (a dim row says how much
    is still coming), and the viewer's poll is a key compare. The open cache's memory is measured, not
    guessed (tracemalloc over a synthetic 2,000-message session, 2026-12-07): ~3 KB a message — 5 MB held open on 2,000
    messages, ~51 MB at 20,000; the join adds references, not bytes; `closed()` releases it all (the
    dropped rows have no referrers) and keeps the tail's 0.2 MB. The "54 MB at 777" remembered here was
    the cold open's one-shot render, not this cache."""

    def __init__(
        self,
        *,
        messages: Callable[[], list[Message]],
        printer: Callable[[], Any],
        stopping: Callable[[], bool],
        closing: Callable[[], tuple[dict[int, str], dict[int, list[str]]]] | None = None,
    ) -> None:
        self._messages, self._printer, self._stopping, self._closing = messages, printer, stopping, closing
        self.open = False  # the viewer is up: the warm-up may render past the tail until it closes
        self.done: dict[int, tuple[Message, list[StyleAndTextTuples], tuple]] = {}
        # ^ (message, rows, what their closing rows were drawn with: the usage line, the recap lines)
        self.memo: list[StyleAndTextTuples] = []
        self._key: tuple[Any, ...] | None = None
        self._generation = 0  # bumped when the identity pass drops a row: the key, without every id in it
        self._task: asyncio.Task[None] | None = None
        self._run: object | None = None  # the warm-up in flight: `cancel` retires it by clearing this

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    def render(
        self, m: Message, outcomes: dict[str, bool] | None = None, blocks: dict[str, ToolResultBlock] | None = None
    ) -> list[StyleAndTextTuples]:
        printer = self._printer()  # `/theme` may have changed them since startup
        return render_transcript_lines(
            [m],
            color=rich_color_system(),
            code_theme=printer.code_theme,
            theme=printer.theme,
            thinking=True,
            outcomes=outcomes,
            blocks=blocks,
        )

    def _closings(self) -> tuple[dict[int, str], dict[int, list[str]]]:
        """The usage lines and the recaps by message index, from the callback; none without one (the tests')."""
        return self._closing() if self._closing is not None else ({}, {})

    def _with_closing(
        self, index: int, lines: list[StyleAndTextTuples], usage: dict[int, str], recaps: dict[int, list[str]]
    ) -> list[StyleAndTextTuples]:
        """A message's rows and what closes its turn under it: the usage line, then the `↳` recap — as the
        window draws them (`Repl._message_lines`). An open turn has no line yet: the closing lines are the
        window's builders' to withhold."""
        closing = [(usage[index], True)] if usage.get(index) else []
        closing += [(f"  ↳ {line}", True) for line in recaps.get(index) or []]
        return [*lines, *note_lines(closing)] if closing else lines

    def lines(self) -> list[StyleAndTextTuples]:
        """The viewer's lines — thinking included — from the cache, the live turn on top, memoised on
        the key and the cache's size. The end is warmed first; what is not rendered yet is one dim
        row saying how much is still coming, filled in by `warm` while the viewer is open (the
        refresh poll picks it up)."""
        printer = self._printer()
        messages = self._messages()
        have = self.done
        # rows of another list (a /resume, a /clear, a compaction) are not this one's: an index
        # holds its message, or nothing. Every call, before the key — the key counts, and a message
        # replaced in place (the same length) must still re-render (2026-12-06, a probe). The pass
        # bumps a generation rather than keying the identities: a tuple of every message's id per
        # frame lost the first frame's race with the warm-up on a long session
        dropped = False
        for i, (m, _, _) in list(have.items()):
            if i >= len(messages) or messages[i] is not m:
                del have[i]
                dropped = True
        if dropped:
            self._generation += 1
        # the generation sits before the count: the stored key is `(*key[:-1], len(have))` — the count
        # is the slot the fill rewrites, and it must stay the last one (2026-12-06: the other order
        # turned the count into the generation and the memo never matched again). The recap lines sit
        # before it too: the fast model's line lands on the answer after the turn, in place, and a key
        # that did not say them kept the answer's opening (2026-12-07, as the window's did)
        usage, recaps = self._closings()
        key = (
            len(messages),
            len(printer.live_text),
            len(printer.uncommitted_thinking),
            printer.code_theme,
            id(printer.theme),
            self._generation,
            tuple(recaps.values()),
            len(have),
        )
        if key != self._key:
            first = min(have) if have else len(messages)
            body: list[StyleAndTextTuples] = []
            if first > 0:
                body += note_lines([(f"… {first} earlier messages are still rendering — the end is shown first", True)])
            outcomes = tool_outcomes(messages)  # once per pass: a finished call's ● green or red
            blocks = tool_results(messages)  # … and its result under it
            for i in range(first, len(messages)):
                entry = have.get(i)
                drawn_with = (usage.get(i), tuple(recaps.get(i) or ()))  # the closing rows as they stand
                if entry is not None and entry[2] != drawn_with:
                    entry = None  # the recap landed, the turn closed: its rows are drawn again
                if entry is None:
                    entry = (messages[i], self._with_closing(i, self.render(messages[i], outcomes, blocks), usage, recaps), drawn_with)
                    if not _running(messages[i], outcomes):
                        have[i] = entry  # final: cached. A call not answered yet is shown as running, and
                        # rendered again next pass until its result lands (2026-12-05: the viewer showed a
                        # result without the call above it when such a message was simply left out)
                body += entry[1]
            body += render_transcript_lines(
                [],
                live_thinking=printer.uncommitted_thinking,
                live_text=printer.live_text,
                color=rich_color_system(),
                code_theme=printer.code_theme,
                theme=printer.theme,
            )
            self.memo = body
            # the key as the cache stands after the fill, not as it was found: the rows rendered on
            # demand changed its size, and the next ask must find the memo
            self._key = (*key[:-1], len(have))
        return self.memo

    def schedule_warm(self) -> None:
        """Render the messages the viewer will show (thinking through rich) in the background, newest
        first — the end it opens at; only the last VIEWER_TAIL while the viewer is closed, the rest
        while it is open. Both scroll modes: the viewer is the same."""
        if self._task is None or self._task.done():
            self._run = object()  # this warm-up's token
            self._task = asyncio.create_task(self._warm(self._run))

    async def _warm(self, run: object) -> None:
        """Start the warm-up in a worker thread (`_render_ready`) and wait for its end: nothing goes
        through the event loop between messages. Until 2026-12-06 each message was a hop — the thread
        rendered one, the loop stored it and sent the next — so a main thread that stalled between
        hops stalled the warm-up with it: a terminal slow to take the viewer's frames blocks it in
        `write`, and the warm-up advanced one message per blocked write (41 s for 163 messages where
        a continuous reader took 3 s — measured in a pty, 2026-12-06)."""
        await asyncio.to_thread(self._render_ready, run)

    def _render_ready(self, run: object) -> None:
        """The warm-up itself, in that thread: message after message until nothing is left, the viewer
        closes on the tail, or the run is retired. A message with a call not answered yet is passed
        over — never cached — and the warm-up goes on below it: until 2026-12-06 it was skipped one
        index at a time, so the newest final message rendered again and again (170 renders a second)
        and nothing earlier while a tool ran — Ctrl-O under a two-minute shell command sat at "… 90
        earlier messages are still rendering" (the user: "very long rendering"). `done` is written
        here and read by `lines()` on the main thread: one assignment at a time, under the GIL. The
        sleep between messages hands the GIL over — rich holds it — so the UI keeps its frames."""
        color = rich_color_system()
        while not self._stopping() and self._run is run:
            messages = self._messages()
            printer = self._printer()
            limit = 0 if self.open else max(0, len(messages) - VIEWER_TAIL)
            outcomes = tool_outcomes(messages)  # a finished call's ● green or red, from the whole list
            blocks = tool_results(messages)  # … and each one's result, drawn under it
            index = next(
                (
                    i
                    for i in range(len(messages) - 1, limit - 1, -1)
                    if (i not in self.done or self.done[i][0] is not messages[i]) and not _running(messages[i], outcomes)
                ),
                None,
            )
            if index is None:
                return
            m = messages[index]
            usage, recaps = self._closings()
            drawn_with = (usage.get(index), tuple(recaps.get(index) or ()))
            lines = self._with_closing(
                index,
                render_transcript_lines(
                    [m],
                    color=color,
                    code_theme=printer.code_theme,
                    theme=printer.theme,
                    thinking=True,
                    outcomes=outcomes,
                    blocks=blocks,
                ),
                usage,
                recaps,
            )
            now = self._messages()
            if index < len(now) and now[index] is m and self.done.get(index, (None,))[0] is not m:
                self.done[index] = (m, lines, drawn_with)  # nobody rendered it meanwhile: take it
            time.sleep(0.002)

    def closed(self) -> None:
        """The viewer is gone: the rows rendered for it beyond the tail go too — the memo with them,
        it held every line — and the lru keeps the blocks it can (the rest renders again next time)."""
        self.open = False
        self.memo = []
        self._key = None
        keep_from = max(0, len(self._messages()) - VIEWER_TAIL)
        self.done = {i: entry for i, entry in self.done.items() if i >= keep_from}

    def reset(self) -> None:
        """Another message list is in place (a swapped runtime, a resumed context): the rows rendered
        for the old one go — the cache checks identity too, but holding another session's rows is
        memory for nothing."""
        self.done = {}
        self._key = None
        self.memo = []

    def cancel(self) -> None:
        """The way out: the background render is not needed anymore. The thread reads `_run` between
        messages — a cancelled await alone would not reach it."""
        self._run = None
        if self._task is not None:
            self._task.cancel()


class _LineLexer(Lexer):
    """Hands back fragment line `lineno`; the buffer holds the very same text."""

    def __init__(self, lines: Sequence[StyleAndTextTuples]) -> None:
        self.lines = lines

    def get_tokens(self, line: str) -> list[tuple[str, str]]:
        return [("", line)]

    def lex_document(self, document: Document) -> Any:
        lines = self.lines

        def get(lineno: int) -> list[tuple[str, str]]:
            return list(lines[lineno]) if lineno < len(lines) else []

        return get


def _first_non_blank(line: str) -> int:
    """Column of the first non-blank (0 on a blank line): vim's `^`, and where its `G`, `H`/`M`/`L`
    and `{`/`}` put the cursor."""
    indent = len(line) - len(line.lstrip())
    return indent if indent < len(line) else 0


def _blank(line: str) -> bool:
    return not line.strip()


class _Pager:
    """Vim's normal-mode motions over the viewer's read-only buffer. Line motions are the
    buffer's; the scrolling ones move the window instead and the cursor keeps its line unless it
    would leave the window (vim's rule for Ctrl-D and friends), landing on the window's first or
    last line at the first non-blank. Everything is counted in screen rows through the last
    render's line heights, so a wrapped line is what it takes on screen. Every method takes the
    count the keys feed it (`event.arg`, 1 when none was typed)."""

    def __init__(self, buffer: Buffer, view: Reader) -> None:
        self.buffer = buffer
        self.view = view

    @property
    def doc(self) -> Document:
        return self.buffer.document

    def goto(self, row: int) -> None:
        """The cursor to the first non-blank of line `row`, clamped to the document."""
        doc = self.doc
        row = max(0, min(row, doc.line_count - 1))
        self.buffer.cursor_position = doc.translate_row_col_to_index(row, _first_non_blank(doc.lines[row]))

    def line(self, count: int, *, down: bool) -> None:
        """`j` / `k`: `count` lines, the wanted column kept across shorter lines (on their last
        character, where vim puts it) for the next `j` / `k`."""
        doc = self.doc
        column = self.buffer.preferred_column or doc.cursor_position_col
        row = max(0, min(doc.cursor_position_row + (count if down else -count), doc.line_count - 1))
        self.buffer.cursor_position = doc.translate_row_col_to_index(row, min(column, max(0, len(doc.lines[row]) - 1)))
        self.buffer.preferred_column = column

    def column(self, count: int, *, right: bool) -> None:
        """`h` / `l`: `count` columns within the line — `h` stops at column 0, `l` on the last
        character (`$` is what goes to the end)."""
        doc = self.doc
        col = doc.cursor_position_col
        col = min(col + count, len(doc.current_line) - 1) if right else max(0, col - count)
        self.buffer.cursor_position = doc.translate_row_col_to_index(doc.cursor_position_row, col)

    def line_start(self, *, non_blank: bool) -> None:
        """`0`, or `^` / Home: the first non-blank."""
        doc = self.doc
        col = _first_non_blank(doc.current_line) if non_blank else 0
        self.buffer.cursor_position = doc.translate_row_col_to_index(doc.cursor_position_row, col)

    def line_end(self, count: int) -> None:
        """`$` / End: the last character, `count - 1` lines down."""
        self.line(count - 1, down=True)
        doc = self.doc
        self.buffer.cursor_position = doc.translate_row_col_to_index(doc.cursor_position_row, max(0, len(doc.current_line) - 1))

    def word(self, count: int, *, forward: bool, end: bool = False) -> None:
        """`w` / `b`, or `e`, by prompt_toolkit's word rules (a run of punctuation is a word too);
        its word end is one past the last character, vim's `e` sits on it."""
        doc = self.doc
        if end:
            pos = doc.find_next_word_ending(count=count)
            pos = pos - 1 if pos is not None else None
        elif forward:
            pos = doc.find_next_word_beginning(count=count)
        else:
            pos = doc.find_previous_word_beginning(count=count)
        if pos is not None:
            self.buffer.cursor_position += pos

    def paragraph(self, count: int, *, forward: bool) -> None:
        """`{` / `}`: the next / previous blank line — the transcript's blocks stand between them
        — the `count`-th, or the last one there is; the document's last / first line when there is
        none at all."""
        doc = self.doc
        rel = doc.find_next_matching_line(_blank, count) if forward else doc.find_previous_matching_line(_blank, count)
        if rel is None:
            self.goto(doc.line_count - 1 if forward else 0)
        else:
            self.goto(doc.cursor_position_row + rel)

    def jump(self, count: int | None, *, first: bool) -> None:
        """`gg` / `G`: the first / last line; a count is the line number."""
        if count is not None:
            self.goto(count - 1)
        else:
            self.goto(0 if first else self.doc.line_count - 1)

    def window_line(self, where: str, count: int = 1) -> None:
        """`H` / `M` / `L`: the window's first line (`count` - 1 down), its middle, or its last
        line shown whole (`count` - 1 up)."""
        if not self.view.height:
            return
        top = self.view.first
        if where == "top":
            row = top + count - 1
        elif where == "bottom":
            row = max(top, self._last_fitting(top) - count + 1)
        else:
            row = self._middle(top)
        self.goto(row)

    def scroll(self, rows: int) -> None:
        """`Ctrl-D/U/F/B/E/Y`: the window moves `rows` screen rows, down when positive; nothing
        moves when there is nothing to scroll (the document fits, or the end is reached). The
        cursor is placed before the offset is set: the next render clamps the offset to what keeps
        the cursor's line whole and visible, which would otherwise undo the scroll."""
        if not self.view.height:
            return
        top = self.view.first
        new = min(self._skip(top, rows), self._topmost()) if rows > 0 else self._back(top, -rows)
        if new == top:
            return
        row = self.doc.cursor_position_row
        row = new if row < new else min(row, self._last_fitting(new))
        self.goto(row)
        self.view.offset = new

    def scroll_cursor(self, where: str) -> None:
        """`zt` / `zz` / `zb`: the cursor line to the top, the middle or the bottom of the window;
        the cursor itself does not move. Near the ends the render clamps the offset, as vim does."""
        if not self.view.height:
            return
        row = self.doc.cursor_position_row
        if where == "top":
            self.view.offset = row
        elif where == "bottom":
            self.view.offset = 0  # the render raises it until the line is whole and visible
        else:
            used, y = 0, row - 1
            while y > 0 and used + self.view.rows_of(y) < self.view.height // 2:
                used += self.view.rows_of(y)
                y -= 1
            self.view.offset = max(0, y)

    # -- the window's arithmetic, in screen rows -------------------------------------------------

    def _skip(self, start: int, rows: int) -> int:
        """The first line after `start` once `rows` screen rows are covered."""
        y, used = start, 0
        while y < self.doc.line_count and used < rows:
            used += self.view.rows_of(y)
            y += 1
        return y

    def _back(self, start: int, rows: int) -> int:
        """Like `_skip`, upwards: the line `rows` rows above `start`."""
        y, used = start - 1, 0
        while y >= 0 and used < rows:
            used += self.view.rows_of(y)
            y -= 1
        return y + 1

    def _topmost(self) -> int:
        """The last possible first line: the one that still shows the document's end — the
        offset prompt_toolkit clamps to (its `topmost_visible`)."""
        y, used = self.doc.line_count - 1, 0
        while y >= 0 and used < self.view.height:
            used += self.view.rows_of(y)
            y -= 1
        return y + 1

    def _last_fitting(self, top: int) -> int:
        """The last line shown whole when `top` is the first: the cursor may land there without
        the render scrolling to make its line fit."""
        y, used = top, 0
        while y < self.doc.line_count and used + self.view.rows_of(y) <= self.view.height:
            used += self.view.rows_of(y)
            y += 1
        return max(top, y - 1)

    def _middle(self, top: int) -> int:
        """The line under the window's middle row."""
        y, start = top, 0
        half = self.view.height // 2
        while y < self.doc.line_count - 1 and start + self.view.rows_of(y) <= half:
            start += self.view.rows_of(y)
            y += 1
        return y


async def show_transcript(
    lines: Sequence[StyleAndTextTuples],
    *,
    title: str = "transcript",
    theme: Theme | None = None,
    refresh: Callable[[], Sequence[StyleAndTextTuples]] | None = None,
    leave: Callable[[], bool] | None = None,
) -> None:
    """Full-screen, alternate buffer; closes on q / Esc / Ctrl-O / Ctrl-C. Opens at the end; the
    keys are vim's normal mode (no help row — the footer is the title and the quit hint), counts
    included: the digits build `event.arg`,
    and a `0` is the line start unless a count is under way. The markers and the diff rows take
    the theme's colours, its text colour and ground the whole screen (`viewer_style`'s base rule,
    on styled windows — prompt_toolkit writes no cell it was not asked for). Opens with
    the cursor after the last text, not after a code block's background padding.

    `/` is vim's search, on prompt_toolkit's incremental search over this buffer: the first match
    is previewed as the pattern is typed, Enter keeps it and paints every match — the theme's ground colour
    on the accent's ground (9:1 on monokai; its white ink 1.55:1, 2026-12-19), the one under the cursor the same
    block bold and underlined, never `reverse` (that was cyan text on a dark row: "only text is colored", the
    user) — `n` / `N` walk them
    round the ends, Esc leaves the cursor where `/` was typed, `/` then Enter clears the paint. While
    a pattern is typed the viewer's own keys are off, so the `q` of `/query` is a letter. A match is
    one row of the buffer — plain text, never across rows (the user, 2026-12-06: "transcript should
    have / search capability(like in vim)").

    `refresh`: the lines as they are now, for a turn running behind the viewer — polled while
    the viewer is open, new rows appearing live; the view follows the end while its last row is
    in view, and stays where the user moved it otherwise.

    `leave`: a question waiting behind the viewer (a permission ask, the `Question` tool's menu). True
    closes the viewer — the question is the prompt block's to draw, and an ask under the open viewer was
    invisible in the terminal until 2026-12-07 (the viewer's sweep, A3; the user's choice: leave the
    viewer). Asked on the refresh's beat, and as the filter of every motion: with a question waiting
    no motion takes a key, and the one binding that stands exits."""

    def end_of(text: str) -> int:
        return len(text) if text.endswith("\n") else len(text.rstrip())  # not after a code block's pad

    text = "\n".join(fragment_list_to_text(line) for line in lines)
    buffer = Buffer(document=Document(text, cursor_position=end_of(text)), read_only=True)
    lexer = _LineLexer(lines)
    # `/`: the pattern in a field of its own, shown `/` forward or `?` back. Case is ignored unless
    # the pattern has an upper-case letter (vim's `smartcase`): what is typed is read while it is
    # typed, the kept pattern after
    search_control = SearchBufferControl(
        buffer=Buffer(),
        input_processors=[
            BeforeInput(
                lambda: "?" if search_control.searcher_search_state.direction is search.SearchDirection.BACKWARD else "/",
                style="class:transcript.search",
            )
        ],
        ignore_case=Condition(
            lambda: (search_control.buffer.text if is_searching() else search_control.searcher_search_state.text).islower()
        ),
    )
    control = BufferControl(buffer=buffer, lexer=lexer, focusable=True, preview_search=True, search_buffer_control=search_control)
    # the theme's ground under the whole screen: a Window with a style gets its whole area written
    # (`class:transcript` carries no rule of its own; the base rule colours the cells)
    window = Window(control, wrap_lines=True, style="class:transcript")
    pager = _Pager(buffer, WindowReader(window))
    kb = KeyBindings()  # the motions: off while a pattern is typed — and off while a question waits (`leave`)
    asking = Condition(lambda: leave is not None and leave())

    # a question waiting: no motion takes a key, and any key closes the viewer (the motions' filters are
    # read on every key press — `Binding.filter` is a plain attribute). Searched keys stay: `/` then
    # Enter clears a paint, and a pattern half typed is no reason to hold the question
    for binding in kb.bindings:
        binding.filter = binding.filter & ~asking
    leave_keys = KeyBindings()

    @leave_keys.add(Keys.Any, eager=True, filter=asking)
    def _leave(event: Any) -> None:
        event.app.exit()

    def typed(event: Any) -> int | None:
        """The count that was typed, None when none — `gg` and `G` read the difference."""
        return event.arg if event.arg_present else None

    def half() -> int:
        """Ctrl-D/U without a count: half the window, vim's default 'scroll'."""
        return max(1, pager.view.height // 2)

    def page() -> int:
        """Ctrl-F/B: a page with two rows of overlap, as vim scrolls."""
        return max(1, pager.view.height - 2)

    @kb.add("q")
    @kb.add("escape")
    @kb.add("c-o")
    @kb.add("c-c")
    def _exit(event: Any) -> None:
        event.app.exit()

    for digit in "123456789":

        @kb.add(digit)
        def _digit(event: Any, digit: str = digit) -> None:
            event.append_to_arg_count(digit)

    @kb.add("0", filter=has_arg)
    def _zero(event: Any) -> None:
        event.append_to_arg_count("0")

    @kb.add("down")
    @kb.add("j")
    def _down(event: Any) -> None:
        pager.line(event.arg, down=True)

    @kb.add("up")
    @kb.add("k")
    def _up(event: Any) -> None:
        pager.line(event.arg, down=False)

    @kb.add("right")
    @kb.add("l")
    def _right(event: Any) -> None:
        pager.column(event.arg, right=True)

    @kb.add("left")
    @kb.add("h")
    def _left(event: Any) -> None:
        pager.column(event.arg, right=False)

    @kb.add("home")
    @kb.add("^")
    def _caret(event: Any) -> None:
        pager.line_start(non_blank=True)

    @kb.add("0", filter=~has_arg)
    def _line_start(event: Any) -> None:
        pager.line_start(non_blank=False)

    @kb.add("end")
    @kb.add("$")
    def _dollar(event: Any) -> None:
        pager.line_end(event.arg)

    @kb.add("w")
    def _w(event: Any) -> None:
        pager.word(event.arg, forward=True)

    @kb.add("b")
    def _b(event: Any) -> None:
        pager.word(event.arg, forward=False)

    @kb.add("e")
    def _e(event: Any) -> None:
        pager.word(event.arg, forward=True, end=True)

    @kb.add("}")
    def _paragraph_down(event: Any) -> None:
        pager.paragraph(event.arg, forward=True)

    @kb.add("{")
    def _paragraph_up(event: Any) -> None:
        pager.paragraph(event.arg, forward=False)

    @kb.add("g", "g")
    def _gg(event: Any) -> None:
        pager.jump(typed(event), first=True)

    @kb.add("G")
    def _G(event: Any) -> None:
        pager.jump(typed(event), first=False)

    @kb.add("H")
    def _H(event: Any) -> None:
        pager.window_line("top", event.arg)

    @kb.add("M")
    def _M(event: Any) -> None:
        pager.window_line("middle")

    @kb.add("L")
    def _L(event: Any) -> None:
        pager.window_line("bottom", event.arg)

    @kb.add("c-d")
    def _half_down(event: Any) -> None:
        pager.scroll(event.arg if event.arg_present else half())

    @kb.add("c-u")
    def _half_up(event: Any) -> None:
        pager.scroll(-(event.arg if event.arg_present else half()))

    @kb.add("c-f")
    @kb.add("pagedown")
    def _page_down(event: Any) -> None:
        pager.scroll(page() * event.arg)

    @kb.add("c-b")
    @kb.add("pageup")
    def _page_up(event: Any) -> None:
        pager.scroll(-page() * event.arg)

    @kb.add("c-e")
    def _line_down(event: Any) -> None:
        pager.scroll(event.arg)

    @kb.add("c-y")
    def _line_up(event: Any) -> None:
        pager.scroll(-event.arg)

    @kb.add("z", "t")
    @kb.add("z", "enter")
    @kb.add("z", "+")
    def _zt(event: Any) -> None:
        pager.scroll_cursor("top")

    @kb.add("z", "z")
    @kb.add("z", ".")
    def _zz(event: Any) -> None:
        pager.scroll_cursor("middle")

    @kb.add("z", "b")
    @kb.add("z", "-")
    def _zb(event: Any) -> None:
        pager.scroll_cursor("bottom")

    # the wheel moves the window WHEEL_ROWS a notch; a notch down at the end closes — tmux's
    # `copy-mode -e`: back at the bottom is back at the prompt (the REPL opens this viewer on a
    # notch up). A click is prompt_toolkit's: the cursor follows it.
    @kb.add(Keys.Vt100MouseEvent)
    def _wheel(event: Any) -> Any:
        notch = wheel(event.data)
        if not notch:
            return dispatch(event)
        if notch < 0 and end_in_view(pager.view.first, pager.doc.line_count, pager.view):
            event.app.exit()
        else:
            pager.scroll(-notch * WHEEL_ROWS)
        return None

    # -- search -------------------------------------------------------------------------------
    # vim's `/` on prompt_toolkit's incremental search: the match is previewed as the pattern is
    # typed (a document of the preview's own — the cursor waits), Enter keeps it and paints every
    # match, `n` / `N` walk them round the ends, Esc leaves the cursor where `/` was typed.
    keys = KeyBindings()
    origin = 0

    def _start(direction: search.SearchDirection) -> None:
        nonlocal origin
        origin = buffer.cursor_position
        search.start_search(control, direction)

    def _jump(state: search.SearchState, count: int) -> None:
        if state.text:  # nothing was ever searched: `n` is no motion
            buffer.apply_search(state, include_current_position=False, count=count)

    @keys.add("/", filter=~is_searching)
    def _search_forward(event: Any) -> None:
        _start(search.SearchDirection.FORWARD)

    @keys.add("?", filter=~is_searching)
    def _search_backward(event: Any) -> None:
        _start(search.SearchDirection.BACKWARD)

    @keys.add("n", filter=~is_searching)
    def _search_next(event: Any) -> None:
        _jump(event.app.current_search_state, event.arg)

    @keys.add("N", filter=~is_searching)
    def _search_previous(event: Any) -> None:
        _jump(~event.app.current_search_state, event.arg)

    @keys.add("enter", filter=is_searching)
    def _search_accept(event: Any) -> None:
        if search_control.buffer.text:
            search.accept_search()
        else:
            control.search_state.text = ""  # `/` then Enter: the last search's paint goes, vim's :nohlsearch
            search.stop_search(control)

    @keys.add("escape", filter=is_searching, eager=True)
    @keys.add("c-c", filter=is_searching)
    @keys.add("c-g", filter=is_searching)
    def _search_abort(event: Any) -> None:
        search.stop_search(control)
        buffer.cursor_position = origin

    footer = FormattedTextControl([(_class(USER), title), ("class:transcript.help", QUIT)])
    layout = Layout(
        HSplit(
            [
                window,
                # the pattern as it is typed: a row of its own while the search field has the focus
                ConditionalContainer(Window(search_control, height=1, style="class:transcript"), filter=is_searching),
                Window(footer, height=1, style="class:transcript"),
            ]
        )
    )
    app: Application[None] = Application(
        layout=layout,
        # the search keys always stand; the motions go while a pattern is typed, so a letter of it
        # is never a motion — the `q` of `/query` does not close the viewer
        key_bindings=merge_key_bindings([leave_keys, keys, DynamicKeyBindings(lambda: None if is_searching() else kb)]),
        full_screen=True,
        mouse_support=True,
        style=Style.from_dict(viewer_style(theme or default_theme())),
        color_depth=ui_color_depth(),
    )
    app.timeoutlen, app.ttimeoutlen = KEY_PREFIX_TIMEOUT, KEY_FLUSH_TIMEOUT  # `gg`, `zt`: Vim's timers

    if refresh is not None or leave is not None:
        scroll = Scroll()  # the viewer's place in the rows: at the end while following, else the top row
        failed = ""  # the refresh's last fault, said in the footer until the rows move on

        async def follow() -> None:
            nonlocal failed
            while True:
                await asyncio.sleep(0.4)
                if leave is not None and leave():
                    app.exit()  # a question waits: the viewer goes, the prompt block draws it
                    return
                if refresh is None:
                    continue
                try:
                    new = list(refresh())
                except Exception as e:
                    if not failed:
                        failed = f" ⚠ live view failed: {type(e).__name__} · q closes"
                        footer.text = [(_class(USER), title), ("class:transcript.help", QUIT), ("class:transcript.error", failed)]
                        app.invalidate()
                    continue
                if failed:  # the rows moved on: the fault is over
                    failed = ""
                    footer.text = [(_class(USER), title), ("class:transcript.help", QUIT)]
                if new == list(lexer.lines):
                    continue
                old_first = pager.view.first
                # following: the window showed the document's last row — `Scroll`'s question, exact
                # where a wrapped line costs a row more. Until 2026-12-07 it was read off the Window's
                # offset (`not window.vertical_scroll`), which prompt_toolkit sets past zero on any
                # transcript taller than the screen: the viewer never followed a turn on a real session
                following = end_in_view(old_first, len(lexer.lines), pager.view)
                # the row the reader has at the top, from before the swap: the rows above it may have
                # grown (a turn's usage line, a note), and a raw offset into the new list would show a
                # later row — the text crept under the reader (the window had the rule, 2026-12-03; the
                # viewer did not until 2026-12-06)
                top = ""
                if not following and 0 <= old_first < len(lexer.lines):
                    top = fragment_list_to_text(lexer.lines[old_first])
                cursor_row = buffer.document.cursor_position_row
                scroll.following = following
                scroll.first = old_first
                lexer.lines = new
                text = "\n".join(fragment_list_to_text(line) for line in new)
                plain = text.split("\n")
                scroll.keep_top(top, old_first, len(plain), plain.__getitem__)
                # the cursor follows the end unless the user moved it, and otherwise stays where
                # it was (the view with it); the buffer is read-only: bypassed for the swap
                buffer.set_document(
                    Document(text, cursor_position=end_of(text) if following else min(buffer.cursor_position, len(text))),
                    bypass_readonly=True,
                )
                if not following and scroll.first != old_first:
                    # the top row moved: the window's offset goes to where it is now, and the cursor
                    # to the row it was on, counted from the top
                    moved = scroll.first - old_first
                    pager.goto(max(0, min(cursor_row + moved, len(plain) - 1)))
                    window.vertical_scroll = scroll.first
                app.invalidate()

        ticker = asyncio.create_task(follow())
    try:
        await app.run_async()
    finally:
        if refresh is not None or leave is not None:
            ticker.cancel()
