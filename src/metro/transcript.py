"""Ctrl-O: the full transcript of this session, scrollable, on the alternate screen.

The REPL's scrollback shows answers and tool lines only — thinking is a one-line pane, results
are previews. This view renders the live message list (`AgentLoop.messages`): every prompt as a
`>` line, the full thinking as a `✻` block, each call with its result, then the turn in
progress. Model text and thinking are markdown, rendered by rich exactly as the REPL renders
answers (colours and code theme included, in the theme's markdown rules; thinking keeps its `✻`
marker and an indent); prompts, calls and results are plain lines with a marker — a write tool's
result is its diff, whole, numbered and coloured like the REPL's. The theme's text colour and
ground sit under the whole screen (`viewer_style`'s base rule). Everything is built as
prompt_toolkit fragment lines once: the viewer's buffer holds their text and its lexer hands the
fragments back per line, so what is styled is exactly what is scrolled. `render_transcript` is
their plain text.

The keys are vim's normal mode (`_Pager`): `j k h l`, `gg` / `G`, `0 ^ $`, `w b e`, `{ }` across
the blank lines between blocks, all with a count (`5j`); the scrolling ones — `Ctrl-D/U`,
`Ctrl-F/B`, `Ctrl-E/Y`, `H M L`, `zt zz zb` — move the window and read the last render's line
heights, so a wrapped line counts for what it takes on screen. The wheel moves the window
`mouse.WHEEL_ROWS` a notch, and a notch down at the end closes — tmux's `copy-mode -e`: back at
the bottom is back at the prompt (the REPL opens this viewer on a notch up).
"""

from __future__ import annotations

import asyncio
import io
import re
import shutil
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any, Protocol

from prompt_toolkit import search
from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, has_arg, is_searching
from prompt_toolkit.formatted_text import (
    ANSI,
    StyleAndTextTuples,
    fragment_list_to_text,
    split_lines,
    to_formatted_text,
)
from prompt_toolkit.key_binding import DynamicKeyBindings, KeyBindings, merge_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, SearchBufferControl
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.styles import Style
from rich.console import Console

from metro.commands import injected_echo, shell_echo, telegram_echo
from metro.layout import KEY_FLUSH_TIMEOUT, KEY_PREFIX_TIMEOUT
from metro.mouse import WHEEL_ROWS, dispatch, wheel
from metro.text import diff_box, display_tool_name, highlight_diff, model_markdown, rich_theme, safe_text, split_hook_note
from metro.theme import Theme, default_theme, truecolor
from metro.types import (
    SUMMARY_OPEN,
    Message,
    Role,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    is_summary,
    preview_of,
)

MAX_RESULT_LINES = 12
QUIT = " q / Ctrl-O closes · / search "  # the footer's one row: the title, then this; the keys are not listed
USER, THINK, TOOL, RESULT, ERROR, NOTE, HOOK = "user", "thinking", "tool", "result", "error", "note", "hook"
WARN = "warn"  # a kept row the Printer coloured as a warning (⟳ retry, ⚠ hook, ⚡ auto-denied): yellow in Monokai
OK = "ok"  # a finished call's ● that succeeded — green, as a failed one is red (the user, 2026-12-05)
# an OSC sequence (BEL- or ST-terminated): rich's hyperlinks, dropped before prompt_toolkit's lexer
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# a write tool's diff (`diff_box`): the frame, the code block's ground, a `-` and a `+` row, and
# their markers on the same ground
DIFF_FRAME, DIFF_CTX, DIFF_REMOVE, DIFF_ADD = "diff.frame", "diff.ctx", "diff.remove", "diff.add"
DIFF_REMOVE_MARK, DIFF_ADD_MARK = "diff.remove-mark", "diff.add-mark"
_RICH_COLORS = {
    ColorDepth.DEPTH_24_BIT: "truecolor",
    ColorDepth.DEPTH_8_BIT: "256",
    ColorDepth.DEPTH_4_BIT: "standard",
}


def ui_color_depth() -> ColorDepth:
    """The depth prompt_toolkit's apps render at — the REPL's prompt and the viewer: 24-bit when the
    terminal was promised it (`theme.truecolor`), else prompt_toolkit's own 256, so a theme's hex
    comes out whole wherever metro draws, the Printer's SGR included."""
    return ColorDepth.DEPTH_24_BIT if truecolor() else ColorDepth.DEFAULT


def rich_color_system() -> str | None:
    """rich's name for the colour depth the viewer's app renders with (`ui_color_depth`)."""
    return _RICH_COLORS.get(ui_color_depth())


def _class(cls: str) -> str:
    return f"class:transcript.{cls}"


