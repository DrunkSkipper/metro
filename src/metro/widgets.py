"""prompt_toolkit floats the REPL draws over its prompt: the effort slider (Ctrl-T).

A slider is a titled box of four rows: the level labels over a track whose knob sits under the
picked one, between a top border carrying the title and a bottom border carrying the key hint.
`slider_rows` is a pure function of `(levels, picked, theme)`, so the geometry is tested without
a terminal; `effort_slider` wraps it as a full-width Window the REPL floats over its input
block (`bottom=0`, `left=right=0` in the block's own `FloatContainer`): the box is centred
inside it per render and the flanks come out blank. Over the block rather than above it because
a float cannot leave the layout region, which stops where the scrolled output begins — so
nothing scrolls and no output is covered; the rows above the block (thinking, a permission ask)
stay visible. Colours come from the `StatusTheme` (the toolbar's effort magenta, dim for the
rest), so `[status.styles]` overrides reach the popup too.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from prompt_toolkit.application import get_app
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout.containers import AnyContainer, Window
from prompt_toolkit.layout.controls import FormattedTextControl

from metro.status import StatusTheme

TRACK = 37  # track cells: the first and the last stop sit at its ends, 9 apart for five levels
WIDTH = TRACK + 4  # the box: track, one cell of padding and a border on each side
ROWS = 4  # the input block without its upper rule (and all of it under --no-status)
HINT = "←/→ move · enter set · esc cancel"
ANSWER_ROWS = 12  # a /btw answer's box: as tall as its rows, at most this — the rest scrolls with j/k


def knob_columns(count: int, width: int = TRACK) -> list[int]:
    """Column of each of `count` stops: the ends at 0 and `width - 1`, evenly spaced between."""
    if count < 2:
        return [0]
    return [round(i * (width - 1) / (count - 1)) for i in range(count)]


def label_starts(labels: Sequence[str], columns: Sequence[int], width: int = TRACK) -> list[int]:
    """Start column of each label: centred on its stop, kept inside the track and two cells
    after the previous label (a label that would overlap it is shifted right)."""
    starts: list[int] = []
    prev_end = -2  # lets the first label begin at column 0
    for label, col in zip(labels, columns, strict=True):
        start = min(max(col - len(label) // 2, prev_end + 2), width - len(label))
        starts.append(start)
        prev_end = start + len(label) - 1
    return starts


def slider_rows(levels: Sequence[str], picked: str, theme: StatusTheme, *, title: str, width: int = TRACK) -> list[StyleAndTextTuples]:
    """The box's four rows, each `width + 4` cells: the title border, the labels (the picked one
    bold magenta), the track (magenta up to the bold knob, dim after it), the hint border."""
    dim = theme.pt_style("dim")
    hot = theme.pt_style("magenta", bold=True)
    fill = theme.pt_style("magenta")
    cols = knob_columns(len(levels), width)
    labels: StyleAndTextTuples = []
    x = 0
    for label, start in zip(levels, label_starts(levels, cols, width), strict=True):
        labels += [("", " " * (start - x)), (hot if label == picked else dim, label)]
        x = start + len(label)
    labels.append(("", " " * (width - x)))
    knob = cols[list(levels).index(picked)] if picked in levels else cols[0]
    track: StyleAndTextTuples = [
        (fill, "━" * knob),
        (hot, "●"),
        (dim, "─" * (width - knob - 1)),
    ]
    inner = width + 2
    pad = inner - len(HINT) - 2  # the hint sits in the bottom border, centred like the title
    return [
        [
            (dim, "╭─"),
            (hot, f" {title} "),
            (dim, "─" * (inner - len(title) - 3) + "╮"),
        ],
        [(dim, "│"), ("", " "), *labels, ("", " "), (dim, "│")],
        [(dim, "│"), ("", " "), *track, ("", " "), (dim, "│")],
        [(dim, "╰" + "─" * (pad // 2) + f" {HINT} " + "─" * (pad - pad // 2) + "╯")],
    ]


def slider_text(
    levels: Sequence[str],
    picked: str,
    theme: StatusTheme,
    *,
    title: str,
    width: int = TRACK,
    pad: int = 0,
) -> StyleAndTextTuples:
    """The rows as one formatted text, each indented by `pad` cells (centring is the caller's —
    it knows the screen width)."""
    out: StyleAndTextTuples = []
    for i, row in enumerate(slider_rows(levels, picked, theme, title=title, width=width)):
        out += [("", " " * pad), *row]
        if i < ROWS - 1:
            out.append(("", "\n"))
    return out


def effort_slider(levels: Sequence[str], picked: Callable[[], str], theme: StatusTheme) -> AnyContainer:
    """The slider as a full-width Window as tall as its rows: the float that carries it spans
    the input block, and the box is centred inside it per render, so the block's own text never
    shows beside the box."""

    def text() -> StyleAndTextTuples:
        columns = get_app().output.get_size().columns
        return slider_text(levels, picked(), theme, title="effort", pad=max(0, columns - WIDTH) // 2)

    return Window(FormattedTextControl(text), dont_extend_height=True)


AGENTS_HINT = " j/k select · enter history · p pause · x cancel · ↑ on first / esc close "


def menu_box(title: str, rows: Sequence[StyleAndTextTuples], hint: str, dim: str) -> StyleAndTextTuples:
    """A rounded box `width` cells wide around `rows`, each padded to that width, the title in the
    top border and the hint in the bottom one — the sub-agent menu's frame, in the effort slider's
    style (`dim` is a prompt_toolkit style string; "" draws it plain). A row is `│`, a space, the
    row, padding, a space, `│`; the borders fill the same width around their text."""
    widths = [sum(len(text) for _, text in row) for row in rows]
    width = max(len(title) + 5, len(hint) + 2, max(widths, default=0) + 4, 20)
    out: StyleAndTextTuples = [
        (dim, "╭─"),
        (dim, f" {title} "),
        (dim, "─" * (width - len(title) - 5) + "╮"),
        ("", "\n"),
    ]
    for row, w in zip(rows, widths, strict=True):
        out += [
            (dim, "│"),
            ("", " "),
            *row,
            ("", " " * (width - w - 4)),
            ("", " "),
            (dim, "│"),
            ("", "\n"),
        ]
    rest = width - len(hint) - 2
    out += [(dim, "╰" + "─" * (rest // 2) + hint), (dim, "─" * (rest - rest // 2) + "╯")]
    return out


def agents_menu(rows: Callable[[], Sequence[StyleAndTextTuples]], dim: str) -> AnyContainer:
    """The sub-agent menu as a Window as tall as its box (one row per sub-agent in flight, the
    picked one in reverse video): the float that carries it spans the input block, like the effort
    slider's. No rows — the last one finished while the menu was open — is said in the box."""

    def text() -> StyleAndTextTuples:
        shown = list(rows())
        title = f"sub-agents · {len(shown)} in flight"
        if not shown:
            return menu_box(title, [[("", "(none in flight)")]], "", dim)
        return menu_box(title, shown, AGENTS_HINT, dim)

    return Window(FormattedTextControl(text), dont_extend_height=True)


