"""Terminal rendering of UIEvents with plain ANSI (the REPL layer adds the status line later)."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any, TextIO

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

Ask = Callable[[PermissionRequest], Awaitable[bool]]

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_RED = "\x1b[31m"
_YELLOW = "\x1b[33m"
_CYAN = "\x1b[36m"


def human_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def make_terminal_ask(policy: Any = None, *, input_fn: Callable[..., str] = input) -> Ask:
    """y / n / a(always, this session) on a terminal; deny without one (scripts never hang)."""

    async def ask(req: PermissionRequest) -> bool:
        if not sys.stdin.isatty():
            print(f"  [denied: no terminal to ask] {req.call.name}: {req.preview}")
            return False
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
    """Consumes UIEvents and prints them; permission asks go through `ask`."""

    def __init__(
        self,
        out: TextIO | None = None,
        *,
        color: bool | None = None,
        ask: Ask = tty_ask,
        context_limit: int = 1_000_000,
        show_thinking: bool = True,
    ) -> None:
        self.out = out or sys.stdout
        self.color = (self.out.isatty() if color is None else color) and not _no_color()
        self.ask = ask
        self.context_limit = context_limit
        self.show_thinking = show_thinking
        self._started = 0.0
        self._at_line_start = True

    # -- helpers ---------------------------------------------------------------------

    def _c(self, code: str, text: str) -> str:
        return f"{code}{text}{_RESET}" if self.color else text

    def _newline(self) -> None:
        if not self._at_line_start:
            self.out.write("\n")
            self._at_line_start = True

    def _line(self, text: str) -> None:
        self._newline()
        self.out.write(text + "\n")
        self.out.flush()

    # -- events ----------------------------------------------------------------------

    async def handle(self, ev: UIEvent) -> None:
        if isinstance(ev, TurnStarted):
            self._started = time.monotonic()
        elif isinstance(ev, TextDelta):
            self.out.write(ev.text)
            self.out.flush()
            self._at_line_start = ev.text.endswith("\n")
        elif isinstance(ev, ThinkingDelta):
            if self.show_thinking:
                self.out.write(self._c(_DIM, ev.text))
                self.out.flush()
                self._at_line_start = ev.text.endswith("\n")
        elif isinstance(ev, ToolCallStarted):
            self._line(
                f"{self._c(_BOLD, '●')} {self._c(_CYAN, ev.name)}{self._c(_DIM, ' ' + ev.preview)}"
            )
        elif isinstance(ev, PermissionRequest):
            self._line(f"  {self._c(_YELLOW, '⚠')} {self._c(_BOLD, ev.call.name)}: {ev.preview}")
            allowed = await self.ask(ev)
            if not ev.future.done():
                ev.future.set_result(allowed)
        elif isinstance(ev, PermissionDecided):
            if not ev.allowed:
                self._line(self._c(_DIM, f"  [denied] {ev.reason}"))
        elif isinstance(ev, ToolCallFinished):
            mark = self._c(_RED, "✗") if ev.is_error else self._c(_DIM, "⎿")
            more = self._c(_DIM, " · truncated" if ev.truncated else "")
            self._line(
                f"  {mark} {self._c(_DIM, ev.preview)}{more}"
                f"{self._c(_DIM, f' · {ev.duration_ms / 1000:.1f}s')}"
            )
        elif isinstance(ev, RetryScheduled):
            self._line(self._c(_YELLOW, f"⟳ retry {ev.attempt} in {ev.delay_s:.1f}s — {ev.reason}"))
        elif isinstance(ev, (CompactionStarted, CompactionFinished)):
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
            self._line(self._c(_RED, f"✗ {ev.message}"))
        elif isinstance(ev, TurnFinished):
            self._newline()
            u = ev.usage
            parts = [
                f"in {human_tokens(u.total_input)}",
                f"out {human_tokens(u.output_tokens)}",
                f"ctx {human_tokens(u.total_input + u.output_tokens)}"
                f"/{human_tokens(self.context_limit)}",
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
    import os

    return bool(os.environ.get("NO_COLOR"))