def viewer_style(theme: Theme) -> dict[str, str]:
    """The viewer's prompt_toolkit rules from the theme: the base rule ("" — the theme's text colour
    and ground under the whole screen, when it has either), the block classes (the markers — the
    blocks' own text carries rich's styles, in the theme's markdown rules) and the diff rows, whose
    ground carries the colour."""
    style = {
        f"transcript.{USER}": f"bold {theme.user}".rstrip(),
        f"transcript.{THINK}": theme.accent,
        f"transcript.{TOOL}": theme.tool or theme.accent,
        f"transcript.{RESULT}": "",
        f"transcript.{ERROR}": theme.error,
        f"transcript.{WARN}": theme.warn,
        f"transcript.{OK}": theme.ok,
        f"transcript.{NOTE}": theme.dim or "",
        f"transcript.{HOOK}": theme.dim or "",
        f"transcript.{DIFF_FRAME}": theme.diff_frame,
        f"transcript.{DIFF_CTX}": f"bg:{theme.diff_ctx_bg}",
        f"transcript.{DIFF_REMOVE}": f"bg:{theme.diff_remove_bg}",
        f"transcript.{DIFF_ADD}": f"bg:{theme.diff_add_bg}",
        f"transcript.{DIFF_REMOVE_MARK}": f"bold {theme.diff_remove} bg:{theme.diff_remove_bg}",
        f"transcript.{DIFF_ADD_MARK}": f"bold {theme.diff_add} bg:{theme.diff_add_bg}",
        "transcript.help": "reverse",
    }
    # `/` in the viewer (prompt_toolkit's `search` / `incsearch` classes): a match is the accent's
    # ground with the theme's ink on it; the one under the cursor, its colour instead, bold
    if theme.accent:
        painted = " ".join(filter(None, ("noinherit", theme.bg or theme.fg, f"bg:{theme.accent}")))
        on_cursor = painted.replace("noinherit", "noinherit bold reverse", 1)
        for name in ("search", "incsearch"):
            style[name] = painted
            style[f"{name}.current"] = on_cursor
    style["transcript.search"] = theme.dim or ""
    if theme.base_style:
        style[""] = theme.base_style
    return style


def _rstrip_plain(line: StyleAndTextTuples) -> StyleAndTextTuples:
    """Drop trailing plain spaces: rich pads code blocks to its width and the viewer wraps
    itself; padding that carries a background (other code themes) stays."""
    out = list(line)
    while out and not out[-1][0] and not out[-1][1].strip():
        out.pop()
    if out and not out[-1][0]:
        out[-1] = (out[-1][0], out[-1][1].rstrip())
    return out or [("", "")]


@lru_cache(maxsize=128)
def _markdown_lines(
    text: str,
    color: str | None,
    code_theme: str,
    width: int,
    questions: bool,
    theme: Theme,
    thinking: bool,
    tool_names: frozenset[str],
) -> tuple[StyleAndTextTuples, ...]:
    """rich's rendering of `text` as fragment lines, cached per block (the theme is part of the key,
    a frozen dataclass): a long session reopens its transcript instantly. rich wraps to the width
    itself — a list item is drawn by its line renderer, which under soft wrap cropped it at the
    width instead of letting the window wrap it (a bullet longer than the screen lost its tail,
    2026-12-01) — so the window's own wrapping only covers a resize, until the next refresh
    re-renders at the new width; no trailing blank line (blocks are stacked directly), the theme's
    markdown rules on rich's Console. `questions`: model text, whose questions to the user are
    bold; `thinking`: its plain text in the theme's dim, as the REPL's thinking pane is.
    rich's hyperlinks (OSC 8) are dropped first: prompt_toolkit's ANSI lexer does not know them and
    would print their text (`8;id=…;https://…`) around the link."""
    buf = io.StringIO()
    # three columns short of the width: rich pads code-block lines to the console width, a marked
    # block indents every row but its first by two, and the viewer's window wraps a line that
    # reaches its own edge (a styled pad is kept, see below)
    Console(file=buf, width=max(width - 3, 20), color_system=color, theme=rich_theme(theme, thinking=thinking)).print(
        model_markdown(text, code_theme=code_theme, questions=questions, tool_names=tool_names),
        markup=False,
        highlight=False,
    )
    # rich emits a fragment per token under its own SGR run — one per character in a highlighted
    # code block: 12k fragments, 0.8 MB for a 12k-char thought. Neighbours with one style are one
    # fragment (a tenth of them, a fifth of the memory), and the Window styles a row in fewer steps.
    lines = [_rstrip_plain(_merge(list(line))) for line in split_lines(to_formatted_text(ANSI(_OSC.sub("", buf.getvalue()))))]
    # trailing rows that are blank or only padding (a styled code block keeps its spaces) go
    while lines and not fragment_list_to_text(lines[-1]).strip():
        lines.pop()
    return tuple(tuple(line) for line in lines)


def _merge(line: StyleAndTextTuples) -> StyleAndTextTuples:
    merged: StyleAndTextTuples = []
    for frag in line:
        if merged and merged[-1][0] == frag[0]:
            merged[-1] = (frag[0], merged[-1][1] + frag[1], *frag[2:])
        else:
            merged.append(frag)
    return merged


