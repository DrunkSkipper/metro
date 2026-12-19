"""Terminal rendering of UIEvents with plain ANSI: the `Printer`.

Untrusted event text (model output, tool results) is sanitised on the way in (`text.safe_text`),
and every write ends in a newline: under `patch_stdout` a partial line is erased by the next
redraw.

The one rewrite of an already-printed row is `Printer._recolor`: a finished call's `●` turns
green (ok) or red (error) in place. It repaints from that row down with the same rows and ends
at the same cursor position, so prompt_toolkit's erase/CPR cycle around each write is unaffected.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields
from typing import Any, TextIO

from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console

from metro.recap import turn_recaps
from metro.status import compacted_row, human_tokens, retry_row
from metro.text import (
    ANSI,
    CONTROL,
    cwidth,
    diff_box,
    display_tool_name,
    model_markdown,
    paragraph_end,
    rich_theme,
    safe_text,
    split_hook_note,
    terminal_size,
    thinking_lines,
)
from metro.theme import ERROR, WARN, Theme, default_theme
from metro.tools import summary_of
from metro.transcript import CALL, CALL_ERROR
from metro.types import (
    SUMMARY_OPEN,
    CompactionFinished,
    CompactionStarted,
    HookNotice,
    LoopError,
    Message,
    ModeChanged,
    NoticeDelivered,
    PermissionDecided,
    PermissionRequest,
    Prices,
    ProgressUpdate,
    QuestionRequest,
    RetryScheduled,
    Role,
    StepUsage,
    StopReason,
    TextBlock,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    ToolResultBlock,
    ToolUseBlock,
    TurnFinished,
    TurnStarted,
    TurnStep,
    UIEvent,
    Usage,
    is_prompt,
    is_summary,
    preview_of,
)

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"  # an attribute, not a colour: the theme has no say in it


def always_choice(policy: Any, call: Any) -> str:
    """The `a` key's wording: `always rm… this session` for a bash command with a prefix to
    grant (`PermissionPolicy.always_hint`), `always this session` otherwise."""
    hint = policy.always_hint(call) if policy is not None else ""
    return f"[a]lways {hint}… this session" if hint else "[a]lways this session"


def make_terminal_ask(policy: Any = None, *, input_fn: Callable[..., str] = input) -> Any:
    """y / n / a(always, this session) on a terminal; deny without one (scripts never hang). `a` only
    where `PermissionRequest.always` says a grant would hold: a call that asks whatever the grants say
    offers none. `n <words>` denies with them (N9): the words ride the result, so the model reads why."""

    async def ask(req: PermissionRequest) -> bool:
        if not sys.stdin.isatty():
            return False  # the Printer explains; scripts must never hang on a prompt
        always = policy is not None and req.always
        choices = (
            f"  Allow? [y]es [n]o {always_choice(policy, req.call)}: " if always else "  Allow? [y]es [n]o — a no may say why (`n <why>`): "
        )
        try:
            answer = (await asyncio.to_thread(input_fn, choices)).strip()
        except EOFError:
            answer = ""
        word, _, why = answer.partition(" ")
        if word.lower() in ("a", "always") and always:
            policy.grant(req.call)
            return True
        if word.lower() in ("n", "no"):
            req.denied_why = why.strip()
            return False
        return word.lower() in ("y", "yes")

    return ask


def make_terminal_question(*, input_fn: Callable[..., str] = input) -> Any:
    """A one-shot's menu: what was asked is printed — the question and its numbered options, `●` on
    the default — then on a terminal a digit (or an option's name) picks and anything else typed is
    the answer itself, an empty line skips; without a terminal nobody could be asked ("") and the
    loop takes the default, saying so. The REPL's box, without the box; the rows are plain, as
    `make_terminal_ask`'s prompt is. Scripts never hang on a prompt."""

    async def question(req: QuestionRequest) -> str | None:
        for line in (req.spec.context or "").splitlines():
            print(f"    {safe_text(line)}")
        if req.spec.context:
            print()
        print(f"  ? {safe_text(req.spec.question)}")
        for n, option in enumerate(req.spec.options, 1):
            mark = "● " if option.label == req.spec.default else "  "
            print(f"  {mark}{n} · {safe_text(option.label)}" + (f" — {safe_text(option.description)}" if option.description else ""))
        if not sys.stdin.isatty():
            print("  [no menu here — the default is taken, else not answered]")
            return ""
        print("  [a digit or an option's name chooses it · anything typed is the answer · Enter skips]")
        labels = [o.label for o in req.spec.options]
        try:
            answer = (await asyncio.to_thread(input_fn, "  ? ")).strip()
        except EOFError:
            answer = ""
        if not answer:
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(labels):
            return labels[int(answer) - 1]
        return answer  # an option's name or any other text: itself, verbatim

    return question


tty_ask = make_terminal_ask()


@dataclass(slots=True)
class _Bullet:
    """A printed `● name preview` line that waits for its call's outcome. `row` counts terminal
    rows since the Printer was created; `size` is the terminal size the line was laid out at."""

    row: int
    name: str
    preview: str
    size: tuple[int, int]


class _Sink(io.TextIOBase):
    """Where a `silent` Printer's writes go: counted and dropped. An unbounded `StringIO` kept every
    result preview and width-padded diff box of the session for nothing."""

    def write(self, s: str) -> int:
        return len(s)

    def isatty(self) -> bool:
        return False


class Printer:
    """Consumes UIEvents and prints them; permission asks go through `ask`.

    Thinking (`thinking="collapsed"`, the default) is buffered and never written: the frontend
    shows `thinking_lines()` in a pane of its own (one tail line, or more on Ctrl-O) and the
    turn's text stays available in `thinking_all` until the turn ends — collapsing really
    collapses because nothing was printed. `"expanded"` prints complete paragraphs as markdown
    instead, rendered like the answer and marked `✻ ` (one-shot has no pane). Either way every
    write ends in a newline — under `patch_stdout` a partial line lands on the prompt's row and
    the next erase wipes that row.

    The theme's colours run through everything: its roles as SGR codes, its markdown rules where
    rich draws the model's text (`rich_theme`, in place of rich's ANSI defaults), and with
    `ground=True` (the real frontends) its text colour and ground under every row (`_ground`).

    `silent=True` is the REPL under `scroll = metro`: nothing reaches the terminal — the rows above
    the prompt block are a window that renders the message list (`Repl._conversation`) — so the
    state is kept as ever (`live_text`, the thinking, the bullets) and every write goes to a sink;
    what the message list does not hold (the banner, notes, a `! command`'s output, the usage line
    of a turn, a `btw` answer, hook notices) is kept in `lines` for that window instead (`_keep`).
    """

    def __init__(
        self,
        out: TextIO | None = None,
        *,
        color: bool | None = None,
        ask: Any = tty_ask,
        question: Any = None,
        context_limit: int = 1_000_000,
        show_thinking: bool = True,
        thinking: str = "collapsed",
        code_theme: str | None = None,
        theme: Theme | None = None,
        ground: bool = False,
        silent: bool = False,
        at: Callable[[], int] | None = None,
    ) -> None:
        self.out = out  # None = whatever sys.stdout is at call time (patch_stdout in the REPL)
        stream = out or sys.stdout
        self.color = (stream.isatty() if color is None else color) and not _no_color()
        self.ask = ask
        self.question = question  # the Question tool's menu (`Repl._ask_question`); None: the rows below, and ""
        self.silent = silent  # `scroll = metro`: the conversation window renders; writes go to a sink
        self._sink: TextIO = _Sink()
        # under `silent`: metro's own rows, (text, dim, at[, kind]), in order. `at` is where the conversation
        # window places a row: the message index it precedes, from `at()` when a turn is running (a
        # denial, a hook notice, a `! command`'s output — in the sequence, where it happened), -1
        # when nothing runs (a head or tail note, as before). Rows kept without `at` are all -1; a
        # compaction cuts the list under them and moves them with the messages (`refile`).
        self.at = at
        self.lines: list[tuple[str, bool, int]] = []  # (text, dim, at[, kind]) — `kind` last: the 3-unpacks hold
        self.context_limit = context_limit
        self.show_thinking = show_thinking
        self.thinking_expanded = thinking == "expanded"
        self.theme = theme or default_theme()  # the colours; `/theme` swaps it
        self.ground = ground  # the theme's text colour and ground under every row
        self._partial = 0  # columns the last write left on the current row (no newline): its padding waits
        self.code_theme = code_theme or self.theme.code_theme  # code blocks follow the theme
        self.tool_names: frozenset[str] = frozenset()  # the registry's, set by the runtime: a tool named in prose wears the tool colour
        self._started = 0.0
        self._at_line_start = True
        self._buffer: list[str] = []  # the current assistant message, rendered as markdown at the end
        self._think: list[str] = []  # the current thinking block, never written mid-line
        self._think_done: list[str] = []  # finished blocks of this turn, kept for the pane
        self._think_open: list[str] = []  # finished blocks the message list does not hold yet
        self.render_markdown = True
        # in-place recolour of a finished call's ● (`_recolor`): rows written so far, the ● line
        # of each running call, and every write since the oldest of them (None unless colour is on)
        self._rows = 0
        self._open_calls = 0  # calls of the step still running: the blank closes the step, not
        # each call — a blank after every sibling result reads as "done" while others still run
        self._bullets: dict[str, _Bullet] = {}
        self._since: list[tuple[int, str]] = []  # (row where the write started, text)
        self._held: list[tuple[str, bool]] | None = None  # the writes kept while another app owns the terminal: (text, grounded)

    # -- helpers ---------------------------------------------------------------------

    def _write(self, text: str) -> None:
        self._emit(text)
        if self.color:
            self._count(text)

    def _keep(self, text: str, *, dim: bool, kind: str = "") -> None:
        """A row outside the conversation proper — a note, a banner, a usage line, a hook notice —
        written as `_line` would, and under `silent` kept in `lines` for the conversation window
        instead (the message list does not hold it). Its SGR codes go; a multi-row text is one entry
        per row. `kind` (`warn`, `error`) is the colour the text carries, named by the caller: the codes
        are stripped here, and without it the window drew `⟳ retry`, `⚠ hook` and `✗` rows plain
        (the user, 2026-12-06)."""
        if self.silent:
            at = self.at() if self.at else -1
            self.lines.extend((ANSI.sub("", row).rstrip(), dim, at, kind) for row in text.split("\n") if row.strip())
            return
        self._line(text)

    def refile(self, cut: int, *, head: int) -> None:
        """The message list was cut under the kept rows — a compaction: its first `cut` messages are one
        summary now (`compact.py`: `[summary, *kept]`). A row filed among them (`at < cut`, past the
        `head` rows, which sit above the transcript whatever their index says) goes with the turn it
        annotated; the others move up by `cut - 1`, still before the same message. An index alone did
        not survive a cut: `> /compact` and `⚙ compacting context…`, filed at 58 of 58, stood after the
        newest message while the list was 27 long, and once it grew past 58, 31 messages later than
        where they happened (the user, 2026-12-07)."""
        if cut < 1:
            return

        def moved(n: int, row: tuple[Any, ...]) -> tuple[Any, ...]:
            at = row[2]
            if n < head or at < 0:
                return row
            return (*row[:2], at - cut + 1, *row[3:])

        self.lines = [moved(n, row) for n, row in enumerate(self.lines) if not (n >= head and 0 <= row[2] < cut)]

    def clear_screen(self) -> None:
        """A fresh page, nothing lost: the cursor to the bottom row and one newline per screen
        row scroll the page as it is into the scrollback (no blank padding, unlike a hard
        `\x1b[2J`, which drops it), then home. With a ground the scrolled-in rows take it at once
        (the theme's background is current, and terminals fill scrolled-in rows with it): the
        screen is the theme's before prompt_toolkit's first frame — the MCP servers and the
        SessionStart hooks are awaited in between. The row ledger restarts and no open ● is
        recoloured — its row went with the page. A terminal only: a pipe keeps its bytes. The
        REPL's start; behind the viewer (`suspend`) it waits like any write."""
        stream = self.out or sys.stdout
        if not stream.isatty():
            return
        try:  # the terminal itself, as prompt_toolkit's layout asks — not a stale $LINES
            lines = os.get_terminal_size(stream.fileno()).lines
        except (OSError, ValueError):  # no fd to ask (a test's stand-in): the size as shutil sees it
            lines = terminal_size()[1]
        lines = max(1, lines)
        base = self.theme.base_code if self.ground and self.color and self.theme.base_code else ""
        seq = f"\x1b[{lines};1H{base}" + "\n" * lines + (_RESET if base else "") + "\x1b[H"
        # replayed as written (`grounded=False`): a pad after the cursor's move would erase the bottom row
        if self._held is not None:
            self._held.append((seq, False))
        else:
            stream.write(seq)
            stream.flush()
        self.close_calls()
        self._rows = self._partial = 0
        self._at_line_start = True

    def _raw(self, seq: str) -> None:
        """A cursor move to the real stream, whatever `silent` says (the sink is `_emit`'s): a
        terminal only."""
        stream = self.out or sys.stdout
        if stream.isatty():
            stream.write(seq)
            stream.flush()

    def home(self) -> None:
        """The cursor to the top row before a prompt under `scroll = metro`: prompt_toolkit places its
        layout below the cursor it finds, and the cursor a finished prompt leaves sits inside the
        block — from there the layout is squeezed into the last rows and the conversation scrolls
        into the terminal's scrollback on every Enter (the blink)."""
        self._raw("\x1b[H")

    def hard_clear(self) -> None:
        """The screen emptied in place (`ESC [ 2 J`, home): nothing of it reaches the scrollback — a
        restart's successor under `scroll = metro`, whose window redraws the whole transcript anyway
        (the soft clear would push the predecessor's last frame into the scrollback as stale rows)."""
        self._raw("\x1b[2J\x1b[H")

    def to_scrollback(self, rows: Sequence[Any], style: Any) -> int:
        """The exit under `scroll = metro`: the conversation goes into the terminal's scrollback as
        the `terminal` mode's did — the window's own rows (fragment lines in the theme's style, the
        whole transcript, not the window's slice) rendered to ANSI through `style` on the real
        stream, after a hard clear (the window's last frame would otherwise stay as a duplicate of
        what is printed; the clear itself reaches no scrollback). Every row is padded to the width
        under the theme's ground (a base rule merged into the style, as the printed REPL's rows were).
        What the shell's prompt follows is the last row. Returns the rows written; 0 on a pipe
        (nothing to scroll there — the REPL was silent by design, and `metro --resume`/`sessions` are
        the record). The write is raw: the REPL's stdout is `patch_stdout`'s proxy, whose default
        turns every ESC into `?`."""
        stream = self.out or sys.stdout
        if not stream.isatty():
            return 0
        from prompt_toolkit.output import create_output
        from prompt_toolkit.renderer import print_formatted_text
        from prompt_toolkit.styles import Style, merge_styles

        self.hard_clear()
        output = create_output(stdout=stream)
        t = self.theme
        width = shutil.get_terminal_size().columns if not stream.isatty() else os.get_terminal_size(stream.fileno()).columns
        rules = {"": f"{t.fg} {t.bg}"} if self.ground and self.color and t.fg and t.bg else {}
        merged = merge_styles([style, Style.from_dict(rules)])

        def padded(line: Any) -> Any:
            # under the ground a blank row must reach the width too, or the terminal's own background
            # shows through (the base rule paints the pad; no SGR rides in the fragments). What
            # `print_formatted_text` takes is one flat list of (style, text) pairs: a row is not a unit
            pad = " " * max(width - cwidth(fragment_list_to_text(line)), 0) if rules else ""
            return [*line, ("", pad), ("", "\n")] if (line or rules) else [("", "\n")]

        with patch_stdout(raw=True):
            from metro.transcript import ui_color_depth

            print_formatted_text(  # the app's depth: a theme's hex comes out whole, as the window's did
                output,
                [part for line in rows for part in padded(line)],
                style=merged,
                color_depth=ui_color_depth(),
            )
        stream.flush()
        return sum(1 for line in rows)

    def announce(self, text: str) -> None:
        """A dim line on the real stream, whatever `silent` says — between prompts, when the window
        cannot show it in time: the exit's `resume:` line."""
        stream = self.out or sys.stdout
        if stream.isatty():
            stream.write(self._c(self.theme.dim_code, text) + "\n")
            stream.flush()

    def suspend(self) -> None:
        """Keep every write for later, in order: the transcript viewer owns the terminal (its app
        on the alternate screen), and a row written now would land on it. The row ledger still
        counts (`_count`), and the replay on `resume` moves the cursor just as the writes would
        have — a ● recolour in the held stream lands where it would have."""
        self._held = []

    def resume(self) -> None:
        held, self._held = self._held, None
        for text, grounded in held or []:
            self._emit(text, grounded=grounded)

    def _emit(self, text: str, *, grounded: bool = True) -> None:
        """The one sink. `grounded=False` is for a write that must go out as written (`clear_screen`)."""
        if self._held is not None:
            self._held.append((text, grounded))
            return
        stream = self._sink if self.silent else (self.out or sys.stdout)
        if grounded and self.ground and self.color and self.theme.base_code:
            text = self._ground(text)
        stream.write(text)
        stream.flush()

    def _ground(self, text: str) -> str:
        """The theme's text colour and ground under every row: `base` opens the row and is
        re-applied after every reset inside it — a coloured fragment's `␛[0m` would drop the ground
        for the plain text after it — the row is padded to the terminal width and closed with a
        reset, as the prompt bar is. A write's last row without a newline gets its base but no
        padding: the next write continues it (`_partial` is the columns it left)."""
        base = self.theme.base_code
        width = terminal_size()[0]
        *rows, last = text.split("\n")
        out = []
        carried = self._partial
        for row in rows:
            row = row.replace(_RESET, _RESET + base)
            # control characters go before the count: `wcswidth` is -1 for a row holding one
            # (`_recolor` opens its write with `␛[NA␍`), which `cwidth` clamps to 0 — the row
            # would take the full width in padding and wrap under the cursor ledger (`_count`)
            visible = cwidth(CONTROL.sub("", ANSI.sub("", row)))
            # a row past the width wraps, and its last screen row would end without the ground:
            # padded to that row's edge (a row exactly at the edge takes nothing); a row that shows
            # nothing is a blank row — the whole width of it (a bare `% width` left it unpainted)
            used = carried + visible
            out.append(base + row + " " * (width if not used else (width - used) % width) + _RESET)
            carried = 0
        self._partial = cwidth(CONTROL.sub("", ANSI.sub("", last))) if last else 0
        return "\n".join([*out, base + last.replace(_RESET, _RESET + base) if last else last])

    def _count(self, text: str) -> None:
        """Rows the write consumed: one per line, plus terminal wraps at the current width."""
        cols = max(1, shutil.get_terminal_size().columns)
        parts = text.split("\n")
        if text.endswith("\n"):
            parts.pop()
        rows = sum(max(1, -(-cwidth(ANSI.sub("", p)) // cols)) for p in parts)
        start = self._rows
        self._rows = start + rows
        if self._bullets:  # only what follows a pending ● may have to be reprinted
            self._since.append((start, text))

    @property
    def buffered_chars(self) -> int:
        return sum(len(part) for part in self._buffer)

    @property
    def live_text(self) -> str:
        """The answer streaming so far (rendered as markdown when the message completes)."""
        return "".join(self._buffer)

    def _flush_text(self) -> None:
        """Render the buffered assistant message as markdown (code blocks, lists, emphasis)."""
        text = "".join(self._buffer)
        self._buffer.clear()
        self.block(text)

    def block(self, text: str) -> None:
        """A finished assistant message as markdown — the live buffer's path, for text that did
        not stream through it (a compaction's summary, a block the window renders again). Under
        `silent` the conversation window renders the message from the list: nothing to do."""
        if self.silent or not text.strip():
            return
        self._newline()
        if self.render_markdown:
            self._render_markdown(text.strip(), questions=True)
        else:
            self._write(text.rstrip("\n") + "\n")
        self._at_line_start = True

    @property
    def calls_in_flight(self) -> bool:
        """A ● is waiting for its result (a tool still running in the turn)."""
        return bool(self._bullets)

    def close_calls(self) -> None:
        """A turn that ended without its `TurnFinished` (a fault in the frontend, not in the
        loop): no ● will be recoloured, so none stays open and `_since` stops growing."""
        self._bullets.clear()
        self._since.clear()
        self._open_calls = 0

    def _usage_line(self, ev: TurnFinished, seconds: float | None = None) -> str:
        """`seconds` is the turn's (`_started`) unless the caller times its own request."""
        u = ev.usage
        parts = [
            f"in {human_tokens(u.total_input)}",
            f"out {human_tokens(u.output_tokens)}",
            f"ctx {human_tokens(ev.context_used)}/{human_tokens(self.context_limit)}",
        ]
        if u.cache_read_input_tokens:
            parts.append(f"cache {human_tokens(u.cache_read_input_tokens)}")
        parts.append(f"{ev.api_turns} api turn{'s' if ev.api_turns != 1 else ''}")
        elapsed = time.monotonic() - self._started if seconds is None else seconds
        parts.append(f"{elapsed:.1f}s")
        if ev.cost_usd:
            parts.append(f"${ev.cost_usd:.4f}")
        return "  · ".join(parts) + ("  [cancelled]" if ev.cancelled else "")

    def _render_markdown(self, text: str, *, questions: bool = False) -> None:
        """Markdown through rich, then out through `_write` as one counted write: `_rows` and
        `_since` stay exact, so a ● recoloured later reprints a block that landed while it was
        open instead of erasing it, and a side answer needs no quiet moment to print in. Rich
        renders into a buffer with the terminal's own colour system and width — a probe Console
        on the stream reads both (a buffer on its own would detect neither) — in the theme's
        markdown rules (`rich_theme`), wrapping to that width itself: rich draws a list item
        through its line renderer, which under soft wrap cropped it at the width instead of
        letting the terminal wrap it (a bullet longer than the screen lost its tail, 2026-12-01),
        so no row relies on the terminal's wrapping and a wrapped item gets its hanging indent.
        `questions`: an answer, whose questions to the user are set bold (`model_markdown`); the
        thinking is not."""
        probe = Console(file=self._sink if self.silent else (self.out or sys.stdout), color_system="auto" if self.color else None)
        buf = io.StringIO()
        Console(
            file=buf,
            width=probe.width,
            color_system=probe.color_system,
            legacy_windows=False,
            theme=rich_theme(self.theme),
        ).print(
            model_markdown(text, code_theme=self.code_theme, questions=questions, tool_names=self.tool_names),
            markup=False,
            highlight=False,
        )
        # rich left-justifies, padding every wrapped line to its width: plain trailing spaces are
        # nothing on the theme's ground and clutter a pipe, so they go; a code block's pad sits
        # inside its background's SGR and stays
        self._write("\n".join(line.rstrip(" ") for line in buf.getvalue().split("\n")))

    # -- thinking ----------------------------------------------------------------------

    @property
    def thinking_text(self) -> str:
        return "".join(self._think)

    @property
    def thinking_all(self) -> str:
        """Everything thought in this turn: finished blocks plus the one streaming."""
        return "".join(self._think_done) + self.thinking_text

    @property
    def uncommitted_thinking(self) -> str:
        """What the transcript viewer adds live: finished blocks the loop has not appended as a
        message yet (until the next `TurnStep`) plus the block streaming now."""
        return "".join(self._think_open) + self.thinking_text

    def thinking_lines(self, width: int, max_rows: int) -> list[str]:
        """The pane's rows: the last `max_rows` lines of this turn's thinking, at most `width`
        columns (wide characters count twice, so no row ever wraps)."""
        return thinking_lines(self.thinking_all, width, max_rows)

    def _flush_thinking(self, *, final: bool = False) -> None:
        """Expanded: complete paragraphs leave the buffer as `✻ ` markdown (`_render_markdown`).
        Collapsed: a finished block moves to `thinking_all` for the frontend's pane (nothing is
        ever written)."""
        text = self.thinking_text
        if not final:
            cut = paragraph_end(text)
            if cut < 0:
                return
            text, rest = text[:cut], text[cut:]
            self._think = [rest]
        else:
            self._think = []
        if not text.strip():
            return
        if self.thinking_expanded:
            self._newline()
            self._write(self._c(self.theme.accent_code, "✻ "))  # the thinking marker, as in the transcript viewer
            self._render_markdown(text.strip())
            self._line("")  # the thought entry stands alone too
        elif final:
            self._think_done.append(text)
            self._think_open.append(text)

    def _c(self, code: str, text: str) -> str:
        return self.colorize(code, text)

    def colorize(self, code: str, text: str) -> str:
        return f"{code}{text}{_RESET}" if self.color else text

    def note(self, text: str) -> None:
        """A dim line outside any turn: metro's own notes (startup, a queued input, a cancellation)."""
        self._keep(self._c(self.theme.dim_code, text), dim=True)

    def _newline(self) -> None:
        if not self._at_line_start:
            self._write("\n")
        self._at_line_start = True

    def _line(self, text: str) -> None:
        self._newline()
        self._write(text + "\n")
        self._at_line_start = True

    def message(self, text: str) -> None:
        """Plain line outside any turn (slash-command output, banners)."""
        self._keep(text, dim=False)

    def prompt(self, text: str) -> None:
        """A dispatched prompt as a bold `> ` transcript line on the theme's prompt ground: the
        bar marks the running prompt, a multi-line one continues indented with every row on it.
        Padded to the terminal width only with colour — without it the blanks would trail. The
        text is the user's buffer: control characters and tabs go (`safe_text`)."""
        first, *rest = safe_text(text).split("\n")
        code = self.theme.prompt_code
        width = terminal_size()[0] if self.color and self.theme.prompt_bg else 0
        for line in [f"> {first}", *(f"  {r}" for r in rest)]:
            pad = " " * max(width - cwidth(line), 0)
            self._line(self._c(code, line + pad))

    def prompt_row(self, text: str) -> None:
        """A dispatched command that never becomes a message (`/btw …`, `/effort low`), under `silent`:
        a kept `> ` row — the window renders it in the prompt's style (`transcript.note_lines`),
        filed where it ran. Under `terminal` this is `prompt`."""
        if self.silent:
            first, *rest = safe_text(text).split("\n")
            self._keep("\n".join([f"> {first}", *(f"  {r}" for r in rest)]), dim=False)
        else:
            self.prompt(text)

    def shell_result(self, content: str, *, is_error: bool, duration_ms: float, truncated: bool) -> None:
        """A direct command's output (`! command` in the REPL): a finished call's result rows, but
        whole — every line of the run (`shell_body`: no timing line), not a preview. The tool's
        notes stay (`[exit N]`, `[timeout …]`, `[N bytes of output not captured]`); a `\\r`-redrawn
        progress line shows its last frame, as the terminal would have; the blank closes the block
        as after a call."""
        lines = [safe_text(line.rsplit("\r", 1)[-1]) for line in content.split("\n")]
        while lines and not lines[0].strip():  # no output but the notes: the notes open the block
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        if self.silent:  # a direct command is not a tool call: the message list does not hold its output
            rows = [f"  {'✗' if is_error else '⎿'} {lines[0]}", *(f"    {ln}" for ln in lines[1:])] if lines else ["  ⎿ (no output)"]
            self._keep("\n".join(rows), dim=is_error)
            self._keep(f"    {duration_ms / 1000:.1f}s", dim=True)
            return
        self._result_rows(lines or ["(no output)"], is_error, truncated)
        self._duration_row(duration_ms)
        self._line("")

    def _result_rows(self, lines: list[str], is_error: bool, truncated: bool) -> None:
        """A result's rows: `⎿` (a red `✗` for an error) on the first, the rest at the time's
        column, the truncation note on the last — a call's preview or a direct command's whole
        output."""
        lines = list(lines)
        # a result a few shades darker than the model's text (the user, 2026-12-18); an error's stays the plain
        # text under its red mark. Each line carries its own code, so the dim note after the last never nests
        code = "" if is_error else self.theme.result_code

        def paint(text: str) -> str:  # no code: the text as before — `_c("", …)` would still reset
            return self._c(code, text) if code else text

        mark = self._c(self.theme.error_code, "✗") if is_error else paint("⎿")

        def paint(text: str) -> str:  # an error's row: as before, no code at all — `_c("", …)` would still reset
            return self._c(code, text) if code else text

        first = (
            f"  {mark} {paint(lines[0])}" if lines[0] else f"  {mark}"
        )  # an empty preview: the mark alone, a blank row after it as before
        rows = [first, *(paint(f"    {ln}") if ln else "" for ln in lines[1:])]
        if truncated:
            rows[-1] += self._c(self.theme.dim_code, " · truncated")
        for row in rows:
            self._line(row)

    def _duration_row(self, duration_ms: float) -> None:
        self._line(self._c(self.theme.dim_code, f"    {duration_ms / 1000:.1f}s"))  # its own line, under

    # -- a transcript into the scrollback ---------------------------------------------------

    def turn_usage_lines(self, messages: Sequence[Message], prices: Prices | None = None) -> dict[int, str]:
        """The usage line that closes each turn — the turn's steps summed, as `TurnFinished` sums them,
        its seconds the timestamps', its cost from `prices` — by the index of the turn's last assistant
        message. What `replay` prints under each turn, and the conversation window under `scroll =
        metro` renders there (a loaded transcript has no `TurnFinished` to keep)."""
        started, turns, last, total = 0.0, 0, None, Usage()
        out: dict[int, str] = {}

        def close_turn() -> None:
            if last_i is not None and last is not None and last.usage is not None:
                cost = total.cost_usd(prices) if prices else 0.0
                # a cancelled turn's kept text (`_keep_cut_text`) carries `interrupted`: the line says so
                ev = TurnFinished(
                    last.stop_reason or StopReason.UNKNOWN,
                    total,
                    cost,
                    turns,
                    last.stop_reason is StopReason.INTERRUPTED,
                    last.usage.next_context,
                )
                # a turn that ended on a tool step (cancelled, `max_tokens`, a fault): its results are the
                # message after the last assistant one, and the window draws a step as its calls then its
                # results — the line goes under THEM, or it lands between the `●`s and the `⎿`s of the
                # step it closes (the user: "diff is not in correct place", 2026-12-05)
                after = last_i + 1
                key = last_i
                if after < len(messages) and messages[after].role is Role.USER and messages[after].tool_results():
                    key = after
                out[key] = self._usage_line(ev, max(0.0, last.ts - started))

        last_i = None
        for i, m in enumerate(messages):
            if m.role is Role.USER:
                if is_prompt(m):  # a prompt of the user's own: the turn before closes here
                    close_turn()
                    started, turns, last, last_i, total = m.ts, 0, None, None, Usage()
                continue
            turns += 1
            last, last_i = m, i
            total = total + (m.usage or Usage())
        close_turn()
        return out

    def replay(self, messages: Sequence[Message], *, prices: Prices | None = None, check: str | None = None) -> None:
        """A transcript loaded into a fresh screen (`metro --resume`, `/resume <id>`) drawn into the
        scrollback the way the live REPL drew it, so the terminal can scroll it: each prompt its `> `
        line, each assistant message its text as markdown and its calls as finished `●` lines
        (coloured at once — nothing to recolour, the rows may be many screens up by the end), the
        results under the calls as the `⎿` previews with their diffs and durations, the usage line
        closing each turn — its seconds the timestamps', its cost from `prices` — and the recap under it
        (`check`: a turn whose last edit went unchecked ends with its warning). Thinking is not
        printed: the REPL never prints it, Ctrl-O has it; nor is a hook's context under a prompt —
        the typed words alone, as the live REPL echoed them. A compaction's summary is a `⚙` note and
        its text, as the model reads it."""
        results = {r.tool_use_id: r for m in messages for r in m.tool_results()}
        usage = self.turn_usage_lines(messages, prices)  # each turn's line, by the index of its last message
        recaps = turn_recaps(messages, check=check)  # …and its ledger, the same key
        pending: list[str] = []  # a closed turn's rows: under the next prompt of the user's own

        def close_turn() -> None:
            nonlocal pending
            for row in pending:
                self._line(self._c(self.theme.dim_code, row))
            pending = []

        for i, m in enumerate(messages):
            if m.role is Role.USER:
                for r in m.tool_results():
                    self._result(r)
                if m.tool_results():
                    self._line("")  # the execution stands alone
                if is_summary(m):
                    self._line(self._c(self.theme.dim_code, "⚙ compacted — the summary the context carries:"))
                    self.block(safe_text(m.text.strip().removeprefix(SUMMARY_OPEN).removesuffix("</summary>"), tabs=False))
                elif is_prompt(m):  # a prompt of the user's own: the turn before closes here
                    close_turn()
                    self.prompt(split_hook_note(m.text)[0])
                elif m.text.strip():  # a prompt injected into the running turn rides on its results message
                    self.prompt(split_hook_note(m.text)[0])
                continue
            if i in usage:
                pending = [usage[i], *(f"  ↳ {line}" for line in recaps.get(i, []))]
            for b in m.content:
                if isinstance(b, TextBlock) and b.text.strip():
                    self.block(safe_text(b.text, tabs=False))
                elif isinstance(b, ToolUseBlock):
                    r = results.get(b.id)
                    bullet = _BOLD if r is None else self.theme.error_code if r.is_error else self.theme.ok_code
                    self._line(self._call_line(safe_text(b.name), safe_text(preview_of(b.name, b.input)), bullet))
        close_turn()

    def _result(self, r: ToolResultBlock) -> None:
        """A call's result rows as `ToolCallFinished` draws them, from the block alone."""
        self._result_rows(safe_text(r.summary or summary_of(r.content)).split("\n"), r.is_error, r.truncated)
        self._diff_block(safe_text(r.diff))
        if r.duration_ms is not None:
            self._duration_row(r.duration_ms)

    def side_call(self, ev: ToolCallFinished, args: str) -> None:
        """A finished call of a loop whose messages are not the session's (`/init`'s reader, 2026-12-10):
        `● name (args)` in its outcome's colour, the result's rows under it, the duration — a turn's rows,
        kept. Under the window (`silent`) they are kept lines filed where they happen, as a `!` command's
        output is: the transcript is drawn from the session's messages, and these are not in them (until
        2026-12-10 the call's `●` printed through `handle` and its result never came). `args` is the call's
        own preview (`ToolCallStarted.preview`): the finished event carries the result's. Until 2026-12-11
        a coloured terminal read `●● Read (1  <the file's first line>` — the bullet coloured twice, the
        result passed for the arguments (the user, in pt-ngfw) — and no test saw it: colour off drops the
        stray bullet, and a substring match finds one ● in two."""
        code = self.theme.ok_code if not ev.is_error else self.theme.error_code
        lines = [safe_text(ln) for ln in ev.preview.split("\n")]
        self._keep(self._call_line(ev.name, safe_text(args), code), dim=False, kind=CALL_ERROR if ev.is_error else CALL)
        mark = "✗" if ev.is_error else "⎿"
        self._keep(f"  {mark} {lines[0]}" + (" · truncated" if ev.truncated else ""), dim=False, kind=ERROR if ev.is_error else "")
        for ln in lines[1:]:
            self._keep(f"    {ln}", dim=False)
        self._keep(f"    {ev.duration_ms / 1000:.1f}s", dim=True)
        self._keep("", dim=True)  # the pair stands alone: a printed blank row (the window keeps no empty row)

    # -- finished calls: the ● in place ------------------------------------------------

    def _call_line(self, name: str, preview: str, bullet: str) -> str:
        """`● Bash (echo ok)`: the name in the tool colour, a space, the arguments plain in parentheses —
        as the viewer's rows. An MCP tool shows its display name (`display_tool_name`)."""
        tool = self.theme.tool_code  # not dim: a call
        return f"{self._c(bullet, '●')} {self._c(tool, display_tool_name(name))} ({preview})"

    def _diff_block(self, diff: str) -> None:
        """A write tool's diff under the `⎿` line: the box of `diff_box`, two cells in. The frame
        is dim; every other row is one counted line (`_recolor`) painted to the box's width on
        its ground — `-` dark red, `+` dark green, context and the gap on the code block's — the
        marker bold in its colour, the text itself never dimmed."""
        box = diff_box(diff, terminal_size()[0] - 2)
        for kind, before, marker, after, pad in box:
            if kind == "border":
                self._line("  " + self._c(self.theme.dim_code, before))
                continue
            bg = (
                self.theme.diff_remove_bg_code
                if kind == "-"
                else self.theme.diff_add_bg_code
                if kind == "+"
                else self.theme.diff_ctx_bg_code
            )
            mark = self.theme.diff_remove_mark_code if kind == "-" else self.theme.diff_add_mark_code if kind == "+" else bg
            tail = after + " " * pad
            frame = self.theme.dim_code  # the side cells are the outline too: the ground stays inside
            row = (
                self._c(frame, "│") + self._c(bg, " " + before) + self._c(mark, marker) + self._c(bg, tail + " ") + self._c(frame, "│")
                if self.color
                else "│ " + before + marker + tail + " │"
            )
            self._line("  " + row)

    def _recolor(self, call_id: str, is_error: bool) -> None:
        """Turn a finished call's ● green (ok) or red (error) where it was printed.

        The line sits `up` rows above the cursor (sibling calls of a parallel step may follow it);
        everything from there down is erased (`ED 0`) and reprinted with the same rows in the same
        write, so the cursor ends where a plain line write would leave it and the layout that
        prompt_toolkit redraws below is untouched. Only when the row count is certain: same terminal
        size as when the line was printed (a resize re-wraps it) and fewer rows above than the
        screen has."""
        b = self._bullets.pop(call_id, None)
        if b is None:
            return
        size = shutil.get_terminal_size()
        up = self._rows - b.row
        if (size.columns, size.lines) == b.size and up < size.lines:
            line = self._call_line(b.name, b.preview, self.theme.error_code if is_error else self.theme.ok_code) + "\n"
            rest = "".join(t for r, t in self._since if r > b.row)
            self._emit(f"\x1b[{up}A\r\x1b[J" + line + rest)
            # an earlier ● rewritten later reprints everything after it: keep the coloured text
            self._since = [(r, line if r == b.row else t) for r, t in self._since]
        if not self._bullets:
            self._since.clear()

    # -- events ----------------------------------------------------------------------

    async def handle(self, ev: UIEvent) -> None:
        # model output and tool results are untrusted text: nothing in them may drive the terminal
        rows = not isinstance(ev, (TextDelta, ThinkingDelta))  # the deltas are rich's, tabs included
        for f in fields(ev):
            v = getattr(ev, f.name)
            if type(v) is str:  # not StopReason & co., which subclass str
                setattr(ev, f.name, safe_text(v, tabs=rows))
        if isinstance(
            ev, (StepUsage, ProgressUpdate, ModeChanged)
        ):  # the status models' (the REPL's row, Telegram's text); nothing to draw here
            return
        if isinstance(ev, ThinkingDelta):
            if self.show_thinking:
                self._think.append(ev.text)
                if self.thinking_expanded:
                    self._flush_thinking()
            return
        self._flush_thinking(final=True)  # anything else ends the thinking block
        if isinstance(ev, TurnStarted):
            self._started = time.monotonic()
            self._think_done.clear()  # the pane shows this turn's thinking only
            self._think_open.clear()
            self._bullets.clear()  # a cancelled turn leaves ●s without an outcome
            self._since.clear()
            self._open_calls = 0
        elif isinstance(ev, TurnStep):
            self._think_open.clear()  # the response before it is in the message list now
        elif isinstance(ev, TextDelta):
            self._buffer.append(ev.text)
        elif isinstance(ev, ToolCallStarted):
            self._flush_text()
            # a call runs only after its message — thinking included — is in the list: until the
            # next TurnStep the block would otherwise ride in `uncommitted_thinking` as well
            self._think_open.clear()
            if self.color:
                self._bullets[ev.id] = _Bullet(self._rows, ev.name, ev.preview, terminal_size())
            self._open_calls += 1
            self._line(self._call_line(ev.name, ev.preview, _BOLD))
        elif isinstance(ev, PermissionRequest):
            self._flush_text()
            name = safe_text(display_tool_name(ev.call.name))  # the ToolCall is shared with the loop; never mutate it
            self._line(f"  {self._c(self.theme.warn_code, '⚠')} {self._c(_BOLD, name)}: {ev.preview}")
            if ev.reason:  # the classifier's own "ask": why the user is asked, dim under the call
                self._line(self._c(self.theme.dim_code, f"  auto-check: {safe_text(ev.reason)}"))
            if not sys.stdin.isatty():
                self._line(self._c(self.theme.dim_code, "  [no terminal to ask — denied]"))
            allowed = await self.ask(ev)
            if not ev.future.done():
                ev.future.set_result(allowed)
        elif isinstance(ev, PermissionDecided):
            if ev.source == "auto" and not ev.allowed:  # an auto-allow is noise; a denial is news
                self._keep(self._c(self.theme.warn_code, f"  ⚡ auto-denied: {ev.reason}"), dim=False, kind=WARN)
            elif not ev.allowed:
                self._keep(self._c(self.theme.dim_code, f"  [denied] {ev.reason}"), dim=True)
        elif isinstance(ev, QuestionRequest):
            self._flush_text()
            answer = ""
            if self.question is None:  # no menu here (a one-shot, a pipe): what was asked is said, and nobody could be asked
                self._line(self._c(_BOLD, f"  ? {safe_text(ev.spec.question)}"))
                for n, option in enumerate(ev.spec.options, 1):
                    self._line(self._c(self.theme.dim_code, f"  {n} · {safe_text(option.label)} — {safe_text(option.description)}"))
                self._line(self._c(self.theme.dim_code, "  [no menu here — the default is taken, else not answered]"))
            else:
                answer = await self.question(ev)
            if not ev.future.done():
                ev.future.set_result(answer)
        elif isinstance(ev, ToolCallFinished):
            self._recolor(ev.id, ev.is_error)
            self._result_rows(ev.preview.split("\n"), ev.is_error, ev.truncated)  # a summary of two lines: two rows
            self._diff_block(ev.diff)  # the write tools: the change itself, under its summary
            self._duration_row(ev.duration_ms)
            self._open_calls -= 1
            if self._open_calls <= 0:  # the last of its step: the execution stands alone, the next
                self._open_calls = 0  # call or the answer starts fresh
                self._line("")
        elif isinstance(ev, RetryScheduled):
            self._flush_text()
            # the failed attempt's thought is nobody's: the retry thinks anew, and the viewer's live
            # thinking (`uncommitted_thinking`) must not carry it into the next message (2026-12-05)
            self._think = []
            self._think_open.clear()
            self._keep(self._c(self.theme.warn_code, retry_row(ev)), dim=False, kind=WARN)
        elif isinstance(ev, (CompactionStarted, CompactionFinished)):
            self._flush_text()
            if isinstance(ev, CompactionFinished):
                self._keep(
                    self._c(
                        self.theme.dim_code,
                        compacted_row(ev.before, ev.after),
                    ),
                    dim=True,
                )
            else:
                self._keep(self._c(self.theme.dim_code, "⚙ compacting context…"), dim=True)
        elif isinstance(ev, LoopError):
            self._flush_text()
            self._keep(self._c(self.theme.error_code, f"✗ {ev.message}"), dim=False, kind=ERROR)
        elif isinstance(ev, HookNotice):
            self._flush_text()
            self._keep(self._c(self.theme.warn_code, f"  ⚠ {safe_text(ev.text)}"), dim=False, kind=WARN)
        elif isinstance(ev, NoticeDelivered):  # a background task that ended: a kept row, dim, where it happened
            self._flush_text()
            self._keep(self._c(self.theme.dim_code, f"  ⏹ {safe_text(ev.text)}"), dim=True)
        elif isinstance(ev, TurnFinished):
            self._flush_text()
            self._bullets.clear()
            self._since.clear()
            self._open_calls = 0
            # the pane is the running turn's: a finished turn's last thought would otherwise sit
            # above the input as a `✻ …` row that reads like a new one — it is Ctrl-O's now
            self._think_done.clear()
            self._think_open.clear()
            self._line(self._c(self.theme.dim_code, self._usage_line(ev)))  # under `silent`: the window renders it from the list


def _no_color() -> bool:
    return bool(os.environ.get("NO_COLOR"))