ANSWER_HINT = " j/k scroll · esc close "


def answer_text(rows: Sequence[StyleAndTextTuples], first: int, dim: str, *, cancelled: bool = False) -> StyleAndTextTuples:
    """The `/btw` box for the rows from `first` on: at most `ANSWER_ROWS` rows, `…` standing for
    the rows cut above (once scrolled) and below, `⏹ btw` the title of an answer Ctrl-C cut.
    Pure, like `slider_text`: the geometry is tested without a terminal."""
    first = max(0, min(first, len(rows) - 1)) if rows else 0
    room = ANSWER_ROWS - (1 if first > 0 else 0)  # the `…` above, once scrolled
    shown = [list(r) for r in rows[first : first + room]]
    if first + room < len(rows):
        shown, room = shown[:-1], room - 1  # the `…` below takes the last row
    if first > 0:
        shown = [[("", "…")], *shown]
    if first + room < len(rows):
        shown = [*shown, [("", "…")]]
    return menu_box("⏹ btw" if cancelled else "btw", shown, ANSWER_HINT, dim)


def answer_box(
    lines: Callable[[], Sequence[StyleAndTextTuples]], scroll: Callable[[], int], dim: str, cancelled: Callable[[], bool] = lambda: False
) -> AnyContainer:
    """A `/btw` answer as a box over the input block: the markdown rows in a `menu_box` frame, at
    most `ANSWER_ROWS` of them at a time — `scroll()` is the first row shown (`j`/`k` move it in
    the REPL), the box says `…` where rows are cut above or below, `⏹ btw` when Ctrl-C cut the
    answer. A read-only Window over a control with no cursor: the block behind it keeps its own
    text; the conversation never moves."""

    def text() -> StyleAndTextTuples:
        return answer_text(list(lines()), scroll(), dim, cancelled=cancelled())

    return Window(FormattedTextControl(text), dont_extend_height=True, always_hide_cursor=True)