def markdown_lines(
    text: str,
    *,
    color: str | None,
    code_theme: str = "ansi_dark",
    width: int | None = None,
    questions: bool = False,
    theme: Theme | None = None,
    thinking: bool = False,
    tool_names: frozenset[str] = frozenset(),
) -> list[StyleAndTextTuples]:
    """Markdown as fragment lines — headings, emphasis, code blocks and colours as rich renders
    them in the theme's markdown rules; `color=None` is structure without colour, `thinking` the
    block's text in the theme's dim; `tool_names`: the registry's, so a tool named in prose (`` `Bash` ``)
    wears `markdown.tool` (`text.model_markdown`)."""
    width = width or shutil.get_terminal_size().columns
    # the cached lines themselves, not copies: the window's and the viewer's per-message caches hold
    # these for a long session, and a fresh list per line per call doubled them (53 MB for one)
    return list(_markdown_lines(text, color, code_theme, width, questions, theme or default_theme(), thinking, tool_names))


def _marked(lines: Sequence[StyleAndTextTuples], marker: str, cls: str) -> list[StyleAndTextTuples]:
    """The first line gets the marker in its block's class; the others are indented under it
    (blank ones stay empty: no trailing spaces)."""
    if not lines:
        return []
    head = _class(cls)
    rest = [[(head, "  "), *line] if fragment_list_to_text(line) else line for line in lines[1:]]
    return [[(head, marker), *lines[0]], *rest]


def _plain(lines: Sequence[str], cls: str) -> list[StyleAndTextTuples]:
    # spaces for tabs: prompt_toolkit counts a tab as nothing and the terminal jumps it to its
    # stop, so every repaint of the row lands at the wrong column (Read's `N<TAB>line`)
    return [[(_class(cls), line.expandtabs(4))] for line in lines]


def _diff_block(
    r: ToolResultBlock, width: int | None = None, *, path: str = "", code_theme: str = "ansi_dark", call: str | None = None
) -> list[StyleAndTextTuples]:
    """A write tool's result whole (`ToolResultBlock.diff` — never cut at MAX_RESULT_LINES, the
    change is the point): the summary as the `⎿` line, then the box of `diff_box` like the
    REPL's, two cells in — every row painted to the width on its ground (a class per kind), the
    frame muted, nothing else dimmed. `call`: the calling tool's name, on a step of several calls.
    The code itself is tokenised in its file's language (`path`, Pygments' lexer for the suffix;
    `text.highlight_diff`), each token a fragment on the row's ground with the code theme's colour
    on top — as the code blocks read."""
    head = _class(RESULT)
    summary = r.summary or r.content.split("\n", 1)[0].expandtabs(4)  # a record from before the field existed
    out: list[StyleAndTextTuples] = [[(head, "⎿ "), (head, f"{call}: " if call else ""), (head, summary)]]
    # one column short of the width with its two-cell indent: the viewer's window wraps a row
    # that reaches its own edge, which put a blank row under every line of the box
    box = diff_box(r.diff, (width or shutil.get_terminal_size().columns) - 3)
    for kind, before, marker, after, pad in box:
        if kind == "border":
            out.append([(head, "  "), (_class(DIFF_FRAME), before)])
            continue
        ground = DIFF_REMOVE if kind == "-" else DIFF_ADD if kind == "+" else DIFF_CTX
        mark = DIFF_REMOVE_MARK if kind == "-" else DIFF_ADD_MARK if kind == "+" else ground
        frame = _class(DIFF_FRAME)  # the side cells are the outline too: the ground stays inside
        pieces = highlight_diff(after, path, code_theme=code_theme) if kind in " +-" and path else [("", after)]
        if len(pieces) == 1 and not pieces[0][0]:  # nothing to colour: the text and its pad are one fragment on the ground
            row = [
                (head, "  "),
                (frame, "│"),
                (_class(ground), " " + before),
                (_class(mark), marker),
                (_class(ground), after + " " * pad + " "),
                (frame, "│"),
            ]
        else:
            row = [
                (head, "  "),
                (frame, "│"),
                (_class(ground), " " + before),
                (_class(mark), marker),
                *((_class(ground) + (" " + style if style else ""), piece) for style, piece in pieces),
                (_class(ground), " " * pad + " "),
                (frame, "│"),
            ]
        out.append(row)
    return out


VIEWER_TAIL = 40  # messages whose viewer rows (thinking included) stay rendered: the end it opens at, a few screens past it


