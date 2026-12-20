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
from textwrap import wrap
from typing import Any

from prompt_toolkit.application import get_app
from prompt_toolkit.formatted_text import StyleAndTextTuples, fragment_list_to_text
from prompt_toolkit.layout.containers import AnyContainer, Window
from prompt_toolkit.layout.controls import FormattedTextControl

from metro.status import StatusTheme
from metro.theme import Theme
from metro.transcript import markdown_lines
from metro.types import QuestionOption, QuestionSpec

TRACK = 37  # track cells: the first and the last stop sit at its ends, 9 apart for five levels
WIDTH = TRACK + 4  # the box: track, one cell of padding and a border on each side
ROWS = 4  # the input block without its upper rule (and all of it under --no-status)
HINT = "←/→ move · enter set · esc cancel"
# a /btw answer's box when no terminal says its size; on a live prompt half the screen (`Repl._btw_rows`) —
# the rest scrolls with j/k
ANSWER_ROWS = 12
QUESTION_ROWS = 12  # a question's box: the sentence, then at most this many option rows — the rest scrolls with ↑/↓
QUESTION_HINT = " ↑/↓ or 1-9 pick · enter choose · esc skip "
TYPING_HINT = " type on the line below · enter send · esc back "
TYPED_HINT = " enter send "
DENY_HINT = " why not? type on the line below · enter deny with it · esc deny "
DENIED_HINT = " enter deny with the line · esc deny without "
TYPE_ROW = "Type something"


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


def list_menu(
    rows: Callable[[], Sequence[StyleAndTextTuples]], title: Callable[[int], str], hint: str, empty: str, dim: str
) -> AnyContainer:
    """A menu as a Window as tall as its box: `rows()` is read at every render, so a list that changes under
    the menu (a sub-agent finishing, a queued input dispatched) is drawn as it is now; the picked row is the
    caller's to mark. No rows — the last one went while the menu was open — is said in the box (`empty`)."""

    def text() -> StyleAndTextTuples:
        shown = list(rows())
        if not shown:
            return menu_box(title(0), [[("", empty)]], "", dim)
        return menu_box(title(len(shown)), shown, hint, dim)

    return Window(FormattedTextControl(text), dont_extend_height=True)


def agents_menu(rows: Callable[[], Sequence[StyleAndTextTuples]], dim: str) -> AnyContainer:
    """The sub-agent menu: one row per sub-agent in flight, the picked one in reverse video. The float
    that carries it spans the input block, like the effort slider's."""

    return list_menu(rows, lambda n: f"sub-agents · {n} in flight", AGENTS_HINT, "(none in flight)", dim)


QUEUE_HINT = " j/k select · enter edit · x drop · c clear all · esc close "


def queue_menu(rows: Callable[[], Sequence[StyleAndTextTuples]], dim: str) -> AnyContainer:
    """The queue picker (`/queue`): one row an input waiting behind the turn — a prompt handed to it and not
    yet shown to the model, or one queued for after it — the picked one in reverse video."""

    return list_menu(rows, lambda n: f"queue · {n} waiting", QUEUE_HINT, "(nothing waiting)", dim)


REWIND_HINT = " j/k select · x put back · a all · esc keep all "


def rewind_menu(rows: Callable[[], Sequence[StyleAndTextTuples]], dim: str) -> AnyContainer:
    """The rewind picker (`/rewind` over a turn that changed several paths, N5): one row a path the last turn
    changed, the picked one in reverse video — x puts it back, a every one, esc keeps all."""

    return list_menu(rows, lambda n: f"rewind · {n} path{'s' if n != 1 else ''} of the last turn", REWIND_HINT, "(nothing to rewind)", dim)


RESUME_HINT = " j/k select · enter resume · esc stay here "


def resume_menu(rows: Callable[[], Sequence[StyleAndTextTuples]], dim: str) -> AnyContainer:
    """The session picker (a bare `/resume`, H12): one row a recent session of this directory — its first
    prompt, its age, its turns — enter resumes the picked one, esc keeps this session."""

    return list_menu(rows, lambda n: f"resume · {n} session{'s' if n != 1 else ''} of this directory", RESUME_HINT, "(no session)", dim)


ANSWER_HINT = " j/k scroll · esc close "


def page_window(count: int, first: int, limit: int) -> tuple[int, int]:
    """The rows `[top, last)` of `count` that a box `limit` rows tall shows from `first` on: the `…`
    rows standing for the cut ones take a row each (`paged`)."""
    top = max(0, min(first, count - 1)) if count else 0
    last = top + limit - (1 if top > 0 else 0)  # the `…` above, once scrolled
    return top, last - 1 if last < count else last  # the `…` below takes the last row


