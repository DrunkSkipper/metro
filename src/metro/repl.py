"""The REPL: one live prompt_toolkit prompt whose bottom toolbar is the status line.

The prompt stays up while a turn runs, at the bottom of the screen just above the toolbar. Turn
output goes through `patch_stdout`, so text scrolls *above* the prompt and the toolbar is always
the last line — no ANSI cursor tricks of our own, except `Printer._recolor`, which repaints a
finished call's `●` row from the cursor and ends at the same position. Enter during a turn queues
the input (prompt or command, FIFO, `/queue` lists it); Ctrl-C cancels the running turn; permission
asks are answered with y / n / a at the same prompt. Accepted prompts are echoed as bold `> `
lines (prompt_toolkit erases the input block on accept); Ctrl-O opens the full transcript
on the alternate screen (`transcript.py`); Ctrl-T floats the effort slider (`widgets.py`) over
the input block — modal while open: h / l / arrows move, Enter sets, Esc cancels, every other
key is swallowed. One `asyncio.run`.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import (
    Condition,
    renderer_height_is_known,
    to_filter,
    vi_navigation_mode,
)
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    ConditionalContainer,
    Float,
    FloatContainer,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.renderer import CPR_Support

from metro import __version__
from metro.app import (
    Runtime,
    build_runtime,
    build_skills,
    compose_prompt,
    expand_slash_skill,
    resume_runtime,
)
from metro.config import EFFORT_LEVELS, Config, metro_dir
from metro.render import Printer, safe_text
from metro.session import SessionError, find_session, format_usage, list_sessions
from metro.status import StatusModel, render_toolbar
from metro.transcript import render_transcript, show_transcript
from metro.types import LoopError, PermissionRequest, TurnFinished, TurnStep
from metro.widgets import effort_slider

COMMANDS = (
    "help",
    "mcp",
    "exit",
    "quit",
    "clear",
    "usage",
    "skills",
    "permissions",
    "model",
    "reload",
    "retry",
    "sessions",
    "resume",
    "compact",
    "queue",
    "effort",
    "keys",
)
PHASE_NOTE: dict[str, int] = {}
_EXIT = object()
_TRANSCRIPT = object()  # Ctrl-O: the prompt returns this to open the transcript view
_ARG_HINTS = {
    "compact": " [focus]",
    "model": " <id>",
    "resume": " [id]",
    "queue": " [clear]",
    "effort": " [level]",
    "keys": " [vi|emacs]",
}
_GLYPH = "› "  # noqa: RUF001 — the prompt glyph is intentional
_ASK_STYLE = "bold yellow"  # a prompt_toolkit style string: the question row is layout


def help_text() -> str:
    """Built from COMMANDS so the help cannot drift from the dispatch again."""
    names = " ".join(f"/{c}{_ARG_HINTS.get(c, '')}" for c in COMMANDS)
    return (
        f"commands: {names}; /<skill-name> args loads a skill; Enter during a turn queues the "
        "input (prompt or command) behind it and /queue acts on it at once; Ctrl-C cancels the "
        "turn together with the queue (or exits on an empty prompt); Ctrl-O opens the full "
        "transcript; Ctrl-T opens the effort slider (h/l, Enter, Esc); vim keys by default (Esc "
        "→ normal mode, j/k history; /keys emacs); Ctrl-D exits"
    )


@dataclass
class Command:
    name: str
    args: str


def parse_slash(text: str) -> Command | None:
    """`/name args` for a known command; None otherwise (maybe a skill, maybe a typo)."""
    if not text.startswith("/"):
        return None
    head, _, rest = text.partition("\n")
    name, _, args = head[1:].strip().partition(" ")
    if name in COMMANDS or name in PHASE_NOTE:
        return Command(name, (args + " " + rest).strip())
    return None


def file_history(path: str) -> Any:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return FileHistory(path)


class _ExitSignal(Exception):
    pass


class _TranscriptSignal(Exception):
    pass


class _BottomPromptSession[T](PromptSession[T]):
    """A prompt whose line sits just above the toolbar, at the bottom of the screen.

    prompt_toolkit's layout gives the input Window every spare row, so the prompt lands at the top
    of the layout with the toolbar far below. Here the input is capped at its own text height and
    an empty filler Window above it takes the spare rows: output written through `patch_stdout`
    (the renderer erases the layout from its top row and redraws it below the text) lands where
    the filler was, and prompt + toolbar stay at the bottom. The rules are Windows filled with
    `─`: the upper one sits inside the main input container, right above the input row, so the
    thinking line above it stays outside the outline; the lower one separates input and toolbar.
    The structure this relies on was verified against prompt_toolkit 3.0.53; a restructured
    upstream layout fails loudly here, at construction.
    """

    def __init__(
        self,
        *args: Any,
        rule_style: str = "dim",
        footer: Any = None,
        floats: list[Float] | None = None,
        **kwargs: Any,
    ) -> None:
        self.rule_style = rule_style  # read by _create_layout, which PromptSession.__init__ runs
        self.footer = footer  # formatted-text callable: the hint row under the toolbar
        self.floats = list(floats or [])  # drawn over the input block, from its bottom row up
        super().__init__(*args, **kwargs)

    def _rule(self) -> Window:
        return Window(char="─", style=self.rule_style, height=1, dont_extend_height=True)

    def _create_layout(self) -> Layout:
        layout = super()._create_layout()
        layout.current_window.dont_extend_height = to_filter(True)
        # Drawn only once the rows below the cursor are known: the CPR answer arrives one redraw
        # late, and a prompt drawn at the cursor first would jump a frame later. A terminal that
        # never answers is declared after CPR_TIMEOUT, and only then is the gate skipped.
        cpr_dead = Condition(lambda: get_app().renderer.cpr_support == CPR_Support.NOT_SUPPORTED)
        visible = renderer_height_is_known | cpr_dead
        outer = layout.container  # HSplit: [main input, toolbars..., bottom toolbar]
        main = outer.children[0]  # ConditionalContainer: the frame, or (default) the main input
        rows = main.alternative_content.content  # HSplit: [rows above the input, input, search]
        main.alternative_content.content = HSplit(
            [rows.children[0], self._rule(), *rows.children[1:]]
        )
        rows = [main, self._rule(), *outer.children[1:]]
        if self.footer is not None:
            rows.append(
                Window(
                    FormattedTextControl(self.footer, style="class:bottom-toolbar.text"),
                    height=1,
                    dont_extend_height=True,
                )
            )
        block = ConditionalContainer(HSplit(rows), visible)

        def filler_rows() -> int:
            """The filler's *preferred* height: the rows above the block. Live renders extend the
            filler anyway, but the done-state render on Enter uses preferred heights — with a
            preferred-0 filler it would redraw the block at the layout's top row, teleporting the
            accepted line upwards and erasing the free space."""
            app = get_app()
            try:
                above = app.renderer.rows_above_layout
            except Exception:
                return 0  # height unknown until the first CPR answer
            size = app.output.get_size()
            inner = block.preferred_height(size.columns, size.rows).preferred
            return max(0, size.rows - above - inner)

        # The floats live in the block's own FloatContainer, so `bottom=0` is "over the block's
        # bottom rows" whatever its height. (Not the filler: a float cannot leave the layout
        # region, and the filler is what is left of the screen once output has scrolled — often
        # nothing. Over the block, nothing scrolls and no output is covered.)
        block = FloatContainer(block, floats=self.floats)
        return Layout(HSplit([Window(height=filler_rows), block]), layout.current_window)


class Repl:
    def __init__(
        self,
        cfg: Config,
        cwd: Path,
        *,
        runtime: Runtime | None = None,
        out: TextIO | None = None,
        history: Any = None,
    ) -> None:
        self.cfg = cfg
        self.cwd = cwd
        self.out = out
        self.rt = runtime or build_runtime(cfg, cwd, on_activity=self._on_activity)
        pc = cfg.active_provider()
        self.model = StatusModel(
            cwd=cwd,
            session_id=self.rt.session.id,
            provider=pc.name,
            model=pc.model,
            effort=pc.effort,
            mode=cfg.permission_mode,
            ctx_limit=pc.context_limit,
        )
        # a resumed transcript already carries context, totals and turns: show them from the start
        self.model.resume_from(self.rt.loop)
        # The prompt's bottom toolbar is the status line; output must reach patch_stdout, so the
        # printer writes to whatever sys.stdout is at call time.
        self.printer = Printer(
            out,
            ask=self._ask,
            context_limit=pc.context_limit,
            code_theme=cfg.code_theme,
        )
        self.pending: PermissionRequest | None = None
        self.turn_task: asyncio.Task | None = None
        self.queue: deque[str] = deque()  # inputs waiting behind the running turn (FIFO)
        self.last_prompt: str | None = None
        self.exit_code = 0
        self.exiting = False
        self.serialize_prompts = False  # tests: wait for a turn before returning the next input
        self._tasks: set[asyncio.Task] = set()
        self._draft = ""  # typed text kept across the Ctrl-O detour
        self.effort_pick: int | None = None  # index into EFFORT_LEVELS while the slider is open
        self.theme = cfg.status
        # The toolbar Window carries `class:bottom-toolbar` (prompt_toolkit default: `reverse`):
        # the theme's style drops reverse video and, when it has a bg, paints the whole row.
        self.pt = _BottomPromptSession(
            self._prompt_message,  # callable: re-rendered on invalidate (the thinking line)
            multiline=True,
            history=history or file_history(str(metro_dir() / "history")),
            key_bindings=self._bindings(),
            editing_mode=EditingMode.VI if cfg.editing_mode == "vi" else EditingMode.EMACS,
            bottom_toolbar=(
                None if cfg.no_status else lambda: render_toolbar(self.model, theme=self.theme)
            ),
            style=self.theme.toolbar_style(),
            rule_style=self.theme.pt_style("dim"),
            footer=self._footer,
            floats=[self._effort_float()],
            enable_open_in_editor=False,
            erase_when_done=True,  # accepted prompts become `> ` lines; the block never lingers
        )
        # the slider covers the input row: no cursor blinking beside the box while it is open
        control = self.pt.app.layout.current_control
        assert isinstance(control, BufferControl)
        control.show_cursor = Condition(lambda: self.effort_pick is None)

    # -- bindings -----------------------------------------------------------------------

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()
        slider = Condition(lambda: self.effort_pick is not None)  # the effort popup is open
        plain = ~slider  # the bindings a modal popup must not let through

        @kb.add("enter", filter=plain)
        def _enter(event: Any) -> None:
            buf = event.app.current_buffer
            if buf.text.rstrip().endswith("\\"):  # backslash continuation
                buf.delete_before_cursor(1)
                buf.insert_text("\n")
            else:
                buf.validate_and_handle()

        @kb.add("escape", "enter", filter=plain)
        @kb.add("c-j", filter=plain)
        def _newline(event: Any) -> None:
            event.app.current_buffer.insert_text("\n")

        @kb.add("c-d", filter=plain)
        def _ctrl_d(event: Any) -> None:
            buf = event.app.current_buffer
            if buf.text.strip():
                buf.delete(1)
            else:
                event.app.exit(result=_EXIT)

        @kb.add("c-c", filter=plain)
        def _ctrl_c(event: Any) -> None:
            if self._running():
                self._cancel()
            elif event.app.current_buffer.text:
                event.app.current_buffer.reset()
            else:
                event.app.exit(result=_EXIT)

        @kb.add("c-o", filter=plain)
        def _ctrl_o(event: Any) -> None:
            event.app.exit(result=_TRANSCRIPT)  # the loop shows the transcript, then re-prompts

        # the effort slider, a popup over the input: Ctrl-T opens it (again: closes, nothing
        # applied); h / l / arrows move the pick, Enter sets it, Esc and Ctrl-C leave the level
        # as it was. Everything else is swallowed below.
        @kb.add("c-t")
        def _ctrl_t(event: Any) -> None:
            self._toggle_effort_slider()

        @kb.add("h", filter=slider)
        @kb.add("left", filter=slider)
        def _left(event: Any) -> None:
            self._slide_effort(-1)

        @kb.add("l", filter=slider)
        @kb.add("right", filter=slider)
        def _right(event: Any) -> None:
            self._slide_effort(1)

        @kb.add("home", filter=slider)
        def _first(event: Any) -> None:
            self._slide_effort(-len(EFFORT_LEVELS))  # clamped to the first stop

        @kb.add("end", filter=slider)
        def _last(event: Any) -> None:
            self._slide_effort(len(EFFORT_LEVELS))  # clamped to the last stop

        @kb.add("enter", filter=slider)
        def _set_slider(event: Any) -> None:
            self._confirm_effort()

        @kb.add("escape", filter=slider)
        @kb.add("c-c", filter=slider)
        def _cancel_slider(event: Any) -> None:
            self._cancel_effort_slider()

        @kb.add(Keys.Any, filter=slider)  # modal: nothing reaches the buffer behind the popup
        def _swallow(event: Any) -> None:
            pass

        # vim keys: in normal mode (Esc) j / k walk the history of a one-line prompt, as in zsh
        one_line = Condition(lambda: self.pt.app.current_buffer.document.line_count == 1) & plain

        @kb.add("j", filter=vi_navigation_mode & one_line)
        def _newer(event: Any) -> None:
            event.app.current_buffer.history_forward()

        @kb.add("k", filter=vi_navigation_mode & one_line)
        def _older(event: Any) -> None:
            event.app.current_buffer.history_backward()

        @kb.add("s-tab", filter=plain)
        def _shift_tab(event: Any) -> None:
            self._cycle_permission_mode()

        # Esc is vim's normal-mode key, so a permission ask is answered with y / n / a only
        pending = Condition(lambda: self.pending is not None) & plain
        for key, value in (("y", "allow"), ("n", "deny"), ("a", "always")):

            @kb.add(key, filter=pending)
            def _answer(event: Any, value: str = value) -> None:
                self._answer(value)

        return kb

    # -- plumbing -------------------------------------------------------------------------

    def _prompt_message(self) -> Any:
        """The prompt glyph, preceded by layout rows that must stay right above the input:
        a dim tail line of this turn's thinking (the full text is Ctrl-O away) and, while a
        permission ask is pending, the question itself — never a printed line, so it cannot
        be pushed around by anything that scrolls."""
        rows: list[tuple[str, str]] = []
        if line := self.printer.thinking_lines(shutil.get_terminal_size().columns - 2, 1):
            rows.append((self.theme.pt_style("dim"), f"✻ {line[0]}\n"))
        if self.pending is not None:
            rows.append((_ASK_STYLE, "  Allow? [y]es [n]o [a]lways (this session)\n"))
        if not rows:
            return _GLYPH
        return [*rows, ("", _GLYPH)]

    def _footer(self) -> Any:
        """The hint row under the toolbar, Claude Code style: `vim normal mode` first while vim's
        normal mode is active, then the permission mode with the keys that change it."""
        dim = self.theme.pt_style("dim")
        app = self.pt.app
        normal = (
            app.editing_mode == EditingMode.VI and app.vi_state.input_mode is InputMode.NAVIGATION
        )
        mode = self.model.mode
        text = {
            "auto": "⏵ auto mode · safe calls pass, the rest ask (y/n/a)",
            "ask": "⏵ ask mode · every risky call asks (y/n/a)",
            "yolo": "⏵ yolo mode · nothing asks",
        }.get(mode, f"⏵ {mode} mode")
        return [
            ("", "  "),
            *([("bold", "vim normal mode"), (dim, " · ")] if normal else []),
            ("ansibrightred" if mode == "yolo" else dim, text),
            (dim, " · Shift+Tab cycles · Ctrl-O transcript · Ctrl-T effort · /help"),
        ]

    def _cycle_permission_mode(self) -> None:
        """Shift+Tab: auto → ask → yolo → auto, for the rest of the session."""
        modes = ("auto", "ask", "yolo")
        mode = (
            modes[(modes.index(self.model.mode) + 1) % len(modes)]
            if self.model.mode in modes
            else "auto"
        )
        self.cfg = replace(self.cfg, permission_mode=mode)
        if self.rt.loop.permissions is not None:
            self.rt.loop.permissions.mode = mode
        self.model.mode = mode
        self._invalidate()

    def _effort_float(self) -> Float:
        """The effort slider as a full-width Float over the input block's bottom rows (it covers
        the input, the lower rule, the toolbar and the hint row; the upper rule and any thinking
        or permission row above stay visible — a float cannot reach into the scrolled output).
        A ConditionalContainer keeps it out of the layout while the slider is closed."""

        def picked() -> str:
            return EFFORT_LEVELS[self.effort_pick or 0]

        popup = effort_slider(EFFORT_LEVELS, picked, self.theme)
        open_ = Condition(lambda: self.effort_pick is not None)
        return Float(left=0, right=0, bottom=0, content=ConditionalContainer(popup, filter=open_))

    def _toggle_effort_slider(self) -> None:
        """Ctrl-T: open the slider at the current level, or close it without applying."""
        if self.effort_pick is not None:
            self.effort_pick = None
        else:
            current = self.model.effort
            self.effort_pick = EFFORT_LEVELS.index(current) if current in EFFORT_LEVELS else 0
        self._invalidate()

    def _slide_effort(self, delta: int) -> None:
        """h / l / arrows: move the pick (clamped to the ends); nothing is applied until Enter."""
        if self.effort_pick is not None:
            self.effort_pick = max(0, min(len(EFFORT_LEVELS) - 1, self.effort_pick + delta))
            self._invalidate()

    def _confirm_effort(self) -> None:
        """Enter: set the pick, close."""
        if self.effort_pick is not None:
            self._set_effort(EFFORT_LEVELS[self.effort_pick])
            self.effort_pick = None
        self._invalidate()

    def _cancel_effort_slider(self) -> None:
        """Esc / Ctrl-C: close; the level is whatever it was when the slider opened."""
        self.effort_pick = None
        self._invalidate()

    def _set_keys(self, mode: str) -> None:
        self.pt.app.editing_mode = EditingMode.VI if mode == "vi" else EditingMode.EMACS
        self.cfg = replace(self.cfg, editing_mode=mode)

    def _set_effort(self, level: str) -> None:
        if level not in EFFORT_LEVELS:
            self.printer.message(f"effort must be one of {', '.join(EFFORT_LEVELS)}")
            return
        self.rt.provider.effort = level  # read per request, so a running turn picks it up too
        self.model.effort = level
        self._invalidate()

    def _invalidate(self) -> None:
        app = getattr(self.pt, "app", None)
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    def _on_activity(self, text: str | None) -> None:
        self.model.set_activity(text)
        self._invalidate()

    def _color(self, text: str, code: str) -> str:
        return self.printer.colorize(code, text)

    def _running(self) -> bool:
        return self.turn_task is not None and not self.turn_task.done()

    def _cancel(self) -> None:
        if self._running():
            assert self.turn_task is not None
            self.turn_task.cancel()
            dropped = len(self.queue)
            self.queue.clear()
            self.model.queued = 0
            note = f"cancelled ({dropped} queued dropped)" if dropped else "cancelled"
            self.printer.message(self._color(note, "\x1b[2m"))

    async def _wait_idle(self) -> None:
        if self.turn_task is not None:
            await asyncio.gather(self.turn_task, return_exceptions=True)

    def _answer(self, value: str) -> None:
        req = self.pending
        if req is None:
            return
        if value == "always":
            policy = self.rt.loop.permissions
            if policy is not None:
                policy.grant(req.call)
        self.pending = None
        if not req.future.done():
            req.future.set_result(value != "deny")
        self._invalidate()

    async def _ask(self, req: PermissionRequest) -> bool:
        if not sys.stdin.isatty():
            return False  # the Printer has already explained; scripts never hang on a prompt
        self.pending = (
            req  # the question is a layout row right above the input (see _prompt_message)
        )
        self._invalidate()
        try:
            return await req.future
        finally:
            self.pending = None
            self._invalidate()

    # -- lifecycle ------------------------------------------------------------------------

    async def run(self) -> int:
        self._banner()
        try:
            for note in await self.rt.connect_mcp():
                self.printer.message(self._color(f"metro: {note}", "\x1b[2m"))
            self._refresh_mcp_status()
            while not self.exiting:
                if self.serialize_prompts:
                    await self._wait_idle()
                self.model.refresh_git()
                self.model.set_activity(None)
                self._invalidate()
                try:
                    text = await self._prompt()
                except _ExitSignal:
                    break
                except _TranscriptSignal:
                    await self._show_transcript()
                    continue
                if not text or not text.strip():
                    continue
                text = text.strip()
                self._echo(text)
                if self._running():
                    cmd = parse_slash(text)
                    if cmd is not None and cmd.name == "queue":
                        await self._command(cmd)  # manages the queue itself: acts now, mid-turn
                    else:
                        self._enqueue(text)
                    continue
                if await self._run_input(text, drain=False):
                    break
        finally:
            self.exiting = True
            if self._running():
                self._cancel()
            await self._wait_idle()
            await self.rt.aclose()
        return self.exit_code

    async def _prompt(self) -> str:
        if self.effort_pick is not None:
            self._cancel_effort_slider()  # the prompt ended under an open slider (a queued /exit)
        try:
            # raw=True: the proxy's default goes through Vt100_Output.write, which replaces every
            # ESC with '?', so the Printer's own ANSI printed as `?[2m…?[0m` (untrusted text is
            # stripped in render.safe_text instead)
            with patch_stdout(raw=True):
                result = await self.pt.prompt_async(default=self._draft)
        except (EOFError, KeyboardInterrupt):
            raise _ExitSignal from None
        self._draft = ""
        if result is _EXIT:
            raise _ExitSignal
        if result is _TRANSCRIPT:
            self._draft = self.pt.default_buffer.text  # what was typed survives the detour
            raise _TranscriptSignal from None
        return str(result)

    async def _show_transcript(self) -> None:
        """Ctrl-O: everything so far — prompts, full thinking, calls with results, the live turn."""
        text = render_transcript(
            self.rt.loop.messages,
            live_thinking=self.printer.thinking_all,
            live_text=self.printer.live_text,
        )
        await show_transcript(text, title=f" transcript · session {self.rt.session.id[:8]} ")

    def _start_turn(self, text: str) -> None:
        self.turn_task = asyncio.create_task(self._drain(text))

    def _enqueue(self, text: str) -> None:
        """Enter during a turn: the input waits behind it (prompt, skill or command alike)."""
        self.queue.append(text)
        self.model.queued = len(self.queue)
        self._invalidate()
        self.printer.message(self._color(f"  (queued #{len(self.queue)})", "\x1b[2m"))

    async def _drain(self, text: str) -> None:
        """The first input, then everything queued meanwhile, in order. This task *is* the turn
        task, so Ctrl-C cancels whatever runs here and the queue is dropped with it."""
        try:
            if await self._run_input(text, drain=True):
                self.exiting = True
            await self._drain_rest()
        finally:
            # even when an input raised: a stale queue would run on the next Enter, and the
            # toolbar would keep showing "N queued" at an idle prompt
            self.queue.clear()
            self.model.queued = 0
            self._invalidate()

    async def _drain_rest(self) -> None:
        """Run whatever was queued meanwhile; also what was typed during a compaction."""
        while self.queue and not self.exiting:
            item = self.queue.popleft()
            self.model.queued = len(self.queue)
            self._invalidate()
            if await self._run_input(item, drain=True):
                self.exiting = True
        app = self.pt.app  # queued /exit: the main loop is waiting at the prompt
        if self.exiting and app.is_running and app.future is not None and not app.future.done():
            app.exit(result=_EXIT)

    async def _run_input(self, text: str, *, drain: bool) -> bool:
        """One input: a slash command runs now, `/<skill> args` loads the skill, the rest is a
        turn — as a task from the prompt loop (the prompt stays live), inline from the drain.
        Returns True when the REPL should exit."""
        cmd = parse_slash(text)
        if cmd is not None:
            if cmd.name == "retry":
                if not self.last_prompt:
                    self.printer.message("nothing to retry")
                    return False
                self.printer.message("retrying the last prompt")
                text = self.last_prompt
            elif cmd.name == "compact":
                compactor = self.rt.loop.compactor
                if compactor is None:
                    self.printer.message("compaction is disabled (context limit 0)")
                elif compactor.split_index(self.rt.loop.messages) is None:
                    self.printer.message("nothing to compact yet")
                elif drain:
                    await self._compact(compactor, cmd.args)  # already inside the turn task
                else:
                    self.turn_task = asyncio.create_task(
                        self._compact_then_drain(compactor, cmd.args)
                    )
                return False
            else:
                return await self._command(cmd)
        elif text.startswith("/"):
            loaded = expand_slash_skill(self.rt, text)
            if loaded == text:
                self.printer.message(f"unknown command or skill: {text.split()[0]} — /help")
                return False
            text = loaded
        if drain:
            await self._turn(text)
        else:
            self._start_turn(text)
        return False

    async def _turn(self, text: str) -> None:
        self.last_prompt = text
        loop = self.rt.loop
        self.model.turn = loop.turn + 1
        self.model.api_turn = 0
        self.model.set_activity("streaming…")
        self._invalidate()
        ticker = asyncio.create_task(self._ticker())
        try:
            async for ev in loop.run_turn(text):
                if isinstance(ev, TurnStep):
                    self.model.api_turn = ev.api_turn
                elif isinstance(ev, TurnFinished):
                    u = ev.usage
                    self.model.ctx_used = ev.context_used
                    self.model.tokens_in += u.total_input
                    self.model.tokens_out += u.output_tokens
                    self.model.cache_read += u.cache_read_input_tokens
                    self.model.cost_usd += ev.cost_usd
                    if ev.cancelled:
                        self.exit_code = 130
                elif isinstance(ev, LoopError):
                    self.exit_code = 1
                await self.printer.handle(ev)
                self._invalidate()
        finally:
            ticker.cancel()
            self.model.stream_chars = 0
            self.model.set_activity(None)
            self._invalidate()

    async def _ticker(self) -> None:
        """Toolbar: elapsed seconds and streaming size; prompt_toolkit redraws on invalidation."""
        while True:
            await asyncio.sleep(0.25)
            self.model.stream_chars = self.printer.buffered_chars
            self._invalidate()

    # -- output helpers --------------------------------------------------------------------

    def _refresh_mcp_status(self) -> None:
        mcp = self.rt.mcp
        if mcp is None:
            self.model.mcp_ok = self.model.mcp_total = 0
            return
        self.model.mcp_total = len(mcp.status)
        self.model.mcp_ok = sum(1 for s in mcp.status.values() if s.state == "ok")
        self._invalidate()

    def _banner(self) -> None:
        pc = self.cfg.active_provider()
        self.printer.message(f"metro {__version__} · {pc.model} via {pc.name} · {self.cwd} · /help")
        if self.cfg.permission_mode == "yolo":
            self.printer.message(
                self.printer.colorize("\x1b[41m\x1b[1m", " yolo mode ")
                + self.printer.colorize("\x1b[31m", " every tool call runs without asking")
            )
        loaded = len(self.rt.skills)
        if loaded:
            self.printer.message(self._color(f"{loaded} skill(s) loaded (/skills)", "\x1b[2m"))

    def _echo(self, text: str) -> None:
        """An accepted input becomes a bold `> ` transcript line (queued and running alike)."""
        first, *rest = text.split("\n")
        lines = [self._color(f"> {first}", "\x1b[1m")]
        lines += [self._color(f"  {line}", "\x1b[1m") for line in rest]
        self.printer.message("\n".join(lines))

    # -- commands --------------------------------------------------------------------------

    async def _command(self, cmd: Command) -> bool:
        p = self.printer
        if cmd.name in ("exit", "quit"):
            self.exiting = True
            return True
        if cmd.name == "help":
            p.message(help_text())
        elif cmd.name == "clear":
            self.rt.session.append("session_end", reason="clear")
            await self._rebuild(build_runtime(self.cfg, self.cwd, on_activity=self._on_activity))
            p.message("started a new session")
        elif cmd.name == "usage":
            loop = self.rt.loop
            p.message(
                f"turns {loop.turn} · in {loop.usage.total_input} · out {loop.usage.output_tokens} "
                f"· cache {loop.usage.cache_read_input_tokens}"
                + (f" · ${loop.cost_usd:.4f}" if loop.cost_usd else "")
                + f" · ctx {self.model.ctx_pct:.0f}% · session {self.rt.session.id}"
            )
        elif cmd.name == "skills":
            for skill in self.rt.skills.all():
                flag = "  (slash only)" if skill.disable_model_invocation else ""
                p.message(
                    f"{skill.qualified_name} [{skill.source}] — {skill.description[:100]}{flag}"
                )
            if not len(self.rt.skills):
                p.message("no skills found")
        elif cmd.name == "permissions":
            info = self.rt.loop.permissions.describe()
            grants = ", ".join(info["session_grants"]) or "(none)"
            auto = getattr(self.rt.loop.permissions, "auto", None)
            classifier = (
                f" · classifier {auto.model}" if auto is not None and info["mode"] == "auto" else ""
            )
            p.message(f"mode {info['mode']}{classifier} · session grants: {grants}")
        elif cmd.name == "effort":
            if not cmd.args:
                p.message(
                    f"effort: {self.model.effort} · {' / '.join(EFFORT_LEVELS)} "
                    "(Ctrl-T opens the slider; applies from the next request)"
                )
            else:
                self._set_effort(cmd.args.strip())
                p.message(f"effort: {self.model.effort} (applies from the next request)")
        elif cmd.name == "keys":
            mode = cmd.args.strip() or self.cfg.editing_mode
            if cmd.args.strip() and mode not in ("vi", "emacs"):
                p.message("keys: vi or emacs")
            else:
                self._set_keys(mode)
                p.message(
                    f"keys: {mode}"
                    + ("  (Esc → normal mode, j/k history, h/l…)" if mode == "vi" else "")
                )
        elif cmd.name == "model":
            if not cmd.args:
                p.message(f"model: {self.rt.loop.model} (fast: {self.rt.loop.fast_model})")
            else:
                self.rt.loop.model = cmd.args
                self.model.model = cmd.args
                p.message(f"model set to {cmd.args} (the prompt cache resets on a model change)")
        elif cmd.name == "reload":
            skills = build_skills(self.cfg, self.cwd)
            for tool in self.rt.loop.tools:
                if tool.name == "Skill":
                    tool.registry = skills  # type: ignore[attr-defined]
            self.rt.skills = skills
            self.rt.loop.system = compose_prompt(self.cfg, self.cwd, skills=skills)
            p.message("reloaded instructions, memory index and skills (the prompt cache resets)")
        elif cmd.name == "queue":
            if cmd.args.strip() == "clear":
                dropped = len(self.queue)
                self.queue.clear()
                self.model.queued = 0
                p.message(self._color(f"queue cleared ({dropped} dropped)", "\x1b[2m"))
            elif self.queue:
                for i, item in enumerate(self.queue, 1):
                    p.message(f"{i}. {item}")
            else:
                p.message("queue is empty")
        elif cmd.name == "mcp":
            mcp = self.rt.mcp
            if mcp is None:
                p.message("MCP is disabled (--no-mcp)")
            elif not mcp.connected:
                p.message("MCP servers are not connected")
            else:
                for line in mcp.summary():
                    p.message(safe_text(line))  # server names and exception text are external
        elif cmd.name == "sessions":
            metas = list_sessions(cwd=self.cwd, limit=10)
            if not metas:
                p.message("no sessions for this directory")
            for m in metas:
                p.message(
                    f"{m.id} · {m.frontend} · {m.turns} turns · "
                    + format_usage(m.tokens_in, m.tokens_out, m.cache_read, m.cost_usd)
                    + (f" · {m.first_prompt}" if m.first_prompt else "")
                )
        elif cmd.name == "resume":
            try:
                meta = find_session(cmd.args or "latest", cwd=self.cwd if not cmd.args else None)
            except SessionError as e:
                p.message(f"cannot resume: {e}")
                return False
            await self._rebuild(
                resume_runtime(self.cfg, meta, cwd=self.cwd, on_activity=self._on_activity)
            )
            p.message(f"resumed {meta.id} ({len(self.rt.loop.messages)} messages)")
        else:
            p.message(f"/{cmd.name} arrives in phase {PHASE_NOTE[cmd.name]}")
        return False

    async def _compact_then_drain(self, compactor: Any, focus: str) -> None:
        await self._compact(compactor, focus)
        await self._drain_rest()  # input typed during compaction waits behind it, in order

    async def _compact(self, compactor: Any, focus: str) -> None:
        """Runs like a turn: the prompt stays up, Ctrl-C cancels through the same task."""
        self.model.set_activity("compacting")
        self._invalidate()
        try:
            async for ev in compactor.compact(self.rt.loop, focus=focus):
                await self.printer.handle(ev)
        except asyncio.CancelledError:
            self.printer.message(self._color("compaction cancelled", "\x1b[2m"))
        except Exception as e:
            self.printer.message(f"compaction failed: {e}")
        finally:
            self.model.ctx_used = self.rt.loop.context_used
            self.model.set_activity(None)
            self._invalidate()

    async def _rebuild(self, runtime: Runtime) -> None:
        """Swap in a fresh runtime: close the old one (MCP servers included), reconnect, rebind.

        A Ctrl-C landing mid-swap (a queued /clear reconnecting MCP servers) waits for the swap
        and then takes effect: a half-swapped runtime is worse than a late cancel."""
        inside_drain = self.turn_task is asyncio.current_task()  # a queued /clear runs there
        task = asyncio.ensure_future(self._swap(runtime, wait_idle=not inside_drain))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _swap(self, runtime: Runtime, *, wait_idle: bool) -> None:
        if wait_idle:  # from the prompt loop: let a running drain finish first
            await self._wait_idle()
        await self.rt.aclose()
        self.rt = runtime
        self.last_prompt = None
        self.model.session_id = self.rt.session.id
        self.model.tokens_in = self.model.tokens_out = self.model.cache_read = 0
        self.model.cost_usd = 0.0
        self.model.ctx_used = self.rt.loop.context_used
        self.model.turn = self.rt.loop.turn
        self.model.api_turn = 0
        for note in await self.rt.connect_mcp():
            self.printer.message(self._color(f"metro: {note}", "\x1b[2m"))
        self._refresh_mcp_status()
