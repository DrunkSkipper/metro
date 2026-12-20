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
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metro.types import (
    CompactionFinished,
    CompactionProgress,
    ModeChanged,
    ProgressUpdate,
    RetryScheduled,
    SpendNotice,
    StepUsage,
    TurnFinished,
    TurnStep,
    UIEvent,
    Usage,
)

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


def retry_row(ev: RetryScheduled) -> str:
    """The retry's one row, for every front-end (2026-12-12: the terminal printed `1.5s`, the chat `2s`, a side
    answer `btw: retry …` — three copies of one fact)."""
    return f"⟳ retry {ev.attempt} in {ev.delay_s:.1f}s — {ev.reason}"


def spend_row(ev: SpendNotice) -> str:
    """A `[spend] warn_tokens` crossing's one row (H31, 2026-12-20): context re-sent this turn — a rate
    limit's unit, the user's ("I only have rate limits, no pricing can be applied") — never a bill's."""
    return f"⚠ this turn: {human_tokens(ev.tokens)} of context re-sent · {ev.steps} steps · next at {human_tokens(ev.next_at)}"


def compacted_row(before: int, after: int) -> str:
    """A finished compaction's one line, as every surface shows it: the row the Printer keeps — and, a
    `/compact` asked from the chat, the message that goes back there (`Repl._compact`)."""
    return f"⚙ compacted {human_tokens(before)} → {human_tokens(after)} tokens"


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
    step_in: int = 0  # the current step (API turn): its uncached input — estimated until the API reports it
    step_out: int = 0  # … and its output once its message is done; while that streams, the estimate
    streaming: bool = False  # a step's response is under way: its output is the estimate from its chars
    cached: int = 0  # what the previous request found in the cache: the stand-in takes it off the context
    chars_per_token: float = 4.0  # the streaming step's output is estimated from its chars; re-measured per step
    turn: int = 0
    api_turn: int = 0
    activity: str | None = None  # None = idle
    activity_started: float | None = None
    progress: int | None = None  # the running activity's % (a compaction's summary); None = none to show
    plan: str = ""  # the `Progress` tool's row: the turn's plan and where it is (`Plan.line`); "" = none
    queued: int = 0  # inputs waiting behind the running turn
    mcp_ok: int = 0
    mcp_total: int = 0
    muted: bool = False  # sound muted (`/sound off`, Ctrl-S): a 🔇 in the toolbar, so the state is on screen

    def set_activity(self, text: str | None) -> None:
        if text != self.activity:
            self.activity_started = time.monotonic() if text else None
            self.progress = None  # a new activity starts without one
        self.activity = text

    def activity_text(self, now: float | None = None) -> str:
        if not self.activity:
            return ""
        now = now or time.monotonic()
        elapsed = ""
        if self.activity_started is not None and now - self.activity_started >= 1:
            elapsed = f"{now - self.activity_started:.0f}s"
        head = self.activity if self.progress is None else f"{self.activity} {self.progress}%"
        if not elapsed:
            return head
        return f"{head} · {elapsed}" if self.progress is not None else f"{head} {elapsed}"

    def step_started(self, expected_input: int = 0) -> None:
        """The next step's request is on its way (`TurnStep`): until the API reports the input, the
        context the prompt carried less what the previous request found in the cache stands in for
        its uncached part (nothing when neither is known); its output starts at nothing."""
        self.streaming = True
        self.step_in = max(expected_input - self.cached, 0)
        self.step_out = 0

    def step_usage(self, usage: Usage, *, done: bool, chars: int = 0) -> None:
        """The API's count for the step (`StepUsage`): its uncached input (`input_tokens` — the
        cached tokens are a re-read, not this request's) once it reports one (Z.ai's message_start
        carries zeros — the stand-in stays), and what it found in the cache, for the next stand-in;
        its output when the message is done — the step's final count, shown through its tool calls
        — and then its chars per output token (a short sample is noise) measure the next step's
        live estimate."""
        if usage.input_tokens or usage.cache_read_input_tokens or usage.cache_creation_input_tokens:
            self.step_in = usage.input_tokens
            self.cached = usage.cache_read_input_tokens + usage.cache_creation_input_tokens
        if done:
            self.streaming = False
            self.step_out = usage.output_tokens
            if usage.output_tokens >= 32 and chars:
                self.chars_per_token = chars / usage.output_tokens

    def end_turn(self) -> None:
        """The step's counts are the running turn's: gone with it (a side question or a
        compaction runs beside or without a turn and must not show the last one's). The cached
        prefix's measure stays, like the chars-per-token one: the next request builds on it."""
        self.streaming = False
        self.step_in = self.step_out = 0
        self.plan = ""  # the plan was the turn's

    def step_counts(self, chars: int) -> tuple[int, int]:
        """(in, out) of the current step — the API turn the toolbar numbers, never a running sum:
        its uncached input as the API reports it (until then the context it carried less the cached
        prefix), its output as the API counts it once the message is done and, until then, the
        estimate from `chars` (`AgentLoop.streamed_chars`)."""
        out = int(chars / self.chars_per_token) if self.streaming else self.step_out
        return self.step_in, out

    @property
    def ctx_pct(self) -> float:
        return 100.0 * self.ctx_used / max(self.ctx_limit, 1)

    def resume_from(self, loop: AgentLoop) -> None:
        """Take over what a resumed transcript already carries — the context the next prompt
        will carry, the session totals, the turn count, and what the last request found in the
        cache — so the bar is complete before the first turn ends. A fresh loop holds zeros: a
        no-op. The cached count is the transcript's: after a restart the provider's cache may have
        gone cold, so the first stand-in is optimistic until the API reports."""
        self.ctx_used = loop.context_used
        self.tokens_in = loop.usage.total_input
        self.tokens_out = loop.usage.output_tokens
        self.cache_read = loop.usage.cache_read_input_tokens
        self.cost_usd = loop.cost_usd
        self.turn = loop.turn
        self.cached = loop.last_cached_input

    def observe(self, ev: UIEvent, *, chars: int = 0) -> None:
        """What every front-end does with a turn's events: the step's counts as the API reports
        them (`TurnStep`, `StepUsage` — `chars` the loop's streamed estimate between reports), the
        cache gone after a compaction, and the session's totals at the end. What a front-end adds on
        top — an exit code, a chat's error line — is its own."""
        if isinstance(ev, TurnStep):
            self.api_turn = ev.api_turn
            self.step_started(ev.context_used)
        elif isinstance(ev, StepUsage):
            self.step_usage(ev.usage, done=ev.done, chars=chars)
        elif isinstance(ev, CompactionProgress):
            # the summary's streamed chars against its expected length: never back, 99 until done
            self.progress = max(self.progress or 0, min(99, 100 * ev.chars // max(ev.expected, 1)))
        elif isinstance(ev, CompactionFinished):
            self.progress = None
            self.cached = 0  # a new prefix: nothing of it is in the cache yet, the next stand-in is the whole context
        elif isinstance(ev, ProgressUpdate):
            self.plan = ev.plan.line()
        elif isinstance(ev, ModeChanged):
            self.mode = ev.mode
        elif isinstance(ev, TurnFinished):
            self.ctx_used = ev.context_used
            self.tokens_in += ev.usage.total_input
            self.tokens_out += ev.usage.output_tokens
            self.cache_read += ev.usage.cache_read_input_tokens
            self.cost_usd += ev.cost_usd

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
    line has the arguments); every other — thinking, a permission wait, an auto-check, a
    compaction — is `…`. ('', '') when idle."""
    if not text:
        return "", ""
    if text.startswith("⏵"):
        return "⏵", text[1:].strip()
    return "…", text


def _seg_cwd(m: StatusModel) -> list[Seg]:
    # ✻ rather than the robbyrussell ➜: the bar must never be mistaken for the zsh prompt
    return [Seg("✻ ", "green", bold=True), Seg(m.cwd.name, "cyan")]


def _seg_git(m: StatusModel) -> list[Seg]:
    if not m.git_branch:
        return []
    segs = [Seg("git:(", "blue", bold=True), Seg(m.git_branch, "plain"), Seg(")", "red")]
    if m.git_dirty:
        segs.append(Seg("✗", "yellow", bold=True))
    return segs


def _seg_model(m: StatusModel) -> list[Seg]:
    return [Seg(m.model, "cyan", bold=True)] if m.model else []


def _seg_effort(m: StatusModel) -> list[Seg]:
    return [Seg(f"effort {m.effort}", "magenta", bold=True)] if m.effort else []


def _seg_turn(m: StatusModel) -> list[Seg]:
    # what the turn is doing (`… thinking…`, `⏵ executing Bash`) is not here: it is the prompt
    # block's row above the thinking line, with the current step's token count (`Repl._prompt_message`)
    if not (m.turn and m.activity):
        return []
    return [Seg(f"turn {m.turn}", "dim"), Seg(f" · {m.api_turn}", "dim")]


def _seg_queued(m: StatusModel) -> list[Seg]:
    return [Seg(f"{m.queued} queued", "yellow")] if m.queued else []


def _seg_context(m: StatusModel) -> list[Seg]:
    if not m.ctx_used:
        return []
    pct = m.ctx_pct
    # a bare percentage like Claude Code's bar; the absolute numbers only once it matters
    segs = [Seg(f"{pct:.0f}%", "yellow", bold=True)]
    if pct >= 80:
        segs.append(Seg(f" ({human_tokens(m.ctx_used)}/{human_tokens(m.ctx_limit)})", "dim"))
    return segs


def _seg_cost(m: StatusModel) -> list[Seg]:
    # the session's token totals are not here: `/usage` has them, and while a turn runs the
    # prompt block's row above the thinking line counts its current step (`Repl._prompt_message`). Not in the
    # default bar since 2026-12-21 (the user: a flat plan has no bill): a name `[status] segments` may still pick
    return [Seg(f"${m.cost_usd:.4f}", "dim")] if m.cost_usd else []


def _seg_muted(m: StatusModel) -> list[Seg]:
    return [Seg("🔇", "yellow")] if m.muted else []


def _seg_mcp(m: StatusModel) -> list[Seg]:
    if not m.mcp_total:
        return []
    ok = "dim" if m.mcp_ok == m.mcp_total else "yellow"
    return [Seg(f"mcp {m.mcp_ok}/{m.mcp_total}", ok)]


def _seg_session(m: StatusModel) -> list[Seg]:
    return [Seg(f"#{m.session_id[:8]}", "dim")] if m.session_id else []


# the toolbar's segments by name — what `[status] segments` picks from and orders (H27, 2026-12-20). One
# each; a part that has nothing (no branch, nothing queued) yields no rows, and takes no separator with it.
# Not a segment: the permission mode — the footer's first words under the toolbar are it, in its colour
# (the user, 2026-12-18: "yolo mode not needed in status line - it's already in footer").
SEGMENTS: dict[str, Callable[[StatusModel], list[Seg]]] = {
    "cwd": _seg_cwd,
    "git": _seg_git,
    "model": _seg_model,
    "effort": _seg_effort,
    "turn": _seg_turn,
    "queued": _seg_queued,
    "context": _seg_context,
    "muted": _seg_muted,
    "mcp": _seg_mcp,
    "session": _seg_session,
    "cost": _seg_cost,  # opt-in: a `[status] segments` name, not in the default bar
}
# the default bar — `SEGMENTS` without `cost` (2026-12-21, the user: "drop the billing cost from status bar");
# a config that names `cost` keeps it, by its own word
DEFAULT_SEGMENTS = tuple(name for name in SEGMENTS if name != "cost")


def segments(m: StatusModel, names: Sequence[str] = DEFAULT_SEGMENTS) -> list[Seg]:
    """The bar's segments, in `names`' order — the default list is the bar without the cost (2026-12-21), and a
    list naming every segment renders the bar as it had been (`test_a_configured_list_in_the_default_order_is_the_default_bar`)."""
    out: list[Seg] = []
    for name in names:
        part = SEGMENTS[name](m)
        if not part:
            continue
        if out:
            out.append(Seg(" ", "dim"))  # the separator: the bar's, not a segment's — a dropped part leaves no gap
        out.extend(part)
    return out


@dataclass
class StatusTheme:
    """Toolbar colours: `bg` paints the whole row ("" = the terminal's own background, the
    default), `styles` override segment colours by name (`_STYLES`). Values are prompt_toolkit
    style strings: `#rgb`, `#rrggbb`, `ansi…` palette names, Pygments colour names, optionally
    with attributes (`#0f0 bold`). `segments` is the user's own bar (H27, 2026-12-20): the names
    to show, in order — None, the bar as it has been."""

    bg: str = ""
    styles: dict[str, str] = field(default_factory=dict)
    segments: tuple[str, ...] | None = None

    @classmethod
    def from_toml(cls, data: dict[str, Any]) -> StatusTheme:
        """Parse the `[status]` table; ValueError on unknown keys, a segment not in `SEGMENTS`, or colours
        prompt_toolkit rejects (surfaced as ConfigError by the loader, so a typo never reaches the REPL)."""
        # lazy: config is imported by `metro --version`, which must not pay for prompt_toolkit
        from prompt_toolkit.styles import Style

        unknown = set(data) - {"bg", "segments", *_STYLES}
        if unknown:
            raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
        theme = cls()
        if "segments" in data:
            theme.segments = _segments_of(data["segments"])
        for key, value in data.items():
            if key == "segments":
                continue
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

    def toolbar_style(self, *, fg: str = "", bg: str = "", rules: dict[str, str] | None = None) -> BaseStyle:
        """`PromptSession(style=…)`: the toolbar's rule — the theme's background on the full-width
        toolbar row (`bg`, else the colour theme's ground when that has one), or plain text (no
        `reverse`) when neither — and, when the colour theme has a text colour or a ground, the
        base rule (`""`) that puts them under everything prompt_toolkit draws: the input block,
        the rules, the footer, the menus. `rules` are the caller's own class rules, merged in last
        — so they must not name the reserved keys (`""`, `bottom-toolbar`)."""
        from prompt_toolkit.styles import Style  # lazy: `metro --version` must not pay for prompt_toolkit

        merged = {"": " ".join(p for p in (fg, f"bg:{bg}" if bg else "") if p)} if fg or bg else {}
        merged["bottom-toolbar"] = f"bg:{self.bg or bg} noreverse" if self.bg or bg else "noreverse"
        merged.update(rules or {})
        return Style.from_dict(merged)

    def pt_style(self, name: str, *, bold: bool = False) -> str:
        """The override for `name` or its default; a segment's `bold` is added unless the override
        already says `bold` / `nobold` itself."""
        style = self.styles.get(name) or _STYLES[name]
        if bold and not {"bold", "nobold"} & set(style.split()):
            style = f"{style} bold" if style else "bold"
        return style


def _segments_of(value: Any) -> tuple[str, ...]:
    """`[status] segments`: a list of the segment names (`SEGMENTS`), the order to show them in — a name
    not there, or not a list, is refused (H27)."""
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError("segments must be a list of segment names")
    if not value:
        raise ValueError("segments must name at least one segment")  # an empty bar is a wrong list, not a wish
    unknown = [name for name in value if name not in SEGMENTS]
    if unknown:
        raise ValueError(f"segments: unknown {', '.join(repr(n) for n in unknown)} — the names: {', '.join(SEGMENTS)}")
    return tuple(value)


DEFAULT_THEME = StatusTheme()


def render_toolbar(m: StatusModel, *, theme: StatusTheme | None = None) -> list[tuple[str, str]]:
    """prompt_toolkit formatted text fragments for `bottom_toolbar`. The row background is not
    baked in here: `theme.toolbar_style()` paints the whole Window, fragments only colour text."""
    theme = theme or DEFAULT_THEME
    return [
        (theme.pt_style(s.style, bold=s.bold), s.text) for s in segments(m, DEFAULT_SEGMENTS if theme.segments is None else theme.segments)
    ]  # () is a bar of nothing, not the default


def render_telegram(m: StatusModel, now: float | None = None, *, chars: int = 0) -> str:
    """The live status text; `chars` is the running step's (`AgentLoop.streamed_chars`), for the
    step's output estimate — the same count the REPL's prompt block shows."""
    parts = [m.model] if m.model else []
    if m.turn:
        parts.append(f"turn {m.turn}")
    activity = m.activity_text(now)
    if activity:
        parts.append(activity)
    if m.ctx_used:
        parts.append(f"ctx {m.ctx_pct:.0f}%")
    tokens_in, tokens_out = m.step_counts(chars)
    # a count the API has not reported yet (Z.ai's message_start, a first request's context) is
    # left out, not shown as 0
    counts = [f"{word} {human_tokens(n)}" for word, n in zip(("in", "out"), (tokens_in, tokens_out), strict=True) if n]
    if counts:
        parts.append(" ".join(counts))
    if m.cost_usd:
        parts.append(f"${m.cost_usd:.4f}")
    return " · ".join(parts)


def metro_status(m: StatusModel | None, *, cwd: Path, mode: str, chars: int = 0) -> str:
    """The harness's own one-line status — the chat's `/metro_status` (its `/status` until 2026-12-19, when the
    user moved that name to the session's own answer): the live status text while a turn runs, else the idle
    line. One function for both front-ends: the same line from a REPL's session and a headless one."""
    if m is not None and m.activity:
        return render_telegram(m, chars=chars)
    return f"idle · cwd `{cwd}` · mode {mode}"


def status_facts(loop: Any, tasks: Sequence[str], *, activity: str = "", plan: str = "", queued: Sequence[str] | int = ()) -> list[str]:
    """What the harness knows of this moment for a `/status` question (`prompts.status_question` takes the
    list): the loop's (`AgentLoop.live_facts`: the running turn and its live step), then the front-end's own
    rows — what its status row says the turn does, the plan, the background tasks, what waits behind the turn
    (the REPL names its queue; a headless chat counts its own)."""
    facts = loop.live_facts()
    if activity:
        facts.append(f"the block's row says: {activity}")
    if plan:
        facts.append(f"the plan: {plan}")
    facts += [f"background task: {row}" for row in tasks if row != "no tasks"] or ["no background tasks"]
    if queued:
        if isinstance(queued, int):
            facts.append(f"queued behind the turn: {queued}")
        else:
            waiting = "; ".join(" ".join(item.split())[:80] for item in list(queued)[:5])
            facts.append(f"queued behind the turn ({len(queued)}): {waiting}")
    return facts