def paged(rows: Sequence[StyleAndTextTuples], first: int, limit: int) -> list[list[Any]]:
    """At most `limit` of `rows` from `first` on, a row of `…` standing for the ones cut above (once
    scrolled) and below: what a box too short for its rows shows."""
    top, last = page_window(len(rows), first, limit)
    shown = [list(r) for r in rows[top:last]]
    if top > 0:
        shown.insert(0, [("", "…")])
    if last < len(rows):
        shown.append([("", "…")])
    return shown


def answer_text(
    rows: Sequence[StyleAndTextTuples],
    first: int,
    dim: str,
    *,
    cancelled: bool = False,
    height: int = ANSWER_ROWS,
    title: str = "btw",
) -> StyleAndTextTuples:
    """The `/btw` box for the rows from `first` on: at most `height` rows (`paged`; half the screen where the
    REPL sizes it, `ANSWER_ROWS` by default), `⏹ <title>` the title of an answer Ctrl-C cut — the title is
    the question's kind (`btw`, `status`). Pure, like `slider_text`: the geometry is tested without a
    terminal."""
    return menu_box(f"⏹ {title}" if cancelled else title, paged(rows, first, height), ANSWER_HINT, dim)


def option_rows(n: int, o: QuestionOption, default: bool, inner: int) -> list[tuple[str, str]]:
    """One option's rows, no line past `inner` cells: `n · label` (`●` on the default), a long label carried on
    over its own lines under the number; then the description — a line of its own under the label, and as many
    more as it takes. Until 2026-12-08 both were one row, cut at the width: a long label and its explanation
    lost their ends (the user: "long lines in question mode can't be read, variants should be able to span
    multiple lines, explanation of the options should be present"). `(kind, text)` a row."""
    head = f"{'●' if default else ' '} {n} · "
    room = max(8, inner - len(head))
    label = wrap(o.label, room) or [""]
    rows = [("label", head + label[0]), *(("label", " " * len(head) + line) for line in label[1:])]
    if o.description:
        rows += [("description", " " * len(head) + line) for line in wrap(o.description, room)]
    return rows


def question_first(spec: QuestionSpec, pick: int, first: int, *, width: int) -> int:
    """The option the page starts from, so that the picked one is on it: never before `first`, unless the pick is;
    and forward from `first` while the pick's rows would fall past the page — `QUESTION_ROWS - 1` rows of
    options, an `…` above taking one. An option taller than the page is shown from its first row, cut. Pure:
    the box asks it on every render, so ↑/↓ needs no arithmetic of its own."""
    inner = max(20, width) - 4
    heights = [len(option_rows(n, o, o.label == spec.default, inner)) for n, o in enumerate(spec.options, 1)]
    if not heights:
        return 0
    first = max(0, min(first, len(heights) - 1))
    if pick < first:
        return pick

    def last_on(top: int) -> int:
        budget, used, last = QUESTION_ROWS - 1 - (1 if top > 0 else 0), 0, top
        for i in range(top, len(heights)):
            if used + heights[i] > budget and i > top:
                break
            used += heights[i]
            last = i
        return last

    while last_on(first) < pick < len(heights) - 1:
        first += 1
    return first


def context_rows(
    context: str, inner: int, *, color: str | None = None, code_theme: str = "ansi_dark", theme: Theme | None = None
) -> list[StyleAndTextTuples]:
    """A question's context as the model's text is drawn everywhere else: markdown through the theme's rules
    (`transcript.markdown_lines` — bold, inline code on its ground, a list's markers), rich wrapping at `inner`
    (it wraps three columns short of the width it is given), its blank rows left out — every row of the box
    counts. Until 2026-12-18 the box showed the raw text, `**` and backticks on show (the user: "text inside
    question box is not markdown rendered - raw symblos")."""
    rows = markdown_lines(context, color=color, code_theme=code_theme, width=inner + 3, theme=theme)
    return [list(row) for row in rows if fragment_list_to_text(row).strip()]