class ViewerCache:
    """The Ctrl-O viewer's rows, per message: `done` keeps (message, lines) by index — rendered in
    the background newest first (`warm`), only the last VIEWER_TAIL while the viewer is closed —
    and `lines()` joins them under the live turn, memoised on the key and the cache's size. The
    callbacks lend the message list (the loop's, read as it is), the Printer (the live text, the
    thinking, the themes) and the stopping flag. A cold open rendered every thinking block through
    rich at once — 1.3 s on a 777-message session, 54 MB for one session's rows: the first frame
    joins the warmed tail, the rest renders while the viewer is open (a dim row says how much is
    still coming), and the viewer's poll is a key compare."""

    def __init__(self, *, messages: Callable[[], list[Message]], printer: Callable[[], Any], stopping: Callable[[], bool]) -> None:
        self._messages, self._printer, self._stopping = messages, printer, stopping
        self.open = False  # the viewer is up: the warm-up may render past the tail until it closes
        self.done: dict[int, tuple[Message, list[StyleAndTextTuples]]] = {}
        self.memo: list[StyleAndTextTuples] = []
        self._key: tuple[Any, ...] | None = None
        self._generation = 0  # bumped when the identity pass drops a row: the key, without every id in it
        self._task: asyncio.Task[None] | None = None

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
        for i, (m, _) in list(have.items()):
            if i >= len(messages) or messages[i] is not m:
                del have[i]
                dropped = True
        if dropped:
            self._generation += 1
        # the generation sits before the count: the stored key is `(*key[:-1], len(have))` — the count
        # is the slot the fill rewrites, and it must stay the last one (2026-12-06: the other order
        # turned the count into the generation and the memo never matched again)
        key = (
            len(messages),
            len(printer.live_text),
            len(printer.uncommitted_thinking),
            printer.code_theme,
            id(printer.theme),
            self._generation,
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
                if entry is None:
                    entry = (messages[i], self.render(messages[i], outcomes, blocks))
                    if not any(isinstance(b, ToolUseBlock) and b.id not in outcomes for b in messages[i].content):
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
        """Render the messages the viewer will show (thinking through rich) in the background, one
        message per thread hop, newest first — the end it opens at; only the last VIEWER_TAIL while
        the viewer is closed, the rest while it is open. Both scroll modes: the viewer is the same."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._warm())

    async def _warm(self) -> None:
        color = rich_color_system()
        while not self._stopping():
            messages = self._messages()
            printer = self._printer()
            have = self.done
            limit = 0 if self.open else max(0, len(messages) - VIEWER_TAIL)
            index = next(
                (i for i in range(len(messages) - 1, limit - 1, -1) if i not in have or have[i][0] is not messages[i]),
                None,
            )
            if index is None:
                return
            m = messages[index]
            outcomes = tool_outcomes(messages)  # a finished call's ● green or red, from the whole list
            blocks = tool_results(messages)  # … and each one's result, drawn under it
            if any(isinstance(b, ToolUseBlock) and b.id not in outcomes for b in m.content):
                index -= 1  # a call of this message is not answered yet: not final, not cached — the one below it
                if index < limit:
                    return
                m = messages[index]
            lines = await asyncio.to_thread(
                render_transcript_lines,
                [m],
                color=color,
                code_theme=printer.code_theme,
                theme=printer.theme,
                thinking=True,
                outcomes=outcomes,
                blocks=blocks,
            )
            now = self._messages()
            if index < len(now) and now[index] is m and self.done.get(index, (None,))[0] is not m:
                self.done[index] = (m, lines)  # nobody rendered it meanwhile: take it
            await asyncio.sleep(0.005)  # rich holds the GIL: spread the warm-up so the UI keeps its frames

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
        """The way out: the background render is not needed anymore."""
        if self._task is not None:
            self._task.cancel()


def tool_paths(messages: Sequence[Message]) -> dict[str, str]:
    """A tool call's id → the file it edited: a diff's code is tokenised in its language. Over the
    whole list — the conversation window renders one message at a time, and a result rendered alone
    would never find its call (`render_transcript_lines(paths=…)`)."""
    out: dict[str, str] = {}
    for m in messages:
        if m.role is Role.ASSISTANT:
            for b in m.content:
                if isinstance(b, ToolUseBlock):
                    arg = b.input.get("path") or b.input.get("file_path")
                    if isinstance(arg, str):
                        out[b.id] = arg
    return out


def tool_outcomes(messages: Sequence[Message]) -> dict[str, bool]:
    """A tool call's id → its result's `is_error`: a finished call's ● is green or red. Over the whole
    list, as `tool_paths` — a result is in the message after its call (`render_transcript_lines(outcomes=…)`)."""
    return {b.tool_use_id: b.is_error for m in messages if m.role is Role.USER for b in m.content if isinstance(b, ToolResultBlock)}


def tool_results(messages: Sequence[Message]) -> dict[str, ToolResultBlock]:
    """A tool call's id → its result block: a result is drawn directly under its own call (the user,
    2026-12-05), so the call's rendering needs it — from the whole list, as `tool_paths` (a result is in
    the message after its call)."""
    return {b.tool_use_id: b for m in messages if m.role is Role.USER for b in m.content if isinstance(b, ToolResultBlock)}


def _result_rows(r: ToolResultBlock, *, paths: dict[str, str], code_theme: str = "ansi_dark") -> list[StyleAndTextTuples]:
    """A result's rows under its call: a write tool's diff whole in its box, else the summary and its
    lines (cut at MAX_RESULT_LINES); an error's under its `✗`."""
    if not r.is_error and r.diff:  # the tool said so; no sniffing of its output
        return _diff_block(r, path=paths.get(r.tool_use_id, ""), code_theme=code_theme)
    lines = r.content.strip("\n").split("\n") if r.content.strip() else ["(no output)"]
    cls = ERROR if r.is_error else RESULT
    out = _marked(_plain(lines[:MAX_RESULT_LINES], cls), "✗ " if r.is_error else "⎿ ", cls)
    if len(lines) > MAX_RESULT_LINES:
        out.append([(_class(cls), f"  … ({len(lines) - MAX_RESULT_LINES} more lines)")])
    return out


