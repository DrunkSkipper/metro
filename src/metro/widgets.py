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


def slider_rows(
    levels: Sequence[str], picked: str, theme: StatusTheme, *, title: str, width: int = TRACK
) -> list[StyleAndTextTuples]:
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


def effort_slider(
    levels: Sequence[str], picked: Callable[[], str], theme: StatusTheme
) -> AnyContainer:
    """The slider as a full-width Window as tall as its rows: the float that carries it spans
    the input block, and the box is centred inside it per render, so the block's own text never
    shows beside the box."""

    def text() -> StyleAndTextTuples:
        columns = get_app().output.get_size().columns
        return slider_text(
            levels, picked(), theme, title="effort", pad=max(0, columns - WIDTH) // 2
        )

    return Window(FormattedTextControl(text), dont_extend_height=True)
