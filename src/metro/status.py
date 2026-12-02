"""One StatusModel, two surfaces: the REPL's prompt toolbar (prompt_toolkit fragments) and the
Telegram live status text. The toolbar has the palette of Claude Code's status line
(`~/.claude/statusline-command.sh`, a robbyrussell conversion): bold green `✻`, cyan cwd, bold
blue `git:(`, red `)`, bold yellow `✗`, bold cyan model, bold magenta effort, bold yellow context
percentage.

`StatusTheme` colours the toolbar: by default just coloured text on the terminal's own background
(prompt_toolkit's own default is `reverse`, which is a glaring light strip on a dark terminal);
`bg` opts into a bar background, `styles` override segment colours.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metro.types import Usage

if TYPE_CHECKING:
    from prompt_toolkit.styles import BaseStyle

    from metro.loop import AgentLoop

# Style name → prompt_toolkit style. The names are the plain ANSI palette.
_STYLES: dict[str, str] = {
    "green": "ansigreen",
    "cyan": "ansicyan",
    "blue": "ansiblue",
    "yellow": "ansiyellow",
    "red": "ansired",
    "magenta": "ansimagenta",
    "dim": "dim",
    "bold": "bold",
    "plain": "",
}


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
    tokens_in: int = 0  # session totals (`/usage`, Telegram's closing line; not drawn live)
    tokens_out: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0
    step_in: int = 0  # the running turn's streaming step: its input — the context it carried, then the API's count
    streaming: bool = False  # a step's response is under way: its output is the estimate below
    turn_in: int = 0  # the running turn's finished steps: their inputs
    turn_out: int = 0  # … and outputs
    chars_per_token: float = 4.0  # the streaming step's output is estimated from its chars; re-measured per step
    turn: int = 0
    api_turn: int = 0
    activity: str | None = None  # None = idle
    activity_started: float | None = None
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
        return f"{self.activity}{elapsed}"

    def step_started(self, expected_input: int = 0) -> None:
        """The step's request is on its way (`TurnStep`): until the API reports the input, the
        context the prompt carried stands in for it."""
        self.streaming = True
        self.step_in = expected_input

    def step_usage(self, usage: Usage, *, done: bool, chars: int = 0) -> None:
        """The API's count for the step (`StepUsage`): its input once it reports one (Z.ai's
        message_start carries zeros — the stand-in stays), its output when the message is done —
        and then its chars per output token (a short sample is noise) measure the next step's
        live estimate."""
        if done:
            self.streaming = False
            self.turn_in += usage.total_input
            self.turn_out += usage.output_tokens
            self.step_in = 0
            if usage.output_tokens >= 32 and chars:
                self.chars_per_token = chars / usage.output_tokens
        elif usage.total_input:
            self.step_in = usage.total_input

    def end_turn(self) -> None:
        """The running turn's counts are the running turn's: gone with it (a side question or a
        compaction runs beside or without a turn and must not show the last one's)."""
        self.streaming = False
        self.step_in = self.turn_in = self.turn_out = 0

    def turn_counts(self, chars: int) -> tuple[int, int]:
        """(in, out) of the running turn so far: the inputs as reported, the finished steps'
        output plus — while a step streams — its estimate from `chars` (`AgentLoop.streamed_chars`)."""
        estimate = int(chars / self.chars_per_token) if self.streaming else 0
        return self.turn_in + self.step_in, self.turn_out + estimate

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
    style: str = "dim"  # green | cyan | blue | yellow | red | magenta | dim | bold | plain
    bold: bool = False  # on top of the style's colour; a theme override's own bold/nobold wins


def split_activity(text: str) -> tuple[str, str]:
    """The activity's mark and its text: `⏵` is the loop's own, for an executing tool (the call
    line has the arguments); every other — streaming, a permission wait, an auto-check, a
    compaction — is `…`. ('', '') when idle."""
    if not text:
        return "", ""
    if text.startswith("⏵"):
        return "⏵", text[1:].strip()
    return "…", text


def segments(m: StatusModel) -> list[Seg]:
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
    # what the turn is doing (`… streaming…`, `⏵ executing Bash`) is not here: it is the prompt
    # block's row above the thinking line, with the turn's token count (`Repl._prompt_message`)
    if m.turn and m.activity:
        segs += [Seg(" ", "dim"), Seg(f"turn {m.turn}", "dim"), Seg(f" · {m.api_turn}", "dim")]
    if m.queued:
        segs += [Seg(" ", "dim"), Seg(f"{m.queued} queued", "yellow")]
    if m.ctx_used:
        pct = m.ctx_pct
        # a bare percentage like Claude Code's bar; the absolute numbers only once it matters
        segs += [Seg(" ", "dim"), Seg(f"{pct:.0f}%", "yellow", bold=True)]
        if pct >= 80:
            segs.append(Seg(f" ({human_tokens(m.ctx_used)}/{human_tokens(m.ctx_limit)})", "dim"))
    # the session's token totals are not here: `/usage` has them, and while a turn runs the
    # prompt block's row above the thinking line counts that turn (`Repl._prompt_message`)
    if m.cost_usd:
        segs += [Seg(" ", "dim"), Seg(f"${m.cost_usd:.4f}", "dim")]
    segs += [Seg(" ", "dim"), Seg(m.mode, "red" if m.mode == "yolo" else "dim")]
    if m.mcp_total:
        ok = "dim" if m.mcp_ok == m.mcp_total else "yellow"
        segs += [Seg(" ", "dim"), Seg(f"mcp {m.mcp_ok}/{m.mcp_total}", ok)]
    if m.session_id:
        segs += [Seg(" ", "dim"), Seg(f"#{m.session_id[:8]}", "dim")]
    return segs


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
        style = self.styles.get(name) or _STYLES[name]
        if bold and not {"bold", "nobold"} & set(style.split()):
            style = f"{style} bold" if style else "bold"
        return style


DEFAULT_THEME = StatusTheme()


def render_toolbar(m: StatusModel, *, theme: StatusTheme | None = None) -> list[tuple[str, str]]:
    """prompt_toolkit formatted text fragments for `bottom_toolbar`. The row background is not
    baked in here: `theme.toolbar_style()` paints the whole Window, fragments only colour text."""
    theme = theme or DEFAULT_THEME
    return [(theme.pt_style(s.style, bold=s.bold), s.text) for s in segments(m)]


def render_telegram(m: StatusModel, now: float | None = None, *, chars: int = 0) -> str:
    """The live status text; `chars` is the running step's (`AgentLoop.streamed_chars`), for the
    turn's output estimate — the same count the REPL's prompt block shows."""
    parts = [m.model] if m.model else []
    if m.turn:
        parts.append(f"turn {m.turn}")
    activity = m.activity_text(now)
    if activity:
        parts.append(activity)
    if m.ctx_used:
        parts.append(f"ctx {m.ctx_pct:.0f}%")
    tokens_in, tokens_out = m.turn_counts(chars)
    # a count the API has not reported yet (Z.ai's message_start, a first request's context) is
    # left out, not shown as 0
    counts = [f"{word} {human_tokens(n)}" for word, n in zip(("in", "out"), (tokens_in, tokens_out), strict=True) if n]
    if counts:
        parts.append(" ".join(counts))
    if m.cost_usd:
        parts.append(f"${m.cost_usd:.4f}")
    return " · ".join(parts)
