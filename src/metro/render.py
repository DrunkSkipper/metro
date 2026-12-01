"""Terminal rendering of UIEvents with plain ANSI (optionally routed through a StatusBar).

Untrusted event text (model output, tool results) is sanitised here (`safe_text`), and every
write ends in a newline: under `patch_stdout` a partial line is erased by the next redraw.

The one rewrite of an already-printed row is `Printer._recolor`: a finished call's `●` turns
green (ok) or red (error) in place. It repaints from that row down with the same rows and ends
at the same cursor position, so prompt_toolkit's erase/CPR cycle around each write is unaffected.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from functools import lru_cache
from typing import Any, TextIO

from markdown_it.token import Token
from rich.console import Console
from rich.markdown import Markdown
from rich.theme import Theme as RichTheme

from metro.status import StatusBar, human_tokens
from metro.theme import Theme, default_theme
from metro.types import (
    CompactionFinished,
    CompactionStarted,
    HookNotice,
    LoopError,
    PermissionDecided,
    PermissionRequest,
    RetryScheduled,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    TurnStarted,
    TurnStep,
    UIEvent,
)

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"  # an attribute, not a colour: the theme has no say in it

__all__ = [
    "Printer",
    "diff_box",
    "diff_rows",
    "human_tokens",
    "is_question",
    "make_terminal_ask",
    "model_markdown",
    "plain_markdown",
    "safe_text",
    "thinking_lines",
    "tty_ask",
]

# complete CSI / OSC sequences first (coloured tool output keeps its text, loses the colour),
# then every remaining C0/C1 control character except newline and tab
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def safe_text(text: str, *, tabs: bool = True) -> str:
    """Strip terminal control sequences from untrusted text (model output, tool results) and,
    for a row (`tabs`), put spaces for tabs: the terminal jumps a tab to its stop while `_cwidth`
    says nothing (wcswidth is -1 for a row holding one), so the padding, the row ledger and the
    viewer's repaints all go wrong on it — read_file's `N<TAB>line` results, a tab-indented diff.
    Model text is rich's, which spaces tabs line-relative: a streamed delta expanded on its own
    would count from column 0.

    The REPL writes through `patch_stdout(raw=True)`: an ESC that reaches the stream is executed
    by the terminal, not displayed.
    """
    s = _CONTROL.sub("", _ANSI.sub("", text))
    return s.expandtabs(4) if tabs else s


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

DiffRow = tuple[str, str, str]  # (kind, line number, text): kind is " ", "+", "-", "@" or "…"


def diff_rows(diff: str) -> list[DiffRow]:
    """A unified diff of hunks (as the write tools return it) as rows for the REPL and the
    transcript viewer: `-` and `+` lines with their file's line number, context with the new
    file's, a `@` between hunks and `…` for the cut marker — Claude Code's layout, without the
    `@@` headers. The number column is padded to the widest; the viewer styles by kind."""
    rows: list[DiffRow] = []
    old = new = 0
    gap = False
    for ln in diff.split("\n"):
        m = _HUNK.match(ln)
        if m:
            old, new = int(m[1]), int(m[2])
            gap = bool(rows)  # a row between hunks, never before the first
            continue
        if ln.startswith("…"):
            rows.append(("…", "", ln))
            continue
        if not ln or ln[0] not in " +-":  # nothing else is a row (no `\ No newline` on 3.12)
            continue
        if gap:
            rows.append(("@", "", ""))
            gap = False
        kind, text = ln[:1], ln[1:].expandtabs(4)  # a tab would measure as nothing in `diff_box`
        if kind == "-":
            rows.append(("-", str(old), text))
            old += 1
        elif kind == "+":
            rows.append(("+", str(new), text))
            new += 1
        else:
            rows.append((" ", str(new), text))
            old, new = old + 1, new + 1
    width = max((len(n) for _, n, _ in rows if n), default=0)
    return [(k, n.rjust(width) if n else "", t) for k, n, t in rows]


# a row of `diff_box`: kind (diff_rows', or "border"), then the body in three parts so a caller
# can paint the marker on its own — `before` is the number column, `after` the text; `pad` is the
# blank cells to the box's inner edge
DiffBoxRow = tuple[str, str, str, str, int]


def _cut(text: str, width: int) -> str:
    """The first `width` display columns, `…` standing for what fell off; unchanged if it fits."""
    if _cwidth(text) <= width:
        return text
    out = ""
    for ch in text:
        if _cwidth(out + ch) > width - 1:
            break
        out += ch
    return out + "…"


def diff_box(diff: str, width: int) -> list[DiffBoxRow]:
    """A write tool's diff as a rounded box `width` columns wide — the REPL's and the viewer's
    one layout, Claude Code's: every row painted to the full width on its ground, the text never
    dimmed (the ground and the marker carry the colour). Rows never wrap: a long line is cut."""
    rows = diff_rows(diff)
    if not rows:
        return []
    width = max(width, 24)
    inner = width - 4  # the frame, and a blank cell inside each side
    top = "╭" + "─" * (width - 2) + "╮"
    bottom = "╰" + "─" * (width - 2) + "╯"
    out: list[DiffBoxRow] = [("border", top, "", "", 0)]
    for kind, num, text in rows:
        if kind in "@":
            before, marker, after = "", "⋯", ""
        elif kind == "…":
            before, marker, after = "", "", text
        else:
            before, marker, after = num + " ", kind, " " + text
        after = _cut(after, inner - _cwidth(before) - _cwidth(marker))
        pad = inner - _cwidth(before) - _cwidth(marker) - _cwidth(after)
        out.append((kind, before, marker, after, pad))
    out.append(("border", bottom, "", "", 0))
    return out


def _paragraph_end(text: str) -> int:
    """End of the last complete block — a blank line outside a code fence, or a fence that just
    closed; -1 if none. Fences follow CommonMark: 3+ backticks or tildes indented at most three
    spaces, closed by the same character and at least the same length. A single trailing newline
    is a line break inside a paragraph, not a blank line."""
    if not text:
        return -1
    cut, pos, fence = -1, 0, ""
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    for line in lines:
        end = pos + len(line)
        m = _FENCE.match(line)
        info = m.group(2) if m else ""
        if not fence:
            if m and not (m.group(1)[0] == "`" and "`" in info):
                fence = m.group(1)  # an info string with a backtick is inline code, not a fence
            elif not line.strip():
                cut = end + 1
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not info.strip():
            fence = ""
            cut = end + 1
        pos = end + 1
    return cut


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _cwidth(text: str) -> int:
    try:
        from wcwidth import wcswidth  # a prompt_toolkit dependency
    except ImportError:  # pragma: no cover - width falls back to character count
        return len(text)
    return max(0, wcswidth(text))


def _terminal_size() -> tuple[int, int]:
    s = shutil.get_terminal_size()
    return s.columns, s.lines


def _tail(text: str, width: int) -> str:
    """The last `width` display columns of `text` (CJK and emoji count as two)."""
    out: list[str] = []
    used = 0
    for ch in reversed(text):
        w = _cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(reversed(out))


def _head(text: str, width: int) -> str:
    """The first `width` display columns of `text`."""
    out: list[str] = []
    used = 0
    for ch in text:
        w = _cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def _wrap(line: str, width: int) -> list[str]:
    """Word-wrap to `width` display columns; a word longer than a row is cut by columns."""
    out: list[str] = []
    cur = ""
    for word in line.split(" "):
        candidate = word if not cur else f"{cur} {word}"
        if _cwidth(candidate) <= width:
            cur = candidate
            continue
        if cur:
            out.append(cur)
        while _cwidth(word) > width:
            head = _head(word, width)
            out.append(head)
            word = word[len(head) :].lstrip()
        cur = word
    if cur:
        out.append(cur)
    return out or [""]


_MD_HEADING = re.compile(r"^ {0,3}#{1,6}\s+")
_MD_BULLET = re.compile(r"^(\s*)[-*+]\s+")
_MD_CODE = re.compile(r"`([^`]*)`")
_MD_EMPH = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")


def plain_markdown(text: str, width: int | None = None) -> list[str]:
    """Markdown reduced to plain lines: headings unmarked, `-` bullets become `• `, `code` and
    *emphasis* lose their markers, fenced code keeps its lines indented; paragraphs wrapped to
    `width` display columns (None = no wrap) and separated by a blank line."""
    if not text.strip():
        return []
    lines: list[str] = []
    fence = ""
    for para in re.split(r"\n\s*\n", text):
        out: list[str] = []
        for line in para.split("\n"):
            m = _FENCE.match(line)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence = "" if fence else m.group(1)
                continue
            if fence:
                out.append("    " + line.rstrip())
                continue
            line = _MD_CODE.sub(r"\1", _MD_BULLET.sub(r"\1• ", _MD_HEADING.sub("", line)))
            line = _MD_EMPH.sub(r"\2", line)
            if line.strip():
                out.extend(_wrap(line, width) if width else [line])
        if out:
            lines.extend(out)
            lines.append("")
    while lines and not lines[-1]:
        lines.pop()
    return lines


# A prose line ending in a question mark (a closing quote or bracket may follow) is the model
# asking the user something; such a line is set bold, so the question stands out in the answer.
_QUESTION = re.compile(r"\?[\"'”’)\]]*$")  # noqa: RUF001 — the curly quotes are matched on purpose


def is_question(line: str) -> bool:
    """A line of model text that asks the user something (see `_QUESTION`)."""
    return bool(_QUESTION.search(line.rstrip()))


def model_markdown(text: str, *, code_theme: str = "ansi_dark", questions: bool = True) -> Markdown:
    """rich's `Markdown` for a block of model text; with `questions`, every source line ending in
    `?` is bold: strong tokens are added around that line's parsed inline tokens (`Markdown.parsed`
    is markdown-it's list; a soft line break is rich's space), so no `**` in the text can clash
    with it and an already bold one is not doubled; fenced code has no inline tokens. Thinking is
    rendered with `questions=False`."""
    md = Markdown(text, code_theme=code_theme)
    if questions:
        for tok in md.parsed:
            if tok.type != "inline" or not tok.children:
                continue
            if not is_question(tok.content[tok.content.rfind("\n") + 1 :]):  # its last line
                continue
            start = 0
            for i, child in enumerate(tok.children):
                if child.type in ("softbreak", "hardbreak"):
                    start = i + 1  # the last line's first token; what precedes it stays as it was
            tok.children = [
                Token("strong_open", "strong", 1),
                *tok.children[start:],
                Token("strong_close", "strong", -1),
            ]
    return md


@lru_cache(maxsize=8)
def rich_theme(theme: Theme, *, thinking: bool = False) -> RichTheme:
    """The theme as rich's `Theme` — its `markdown.*` rules (`Theme.markdown_styles`) over rich's
    defaults — for the Console that draws the model's text, in the REPL and the viewer alike. Cached
    per theme, a frozen dataclass: `/theme` swaps the Printer's and the next block takes the new one.
    `thinking`: the plain text in the theme's dim, the grey of the REPL's thinking pane."""
    styles = theme.markdown_styles()
    if thinking:
        styles["markdown.paragraph"] = theme.dim  # inline code, links and headings keep their colours
    return RichTheme(styles=styles)


def thinking_lines(text: str, width: int, max_rows: int) -> list[str]:
    """The last `max_rows` lines of `text` as plain prose (`plain_markdown`), at most `width`
    columns; a line cut above is marked with a leading `…`. The pane is the frontend's."""
    if max_rows <= 0 or width <= 0 or not text.strip():
        return []
    lines = plain_markdown(text[-max_rows * (width + 1) * 4 :], width)
    if len(lines) > max_rows:  # cut above: say so at the start of the first shown line
        lines = lines[-max_rows:]
        first = lines[0]
        lines[0] = "…" + (first if _cwidth(first) + 1 <= width else _tail(first, width - 1))
    return lines


