"""The REPL's prompt block: prompt_toolkit's prompt laid out at the screen's bottom, above the
toolbar, with the `/` popup as a row of the block and the floats (the effort slider, the
sub-agent menu) over its lower rows. Pure layout: `Repl` builds it, feeds it callables and
binds its keys (`repl.py`).

The block is built once per session by `BottomPromptSession`; the structure it relies on was
verified against prompt_toolkit 3.0.53, and a restructured upstream layout fails loudly at
construction, not silently at render.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition, renderer_height_is_known, to_filter
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.layout import ConditionalContainer, Dimension, Float, FloatContainer, HSplit, Layout, Window
from prompt_toolkit.layout.containers import AnyContainer
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.renderer import CPR_Support

GLYPH = "› "  # noqa: RUF001 — the prompt glyph is intentional
# prompt_toolkit's two timers, Vim's own (`ttimeoutlen` and `timeoutlen`), which its defaults keep
# at 0.5 s and 1.0 s. The first: how long the input layer waits for more bytes after a lone ESC
# before it decides it is the Esc key — a whole escape sequence arrives in one terminal write, so
# 100 ms (the common vimrc value) costs nothing and makes Esc Esc instead of half-a-second-Esc.
# The second: how long a key that could prefix a longer binding (`g`, `z`, `d`…) waits for the
# next one before it is dropped. Set on both apps (`BottomPromptSession`, the viewer).
KEY_FLUSH_TIMEOUT = 0.1
KEY_PREFIX_TIMEOUT = 0.3
BLOCK = "class:metro-block"  # carries no rule: a Window with a style gets its whole area written
SHELL = "class:metro-shell"  # the input row while it is a `!` command: the theme's `shell` colour (`Repl._ui_style`)
# the prompt outline's vim mode, in vim's own showmode words; prompt_toolkit's multiple-cursor
# insert and one-character replace are vim's insert and replace
SHOWMODE = {
    InputMode.INSERT: "-- INSERT --",
    InputMode.INSERT_MULTIPLE: "-- INSERT --",
    InputMode.NAVIGATION: "-- NORMAL --",
    InputMode.REPLACE: "-- REPLACE --",
    InputMode.REPLACE_SINGLE: "-- REPLACE --",
}


def painted(container: AnyContainer, style: str | Callable[[], str]) -> None:
    """Give a Window (through a ConditionalContainer) a style, so prompt_toolkit writes its whole
    area: it writes no cell it was not asked for, and a Window with an empty `style` leaves the
    right side of its row on the terminal's own background — `_apply_style` fills an area only for
    a styled Window, and the base rule (`viewer_style`, `toolbar_style`) then colours the cells.
    A callable style is read per render."""
    window = container.content if isinstance(container, ConditionalContainer) else container
    if isinstance(window, Window):
        window.style = style


class ConversationControl(UIControl):
    """The conversation window's content (`scroll = metro`): the REPL's fragment lines, read per
    frame (`Repl._conversation_lines`, memoised) and handed to the Window as they are. A
    `FormattedTextControl` would join them into one text and split it again on every render — 60k
    fragments on a 500-message session, ~40 ms before a single row is painted, and then hash them all
    for its content cache — which made every wheel notch a visible step, and the joined copy was
    another 8 MB; here a frame costs the visible rows."""

    def __init__(self, lines: Callable[[], Sequence[StyleAndTextTuples]], get_cursor_position: Callable[[], Point]) -> None:
        self.lines = lines
        self.get_cursor_position = get_cursor_position

    def create_content(self, width: int, height: int | None) -> UIContent:
        lines = self.lines()
        return UIContent(get_line=lambda i: lines[i], line_count=len(lines), show_cursor=False, cursor_position=self.get_cursor_position())


class BottomPromptSession[T](PromptSession[T]):
    """A prompt whose line sits just above the toolbar, at the bottom of the screen.

    prompt_toolkit's layout gives the input Window every spare row, so the prompt lands at the top
    of the layout with the toolbar far below. Here the input is capped at its own text height and
    a filler Window above it takes the spare rows — on the theme's ground, like the block, so the
    whole screen wears the theme from the first frame: output written through `patch_stdout` (the
    renderer erases the layout from its top row and redraws it below the text) lands where the
    filler was, and prompt + toolbar stay at the bottom. The rules are Windows filled with
    `─`: the upper one sits inside the main input container, right above the input row, so the
    thinking line above it stays outside the outline; the lower one separates input and toolbar
    and carries vim's mode words at its left (`label`), as vim's showmode sits on its last line.
    The `/` popup (`menu`) is a row of that container between the thinking row and the upper
    rule, so it grows with the block and the output above gives way. The structure this relies
    on was verified against prompt_toolkit 3.0.53; a restructured upstream layout fails loudly
    here, at construction.
    """

    def __init__(
        self,
        *args: Any,
        rule_style: str = "dim",
        footer: Any = None,
        floats: list[Float] | None = None,
        menu: AnyContainer | None = None,
        agents_bar: AnyContainer | None = None,
        label: Any = None,
        conversation: Callable[[], Sequence[StyleAndTextTuples]] | None = None,
        conversation_cursor: Callable[[], Point] | None = None,
        popup_height: Callable[[], int] | None = None,
        **kwargs: Any,
    ) -> None:
        self.rule_style = rule_style  # read by _create_layout, which PromptSession.__init__ runs
        self.footer = footer  # formatted-text callable: the hint row under the toolbar
        self.floats = list(floats or [])  # drawn over the input block, from its bottom row up
        self.menu = menu  # the completion popup, a row of the block above the upper rule
        self.agents_bar = agents_bar  # a row under the hint row, while sub-agents are in flight
        self.label = label  # formatted-text callable: the words over the lower rule, at its left
        self.conversation = conversation  # `scroll = metro`: the rows above the block, read per frame
        self.conversation_cursor = conversation_cursor  # the line kept visible: a Window scrolls to its cursor
        self.conversation_window: Window | None = None  # that region's Window: the REPL reads what it shows
        self.popup_height = popup_height  # the rows the open float wants, frame included (0 = none): the block reserves them
        super().__init__(*args, **kwargs)
        self.app.timeoutlen, self.app.ttimeoutlen = KEY_PREFIX_TIMEOUT, KEY_FLUSH_TIMEOUT

    def _rule(self, label: Any = None) -> Window:
        """A row of `─`. With `label`, its text is written over the fill at the left and the fill
        runs on to the right edge: prompt_toolkit paints the `char` area before the body, and the
        label's own style comes last (`nodim` lifts the words off the rule's dim)."""
        content = FormattedTextControl(label) if label is not None else None
        return Window(content, char="─", style=self.rule_style, height=1, dont_extend_height=True)

    def input_style(self) -> str:
        """The input row's style, read per render: the block's, plus the theme's `shell` class while
        the buffer starts with `!` — the dispatch's own test (`Repl._run_input`: the text starts
        with `!`, the bare `!` that prints the usage line included), so the line is pink for
        everything Enter would hand to the shell."""
        return f"{BLOCK} {SHELL}" if self.default_buffer.text.startswith("!") else BLOCK

    def _reserve(self, own: AnyContainer) -> Window:
        """The rows the block adds above its own for an open float (`popup_height`: what the box wants, frame
        included). A float cannot leave the block's container, so the `/btw` box — asked at twelve rows, then
        at half the screen — was cut to the block's own five in every real terminal (2026-12-11, measured on
        a 40-row one: 5 rows, its bottom border gone; the user: "it is 3 lines box"). The box gets its height
        and covers the block, as a short one always did; the conversation gives the rows up (`filler_rows`
        reads the block's preferred height, this included)."""

        def reserve() -> Dimension:
            wanted = self.popup_height() if self.popup_height is not None else 0
            if wanted <= 0:
                return Dimension(min=0, max=0)
            size = get_app().output.get_size()
            inner = own.preferred_height(size.columns, size.rows).preferred or 0
            return Dimension(min=0, max=wanted, preferred=max(0, wanted - inner))

        return Window(height=reserve, style=BLOCK, dont_extend_height=True)

    def _create_layout(self) -> Layout:
        layout = super()._create_layout()
        layout.current_window.dont_extend_height = to_filter(True)
        # Drawn only once the rows below the cursor are known: the CPR answer arrives one redraw
        # late, and a prompt drawn at the cursor first would jump a frame later. A terminal that
        # never answers is declared after CPR_TIMEOUT, and only then is the gate skipped.
        cpr_dead = Condition(lambda: get_app().renderer.cpr_support == CPR_Support.NOT_SUPPORTED)
        visible = renderer_height_is_known | cpr_dead
        outer = layout.container  # HSplit: [main input, toolbars..., bottom toolbar]
        main = outer.children[0]  # ConditionalContainer: the frame, or (default) the main input
        rows = main.alternative_content.content  # HSplit: [rows above the input, input, search]
        prompt_rows, *rest = rows.children
        # the `/` popup, when there is one, is a row between the thinking row and the upper rule
        main.alternative_content.content = HSplit([prompt_rows, *([self.menu] if self.menu is not None else []), self._rule(), *rest])
        # prompt_toolkit's completion menus float at the cursor *inside* this container — two
        # rows tall here, so they would show one clipped row over the upper rule. The REPL draws
        # its own as a row of the container instead (Repl._completion_menu).
        menus = (CompletionsMenu, MultiColumnCompletionsMenu)
        main.alternative_content.floats = [f for f in main.alternative_content.floats if not isinstance(f.content, menus)]
        # the theme's ground under every row of the block: prompt_toolkit writes no cell it was not
        # asked for, and a Window with an empty `style` leaves the right side of its row on the
        # terminal's own background — the input row, the thinking, search, menu and hint rows
        for container in (prompt_rows, *([self.menu] if self.menu is not None else []), *rest[1:]):
            painted(container, BLOCK)
        painted(rest[0], self.input_style)  # the input row: the block's ground, pink while it is a `!` shell command
        rows = [main, self._rule(self.label), *outer.children[1:]]
        if self.footer is not None:
            footer = Window(
                FormattedTextControl(self.footer, style="class:bottom-toolbar.text"),
                height=1,
                dont_extend_height=True,
            )
            painted(footer, BLOCK)
            rows.append(footer)
        if self.agents_bar is not None:
            rows.append(self.agents_bar)  # under the hint row: the mode row, then the sub-agents
        if self.popup_height is not None:
            rows.insert(0, self._reserve(HSplit(rows)))  # the block makes room for its open float
        block = ConditionalContainer(HSplit(rows), visible)

        def filler_rows() -> int:
            """The filler's *preferred* height: the rows above the block. Live renders extend the
            filler anyway, but the done-state render on Enter uses preferred heights — with a
            preferred-0 filler it would redraw the block at the layout's top row, teleporting the
            accepted line upwards and erasing the free space."""
            app = get_app()
            try:
                above = app.renderer.rows_above_layout
            except Exception:
                return 0  # height unknown until the first CPR answer
            size = app.output.get_size()
            inner = block.preferred_height(size.columns, size.rows).preferred
            return max(0, size.rows - above - inner)

        # The floats live in the block's own FloatContainer, so `bottom=0` is "over the block's
        # bottom rows" whatever its height. (Not the filler: a float cannot leave the layout
        # region, and the filler is what is left of the screen once output has scrolled — often
        # nothing. Over the block, nothing scrolls and no output is covered.)
        block = FloatContainer(block, floats=self.floats)
        # The filler wears the block's style too, so the theme's ground covers the whole screen
        # from the first frame: an unstyled Window leaves its rows on the terminal's own
        # background, which showed as a plain band between the banner and the block until enough
        # output had scrolled in. Every erase of the layout (each patched write, each accepted
        # prompt) is followed by its redraw in the same loop turn, so the painted rows do not flash.
        #
        # Under `scroll = metro` the filler is the conversation instead: nothing is written through
        # `patch_stdout`, the region renders the message list per frame (`conversation`, the
        # viewer's fragment lines) and prompt_toolkit's Window scrolls it — to its cursor line, as any
        # Window does (`conversation_cursor`: the bottom row the REPL wants, the last line while
        # following). With line wrapping that is the only lever: `get_vertical_scroll` is honoured
        # without wrapping alone, and a cursor inside the window moves nothing — up pulls the window
        # up to it, down pushes it down until the cursor's line is the last whole row; its ground is
        # the block's, like the filler's was.
        if self.conversation is not None:
            self.conversation_window = Window(
                ConversationControl(self.conversation, self.conversation_cursor),
                height=filler_rows,
                style=BLOCK,
                wrap_lines=True,
                always_hide_cursor=True,
            )
            top: AnyContainer = self.conversation_window
            # drawn only once the height is known, like the block: at the renderer's default height
            # the first frame showed the transcript's *top*, and the next — the real height, the
            # preset offset — its end: the window "started somewhere else and scrolled there" (the
            # user, 2026-12-03). Until then the ground alone, on the block's own terms.
            top = ConditionalContainer(top, visible)
        else:
            top = Window(height=filler_rows, style=BLOCK)
        if self.conversation is not None:
            # the two are the same rows, one or the other per frame: the painted ground until the
            # height is known, the transcript from the first frame that has it — at its end, once
            # (`_conversation_cursor` presets the offset; the pty resume scenario keeps every whole
            # frame and none may show the head without the end)
            ready = visible
            blank = ConditionalContainer(Window(height=filler_rows, style=BLOCK), ~ready)
            top = ConditionalContainer(HSplit([blank, ConditionalContainer(top, ready)]), to_filter(True))
        return Layout(HSplit([top, block]), layout.current_window)


def file_history(path: str) -> Any:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return FileHistory(path)