def render_transcript_lines(
    messages: Sequence[Message],
    *,
    live_thinking: str = "",
    live_text: str = "",
    color: str | None = None,
    code_theme: str = "ansi_dark",
    theme: Theme | None = None,
    thinking: bool = True,
    shell_output: bool = True,
    tool_names: frozenset[str] = frozenset(),
    paths: dict[str, str] | None = None,
    outcomes: dict[str, bool] | None = None,
    blocks: dict[str, ToolResultBlock] | None = None,
) -> list[StyleAndTextTuples]:
    """The transcript as fragment lines; `live_*` is the turn in progress, `color` rich's colour
    system for the markdown (None = structure without colour), `theme` the one its rules wear;
    `thinking=False` leaves the thought entries and the hooks' context rows out (the REPL's
    conversation window: its block has the live tail, Ctrl-O the rest — and the plumbing the model
    reads; the iTerm status hook answers every prompt, and its row stood under each one).
    A `! command`'s prompt is shown as what the user typed, `> ! command`, never the note's
    wording (`commands.shell_echo`); `shell_output=False` leaves its output out too — the
    conversation window has it as metro's own rows, where it ran (`Repl._convo_pins`). `paths`:
    `tool_paths(messages)` — the calls' files, when the list is a slice of a longer one.
    `outcomes`: `tool_outcomes(messages)` — each call's `is_error` by id, so a finished call's ● is
    green or red though the list is a slice (the window renders per message; a result is in the
    next one). A result is drawn directly under its own call — `tool_results(messages)`, the same
    way — and a result whose call is not in the list (a slice's) is drawn on its own."""
    md = markdown_lines
    out: list[StyleAndTextTuples] = []
    names = tool_names  # every block's rendering knows the registry: `Bash` in prose is a tool
    results = outcomes if outcomes is not None else tool_outcomes(messages)  # a slice's caller passes the whole list's
    paired = blocks is not None  # the caller passed the whole list's results: its calls were paired elsewhere
    blocks = blocks if blocks is not None else tool_results(messages)  # id → the result block, drawn under its own call
    # a result already drawn under its call is not drawn again from the results message: with the
    # caller's blocks, their keys are the paired ids; with the list's own, the calls in this list are
    call_ids = (
        set(blocks) if paired else {b.id for m in messages if m.role is Role.ASSISTANT for b in m.content if isinstance(b, ToolUseBlock)}
    )
    paths = dict(paths or {})
    paths.update(tool_paths(messages))  # a call in this list wins over a stale given one
    for m in messages:
        if m.role is Role.USER:
            for r in (b for b in m.content if isinstance(b, ToolResultBlock)):
                if r.tool_use_id in call_ids:
                    continue  # drawn under its own call, where the call was rendered
                out += _result_rows(r, paths=paths, code_theme=code_theme)
            if any(isinstance(b, ToolResultBlock) and b.tool_use_id not in call_ids for b in m.content):
                out.append([("", "")])  # an orphaned result's execution stands alone
            text = "\n".join(b.text for b in m.content if isinstance(b, TextBlock))
            if is_summary(m):  # a compaction's summary, as the printed REPL shows it: a dim note, then the text
                body = text.strip().removeprefix(SUMMARY_OPEN).removesuffix("</summary>").strip()
                out += _plain(["⚙ compacted — the summary the context carries:", *body.split("\n")], NOTE)
                out.append([("", "")])
            elif text.strip() and (run := shell_echo(text)) is not None:  # a `! command`'s run: the typed line, never the note's wording
                out.append([("", "")])
                out += _marked(_plain([f"! {run[0]}"], USER), "> ", USER)
                if shell_output and run[1].strip():
                    out += _marked(_plain(run[1].split("\n"), NOTE), "⎿ ", NOTE)  # as a tool's result, dim
                out.append([("", "")])
            elif (
                text.strip() and (typed := telegram_echo(text.strip())) is not None
            ):  # from the chat: the typed words only — the `↘ from telegram` row says where
                out.append([("", "")])
                out += _marked(_plain(typed.strip().split("\n"), USER), "> ", USER)  # never the mark: that is the API call's
                out.append([("", "")])
            elif text.strip() and (typed := injected_echo(text.strip())) is not None:  # injected mid-turn: the typed words only
                out.append([("", "")])
                out += _marked(_plain(typed.strip().split("\n"), USER), "> ", USER)  # never the note's wording: that is the API call's
                out.append([("", "")])
            elif text.strip():
                typed, hooks = split_hook_note(text)
                out += [
                    [("", "")],
                    *_marked(_plain(typed.strip().split("\n"), USER), "> ", USER),
                ]
                if thinking:  # each hook's context rides on the message: the viewer's dim row, as the thinking is
                    for note in hooks:
                        out += _marked(_plain([note], HOOK), "⚙ ", HOOK)
                out.append([("", "")])
            continue
        for b in m.content:
            if thinking and isinstance(b, ThinkingBlock) and b.thinking.strip():
                out += _marked(
                    md(b.thinking, color=color, code_theme=code_theme, theme=theme, thinking=True, tool_names=names), "✻ ", THINK
                )
                out.append([("", "")])  # the thought entry stands alone
            elif isinstance(b, TextBlock) and b.text.strip():
                out += md(b.text, color=color, code_theme=code_theme, questions=True, theme=theme, tool_names=names)
                if any(isinstance(x, ToolUseBlock) for x in m.content[m.content.index(b) + 1 :]):
                    out.append([("", "")])  # the answer stands apart from the call it leads into
            elif isinstance(b, ToolUseBlock):
                # the bullet carries the outcome — green when the call succeeded, red when it failed, the
                # tool colour while it runs — as the printed REPL recolours it in place (`Printer._recolor`);
                # the window draws a finished call finished (the user, 2026-12-05). The name stays `TOOL`.
                r = results.get(b.id)
                bullet_cls = TOOL if r is None else ERROR if r else OK
                head = _class(bullet_cls)
                out.append(
                    [
                        (head, "● "),
                        (f"{_class(TOOL)} bold", display_tool_name(b.name)),
                        ("", " (" + preview_of(b.name, b.input) + ")"),  # a space, then the arguments plain, as the printed call line
                    ]
                )
                # its result directly under it (the user, 2026-12-05: "the result should be rendered
                # directly below its tool"): the pairing is the position, no label needed — a diff's box
                # reads under its own Update, never under the Bash call that followed it
                res = blocks.get(b.id)
                if res is not None:
                    out += _result_rows(res, paths=paths, code_theme=code_theme)
                    out.append([("", "")])  # the pair stands alone; the next call starts clean
    if thinking and live_thinking.strip():
        out += _marked(md(live_thinking, color=color, code_theme=code_theme, theme=theme, thinking=True, tool_names=names), "✻ ", THINK)
    if live_text.strip():
        out += md(live_text, color=color, code_theme=code_theme, questions=True, theme=theme, tool_names=names)
    return _safe(out)