def question_box(
    spec: QuestionSpec,
    pick: int,
    first: int,
    dim: str,
    *,
    width: int,
    height: int = 24,
    hint: str = QUESTION_HINT,
    fg: str = "",
    color: str | None = None,
    code_theme: str = "ansi_dark",
    theme: Theme | None = None,
) -> StyleAndTextTuples:
    """The Question tool's menu (`Repl._prompt_message`), no row past `width` cells: the context as the
    model's markdown (`context_rows`: the theme's rules, as the transcript draws it — its plain words with no
    style of their own, the text colour of the window it is drawn in; the room the sentence and the options
    leave, never less than half the sentence's — `…` where it is cut); the sentence, wrapped and
    always whole; then the options from `question_first` on, each as many rows as its label and its description
    take (`option_rows`) — at most `QUESTION_ROWS - 1` rows of them, `…` where options are cut above and below —
    and, always last and always shown, `0 · Type something`. The sentence and the labels are in the
    theme's text colour (`fg`), the sentence bold — as the REPL's own text (the user, 2026-12-12: white, not
    grey); the picked option's rows are in reverse video, its description's dim; the sub-agent menu's pick. `hint`
    is the bottom border's — the Repl knows the line under the box. Pure, like `answer_text`."""
    inner = max(20, width) - 4
    cap = max(6, height - 12)  # the sentence's rows: a plan is a long one, and the box must leave the screen its input
    context = context_rows(spec.context, inner, color=color, code_theme=code_theme, theme=theme) if spec.context else []
    text = wrap(spec.question, inner) or [""]
    if len(text) > cap:
        text = [*text[:cap], f"… ({len(text) - cap} more lines)"]
    # the context gets the room the sentence and the options leave, never less than half the sentence's: the options
    # show, and a plan — a question's context since 2026-12-20 — reads as far as the screen has rows for it
    options = sum(len(option_rows(n, o, o.label == spec.default, inner)) for n, o in enumerate(spec.options, 1))
    room = max(cap // 2, cap - len(text) - options - 4)
    if len(context) > room:
        context = [*context[:room], [(fg, f"… ({len(context) - room} more lines)")]]
    sentence = f"bold {fg}".strip()
    rows: list[StyleAndTextTuples] = [list(line) for line in context]
    if context:
        rows.append([("", "")])  # a blank row between the context and the sentence, as in the chat's message
    rows += [[(sentence, line)] for line in text]
    start = question_first(spec, pick, first, width=width)
    budget, shown, last = QUESTION_ROWS - 1 - (1 if start > 0 else 0), 0, start
    if start > 0:
        rows.append([("", "…")])
    for i in range(start, len(spec.options)):
        whole = option_rows(i + 1, spec.options[i], spec.options[i].label == spec.default, inner)
        if i > start and shown + len(whole) > budget:
            break  # an option is shown whole or not at all: a label without its explanation misleads
        block = whole[:budget]  # the first on the page, taller than the page: shown from its first row, cut
        rows += [[("reverse" if i == pick else dim if kind == "description" else fg, text)] for kind, text in block]
        shown, last = shown + len(block), i
        if shown >= budget:
            break
    if last < len(spec.options) - 1:
        rows.append([("", "…")])
    rows.append([("reverse" if pick == len(spec.options) else fg, f"0 · {TYPE_ROW}")])
    return menu_box("?", rows, hint, dim)


def answer_height(rows: Sequence[StyleAndTextTuples], first: int, *, cancelled: bool = False, height: int = ANSWER_ROWS) -> int:
    """The rows `answer_box` draws for these, frame included — what the prompt block reserves for it
    (`BottomPromptSession(popup_height=)`): a float cannot leave the block, and until 2026-12-11 a box
    taller than the block was cut to its five rows in every real terminal."""
    shown = answer_text(list(rows), first, "", cancelled=cancelled, height=height)
    return fragment_list_to_text(shown).count("\n") + 1


def answer_box(
    lines: Callable[[], Sequence[StyleAndTextTuples]],
    scroll: Callable[[], int],
    dim: str,
    cancelled: Callable[[], bool] = lambda: False,
    height: Callable[[], int] = lambda: ANSWER_ROWS,
    title: Callable[[], str] = lambda: "btw",
) -> AnyContainer:
    """A `/btw` answer as a box over the input block: the markdown rows in a `menu_box` frame, at
    most `height()` of them at a time (the REPL passes half the screen) — `scroll()` is the first row
    shown (`j`/`k` move it in the REPL), the box says `…` where rows are cut above or below, and
    `⏹` before `title()` — the question's kind (`/btw`, `/status`) — when Ctrl-C cut the answer. A
    read-only Window over a control with no cursor: the block behind it keeps its own text; the
    conversation never moves."""

    def text() -> StyleAndTextTuples:
        return answer_text(list(lines()), scroll(), dim, cancelled=cancelled(), height=height(), title=title())

    return Window(FormattedTextControl(text), dont_extend_height=True, always_hide_cursor=True)