def make_terminal_ask(policy: Any = None, *, input_fn: Callable[..., str] = input) -> Any:
    """y / n / a(always, this session) on a terminal; deny without one (scripts never hang)."""

    async def ask(req: PermissionRequest) -> bool:
        if not sys.stdin.isatty():
            return False  # the Printer explains; scripts must never hang on a prompt
        choices = "  Allow? [y]es [n]o [a]lways (this session): " if policy else "  Allow? [y]es [n]o: "
        try:
            answer = (await asyncio.to_thread(input_fn, choices)).strip().lower()
        except EOFError:
            answer = ""
        if answer in ("a", "always") and policy is not None:
            policy.grant(req.call)
            return True
        return answer in ("y", "yes")

    return ask


tty_ask = make_terminal_ask()


@dataclass(slots=True)
class _Bullet:
    """A printed `● name preview` line that waits for its call's outcome. `row` counts terminal
    rows since the Printer was created; `size` is the terminal size the line was laid out at."""

    row: int
    name: str
    preview: str
    size: tuple[int, int]


class Printer:
    """Consumes UIEvents and prints them; permission asks go through `ask`.

    When a `status` bar is attached, every write goes through it so the status line stays the
    terminal's last line and output never interleaves with it.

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
    """

    def __init__(
        self,
        out: TextIO | None = None,
        *,
        color: bool | None = None,
        ask: Any = tty_ask,
        context_limit: int = 1_000_000,
        show_thinking: bool = True,
        status: StatusBar | None = None,
        thinking: str = "collapsed",
        code_theme: str | None = None,
        theme: Theme | None = None,
        ground: bool = False,
    ) -> None:
        self.out = out  # None = whatever sys.stdout is at call time (patch_stdout in the REPL)
        stream = out or sys.stdout
        self.color = (stream.isatty() if color is None else color) and not _no_color()
        self.ask = ask
        self.context_limit = context_limit
        self.show_thinking = show_thinking
        self.status = status
        self.thinking_expanded = thinking == "expanded"
        self.theme = theme or default_theme()  # the colours; `/theme` swaps it
        self.ground = ground  # the theme's text colour and ground under every row
        self._partial = 0  # columns the last write left on the current row (no newline): its padding waits
        self.code_theme = code_theme or self.theme.code_theme  # code blocks follow the theme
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
        self._held: list[str] | None = None  # the writes kept while another app owns the terminal

    # -- helpers ---------------------------------------------------------------------

    def _write(self, text: str) -> None:
        self._emit(text)
        if self.color:
            self._count(text)

    def suspend(self) -> None:
        """Keep every write for later, in order: the transcript viewer owns the terminal (its app
        on the alternate screen), and a row written now would land on it. The row ledger still
        counts (`_count`), and the replay on `resume` moves the cursor just as the writes would
        have — a ● recolour in the held stream lands where it would have."""
        self._held = []

    def resume(self) -> None:
        held, self._held = self._held, None
        for text in held or []:
            self._emit(text)

    def _emit(self, text: str) -> None:
        if self._held is not None:
            self._held.append(text)
            return
        stream = self.out or sys.stdout
        if self.ground and self.color and self.theme.base_code:
            text = self._ground(text)
        if self.status is not None and self.status.enabled:
            self.status.print(text)
        else:
            stream.write(text)
        stream.flush()

    def _ground(self, text: str) -> str:
        """The theme's text colour and ground under every row: `base` opens the row and is
        re-applied after every reset inside it — a coloured fragment's `␛[0m` would drop the ground
        for the plain text after it — the row is padded to the terminal width and closed with a
        reset, as the prompt bar is. A write's last row without a newline gets its base but no
        padding: the next write continues it (`_partial` is the columns it left)."""
        base = self.theme.base_code
        width = _terminal_size()[0]
        *rows, last = text.split("\n")
        out = []
        carried = self._partial
        for row in rows:
            row = row.replace(_RESET, _RESET + base)
            # control characters go before the count: `wcswidth` is -1 for a row holding one
            # (`_recolor` opens its write with `␛[NA␍`), which `_cwidth` clamps to 0 — the row
            # would take the full width in padding and wrap under the cursor ledger (`_count`)
            visible = _cwidth(_CONTROL.sub("", _ANSI.sub("", row)))
            # a row past the width wraps, and its last screen row would end without the ground:
            # padded to that row's edge (the modulo; a row exactly at the edge takes nothing)
            out.append(base + row + " " * ((width - carried - visible) % width) + _RESET)
            carried = 0
        self._partial = _cwidth(_CONTROL.sub("", _ANSI.sub("", last))) if last else 0
        return "\n".join([*out, base + last.replace(_RESET, _RESET + base) if last else last])

    def _count(self, text: str) -> None:
        """Rows the write consumed: one per line, plus terminal wraps at the current width."""
        cols = max(1, shutil.get_terminal_size().columns)
        parts = text.split("\n")
        if text.endswith("\n"):
            parts.pop()
        rows = sum(max(1, -(-_cwidth(_ANSI.sub("", p)) // cols)) for p in parts)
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
        not stream through it (`side_answer`)."""
        if not text.strip():
            return
        self._newline()
        if self.render_markdown:
            self._render_markdown(text.strip(), questions=True)
        else:
            self._write(text.rstrip("\n") + "\n")
        self._at_line_start = True

    def side_answer(self, text: str, ev: TurnFinished, seconds: float, error: str | None = None) -> None:
        """A side question answered beside a running turn: dim `btw` header, the answer as one
        block (it was not streamed — the live buffer is the turn's), the usage line under the
        same marker. Counted lines like any other: a ● recoloured later reprints the block."""
        self._line(self._c(self.theme.dim_code, "  btw"))
        if error is not None:
            self._line(self._c(self.theme.error_code, f"  ✗ {safe_text(error)}"))
        else:
            self.block(safe_text(text))
        self._line(self._c(self.theme.dim_code, f"  btw · {self._usage_line(ev, seconds)}"))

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
        markdown rules (`rich_theme`). `questions`: an answer, whose questions to the user are set
        bold (`model_markdown`); the thinking is not."""
        probe = Console(file=self.out or sys.stdout, color_system="auto" if self.color else None, soft_wrap=True)
        buf = io.StringIO()
        Console(
            file=buf,
            width=probe.width,
            color_system=probe.color_system,
            soft_wrap=True,
            legacy_windows=False,
            theme=rich_theme(self.theme),
        ).print(
            model_markdown(text, code_theme=self.code_theme, questions=questions),
            markup=False,
            highlight=False,
        )
        self._write(buf.getvalue())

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

    def set_thinking_expanded(self, expanded: bool) -> None:
        """Ctrl-O: text that arrived in the other mode is printed — expanding shows everything so
        far, collapsing finishes the paragraph being streamed."""
        if expanded:
            self.thinking_expanded = True
        self._flush_thinking(final=True)
        self.thinking_expanded = expanded

    def _flush_thinking(self, *, final: bool = False) -> None:
        """Expanded: complete paragraphs leave the buffer as `✻ ` markdown (`_render_markdown`).
        Collapsed: a finished block moves to `thinking_all` for the frontend's pane (nothing is
        ever written)."""
        text = self.thinking_text
        if not final:
            cut = _paragraph_end(text)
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

    def _newline(self) -> None:
        at_start = self.status.at_line_start if self.status is not None and self.status.enabled else self._at_line_start
        if not at_start:
            self._write("\n")
        self._at_line_start = True

    def _line(self, text: str) -> None:
        self._newline()
        self._write(text + "\n")
        self._at_line_start = True

    def message(self, text: str) -> None:
        """Plain line outside any turn (slash-command output, banners)."""
        self._line(text)

    def prompt(self, text: str) -> None:
        """A dispatched prompt as a bold `> ` transcript line on the theme's prompt ground: the
        bar marks the running prompt, a multi-line one continues indented with every row on it.
        Padded to the terminal width only with colour — without it the blanks would trail. The
        text is the user's buffer: control characters and tabs go (`safe_text`)."""
        first, *rest = safe_text(text).split("\n")
        code = self.theme.prompt_code
        width = _terminal_size()[0] if self.color and self.theme.prompt_bg else 0
        for line in [f"> {first}", *(f"  {r}" for r in rest)]:
            pad = " " * max(width - _cwidth(line), 0)
            self._line(self._c(code, line + pad))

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
        self._result_rows(lines or ["(no output)"], is_error, truncated)
        self._duration_row(duration_ms)
        self._line("")

    def _result_rows(self, lines: list[str], is_error: bool, truncated: bool) -> None:
        """A result's rows: `⎿` (a red `✗` for an error) on the first, the rest at the time's
        column, the truncation note on the last — a call's preview or a direct command's whole
        output."""
        lines = list(lines)
        mark = self._c(self.theme.error_code, "✗") if is_error else "⎿"
        lines[-1] += self._c(self.theme.dim_code, " · truncated") if truncated else ""
        self._line(f"  {mark} {lines[0]}")  # like the call: only the notes are dim
        for line in lines[1:]:
            self._line(f"    {line}" if line else "")

    def _duration_row(self, duration_ms: float) -> None:
        self._line(self._c(self.theme.dim_code, f"    {duration_ms / 1000:.1f}s"))  # its own line, under

    # -- finished calls: the ● in place ------------------------------------------------

    def _call_line(self, name: str, preview: str, bullet: str) -> str:
        tool = self.theme.tool_code  # not dim: a call
        return f"{self._c(bullet, '●')} {self._c(tool, name)}({preview})"  # Claude Code's shape

    def _diff_block(self, diff: str) -> None:
        """A write tool's diff under the `⎿` line: the box of `diff_box`, two cells in. The frame
        is dim; every other row is one counted line (`_recolor`) painted to the box's width on
        its ground — `-` dark red, `+` dark green, context and the gap on the code block's — the
        marker bold in its colour, the text itself never dimmed."""
        box = diff_box(diff, _terminal_size()[0] - 2)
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
        if isinstance(ev, ThinkingDelta):
            if self.show_thinking:
                self._think.append(ev.text)
                if self.thinking_expanded:
                    if self.status is not None and self.status.enabled:
                        self.status.begin_text()
                    self._flush_thinking()
            return
        self._flush_thinking(final=True)  # anything else ends the thinking block
        is_text = isinstance(ev, TextDelta)
        if self.status is not None and self.status.enabled:
            if is_text:
                self.status.begin_text()  # the bar never flashes between the model's lines
            else:
                self.status.end_text()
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
                self._bullets[ev.id] = _Bullet(self._rows, ev.name, ev.preview, _terminal_size())
            self._open_calls += 1
            self._line(self._call_line(ev.name, ev.preview, _BOLD))
        elif isinstance(ev, PermissionRequest):
            self._flush_text()
            name = safe_text(ev.call.name)  # the ToolCall is shared with the loop; never mutate it
            self._line(f"  {self._c(self.theme.warn_code, '⚠')} {self._c(_BOLD, name)}: {ev.preview}")
            if not sys.stdin.isatty():
                self._line(self._c(self.theme.dim_code, "  [no terminal to ask — denied]"))
            allowed = await self.ask(ev)
            if not ev.future.done():
                ev.future.set_result(allowed)
        elif isinstance(ev, PermissionDecided):
            if ev.source == "auto" and not ev.allowed:  # an auto-allow is noise; a denial is news
                self._line(self._c(self.theme.warn_code, f"  ⚡ auto-denied: {ev.reason}"))
            elif not ev.allowed:
                self._line(self._c(self.theme.dim_code, f"  [denied] {ev.reason}"))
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
            self._line(self._c(self.theme.warn_code, f"⟳ retry {ev.attempt} in {ev.delay_s:.1f}s — {ev.reason}"))
        elif isinstance(ev, (CompactionStarted, CompactionFinished)):
            self._flush_text()
            if isinstance(ev, CompactionFinished):
                self._line(
                    self._c(
                        self.theme.dim_code,
                        f"⚙ compacted {human_tokens(ev.before)} → {human_tokens(ev.after)} tokens",
                    )
                )
            else:
                self._line(self._c(self.theme.dim_code, "⚙ compacting context…"))
        elif isinstance(ev, LoopError):
            self._flush_text()
            self._line(self._c(self.theme.error_code, f"✗ {ev.message}"))
        elif isinstance(ev, HookNotice):
            self._flush_text()
            self._line(self._c(self.theme.warn_code, f"  ⚠ {safe_text(ev.text)}"))
        elif isinstance(ev, TurnFinished):
            self._flush_text()
            self._bullets.clear()
            self._since.clear()
            self._open_calls = 0
            # the pane is the running turn's: a finished turn's last thought would otherwise sit
            # above the input as a `✻ …` row that reads like a new one — it is Ctrl-O's now
            self._think_done.clear()
            self._think_open.clear()
            self._line(self._c(self.theme.dim_code, self._usage_line(ev)))


def _no_color() -> bool:
    return bool(os.environ.get("NO_COLOR"))
