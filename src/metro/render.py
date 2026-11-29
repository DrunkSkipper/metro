"""Terminal rendering of UIEvents with plain ANSI (optionally routed through a StatusBar).

Untrusted event text (model output, tool results) is sanitised here (`safe_text`), and every
write ends in a newline: under `patch_stdout` a partial line is erased by the next redraw.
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
from dataclasses import fields
from typing import Any, TextIO

from rich.console import Console
from rich.markdown import Markdown

from metro.status import StatusBar, human_tokens
from metro.types import (
    CompactionFinished,
    CompactionStarted,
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
    UIEvent,
)

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_RED = "\x1b[31m"
_YELLOW = "\x1b[33m"
_CYAN = "\x1b[36m"

__all__ = ["Printer", "human_tokens", "make_terminal_ask", "safe_text", "tty_ask"]

# complete CSI / OSC sequences first (coloured tool output keeps its text, loses the colour),
# then every remaining C0/C1 control character except newline and tab
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def safe_text(text: str) -> str:
    """Strip terminal control sequences from untrusted text (model output, tool results).

    The REPL writes through `patch_stdout(raw=True)`: an ESC that reaches the stream is executed
    by the terminal, not displayed.
    """
    return _CONTROL.sub("", _ANSI.sub("", text))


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


def make_terminal_ask(policy: Any = None, *, input_fn: Callable[..., str] = input) -> Any:
    """y / n / a(always, this session) on a terminal; deny without one (scripts never hang)."""

    async def ask(req: PermissionRequest) -> bool:
        if not sys.stdin.isatty():
            return False  # the Printer explains; scripts must never hang on a prompt
        choices = (
            "  Allow? [y]es [n]o [a]lways (this session): " if policy else "  Allow? [y]es [n]o: "
        )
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


class Printer:
    """Consumes UIEvents and prints them; permission asks go through `ask`.

    When a `status` bar is attached, every write goes through it so the status line stays the
    terminal's last line and output never interleaves with it.

    Thinking (`thinking="collapsed"`, the default) is buffered and never written: the frontend
    shows `thinking_line()` as a running line, and Ctrl-O (`set_thinking_expanded`) switches to
    `"expanded"`, where complete paragraphs are printed as dim markdown. Either way every write
    ends in a newline — under `patch_stdout` a partial line lands on the prompt's row and the
    next erase (`CR + erase-down`) wipes that row, so token-by-token thinking erased itself.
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
    ) -> None:
        self.out = out  # None = whatever sys.stdout is at call time (patch_stdout in the REPL)
        stream = out or sys.stdout
        self.color = (stream.isatty() if color is None else color) and not _no_color()
        self.ask = ask
        self.context_limit = context_limit
        self.show_thinking = show_thinking
        self.status = status
        self.thinking_expanded = thinking == "expanded"
        self._started = 0.0
        self._at_line_start = True
        self._buffer: list[
            str
        ] = []  # the current assistant message, rendered as markdown at the end
        self._think: list[str] = []  # the current thinking block, never written mid-line
        self.render_markdown = True

    # -- helpers ---------------------------------------------------------------------

    def _write(self, text: str) -> None:
        stream = self.out or sys.stdout
        if self.status is not None and self.status.enabled:
            self.status.print(text)
        else:
            stream.write(text)
        stream.flush()

    @property
    def buffered_chars(self) -> int:
        return sum(len(part) for part in self._buffer)

    def _flush_text(self) -> None:
        """Render the buffered assistant message as markdown (code blocks, lists, emphasis)."""
        text = "".join(self._buffer)
        self._buffer.clear()
        if not text.strip():
            return
        self._newline()
        if self.render_markdown:
            self._render_markdown(text.strip(), dim=False)
        else:
            self._write(text.rstrip("\n") + "\n")
        self._at_line_start = True

    def _render_markdown(self, text: str, *, dim: bool) -> None:
        stream = self.out or sys.stdout
        if not dim:
            console = Console(
                file=stream, color_system="auto" if self.color else None, soft_wrap=True
            )
            console.print(Markdown(text), markup=False, highlight=False)
            console.file.flush()
            return
        # plain (no colour system) and wrapped in one dim span: thinking stays grey, with
        # structure; the reset goes before the final newline so the write still ends in a newline
        buf = io.StringIO()
        Console(
            file=buf, width=shutil.get_terminal_size().columns, color_system=None, soft_wrap=True
        ).print(Markdown(text), markup=False, highlight=False)
        self._write(self._c(_DIM, buf.getvalue().rstrip("\n")) + "\n")

    # -- thinking ----------------------------------------------------------------------

    @property
    def thinking_text(self) -> str:
        return "".join(self._think)

    def thinking_line(self, width: int) -> str:
        """The collapsed view: the latest thinking text on one line, at most `width` columns
        (wide characters count twice, so the row never wraps)."""
        text = " ".join(self.thinking_text.split())
        if width <= 0 or not text:
            return ""
        return text if _cwidth(text) <= width else "…" + _tail(text, width - 1)

    def set_thinking_expanded(self, expanded: bool) -> None:
        """Ctrl-O: text that arrived in the other mode is printed — expanding shows everything so
        far, collapsing finishes the paragraph being streamed."""
        if expanded:
            self.thinking_expanded = True
        self._flush_thinking(final=True)
        self.thinking_expanded = expanded

    def _flush_thinking(self, *, final: bool = False) -> None:
        """Expanded: complete paragraphs leave the buffer as dim markdown. Collapsed: the block is
        dropped at its end (the frontend showed the running line; the transcript keeps the text)."""
        text = self.thinking_text
        if not final:
            cut = _paragraph_end(text)
            if cut < 0:
                return
            text, rest = text[:cut], text[cut:]
            self._think = [rest]
        else:
            self._think = []
        if self.thinking_expanded and text.strip():
            self._newline()
            self._render_markdown(text.strip(), dim=True)
            self._at_line_start = True

    def _c(self, code: str, text: str) -> str:
        return self.colorize(code, text)

    def colorize(self, code: str, text: str) -> str:
        return f"{code}{text}{_RESET}" if self.color else text

    def _newline(self) -> None:
        at_start = (
            self.status.at_line_start
            if self.status is not None and self.status.enabled
            else self._at_line_start
        )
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

    # -- events ----------------------------------------------------------------------

    async def handle(self, ev: UIEvent) -> None:
        # model output and tool results are untrusted text: nothing in them may drive the terminal
        for f in fields(ev):
            v = getattr(ev, f.name)
            if type(v) is str:  # not StopReason & co., which subclass str
                setattr(ev, f.name, safe_text(v))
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
        elif isinstance(ev, TextDelta):
            self._buffer.append(ev.text)
        elif isinstance(ev, ToolCallStarted):
            self._flush_text()
            preview = self._c(_DIM, " " + ev.preview)
            self._line(f"{self._c(_BOLD, '●')} {self._c(_CYAN, ev.name)}{preview}")
        elif isinstance(ev, PermissionRequest):
            self._flush_text()
            name = safe_text(ev.call.name)  # the ToolCall is shared with the loop; never mutate it
            self._line(f"  {self._c(_YELLOW, '⚠')} {self._c(_BOLD, name)}: {ev.preview}")
            if not sys.stdin.isatty():
                self._line(self._c(_DIM, "  [no terminal to ask — denied]"))
            allowed = await self.ask(ev)
            if not ev.future.done():
                ev.future.set_result(allowed)
        elif isinstance(ev, PermissionDecided):
            if ev.source == "auto":
                mark = "⚡ auto-allowed" if ev.allowed else "⚡ auto-denied"
                self._line(self._c(_DIM if ev.allowed else _YELLOW, f"  {mark}: {ev.reason}"))
            elif not ev.allowed:
                self._line(self._c(_DIM, f"  [denied] {ev.reason}"))
        elif isinstance(ev, ToolCallFinished):
            mark = self._c(_RED, "✗") if ev.is_error else self._c(_DIM, "⎿")
            more = self._c(_DIM, " · truncated" if ev.truncated else "")
            self._line(
                f"  {mark} {self._c(_DIM, ev.preview)}{more}"
                f"{self._c(_DIM, f' · {ev.duration_ms / 1000:.1f}s')}"
            )
        elif isinstance(ev, RetryScheduled):
            self._flush_text()
            self._line(self._c(_YELLOW, f"⟳ retry {ev.attempt} in {ev.delay_s:.1f}s — {ev.reason}"))
        elif isinstance(ev, (CompactionStarted, CompactionFinished)):
            self._flush_text()
            if isinstance(ev, CompactionFinished):
                self._line(
                    self._c(
                        _DIM,
                        f"⚙ compacted {human_tokens(ev.before)} → {human_tokens(ev.after)} tokens",
                    )
                )
            else:
                self._line(self._c(_DIM, "⚙ compacting context…"))
        elif isinstance(ev, LoopError):
            self._flush_text()
            self._line(self._c(_RED, f"✗ {ev.message}"))
        elif isinstance(ev, TurnFinished):
            self._flush_text()
            u = ev.usage
            parts = [
                f"in {human_tokens(u.total_input)}",
                f"out {human_tokens(u.output_tokens)}",
                f"ctx {human_tokens(ev.context_used)}/{human_tokens(self.context_limit)}",
            ]
            if u.cache_read_input_tokens:
                parts.append(f"cache {human_tokens(u.cache_read_input_tokens)}")
            parts.append(f"{ev.api_turns} api turn{'s' if ev.api_turns != 1 else ''}")
            parts.append(f"{time.monotonic() - self._started:.1f}s")
            if ev.cost_usd:
                parts.append(f"${ev.cost_usd:.4f}")
            self._line(
                self._c(_DIM, "  · ".join(parts) + ("  [cancelled]" if ev.cancelled else ""))
            )


def _no_color() -> bool:
    return bool(os.environ.get("NO_COLOR"))