def _safe(lines: list[StyleAndTextTuples]) -> list[StyleAndTextTuples]:
    """Every fragment's text through `safe_text`: these rows are the terminal's now (the conversation
    window under `scroll = metro`, the viewer), and prompt_toolkit gives a control character no width
    and writes it raw — an ESC in a tool's output or an edited file would be executed. The printed
    path sanitises the same data in `Printer.handle`; the styles are class names, untouched."""
    return [[(style, safe_text(text), *rest) for style, text, *rest in line] for line in lines]


def _typed_prompt(text: str) -> list[StyleAndTextTuples]:
    """A typed prompt as the window's rows: `> ` on its first line, the rest indented under it, every
    row in the prompt's style — as `Printer.prompt` draws it under `terminal`, and as the message list
    does. One row per line: a newline inside a row is a control character to prompt_toolkit, drawn
    `^J` (the user, 2026-12-05: "^J is rendered raw instead of newline in repl" — a two-line prompt
    sent during a turn was echoed as one pending row)."""
    first, *rest = text.split("\n")
    return [[("class:transcript.user", row)] for row in [f"> {first}", *(f"  {line}" for line in rest)]]


def note_lines(notes: Sequence[tuple[str, ...]]) -> list[StyleAndTextTuples]:
    """The REPL's own rows under `scroll = metro` (`Printer.lines`: the banner, notes, a usage line,
    a `! command`'s output) as fragment lines after the transcript — a note dim, a `> ` row (a
    dispatched command: `/btw …`) in the prompt's style, the rest plain. A row's fourth element is its
    kind: `warn` or `error` — the colour the Printer gave it in print, kept for the window too (the user,
    2026-12-06: "Fix 4" — `⟳ retry`, `⚠ hook` and `✗` rows were plain here). A 3-tuple is an older row."""
    rows: list[StyleAndTextTuples] = []
    for row in notes:
        text, dim = row[0], row[1]
        kind = row[3] if len(row) > 3 else ""
        if kind in (WARN, ERROR):
            rows.append([(_class(kind), text)])
        elif dim:
            rows.append([(_class(NOTE), text)])
        elif text.startswith("> "):
            rows += _typed_prompt(text[2:])  # several rows when the typed command had a newline
        else:
            rows.append([("", text)])
    return _safe(rows)


