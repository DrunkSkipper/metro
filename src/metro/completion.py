"""Slash-command completion: the `Completer`, and the popup the REPL draws while it is open.

`SlashCompleter` answers only inside a `/` input: the first word completes the REPL commands
(`COMMANDS` with `COMMAND_HELP`), the loaded skills and the MCP servers' prompts (`/server:name`),
the second word the values a few
commands take (`/effort`, `/keys`, `/queue`, `/resume`, `/model`). Anything else yields nothing,
so ordinary prompts never see a menu. Selection is prompt_toolkit's: Tab / arrows replace the
word in the buffer with the highlighted completion (so Enter runs what is in the input), going
up past the first item restores the typed text, Backspace re-completes the shorter word.

prompt_toolkit's own menu floats at the cursor *inside the input container* — two rows in the
bottom-pinned layout — so it is dropped there (`layout.BottomPromptSession`) and
`completion_menu` draws the list as a row of the input block, between the thinking row and the
upper rule, up to `COMPLETION_ROWS` tall: the block grows by the list's height, so the typed
line, its cursor and the status rows stay put while the scrolled output above moves up for as
long as the list is open (a terminal cannot unscroll, so blank rows stay there until the next
output). Not a `Float` over those rows: a float cannot leave the layout region, which ends where
the output begins — no room at all once the screen is full. `menu_rows` and `visible_window`
are pure, so the geometry is tested without a terminal.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.application import get_app
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout.containers import AnyContainer, Window
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.utils import get_cwidth

from metro.status import StatusTheme
from metro.theme import BUILT_INS

Choices = Sequence[tuple[str, str]]  # (inserted text, description shown in the menu)


@dataclass
class Sources:
    """Where completions come from; callables for what `/reload` or a config edit can change."""

    commands: dict[str, str]  # name → description, in menu order
    arg_hints: dict[str, str]  # command → " [level]": shown after the name, never inserted
    skills: Callable[[], Choices]  # (qualified name, description)
    sessions: Callable[[], Choices]  # (id, summary) for /resume
    models: Callable[[], Choices]  # (id, name) for /model
    levels: Sequence[str]  # for /effort
    keys: Sequence[str] = ("vi", "emacs")  # for /keys
    themes: Sequence[str] = tuple(BUILT_INS)  # for /theme
    prompts: Callable[[], Choices] = list  # (server:name, description): the MCP servers' prompts, as `/server:prompt`


class SlashCompleter(Completer):
    def __init__(self, sources: Sources) -> None:
        self.sources = sources

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or "\n" in text:
            return
        # WORD=True: the whole non-space run, `/e` included (WORD=False would return `e`)
        word = document.get_word_before_cursor(WORD=True)  # "" right after a space
        before = text[: len(text) - len(word)].split()  # the words before the one at the cursor
        if word.startswith("/") and not before:
            yield from self._commands(word)
        elif len(before) == 1:
            yield from self._values(before[0][1:], word)

    def _commands(self, word: str) -> Iterator[Completion]:
        start = -len(word)
        needle = word[1:]
        s = self.sources
        for name, desc in s.commands.items():
            if name.startswith(needle):
                label = f"/{name}{s.arg_hints.get(name, '')}"
                yield Completion(f"/{name}", start_position=start, display=label, display_meta=desc)
        for name, desc in (*s.skills(), *s.prompts()):
            if name.startswith(needle):
                yield Completion(f"/{name}", start_position=start, display_meta=desc)

    def _values(self, command: str, word: str) -> Iterator[Completion]:
        for value, desc in self._arguments(command):
            if value.startswith(word):
                yield Completion(value, start_position=-len(word), display_meta=desc)

    def _arguments(self, command: str) -> list[tuple[str, str]]:
        s = self.sources
        if command == "effort":
            return [(level, "") for level in s.levels]
        if command == "keys":
            return [(key, "") for key in s.keys]
        if command == "theme":
            return [(name, "") for name in s.themes]
        if command == "queue":
            return [
                ("list", "the numbered rows"),
                ("clear", "drop the queued inputs"),
                ("edit ", "item n, then its new text"),
                ("drop ", "item n"),
            ]
        if command == "resume":
            return [("latest", "the newest session for this directory"), *s.sessions()]
        if command == "model":
            return list(s.models())
        return []


def _fit(text: str, width: int) -> str:
    """`text` cut to `width` cells with an ellipsis (wide characters count as two, so a cut
    never leaves half of one); "" when there is no room."""
    if width <= 0:
        return ""
    if get_cwidth(text) <= width:
        return text
    out = ""
    for ch in text:
        if get_cwidth(out + ch) > width - 1:
            break
        out += ch
    return out + "…"


def visible_window(count: int, index: int | None, height: int, previous: int) -> int:
    """First visible row of a `count`-row list shown `height` rows at a time: `previous`, unless
    the selected row would fall outside — then the smallest shift that brings it back, never past
    the end. No selection (the list just opened, or ↑ past the first item) shows the top."""
    if count <= height or index is None:
        return 0
    start = previous if 0 <= previous <= count - height else 0
    if index < start:
        return index
    return max(start, min(index - height + 1, count - height))


def menu_rows(
    items: Choices,
    index: int | None,
    width: int,
    theme: StatusTheme,
    *,
    start: int = 0,
    total: int | None = None,
) -> list[StyleAndTextTuples]:
    """One row per item: `▸ ` marks the selected one, then the label column (every label as wide
    as the widest), then the description. A list that continues above or below the shown rows
    says so with `↑` / `↓` in its last cells. Selected: bold cyan label, plain description;
    the rest: plain label, dim description."""
    total = len(items) + start if total is None else total
    dim = theme.pt_style("dim")
    hot = theme.pt_style("cyan", bold=True)
    label_w = max((get_cwidth(label) for label, _ in items), default=0)
    rows: list[StyleAndTextTuples] = []
    for i, (label, desc) in enumerate(items):
        pos = start + i
        sel = pos == index
        above = pos == start and start > 0
        below = pos == start + len(items) - 1 and start + len(items) < total
        more = " ↕" if above and below else " ↑" if above else " ↓" if below else ""
        room = width - 2 - label_w - 2 - get_cwidth(more)
        style = hot if sel else ""
        rows.append(
            [
                (hot if sel else dim, "▸ " if sel else "  "),
                (style, label + " " * (label_w + 2 - get_cwidth(label))),  # a CJK label too
                ("" if sel else dim, _fit(desc, room)),
                (dim, more),
            ]
        )
    return rows


class CompletionMenuControl(UIControl):
    """The popup's content: the visible slice of the current buffer's completions. The slice is
    remembered between renders so the list scrolls at its edge like any menu, and the content is
    exactly the visible rows, so the Window never scrolls on its own. Its height is the list's
    (`max_rows` at most) and its minimum zero, so on a terminal too short for block + list the
    layout squeezes the list and never the input."""

    def __init__(self, theme: StatusTheme, max_rows: int) -> None:
        self.theme = theme
        self.max_rows = max_rows
        self._start = 0

    def has_focus(self) -> bool:
        return False

    def is_focusable(self) -> bool:
        return False

    def preferred_width(self, max_available_width: int) -> int:
        return max_available_width

    def preferred_height(
        self,
        width: int,
        max_available_height: int,
        wrap_lines: bool,
        get_line_prefix: Any,
    ) -> int | None:
        state = get_app().current_buffer.complete_state
        return min(len(state.completions), self.max_rows) if state else 0

    def create_content(self, width: int, height: int) -> UIContent:
        state = get_app().current_buffer.complete_state
        completions = list(state.completions) if state else []
        index = state.complete_index if state else None
        items = [(c.display_text, c.display_meta_text) for c in completions]
        self._start = start = visible_window(len(items), index, height, self._start)
        rows = menu_rows(items[start : start + height], index, width, self.theme, start=start, total=len(items))
        return UIContent(get_line=lambda i: rows[i], line_count=len(rows))


def completion_menu(theme: StatusTheme, max_rows: int) -> AnyContainer:
    """The popup as a Window exactly as tall as its rows, for the input block's own row above
    the upper rule (`Repl._completion_menu`): `dont_extend_height` keeps the spare rows of a
    squeezed layout for the rest of the block."""
    return Window(CompletionMenuControl(theme, max_rows), dont_extend_height=True)
