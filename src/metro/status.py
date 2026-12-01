"""One StatusModel, three surfaces: the terminal bottom line (prompt toolbar + turn-time last
line), the OSC terminal title, and the Telegram live status text. The terminal line has the
palette of Claude Code's status line (`~/.claude/statusline-command.sh`, a robbyrussell
conversion): bold green `✻`, cyan cwd, bold blue `git:(`, red `)`, bold yellow `✗`, bold cyan
model, bold magenta effort, bold yellow context percentage.

`StatusTheme` colours the toolbar: by default just coloured text on the terminal's own background
(prompt_toolkit's own default is `reverse`, which is a glaring light strip on a dark terminal);
`bg` opts into a bar background, `styles` override segment colours.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from prompt_toolkit.styles import BaseStyle

    from metro.loop import AgentLoop

# Style name → (SGR colour parameter, prompt_toolkit style). The PT names are the plain ANSI
# palette, so both renderers emit the same codes (`ansigreen bold` → `\x1b[0;32;1m`).
_STYLES: dict[str, tuple[int | None, str]] = {
    "green": (32, "ansigreen"),
    "cyan": (36, "ansicyan"),
    "blue": (34, "ansiblue"),
    "yellow": (33, "ansiyellow"),
    "red": (31, "ansired"),
    "magenta": (35, "ansimagenta"),
    "dim": (2, "dim"),
    "bold": (1, "bold"),
    "plain": (None, ""),
}
_RESET = "\x1b[0m"


def human_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


@dataclass
class StatusModel:
    cwd: Path
    session_id: str = ""
    provider: str = ""
    model: str = ""
    effort: str = ""
    mode: str = "ask"
    git_branch: str | None = None
    git_dirty: bool = False
    ctx_used: int = 0
    ctx_limit: int = 1_000_000
    tokens_in: int = 0  # session totals
    tokens_out: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0
    turn: int = 0
    api_turn: int = 0
    activity: str | None = None  # None = idle
    activity_started: float | None = None
    stream_chars: int = 0  # chars of the current message buffered so far (rendered at the end)
    queued: int = 0  # inputs waiting behind the running turn
    mcp_ok: int = 0
    mcp_total: int = 0

    def set_activity(self, text: str | None) -> None:
        if text != self.activity:
            self.activity_started = time.monotonic() if text else None
        self.activity = text

    def activity_text(self, now: float | None = None) -> str:
        if not self.activity:
            return ""
        now = now or time.monotonic()
        elapsed = ""
        if self.activity_started is not None and now - self.activity_started >= 1:
            elapsed = f" {now - self.activity_started:.0f}s"
        size = f" {human_tokens(self.stream_chars)} chars" if self.stream_chars else ""
        return f"{self.activity}{elapsed}{size}"

    @property
    def ctx_pct(self) -> float:
        return 100.0 * self.ctx_used / max(self.ctx_limit, 1)

    def resume_from(self, loop: AgentLoop) -> None:
        """Take over what a resumed transcript already carries — the context the next prompt
        will carry, the session totals, the turn count — so the bar is complete before the
        first turn ends. A fresh loop holds zeros: a no-op."""
        self.ctx_used = loop.context_used
        self.tokens_in = loop.usage.total_input
        self.tokens_out = loop.usage.output_tokens
        self.cache_read = loop.usage.cache_read_input_tokens
        self.cost_usd = loop.cost_usd
        self.turn = loop.turn

    def refresh_git(self) -> None:
        """Called once per prompt (two git calls), never on a tick."""
        self.git_branch, self.git_dirty = None, False
        try:
            branch = subprocess.run(
                ["git", "-C", str(self.cwd), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if branch.returncode != 0 or not branch.stdout.strip():
                return
            self.git_branch = branch.stdout.strip()
            status = subprocess.run(
                ["git", "-C", str(self.cwd), "status", "--porcelain", "--untracked-files=no"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            self.git_dirty = bool(status.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            return


# --- segment model (shared by the three renderers) ----------------------------


@dataclass(slots=True)
class Seg:
    text: str
    style: str = "dim"  # green | cyan | blue | yellow | red | magenta | dim | plain
    bold: bool = False  # on top of the style's colour; a theme override's own bold/nobold wins


def _ansi(s: Seg) -> str:
    """The SGR prefix of a segment: `\x1b[1;36m` for bold cyan, `\x1b[2m` for dim, "" for plain."""
    code = _STYLES[s.style][0]
    parts = (["1"] if s.bold else []) + ([str(code)] if code else [])
    return f"\x1b[{';'.join(parts)}m" if parts else ""


def segments(m: StatusModel, now: float | None = None) -> list[Seg]:
    now = now or time.monotonic()
    # ✻ rather than the robbyrussell ➜: the bar must never be mistaken for the zsh prompt
    segs: list[Seg] = [Seg("✻ ", "green", bold=True), Seg(m.cwd.name, "cyan")]
    if m.git_branch:
        segs += [
            Seg(" ", "dim"),
            Seg("git:(", "blue", bold=True),
            Seg(m.git_branch, "plain"),
            Seg(")", "red"),
        ]
        if m.git_dirty:
            segs.append(Seg("✗", "yellow", bold=True))
    if m.model:
        segs += [Seg(" ", "dim"), Seg(m.model, "cyan", bold=True)]
    if m.effort:
        segs += [Seg(" ", "dim"), Seg(f"effort {m.effort}", "magenta", bold=True)]
    activity = m.activity_text(now)
    if activity:
        mark = "⏵" if activity.startswith("⏵") else "…"
        text = activity[1:].strip() if activity.startswith("⏵") else activity
        segs += [Seg(" ", "dim"), Seg(f"{mark} {text}", "yellow")]
    if m.turn and activity:
        segs += [Seg(" ", "dim"), Seg(f"turn {m.turn}", "dim"), Seg(f" · {m.api_turn}", "dim")]
    if m.queued:
        segs += [Seg(" ", "dim"), Seg(f"{m.queued} queued", "yellow")]
    if m.ctx_used:
        pct = m.ctx_pct
        # a bare percentage like Claude Code's bar; the absolute numbers only once it matters
        segs += [Seg(" ", "dim"), Seg(f"{pct:.0f}%", "yellow", bold=True)]
        if pct >= 80:
            segs.append(Seg(f" ({human_tokens(m.ctx_used)}/{human_tokens(m.ctx_limit)})", "dim"))
    if m.tokens_in or m.tokens_out:
        segs += [
            Seg(" ", "dim"),
            Seg(f"↓ {human_tokens(m.tokens_in)}", "dim"),
            Seg(" · ", "dim"),
            Seg(f"↑ {human_tokens(m.tokens_out)}", "dim"),
        ]
        if m.cache_read:
            segs += [Seg(" · ", "dim"), Seg(f"cache {human_tokens(m.cache_read)}", "dim")]
    if m.cost_usd:
        segs += [Seg(" ", "dim"), Seg(f"${m.cost_usd:.4f}", "dim")]
    segs += [Seg(" ", "dim"), Seg(m.mode, "red" if m.mode == "yolo" else "dim")]
    if m.mcp_total:
        ok = "dim" if m.mcp_ok == m.mcp_total else "yellow"
        segs += [Seg(" ", "dim"), Seg(f"mcp {m.mcp_ok}/{m.mcp_total}", ok)]
    if m.session_id:
        segs += [Seg(" ", "dim"), Seg(f"#{m.session_id[:8]}", "dim")]
    return segs


def _plain(segs: list[Seg]) -> str:
    return "".join(s.text for s in segs)


def render_line(m: StatusModel, width: int | None = None, *, color: bool = True, now: float | None = None) -> str:
    """One ANSI line; truncated with … to `width` (ANSI-aware)."""
    segs = segments(m, now)
    if not color:
        line = _plain(segs)
        return line if width is None or len(line) <= width else line[: width - 1] + "…"
    out: list[str] = []
    visible = 0
    for s in segs:
        prefix = _ansi(s)
        remaining = width - 1 - visible if width is not None else None
        if remaining is not None and len(s.text) > remaining:
            if remaining > 0:
                out.append(f"{prefix}{s.text[:remaining]}{_RESET}")
            out.append("…")
            return "".join(out)
        out.append(f"{prefix}{s.text}{_RESET}" if prefix else s.text)
        visible += len(s.text)
    return "".join(out)


@dataclass
class StatusTheme:
    """Toolbar colours: `bg` paints the whole row ("" = the terminal's own background, the
    default), `styles` override segment colours by name (`_STYLES`). Values are prompt_toolkit
    style strings: `#rgb`, `#rrggbb`, `ansi…` palette names, Pygments colour names, optionally
    with attributes (`#0f0 bold`)."""

    bg: str = ""
    styles: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_toml(cls, data: dict[str, Any]) -> StatusTheme:
        """Parse the `[status]` table; ValueError on unknown keys or colours prompt_toolkit
        rejects (surfaced as ConfigError by the loader, so a typo never reaches the REPL)."""
        # lazy: config is imported by `metro --version`, which must not pay for prompt_toolkit
        from prompt_toolkit.styles import Style

        unknown = set(data) - {"bg", *_STYLES}
        if unknown:
            raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
        theme = cls()
        for key, value in data.items():
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            try:
                Style.from_dict({"x": f"bg:{value}" if key == "bg" else value})
            except ValueError as e:
                raise ValueError(f"{key}: {e}") from e
            if key == "bg":
                theme.bg = "" if value in ("", "default") else value
            else:
                theme.styles[key] = value
        return theme

    def toolbar_style(self, *, fg: str = "", bg: str = "") -> BaseStyle:
        """`PromptSession(style=…)`: the toolbar's rule — the theme's background on the full-width
        toolbar row (`bg`, else the colour theme's ground when that has one), or plain text (no
        `reverse`) when neither — and, when the colour theme has a text colour or a ground, the
        base rule (`""`) that puts them under everything prompt_toolkit draws: the input block,
        the rules, the footer, the menus."""
        from prompt_toolkit.styles import Style  # lazy: `metro --version` must not pay for prompt_toolkit

        rules = {"": " ".join(p for p in (fg, f"bg:{bg}" if bg else "") if p)} if fg or bg else {}
        rules["bottom-toolbar"] = f"bg:{self.bg or bg} noreverse" if self.bg or bg else "noreverse"
        return Style.from_dict(rules)

    def pt_style(self, name: str, *, bold: bool = False) -> str:
        """The override for `name` or its default; a segment's `bold` is added unless the override
        already says `bold` / `nobold` itself."""
        style = self.styles.get(name) or _STYLES[name][1]
        if bold and not {"bold", "nobold"} & set(style.split()):
            style = f"{style} bold" if style else "bold"
        return style


DEFAULT_THEME = StatusTheme()


def render_toolbar(m: StatusModel, now: float | None = None, *, theme: StatusTheme | None = None) -> list[tuple[str, str]]:
    """prompt_toolkit formatted text fragments for `bottom_toolbar`. The row background is not
    baked in here: `theme.toolbar_style()` paints the whole Window, fragments only colour text."""
    theme = theme or DEFAULT_THEME
    return [(theme.pt_style(s.style, bold=s.bold), s.text) for s in segments(m, now)]


def render_title(m: StatusModel, now: float | None = None) -> str:
    activity = m.activity_text(now)
    if not activity:
        return f"metro — {m.cwd.name}"
    parts = [activity]
    if m.turn:
        parts.append(f"turn {m.turn}")
    if m.ctx_used:
        parts.append(f"ctx {m.ctx_pct:.0f}%")
    return f"metro {' · '.join(parts)}"


def render_telegram(m: StatusModel, now: float | None = None) -> str:
    parts = [m.model] if m.model else []
    if m.turn:
        parts.append(f"turn {m.turn}")
    activity = m.activity_text(now)
    if activity:
        parts.append(activity)
    if m.ctx_used:
        parts.append(f"ctx {m.ctx_pct:.0f}%")
    if m.tokens_in or m.tokens_out:
        parts.append(f"in {human_tokens(m.tokens_in)} out {human_tokens(m.tokens_out)}")
    if m.cost_usd:
        parts.append(f"${m.cost_usd:.4f}")
    return " · ".join(parts)


class StatusBar:
    """Keeps the status line as the terminal's last line while a turn runs.

    Scratch-row protocol: the line is written on the empty row that follows a completed output
    line and wiped with `CR + erase-line` before any output continues there. No cursor motion,
    no save/restore — those are not honoured by every terminal and corrupt the screen when they
    are not. The line therefore only refreshes at line boundaries, never mid-line.
    """

    def __init__(
        self,
        model: StatusModel,
        write: Callable[[str], Any],
        *,
        enabled: bool = True,
        color: bool = True,
        min_interval: float = 0.1,
    ) -> None:
        self.model = model
        self._write = write
        self.enabled = enabled
        self.color = color
        self.min_interval = min_interval
        self._shown = False
        self._suspended = False
        self._text = False  # model text is streaming: stay out of the way
        self._at_line_start = True
        self._last_render = 0.0
        self._last_line = ""

    @property
    def active(self) -> bool:
        return self.enabled and self._shown

    def suspend(self) -> None:
        """Hide the line and stop updating while something else (a prompt) owns the terminal."""
        self._suspended = True
        self.clear()

    def resume(self) -> None:
        self._suspended = False
        self._at_line_start = True
        self.update(force=True)

    def begin_text(self) -> None:
        """Model text is arriving: hide the line and keep it hidden until the text stops."""
        self._text = True
        self.clear()

    def end_text(self) -> None:
        self._text = False

    @property
    def at_line_start(self) -> bool:
        return self._at_line_start

    def print(self, text: str) -> None:
        """Write output; a shown status line is wiped first (the row becomes the output row)."""
        if not self.enabled:
            self._write(text)
            return
        self.clear()
        self._write(text)
        self._at_line_start = text.endswith("\n")

    def update(self, *, force: bool = False, now: float | None = None) -> None:
        if not self.enabled or self._suspended or self._text or not self._at_line_start:
            return  # hidden: a prompt owns the terminal, text is streaming, or mid-line
        now = now or time.monotonic()
        if not force and now - self._last_render < self.min_interval:
            return
        width = shutil.get_terminal_size().columns - 1  # a full-width line would auto-wrap
        line = render_line(self.model, width, color=self.color, now=now)
        if self._shown and line == self._last_line:
            return
        self.clear()
        self._write(line)
        self._shown = True
        self._last_line = line
        self._last_render = now
        self.set_title(now)

    def clear(self) -> None:
        if self._shown:
            self._write("\r\x1b[2K")
            self._shown = False
            self._last_line = ""

    def begin_turn(self) -> None:
        self._at_line_start = True
        self.update(force=True)

    def end_turn(self) -> None:
        self._text = False
        self.clear()
        self.model.set_activity(None)
        self.set_title()

    def set_title(self, now: float | None = None) -> None:
        self._write(f"\x1b]2;{render_title(self.model, now)}\x07")


def no_color() -> bool:
    return bool(os.environ.get("NO_COLOR"))