def echo_lines(echoes: Sequence[str]) -> list[StyleAndTextTuples]:
    """Pending echoes under `scroll = metro` — a prompt that joined a running turn, a command the
    drain is dispatching — as `> ` rows in the prompt's style until the message itself is in the
    list (the printed REPL echoed them at once; the window renders the list, where they land later)."""
    return _safe([row for text in echoes for row in _typed_prompt(text)])


def render_transcript(
    messages: Sequence[Message],
    *,
    live_thinking: str = "",
    live_text: str = "",
    color: str | None = None,
    code_theme: str = "ansi_dark",
    theme: Theme | None = None,
    shell_output: bool = True,
    tool_names: frozenset[str] = frozenset(),
) -> str:
    """The transcript as plain text: what the fragment lines say, one line each."""
    lines = render_transcript_lines(
        messages,
        live_thinking=live_thinking,
        live_text=live_text,
        color=color,
        code_theme=code_theme,
        theme=theme,
        shell_output=shell_output,
        tool_names=tool_names,
    )
    return "\n".join(fragment_list_to_text(line) for line in lines)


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


class _View(Protocol):
    """What the pager needs of the last render: the window's height in screen rows, the rows a
    document line takes once wrapped, its first visible line and the scroll offset — the first
    line to show, which the next render clamps so the cursor's line stays whole and visible
    (prompt_toolkit never scrolls past the end either). `_WindowView` reads a `Window`; the tests
    hand in a fake."""

    @property
    def rows(self) -> int: ...

    def rows_of(self, lineno: int) -> int: ...

    @property
    def first(self) -> int: ...

    @property
    def scroll(self) -> int: ...

    @scroll.setter
    def scroll(self, lineno: int) -> None: ...


class _WindowView:
    def __init__(self, window: Window) -> None:
        self.window = window

    @property
    def rows(self) -> int:
        info = self.window.render_info
        return info.window_height if info else 0

    def rows_of(self, lineno: int) -> int:
        info = self.window.render_info
        return info.get_height_for_line(lineno) if info else 1

    @property
    def first(self) -> int:
        info = self.window.render_info
        return info.displayed_lines[0] if info and info.displayed_lines else 0

    @property
    def scroll(self) -> int:
        return self.window.vertical_scroll

    @scroll.setter
    def scroll(self, lineno: int) -> None:
        self.window.vertical_scroll = lineno


class _Pager:
    """Vim's normal-mode motions over the viewer's read-only buffer. Line motions are the
    buffer's; the scrolling ones move the window instead and the cursor keeps its line unless it
    would leave the window (vim's rule for Ctrl-D and friends), landing on the window's first or
    last line at the first non-blank. Everything is counted in screen rows through the last
    render's line heights, so a wrapped line is what it takes on screen. Every method takes the
    count the keys feed it (`event.arg`, 1 when none was typed)."""

    def __init__(self, buffer: Buffer, view: _View) -> None:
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
        if not self.view.rows:
            return
        top = self.view.first
        if where == "top":
            row = top + count - 1
        elif where == "bottom":
            row = max(top, self._last_fitting(top) - count + 1)
        else:
            row = self._middle(top)
        self.goto(row)

    @property
    def at_end(self) -> bool:
        """The window shows the document's last row: nothing to scroll down to. A document that
        fits is at its end from its first row; before a render (`rows` 0) nothing is."""
        return bool(self.view.rows) and self.view.first >= self._topmost()

    def scroll(self, rows: int) -> None:
        """`Ctrl-D/U/F/B/E/Y`: the window moves `rows` screen rows, down when positive; nothing
        moves when there is nothing to scroll (the document fits, or the end is reached). The
        cursor is placed before the offset is set: the next render clamps the offset to what keeps
        the cursor's line whole and visible, which would otherwise undo the scroll."""
        if not self.view.rows:
            return
        top = self.view.first
        new = min(self._skip(top, rows), self._topmost()) if rows > 0 else self._back(top, -rows)
        if new == top:
            return
        row = self.doc.cursor_position_row
        row = new if row < new else min(row, self._last_fitting(new))
        self.goto(row)
        self.view.scroll = new

    def scroll_cursor(self, where: str) -> None:
        """`zt` / `zz` / `zb`: the cursor line to the top, the middle or the bottom of the window;
        the cursor itself does not move. Near the ends the render clamps the offset, as vim does."""
        if not self.view.rows:
            return
        row = self.doc.cursor_position_row
        if where == "top":
            self.view.scroll = row
        elif where == "bottom":
            self.view.scroll = 0  # the render raises it until the line is whole and visible
        else:
            used, y = 0, row - 1
            while y > 0 and used + self.view.rows_of(y) < self.view.rows // 2:
                used += self.view.rows_of(y)
                y -= 1
            self.view.scroll = max(0, y)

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
        while y >= 0 and used < self.view.rows:
            used += self.view.rows_of(y)
            y -= 1
        return y + 1

    def _last_fitting(self, top: int) -> int:
        """The last line shown whole when `top` is the first: the cursor may land there without
        the render scrolling to make its line fit."""
        y, used = top, 0
        while y < self.doc.line_count and used + self.view.rows_of(y) <= self.view.rows:
            used += self.view.rows_of(y)
            y += 1
        return max(top, y - 1)

    def _middle(self, top: int) -> int:
        """The line under the window's middle row."""
        y, start = top, 0
        half = self.view.rows // 2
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
) -> None:
    """Full-screen, alternate buffer; closes on q / Esc / Ctrl-O / Ctrl-C. Opens at the end; the
    keys are vim's normal mode (no help row — the footer is the title and the quit hint), counts
    included: the digits build `event.arg`,
    and a `0` is the line start unless a count is under way. The markers and the diff rows take
    the theme's colours, its text colour and ground the whole screen (`viewer_style`'s base rule,
    on styled windows — prompt_toolkit writes no cell it was not asked for). Opens with
    the cursor after the last text, not after a code block's background padding.

    `/` is vim's search, on prompt_toolkit's incremental search over this buffer: the first match
    is previewed as the pattern is typed, Enter keeps it and paints every match, `n` / `N` walk them
    round the ends, Esc leaves the cursor where `/` was typed, `/` then Enter clears the paint. While
    a pattern is typed the viewer's own keys are off, so the `q` of `/query` is a letter. A match is
    one row of the buffer — plain text, never across rows (the user, 2026-12-06: "transcript should
    have / search capability(like in vim)").

    `refresh`: the lines as they are now, for a turn running behind the viewer — polled while
    the viewer is open, new rows appearing live; the view follows the end while the cursor is
    there and nothing was scrolled, and stays where the user moved it otherwise."""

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
    pager = _Pager(buffer, _WindowView(window))
    kb = KeyBindings()  # the motions: off while a pattern is typed

    def typed(event: Any) -> int | None:
        """The count that was typed, None when none — `gg` and `G` read the difference."""
        return event.arg if event.arg_present else None

    def half() -> int:
        """Ctrl-D/U without a count: half the window, vim's default 'scroll'."""
        return max(1, pager.view.rows // 2)

    def page() -> int:
        """Ctrl-F/B: a page with two rows of overlap, as vim scrolls."""
        return max(1, pager.view.rows - 2)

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
        if notch < 0 and pager.at_end:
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

    layout = Layout(
        HSplit(
            [
                window,
                # the pattern as it is typed: a row of its own while the search field has the focus
                ConditionalContainer(Window(search_control, height=1, style="class:transcript"), filter=is_searching),
                Window(
                    FormattedTextControl([(_class(USER), title), ("class:transcript.help", QUIT)]),
                    height=1,
                    style="class:transcript",
                ),
            ]
        )
    )
    app: Application[None] = Application(
        layout=layout,
        # the search keys always stand; the motions go while a pattern is typed, so a letter of it
        # is never a motion — the `q` of `/query` does not close the viewer
        key_bindings=merge_key_bindings([keys, DynamicKeyBindings(lambda: None if is_searching() else kb)]),
        full_screen=True,
        mouse_support=True,
        style=Style.from_dict(viewer_style(theme or default_theme())),
        color_depth=ui_color_depth(),
    )
    app.timeoutlen, app.ttimeoutlen = KEY_PREFIX_TIMEOUT, KEY_FLUSH_TIMEOUT  # `gg`, `zt`: Vim's timers

    if refresh is not None:

        async def follow() -> None:
            while True:
                await asyncio.sleep(0.4)
                new = list(refresh())
                if new == list(lexer.lines):
                    continue
                old = buffer.document.text
                following = buffer.cursor_position >= end_of(old) and not window.vertical_scroll
                lexer.lines = new
                text = "\n".join(fragment_list_to_text(line) for line in new)
                # the cursor follows the end unless the user moved it, and otherwise stays where
                # it was (the view with it); the buffer is read-only: bypassed for the swap
                buffer.set_document(
                    Document(text, cursor_position=end_of(text) if following else min(buffer.cursor_position, len(text))),
                    bypass_readonly=True,
                )
                app.invalidate()

        ticker = asyncio.create_task(follow())
    try:
        await app.run_async()
    finally:
        if refresh is not None:
            ticker.cancel()
