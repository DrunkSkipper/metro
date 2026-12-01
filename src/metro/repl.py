"""The REPL: one live prompt_toolkit prompt whose bottom toolbar is the status line.

The prompt stays up while a turn runs, at the bottom of the screen just above the toolbar. Turn
output goes through `patch_stdout`, so text scrolls *above* the prompt and the toolbar is always
the last line — no ANSI cursor tricks of our own, except `Printer._recolor`, which repaints a
finished call's `●` row from the cursor and ends at the same position. Enter during a turn: a
prompt joins it (echoed at once, the model reads it with the next tool results), a command queues
behind it silently (FIFO, `/queue` lists it) — its bold `> ` line is printed when the drain
dispatches it; `! command` runs in the shell at once — the output in whole under its echoed
line — and the command with its output go to the model as the next prompt; during a turn it
queues like a command; Ctrl-C cancels the running turn; permission
asks are answered with y / n / a at the same prompt. Accepted prompts are echoed as bold `> `
lines (prompt_toolkit erases the input block on accept); Ctrl-O opens the full transcript
on the alternate screen (`transcript.py`); Ctrl-T floats the effort slider (`widgets.py`) over
the input block — modal while open: h / l / arrows move, Enter sets, Esc cancels, every other
key is swallowed. Typing `/` completes commands, skills and argument values: a list of up to
`COMPLETION_ROWS` rows between the thinking row and the input's upper rule (`completion.py`),
which pushes the scrolled output up while it is open; Tab / arrows pick, Enter runs what is in
the input. One `asyncio.run`.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sys
import time
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import (
    Condition,
    has_completions,
    is_done,
    renderer_height_is_known,
    to_filter,
    vi_navigation_mode,
)
from prompt_toolkit.formatted_text import StyleAndTextTuples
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
from prompt_toolkit.layout.containers import AnyContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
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
from metro.completion import SlashCompleter, Sources, completion_menu
from metro.config import EFFORT_LEVELS, Config, metro_dir
from metro.hooks import DEFAULT_TIMEOUT
from metro.prompts import SHELL_NOTE
from metro.render import Printer, safe_text
from metro.session import SessionError, find_session, format_usage, list_sessions
from metro.status import StatusModel, render_toolbar
from metro.theme import BUILT_INS
from metro.tools.agent import SubAgent
from metro.transcript import render_transcript_lines, rich_color_system, show_transcript, ui_color_depth
from metro.types import (
    LoopError,
    PermissionRequest,
    RetryScheduled,
    Role,
    TextBlock,
    TextDelta,
    TurnFinished,
    TurnStep,
)
from metro.widgets import agents_menu, effort_slider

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
    "theme",
    "agents",
    "btw",
    "save",
    "hooks",
)
PHASE_NOTE: dict[str, int] = {}
_EXIT = object()
_TRANSCRIPT = object()  # Ctrl-O: the prompt returns this to open the transcript view
_AGENT_HISTORY = object()  # Enter in the sub-agent menu: open that sub-agent's transcript
_CTRL_D_AGAIN_S = 3.0  # Ctrl-D on an empty prompt warns once; the second press within this quits
_ARG_HINTS = {
    "compact": " [focus]",
    "model": " <id>",
    "resume": " [name|id]",
    "save": " <name>",
    "queue": " [clear]",
    "effort": " [level]",
    "keys": " [vi|emacs]",
    "theme": " [name]",
    "btw": " <question>",
}
COMPLETION_ROWS = 6  # rows of the / popup above the input's rule (fewer when the list is shorter)
# one line per command for the completion popup; a command without one fails at startup
COMMAND_HELP = {
    "help": "list the commands and keys",
    "mcp": "MCP server status",
    "exit": "leave the REPL",
    "quit": "leave the REPL",
    "clear": "start a new session",
    "usage": "tokens, cost and context so far",
    "skills": "list the loaded skills",
    "permissions": "the permission mode and the session grants",
    "model": "show or set the model id",
    "reload": "reload instructions, memory index and skills",
    "retry": "run the last prompt again",
    "sessions": "recent sessions for this directory",
    "resume": "resume a session (the latest by default)",
    "compact": "summarise the transcript, optionally focusing on a topic",
    "queue": "list the prompts joining the turn and the inputs queued behind it",
    "effort": "show or set the effort level (Ctrl-T)",
    "keys": "show or set vi / emacs keys",
    "theme": "show or set the colour theme (for this session)",
    "agents": "the running sub-agents: select one, see its history, pause or cancel it (Ctrl-A)",
    "btw": "ask a side question outside the session, nothing kept",
    "save": "save the context here under a name (/resume <name> goes back to it)",
    "hooks": "the lifecycle hooks configured, per event",
}
_GLYPH = "› "  # noqa: RUF001 — the prompt glyph is intentional
_BLOCK = "class:metro-block"  # carries no rule: a Window with a style gets its whole area written
# the prompt outline's vim mode, in vim's own showmode words; prompt_toolkit's multiple-cursor
# insert and one-character replace are vim's insert and replace
_SHOWMODE = {
    InputMode.INSERT: "-- INSERT --",
    InputMode.INSERT_MULTIPLE: "-- INSERT --",
    InputMode.NAVIGATION: "-- NORMAL --",
    InputMode.REPLACE: "-- REPLACE --",
    InputMode.REPLACE_SINGLE: "-- REPLACE --",
}


def help_text() -> str:
    """Built from COMMANDS so the help cannot drift from the dispatch again."""
    names = " ".join(f"/{c}{_ARG_HINTS.get(c, '')}" for c in COMMANDS)
    return (
        f"commands: {names}; /<skill-name> args loads a skill; Tab completes commands, skills and "
        "argument values (↑/↓ or Tab cycle the popup, Enter runs what is in the input); Enter "
        "during a turn: a prompt joins it (echoed at once, the model reads it with the next tool "
        "results) and a command queues behind it, echoed when it runs; /queue lists both at once; "
        "! command runs in the shell here and now, its output in full, and the command with its "
        "output go to the model as your prompt; Ctrl-C kills it; /save <name> keeps the context "
        "here and /resume <name> goes back to it (a session id resumes that session); "
        "Ctrl-C cancels the turn together with the queue (or exits "
        "on an empty prompt); "
        "Ctrl-O opens the full transcript; Ctrl-T opens the effort slider (h/l, Enter, Esc); vim "
        "keys by default (Esc → normal mode, j/k history; /keys emacs); Ctrl-D exits"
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


def parse_shell(text: str) -> str | None:
    """`!command` / `! command`: the shell command to run directly, no model deciding it; None
    for the rest."""
    return text[1:].strip() if text.startswith("!") else None


_TIMING = re.compile(r"\[\d+\.\ds\]\Z")  # the bash tool's last line, `[{elapsed:.1f}s]` for the model


def shell_body(content: str) -> str:
    """A `! command`'s run without the bash tool's trailing timing line: the REPL prints its own
    duration row and the model need not read one."""
    return content[: -len(m.group())].strip("\n") if (m := _TIMING.search(content)) else content


def shell_prompt(command: str, output: str) -> str:
    """A `! command`'s run (`shell_body`) as the user's next prompt (`SHELL_NOTE`): the model
    reads the output."""
    return SHELL_NOTE.format(command=command, output=output)


def file_history(path: str) -> Any:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return FileHistory(path)


class _ExitSignal(Exception):
    pass


class _TranscriptSignal(Exception):
    pass


class _AgentHistorySignal(Exception):
    """The prompt returned `_AGENT_HISTORY`: show the sub-agent's transcript, then re-prompt."""

    pass


def painted(container: AnyContainer, style: str) -> None:
    """Give a Window (through a ConditionalContainer) a style, so prompt_toolkit writes its whole
    area: it writes no cell it was not asked for, and a Window with an empty `style` leaves the
    right side of its row on the terminal's own background — `_apply_style` fills an area only for
    a styled Window, and the base rule (`viewer_style`, `toolbar_style`) then colours the cells."""
    window = container.content if isinstance(container, ConditionalContainer) else container
    if isinstance(window, Window):
        window.style = style


class _BottomPromptSession[T](PromptSession[T]):
    """A prompt whose line sits just above the toolbar, at the bottom of the screen.

    prompt_toolkit's layout gives the input Window every spare row, so the prompt lands at the top
    of the layout with the toolbar far below. Here the input is capped at its own text height and
    an empty filler Window above it takes the spare rows: output written through `patch_stdout`
    (the renderer erases the layout from its top row and redraws it below the text) lands where
    the filler was, and prompt + toolbar stay at the bottom. The rules are Windows filled with
    `─`: the upper one sits inside the main input container, right above the input row, so the
    thinking line above it stays outside the outline; the lower one separates input and toolbar
    and carries vim's mode words at its left (`label`), as vim's showmode sits on its last line.
    The `/` popup (`menu`) is a row of that container between the thinking row and the upper
    rule, so it grows with the block and the output above gives way. The structure this relies
    on was verified against prompt_toolkit 3.0.53; a restructured upstream layout fails loudly
    here, at construction.
    """

    def __init__(
        self,
        *args: Any,
        rule_style: str = "dim",
        footer: Any = None,
        floats: list[Float] | None = None,
        menu: AnyContainer | None = None,
        agents_bar: AnyContainer | None = None,
        label: Any = None,
        **kwargs: Any,
    ) -> None:
        self.rule_style = rule_style  # read by _create_layout, which PromptSession.__init__ runs
        self.footer = footer  # formatted-text callable: the hint row under the toolbar
        self.floats = list(floats or [])  # drawn over the input block, from its bottom row up
        self.menu = menu  # the completion popup, a row of the block above the upper rule
        self.agents_bar = agents_bar  # a row under the hint row, while sub-agents are in flight
        self.label = label  # formatted-text callable: the words over the lower rule, at its left
        super().__init__(*args, **kwargs)

    def _rule(self, label: Any = None) -> Window:
        """A row of `─`. With `label`, its text is written over the fill at the left and the fill
        runs on to the right edge: prompt_toolkit paints the `char` area before the body, and the
        label's own style comes last (`nodim` lifts the words off the rule's dim)."""
        content = FormattedTextControl(label) if label is not None else None
        return Window(content, char="─", style=self.rule_style, height=1, dont_extend_height=True)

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
        prompt_rows, *rest = rows.children
        # the `/` popup, when there is one, is a row between the thinking row and the upper rule
        main.alternative_content.content = HSplit([prompt_rows, *([self.menu] if self.menu is not None else []), self._rule(), *rest])
        # prompt_toolkit's completion menus float at the cursor *inside* this container — two
        # rows tall here, so they would show one clipped row over the upper rule. The REPL draws
        # its own as a row of the container instead (Repl._completion_menu).
        menus = (CompletionsMenu, MultiColumnCompletionsMenu)
        main.alternative_content.floats = [f for f in main.alternative_content.floats if not isinstance(f.content, menus)]
        # the theme's ground under every row of the block: prompt_toolkit writes no cell it was not
        # asked for, and a Window with an empty `style` leaves the right side of its row on the
        # terminal's own background — the input row, the thinking and search rows
        for container in (prompt_rows, *rest):
            painted(container, _BLOCK)
        rows = [main, self._rule(self.label), *outer.children[1:]]
        if self.footer is not None:
            rows.append(
                Window(
                    FormattedTextControl(self.footer, style="class:bottom-toolbar.text"),
                    height=1,
                    dont_extend_height=True,
                )
            )
        if self.agents_bar is not None:
            rows.append(self.agents_bar)  # under the hint row: the mode row, then the sub-agents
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
        self.rt.loop._on_activity = self._on_activity  # an injected runtime (tests) reports too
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
            theme=cfg.theme,
            ground=True,  # the theme's text colour and ground under every printed row
        )
        self.pending: PermissionRequest | None = None
        self.turn_task: asyncio.Task | None = None
        self.in_shell = False  # a `! command` is running: the turn task is not the loop's yet
        self.btw_tasks: set[asyncio.Task[None]] = set()  # side questions beside a turn
        self.queue: deque[str] = deque()  # inputs waiting behind the running turn (FIFO)
        self._ctrl_d_at = 0.0  # the first Ctrl-D on an empty prompt: a warning, not an exit
        self.last_prompt: str | None = None
        self.exit_code = 0
        self.exiting = False
        self.serialize_prompts = False  # tests: wait for a turn before returning the next input
        self._tasks: set[asyncio.Task] = set()
        self._draft = ""  # typed text kept across the Ctrl-O detour
        self.effort_pick: int | None = None  # index into EFFORT_LEVELS while the slider is open
        self.agents_pick: int | None = None  # index into the sub-agents in flight while the menu is
        self._agent_history: SubAgent | None = None  # the one Enter opened, for the detour
        self.rt.agents.on_change = self._agents_changed  # the bar, the menu: redraw on every change
        self.theme = cfg.status  # the toolbar's [status] theme; the colours' theme is printer.theme
        self._input_control: BufferControl | None = None  # set once the prompt exists
        self._sessions: list[tuple[str, str]] | None = None  # /resume choices, read once per prompt
        self._injected_raw: dict[str, str] = {}  # an injected prompt → what was typed (/queue shows)
        self.completer = SlashCompleter(
            Sources(
                # alphabetical like the skills: /help's order is not one a user can guess
                commands={c: COMMAND_HELP[c] for c in sorted(COMMANDS)},
                arg_hints=_ARG_HINTS,
                skills=lambda: [(s.qualified_name, s.description) for s in self.rt.skills.all()],
                sessions=self._session_choices,
                models=self._model_choices,
                levels=EFFORT_LEVELS,
                themes=tuple(BUILT_INS) + tuple(cfg.themes),
            )
        )
        # The toolbar Window carries `class:bottom-toolbar` (prompt_toolkit default: `reverse`):
        # the style drops reverse video, paints the toolbar row with the theme's ground and puts
        # the colour theme's text colour and ground under the whole block (`_ui_style`).
        self.pt = _BottomPromptSession(
            self._prompt_message,  # callable: re-rendered on invalidate (the thinking line)
            multiline=True,
            history=history or file_history(str(metro_dir() / "history")),
            key_bindings=self._bindings(),
            editing_mode=EditingMode.VI if cfg.editing_mode == "vi" else EditingMode.EMACS,
            bottom_toolbar=(None if cfg.no_status else lambda: render_toolbar(self.model, theme=self.theme)),
            style=self._ui_style(),
            color_depth=ui_color_depth(),  # the theme's hex comes out whole, as the Printer's
            rule_style=self.theme.pt_style("dim"),
            footer=self._footer,
            label=self._showmode,
            floats=[self._effort_float(), self._agents_float()],
            menu=self._completion_menu(),
            agents_bar=self._agents_bar_widget(),
            completer=self.completer,
            # only `/` inputs complete: ordinary typing never spawns a completer task
            complete_while_typing=self._slash_input(),
            reserve_space_for_menu=0,  # prompt_toolkit's menu is dropped; the popup is a block row
            enable_open_in_editor=False,
            erase_when_done=True,  # accepted prompts become `> ` lines; the block never lingers
        )
        # the slider covers the input row: no cursor blinking beside the box while it is open
        control = self.pt.app.layout.current_control
        assert isinstance(control, BufferControl)
        self._input_control = control
        control.show_cursor = Condition(lambda: self.effort_pick is None)
        # any edit disarms the Ctrl-D warning: the exit takes two presses with nothing typed
        # between them, also when what was typed was deleted again
        self.pt.default_buffer.on_text_changed += self._disarm_ctrl_d

    # -- bindings -----------------------------------------------------------------------

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()
        slider = Condition(lambda: self.effort_pick is not None)  # the effort popup is open
        agents = Condition(lambda: self.agents_pick is not None)  # the sub-agent menu is open
        plain = ~slider & ~agents  # the bindings a modal popup must not let through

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
            self._ctrl_d(event.app.current_buffer, event.app)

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

        # the sub-agent menu, a popup over the input: Ctrl-A (or /agents) opens it; j / k move
        # the pick, Enter opens that sub-agent's transcript, p pauses or resumes it, x cancels
        # it, Esc and Ctrl-C close it. Everything else is swallowed below.
        @kb.add("c-a", filter=~slider)
        def _ctrl_a(event: Any) -> None:
            self._toggle_agents_menu()

        @kb.add("j", filter=agents)
        @kb.add("down", filter=agents)
        def _agents_down(event: Any) -> None:
            self._agents_move(1)

        @kb.add("k", filter=agents)
        @kb.add("up", filter=agents)
        def _agents_up(event: Any) -> None:
            self._agents_move(-1)

        @kb.add("enter", filter=agents)
        def _agents_enter(event: Any) -> None:
            self._agents_history(event.app)

        @kb.add("p", filter=agents)
        def _agents_pause(event: Any) -> None:
            self._agents_pause()

        @kb.add("x", filter=agents)
        def _agents_cancel(event: Any) -> None:
            self._agents_cancel()

        @kb.add("escape", filter=agents)
        @kb.add("c-c", filter=agents)
        def _agents_close(event: Any) -> None:
            self.agents_pick = None
            self._invalidate()

        @kb.add(Keys.Any, filter=agents)  # modal: nothing reaches the buffer behind the popup
        def _swallow_agents(event: Any) -> None:
            pass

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

        # vim keys: in normal mode (Esc) j / k walk the history of a one-line prompt, as in zsh;
        # with the completion popup open they move in the list instead (prompt_toolkit's own
        # navigation-mode bindings, which the two below would otherwise shadow)
        one_line = Condition(lambda: self.pt.app.current_buffer.document.line_count == 1) & plain & ~has_completions

        @kb.add("j", filter=vi_navigation_mode & one_line & ~agents)
        def _newer(event: Any) -> None:
            event.app.current_buffer.history_forward()

        @kb.add("k", filter=vi_navigation_mode & one_line & ~agents)
        def _older(event: Any) -> None:
            event.app.current_buffer.history_backward()

        @kb.add("s-tab", filter=plain)
        def _shift_tab(event: Any) -> None:
            self._cycle_permission_mode()

        # completion popup: Esc closes it in emacs mode and restores the typed word (vim's Esc
        # is normal mode, where j / k and the arrows move in the list); Backspace inside a `/`
        # input re-completes the shorter word — prompt_toolkit itself just closes the list. Insert
        # mode only: vim's normal mode keeps its own Backspace (cursor left)
        emacs = Condition(lambda: self.pt.app.editing_mode == EditingMode.EMACS)

        @kb.add("escape", filter=emacs & has_completions)
        def _cancel_completion(event: Any) -> None:
            event.app.current_buffer.cancel_completion()

        @kb.add("backspace", filter=self._slash_input() & ~vi_navigation_mode & plain)
        def _backspace(event: Any) -> None:
            buf = event.app.current_buffer
            buf.save_to_undo_stack()
            buf.delete_before_cursor(event.arg)
            buf.start_completion()

        # Esc is vim's normal-mode key, so a permission ask is answered with y / n / a only
        pending = Condition(lambda: self.pending is not None) & plain
        for key, value in (("y", "allow"), ("n", "deny"), ("a", "always")):

            @kb.add(key, filter=pending)
            def _answer(event: Any, value: str = value) -> None:
                self._answer(value)

        return kb

    # -- plumbing -------------------------------------------------------------------------

    def _ui_style(self) -> Any:
        """prompt_toolkit's style for the prompt block: the `[status]` toolbar rule and, under
        it, the colour theme's text colour and ground — the base rule of `toolbar_style`. `/theme`
        assigns the result to `app.style`; the app reads its style per render, so the swap is live."""
        t = self.printer.theme
        return self.theme.toolbar_style(fg=t.fg, bg=t.bg)

    def _prompt_message(self) -> Any:
        """The prompt glyph, preceded by layout rows that must stay right above the input:
        a dim tail line of this turn's thinking (the full text is Ctrl-O away) and, while a
        permission ask is pending, the question itself — never a printed line, so it cannot
        be pushed around by anything that scrolls."""
        rows: list[tuple[str, str]] = []
        if line := self.printer.thinking_lines(shutil.get_terminal_size().columns - 2, 1):
            rows.append((self.theme.pt_style("dim"), f"✻ {line[0]}\n"))
        if self.pending is not None:
            question = self.printer.theme.warn_style  # a prompt_toolkit style string, not ANSI
            rows.append((question, "  Allow? [y]es [n]o [a]lways (this session)\n"))
        if not rows:
            return _GLYPH
        return [*rows, ("", _GLYPH)]

    def _showmode(self) -> StyleAndTextTuples:
        """Vim's mode in vim's own showmode words, written over the lower rule of the outline at
        its left — vim puts them on its last line, the one above the ruler; nothing under emacs,
        where the rule stays plain. The words are bold and not dim: the rule's style is the
        window's, the fragment's own comes last."""
        app = self.pt.app
        words = _SHOWMODE.get(app.vi_state.input_mode) if app.editing_mode == EditingMode.VI else None
        if not words:
            return []
        return [("", "─ "), ("bold nodim", words), ("", " ")]

    def _footer(self) -> Any:
        """The hint row under the toolbar, Claude Code style: the permission mode with the keys
        that change it — auto yellow (a classifier decides), yolo bright red (nothing asks), ask
        dim. Vim's mode is not here: it sits in the outline (`_showmode`)."""
        dim = self.theme.pt_style("dim")
        mode = self.model.mode
        text = {
            "auto": "⏵ auto mode",
            "ask": "⏵ ask mode · every risky call asks (y/n/a)",
            "yolo": "⏵ yolo mode · nothing asks",
        }.get(mode, f"⏵ {mode} mode")
        colour = {"auto": self.theme.pt_style("yellow"), "yolo": "ansibrightred"}.get(mode, dim)
        return [
            ("", "  "),
            (colour, text),
            (dim, " · Shift+Tab cycles · Ctrl-O transcript · Ctrl-T effort · /help"),
        ]

    def _cycle_permission_mode(self) -> None:
        """Shift+Tab: auto → ask → yolo → auto, for the rest of the session."""
        modes = ("auto", "ask", "yolo")
        mode = modes[(modes.index(self.model.mode) + 1) % len(modes)] if self.model.mode in modes else "auto"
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

    def _completion_menu(self) -> AnyContainer:
        """The slash-command popup (`completion.py`) as a row of the input block between the
        thinking row and the upper rule, up to `COMPLETION_ROWS` tall: the block grows by the
        list's height, so the typed line, its cursor and the status rows stay put and the
        scrolled output above moves up while the list is open — and, a terminal being unable to
        unscroll, blank rows stay there after it closes, until the next output. Not a `Float`
        over those rows: a float cannot leave the layout region, which ends where the output
        begins. Shown only while the input has the focus, the list is open and no effort slider
        covers the block; prompt_toolkit's own menu floats at the cursor inside the input
        container and is dropped in `_create_layout`."""

        def focused() -> bool:
            control = self._input_control
            return control is not None and get_app().layout.current_control is control

        popup = completion_menu(self.theme, max_rows=COMPLETION_ROWS)
        slider = Condition(lambda: self.effort_pick is None)
        open_ = Condition(focused) & has_completions & ~is_done & slider
        return ConditionalContainer(popup, filter=open_)

    def _slash_input(self) -> Condition:
        """A one-line `/` input: what completes while typing (ordinary typing never spawns a
        completer task) and the only text Backspace re-completes."""

        def check() -> bool:
            text = self.pt.default_buffer.text
            return text.startswith("/") and "\n" not in text

        return Condition(check)

    def _session_choices(self) -> list[tuple[str, str]]:
        """`/resume` values: the contexts saved in this session, then `latest` and the recent
        sessions of this directory. The scan reads whole transcripts, so it runs in a thread once
        per prompt (`_load_sessions`), never on the keystroke: until it lands the list is empty
        (the hint still offers `latest`)."""
        if self._sessions is None:
            self._sessions = []
            self._load_sessions()
        saved = [(name, f"saved context · {len(m)} messages") for name, m in self.rt.loop.checkpoints.items()]
        return [*saved, *self._sessions]

    def _load_sessions(self) -> None:
        """Scan the sessions off the loop's thread; the result lands in `_sessions` for the next
        keystroke — unless the prompt changed meanwhile (`_sessions` was reset), then it is
        dropped and the next keystroke starts a fresh scan."""

        def choices() -> list[tuple[str, str]]:
            return [(m.id, f"{m.turns} turns · {m.first_prompt[:40]}") for m in list_sessions(cwd=self.cwd, limit=8)]

        async def load() -> None:
            found = await asyncio.to_thread(choices)
            if self._sessions is not None:  # not reset while scanning
                self._sessions = found
                self._invalidate()

        try:
            task = asyncio.create_task(load())
        except RuntimeError:  # no running loop (a sync caller): scan now, as before
            self._sessions = choices()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _model_choices(self) -> list[str]:
        """`/model` values: the configured models of the active provider and the priced ones."""
        pc = self.cfg.active_provider()
        names = {pc.model, pc.fast_model, pc.auto_mode_model, *self.cfg.prices}
        return sorted(n for n in names if n)

    def _toggle_effort_slider(self) -> None:
        """Ctrl-T: open the slider at the current level, or close it without applying."""
        if self.effort_pick is not None:
            self.effort_pick = None
        else:
            self.agents_pick = None  # one popup at a time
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

    # -- sub-agents: the bar under the hint row, the control menu ------------------------------------

    def _agents_changed(self) -> None:
        """The registry changed (a sub-agent appeared, moved state or finished): the pick stays on
        a record that is still in flight, or the menu closes with the last one."""
        active = self.rt.agents.active
        if self.agents_pick is not None and self.agents_pick >= len(active):
            self.agents_pick = 0 if active else None
        self._invalidate()

    def _agents_bar_widget(self) -> AnyContainer:
        """One row under the hint row, only while sub-agents are in flight — a ConditionalContainer
        keeps it out of the layout otherwise, so the block is exactly as tall as its rows."""
        row = Window(FormattedTextControl(self._agents_bar), height=1, dont_extend_height=True, style=_BLOCK)
        return ConditionalContainer(row, filter=Condition(lambda: bool(self.rt.agents.active)))

    def _agents_bar(self) -> StyleAndTextTuples:
        """Each sub-agent in flight: its state glyph, number, description, steps and age; then the
        menu's key. Styled with the colour theme (hex strings are prompt_toolkit styles too)."""
        t = self.printer.theme
        out: StyleAndTextTuples = [("", "  ")]
        for i, rec in enumerate(self.rt.agents.active):
            glyph, style = _agent_glyph(rec, t)
            out.append((t.dim, " · " if i else ""))
            out += [
                (style, f"{glyph} {rec.id} {rec.description[:40]}".rstrip()),
                (t.dim, f"  {rec.state} · {rec.steps} steps · {_age(rec.started)}"),
            ]
        out.append((t.dim, "   Ctrl-A manage"))
        return out

    def _agents_float(self) -> Float:
        """The sub-agent menu as a full-width Float over the input block's bottom rows, like the
        effort slider: as tall as its rows (the title, one per sub-agent, the key hint)."""
        popup = agents_menu(self._agents_menu_rows, self.printer.theme.dim)
        open_ = Condition(lambda: self.agents_pick is not None)
        return Float(left=0, right=0, bottom=0, content=ConditionalContainer(popup, filter=open_))

    def _agents_menu_rows(self) -> list[StyleAndTextTuples]:
        t = self.printer.theme
        rows: list[StyleAndTextTuples] = []
        for i, rec in enumerate(self.rt.agents.active):
            glyph, style = _agent_glyph(rec, t)
            mark = "reverse" if i == self.agents_pick else style
            rows.append(
                [
                    (mark, f" {glyph} {rec.id}  {rec.description[:56]}".ljust(66)),
                    (mark, f" {rec.state} · {rec.steps} steps · {_age(rec.started)} "),
                ]
            )
        return rows

    def _toggle_agents_menu(self) -> None:
        """Ctrl-A / `/agents`: open the menu on the first sub-agent in flight, or close it."""
        if self.agents_pick is not None:
            self.agents_pick = None
        elif self.rt.agents.active:
            self.effort_pick = None  # one popup at a time
            self.agents_pick = 0
        else:
            self.printer.message("no sub-agents running")
        self._invalidate()

    def _agents_selected(self) -> SubAgent | None:
        active = self.rt.agents.active
        if self.agents_pick is None or self.agents_pick >= len(active):
            return None
        return active[self.agents_pick]

    def _agents_move(self, delta: int) -> None:
        """j / k: move the pick, clamped to the ends."""
        if self.agents_pick is not None:
            self.agents_pick = max(0, min(len(self.rt.agents.active) - 1, self.agents_pick + delta))
            self._invalidate()

    def _agents_pause(self) -> None:
        """p: a running one is paused (no step starts until resumed), a paused one resumes."""
        rec = self._agents_selected()
        if rec is None:
            return
        done = self.rt.agents.resume(rec.id) if rec.state == "paused" else self.rt.agents.pause(rec.id)
        if not done:
            self.printer.message(f"sub-agent {rec.id} is {rec.state}: nothing to pause or resume")

    def _agents_cancel(self) -> None:
        """x: stop it — its call answers with an error, the parent goes on."""
        rec = self._agents_selected()
        if rec is not None:
            self.rt.agents.cancel(rec.id)

    def _agents_history(self, app: Any) -> None:
        """Enter: that sub-agent's transcript in the viewer (the Ctrl-O detour's path), after the
        prompt returns; the pick closes, the draft survives like Ctrl-O's."""
        rec = self._agents_selected()
        if rec is None or rec.loop is None:
            return
        self._agent_history = rec
        self.agents_pick = None
        app.exit(result=_AGENT_HISTORY)

    async def _show_agent_history(self) -> None:
        """A sub-agent's transcript so far — its prompt, thinking, calls and results — in the
        viewer; q returns to the prompt (the turn, and the sub-agent, ran on meanwhile)."""
        rec, self._agent_history = self._agent_history, None
        if rec is None or rec.loop is None:
            return
        lines = render_transcript_lines(
            rec.loop.messages,
            color=rich_color_system(),
            code_theme=self.printer.code_theme,
            theme=self.printer.theme,
        )
        await show_transcript(
            lines,
            title=f" sub-agent {rec.id} · {rec.description[:48]} ",
            theme=self.printer.theme,
        )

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

    def _disarm_ctrl_d(self, buffer: Any) -> None:
        self._ctrl_d_at = 0.0

    def _ctrl_d(self, buffer: Any, app: Any) -> None:
        """EOF on the prompt: a character when there is text, otherwise a warning first — the
        second press within `_CTRL_D_AGAIN_S` quits; any edit disarms (`_disarm_ctrl_d`), so an
        exit a slip of the finger started does not happen."""
        if buffer.text.strip():
            self._ctrl_d_at = 0.0
            buffer.delete(1)
        elif time.monotonic() - self._ctrl_d_at < _CTRL_D_AGAIN_S:
            app.exit(result=_EXIT)
        else:
            self._ctrl_d_at = time.monotonic()
            self.printer.message(self._color("press Ctrl-D again to quit", self.printer.theme.dim_code))
            app.invalidate()

    def _running(self) -> bool:
        turn = self.turn_task is not None and not self.turn_task.done()
        return turn or bool(self.btw_tasks)

    def _cancel(self) -> None:
        if self._running():
            for t in self.btw_tasks:  # a side question goes with the turn it was asked beside
                t.cancel()
            if self.turn_task is not None and not self.turn_task.done():
                self.turn_task.cancel()
            dropped = len(self.queue) + len(self.rt.loop.pending_injections)
            self.queue.clear()
            self.rt.loop.clear_injections()  # a clarification is dropped with the turn it joined
            self._injected_raw.clear()
            self.model.queued = 0
            note = f"cancelled ({dropped} queued dropped)" if dropped else "cancelled"
            self.printer.message(self._color(note, self.printer.theme.dim_code))

    async def _wait_idle(self) -> None:
        tasks = [t for t in (self.turn_task, *self.btw_tasks) if t is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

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
        self.pending = req  # the question is a layout row right above the input (see _prompt_message)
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
                self.printer.message(self._color(f"metro: {note}", self.printer.theme.dim_code))
            for note in await self.rt.session_start():
                self.printer.message(self._color(f"metro: {note}", self.printer.theme.dim_code))
            self._refresh_mcp_status()
            while not self.exiting:
                if self.serialize_prompts:
                    await self._wait_idle()
                self.model.refresh_git()
                if not self._running():
                    self.model.set_activity(None)  # a turn still running keeps its indicator
                self._sessions = None  # /resume completes the sessions as they are now
                self._invalidate()
                try:
                    text = await self._prompt()
                except _ExitSignal:
                    break
                except _TranscriptSignal:
                    await self._show_transcript()
                    continue
                except _AgentHistorySignal:
                    await self._show_agent_history()
                    continue
                if not text or not text.strip():
                    continue
                text = text.strip()
                if self._running():
                    await self._submit_during_turn(text)
                    continue
                self._echo(text)
                if await self._run_input(text, drain=False):
                    break
        finally:
            self.exiting = True
            if self._running():
                self._cancel()
            await self._wait_idle()
            await self.rt.session_end()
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
        if result is _AGENT_HISTORY:
            self._draft = self.pt.default_buffer.text
            raise _AgentHistorySignal from None
        return str(result)

    async def _show_transcript(self) -> None:
        """Ctrl-O: everything so far — prompts, full thinking, calls with results, the live turn,
        refreshed while the viewer is open. The Printer's writes wait behind it (`suspend`): the
        viewer owns the terminal, and a row written now would land on it."""

        def lines_now() -> list[StyleAndTextTuples]:
            return render_transcript_lines(
                self.rt.loop.messages,
                live_thinking=self.printer.uncommitted_thinking,
                live_text=self.printer.live_text,
                color=rich_color_system(),
                code_theme=self.printer.code_theme,  # `/theme` may have changed it since startup
                theme=self.printer.theme,
            )

        self.printer.suspend()
        try:
            await show_transcript(
                lines_now(),
                title=f" transcript · session {self.rt.session.id[:8]} ",
                theme=self.printer.theme,
                refresh=lines_now,
            )
        finally:
            self.printer.resume()

    def _start_turn(self, text: str) -> None:
        self.turn_task = asyncio.create_task(self._drain(text))

    def _enqueue(self, text: str) -> None:
        """Enter during a turn: a command waits behind it — silently. The toolbar counts it; its
        `> ` line is printed when the drain dispatches it, so a command dropped with the queue
        never was in the transcript. Without a toolbar (`--no-status`) the count is the one line
        printed, or Enter would give no sign at all. A prompt is not queued: it joins the turn
        (`_inject`)."""
        self.queue.append(text)
        self.model.queued = len(self.queue)
        self._invalidate()
        if self.cfg.no_status:
            self.printer.message(self._color(f"  (queued #{len(self.queue)})", self.printer.theme.dim_code))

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
        """Run whatever was queued meanwhile; also what was typed during a compaction, and the
        prompts that joined a turn but never reached it. A queued item is echoed as it is
        dispatched — never at Enter — so the transcript shows a command only once it runs; an
        injected prompt was echoed when it was sent. Again and again until nothing is left: a turn
        run here can itself collect injections, a queued `/compact` or `/btw` too."""
        if self.btw_tasks:  # the drain renders through `handle` — one live buffer — so a side
            await asyncio.gather(*self.btw_tasks, return_exceptions=True)  # question goes first
        while not self.exiting:
            progress = False
            for text in self.rt.loop.take_pending_injections():  # sent mid-turn, never delivered
                self._injected_raw.pop(text, None)
                if self.exiting:  # /exit: the turn ended first, and so does the REPL
                    break
                await self._turn(text)  # a turn of its own now, already echoed
                progress = True
            while self.queue and not self.exiting:
                item = self.queue.popleft()
                self.model.queued = len(self.queue)
                self._invalidate()
                self._echo(item)
                if await self._run_input(item, drain=True):
                    self.exiting = True
                progress = True
            if not progress:
                break
        app = self.pt.app  # queued /exit: the main loop is waiting at the prompt
        if self.exiting and app.is_running and app.future is not None and not app.future.done():
            app.exit(result=_EXIT)

    async def _submit_during_turn(self, text: str) -> None:
        """Enter while something runs: `/queue` acts now, `/btw` goes out beside the turn — it
        shares nothing with it (no tools, no transcript), so it has no reason to wait; a prompt
        (a skill included) joins the running turn (`_inject`: the model reads it with the next
        tool results — a clarification in time); a command — `! command` too — waits in the queue,
        in order."""
        cmd = parse_slash(text)
        if cmd is not None and cmd.name == "queue":
            self._echo(text)  # dispatched at once, like an idle input
            await self._command(cmd)  # manages the queue itself: acts now, mid-turn
        elif cmd is not None and cmd.name == "btw":
            self._echo(text)
            if cmd.args:
                self._start_btw(cmd.args)
            else:
                self.printer.message("usage: /btw <question> — answered outside the session")
        elif cmd is None and not text.startswith("!"):
            self._inject(text)
        else:
            self._enqueue(text)

    def _inject(self, raw: str) -> None:
        """A prompt typed while something runs: echoed now, handed to the loop (`inject`), which
        delivers it with the next tool results or leaves it pending — `_drain_rest` then runs
        what is still pending as the next turn, already echoed. The note says which it will be:
        with no turn under way (a side question only) it is the next turn."""
        text = self._expand_skill(raw)
        if text is None:
            self.printer.message(f"unknown command or skill: {raw.split()[0]} — /help")
            return
        self._echo(raw)
        self.rt.loop.inject(text)
        self._injected_raw[text] = raw  # what /queue shows: the typed form, not a skill's body
        self.printer.message(self._color(f"  ({self._injection_note()})", self.printer.theme.dim_code))

    def _injection_note(self) -> str:
        if self.rt.loop.running:
            return "joins the running turn"
        return "joins the command's turn" if self.in_shell else "runs as the next turn"

    def _expand_skill(self, text: str) -> str | None:
        """What to send: a `/<skill> args` input becomes the skill's instructions, anything else is
        the input itself; None for an unknown command or skill."""
        if not text.startswith("/"):
            return text
        loaded = expand_slash_skill(self.rt, text)
        return None if loaded == text else loaded

    async def _run_input(self, text: str, *, drain: bool) -> bool:
        """One input: `! command` runs in the shell here and now, then goes to the model as the
        user's prompt; a slash command runs now, `/<skill> args` loads the skill, the rest is a
        turn — as a task from the prompt loop (the prompt stays live), inline from the drain.
        Returns True when the REPL should exit."""
        shell = parse_shell(text)
        if shell is not None:
            if not shell:
                self.printer.message("usage: ! <command> — runs in the shell here and now, then goes to the model")
            elif drain:
                await self._shell(shell)
            else:
                self._start_turn(text)  # as a task: the prompt stays live, Ctrl-C kills the command
            return False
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
                    self.turn_task = asyncio.create_task(self._compact_then_drain(compactor, cmd.args))
                return False
            elif cmd.name == "btw":
                if not cmd.args:
                    self.printer.message("usage: /btw <question> — answered outside the session")
                elif drain:
                    await self._btw(cmd.args)  # already inside the turn task
                else:
                    self.turn_task = asyncio.create_task(self._btw_then_drain(cmd.args))
                return False
            else:
                return await self._command(cmd)
        elif text.startswith("/"):
            loaded = self._expand_skill(text)
            if loaded is None:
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
            self.printer.close_calls()  # a turn that died in the handler leaves its ●s to no one
            self.model.stream_chars = 0
            self.model.set_activity(None)
            self._invalidate()

    async def _shell(self, command: str) -> None:
        """`! command`: the bash tool's run, here and now — no permission ask (the user typed it).
        The output in whole under the echoed input (`Printer.shell_result`), then the command and
        the output go to the model as the user's prompt — a turn of its own (`_turn`). The toolbar
        ticks like a turn's; Ctrl-C kills the process group as it does a call's and is the same
        130; a fault in the tool is the `✗` line a turn's fault is, and no turn follows."""
        tool = self.rt.loop.tools.get("bash")
        if tool is None:
            self.printer.message("no bash tool in this session")
            return
        shown = " ".join(command.split())  # the toolbar is one row: a pasted script shows as a word
        self.model.set_activity(f"! {shown}" if len(shown) <= 30 else f"! {shown[:29]}…")
        self.in_shell = True
        self._invalidate()
        start = time.monotonic()
        ticker = asyncio.create_task(self._ticker())
        try:
            out = await tool.run({"command": command}, self.rt.loop.ctx)
        except asyncio.CancelledError:
            self.exit_code = 130
            raise
        except Exception as e:
            await self.printer.handle(LoopError(f"{type(e).__name__}: {e}"))
            return
        finally:
            ticker.cancel()
            self.in_shell = False
            self.model.set_activity(None)
            self._invalidate()
        body = shell_body(out.content)
        self.printer.shell_result(body, is_error=out.is_error, duration_ms=(time.monotonic() - start) * 1000, truncated=out.truncated)
        await self._turn(shell_prompt(command, body))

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
            t = self.printer.theme
            self.printer.message(
                self.printer.colorize("\x1b[1m" + t.error_code + t.diff_remove_bg_code, " yolo mode ")
                + self.printer.colorize(t.error_code, " every tool call runs without asking")
            )
        loaded = len(self.rt.skills)
        if loaded:
            self.printer.message(self._color(f"{loaded} skill(s) loaded (/skills)", self.printer.theme.dim_code))

    def _echo(self, text: str) -> None:
        """A dispatched input becomes a `> ` transcript line on the theme's prompt bar: an idle
        one at once, an injected prompt when it is sent, a queued command when the drain picks
        it up — never while it merely waits, so a dropped command leaves nothing behind."""
        self.printer.prompt(text)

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
                p.message(f"{skill.qualified_name} [{skill.source}] — {skill.description[:100]}{flag}")
            if not len(self.rt.skills):
                p.message("no skills found")
        elif cmd.name == "permissions":
            info = self.rt.loop.permissions.describe()
            grants = ", ".join(info["session_grants"]) or "(none)"
            auto = getattr(self.rt.loop.permissions, "auto", None)
            classifier = f" · classifier {auto.model}" if auto is not None and info["mode"] == "auto" else ""
            p.message(f"mode {info['mode']}{classifier} · session grants: {grants}")
        elif cmd.name == "effort":
            if not cmd.args:
                p.message(
                    f"effort: {self.model.effort} · {' / '.join(EFFORT_LEVELS)} (Ctrl-T opens the slider; applies from the next request)"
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
                p.message(f"keys: {mode}" + ("  (Esc → normal mode, j/k history, h/l…)" if mode == "vi" else ""))
        elif cmd.name == "agents":
            self._toggle_agents_menu()
        elif cmd.name == "theme":
            name = cmd.args.strip()
            themes = {**BUILT_INS, **self.cfg.themes}
            if not name:
                current = self.printer.theme.name
                p.message(
                    "themes: "
                    + "  ".join(f"{n}{' ●' if n == current else ''}" for n in themes)
                    + "  — /theme <name> switches for this session; [ui] theme keeps it"
                )
            elif name not in themes:
                p.message(f"theme: unknown {name!r} — {', '.join(themes)}")
            else:
                following = self.printer.code_theme == self.printer.theme.code_theme
                self.printer.theme = themes[name]
                if following:  # code blocks follow the theme unless something set them apart
                    self.printer.code_theme = themes[name].code_theme
                self.pt.app.style = self._ui_style()  # the text colour and the ground follow too
                p.message(f"theme: {name} · code blocks: {self.printer.code_theme}")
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
                dropped = len(self.queue) + len(self.rt.loop.pending_injections)
                self.queue.clear()
                self.rt.loop.clear_injections()
                self._injected_raw.clear()
                self.model.queued = 0
                p.message(self._color(f"queue cleared ({dropped} dropped)", self.printer.theme.dim_code))
            else:
                pending = self.rt.loop.pending_injections
                for i, item in enumerate(pending, 1):
                    shown = self._injected_raw.get(item, item)
                    p.message(
                        self._color(
                            f"{i}. {shown[:60]}  ({self._injection_note()})",
                            self.printer.theme.dim_code,
                        )
                    )
                for i, item in enumerate(self.queue, 1 + len(pending)):
                    p.message(f"{i}. {item}")
                if not self.queue and not pending:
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
            if cmd.args and self.rt.loop.resume_context(cmd.args):  # a saved context by name
                n = len(self.rt.loop.messages)
                self.model.ctx_used = self.rt.loop.context_used
                self._invalidate()
                p.message(f"resumed the context {cmd.args} ({n} messages)")
            else:  # a session by id, the latest by default
                try:
                    meta = find_session(cmd.args or "latest", cwd=self.cwd if not cmd.args else None)
                except SessionError as e:
                    p.message(f"cannot resume: {e}")
                    return False
                await self._rebuild(resume_runtime(self.cfg, meta, cwd=self.cwd, on_activity=self._on_activity))
                p.message(f"resumed {meta.id} ({len(self.rt.loop.messages)} messages)")
        elif cmd.name == "save":
            if not cmd.args:
                p.message(f"usage: /save <name> — keeps the context here; /resume <name> goes back to it{self._saved_list()}")
            else:
                n = self.rt.loop.save_context(cmd.args)
                p.message(f"saved the context {cmd.args} ({n} messages)")
        elif cmd.name == "hooks":
            hooks = self.rt.hooks
            if hooks is None:
                p.message("hooks are off (--no-hooks)")
            elif not hooks.groups:
                p.message("no hooks configured: the hooks tables of the Claude Code settings files")
            else:
                for event, groups in hooks.groups.items():
                    for group in groups:
                        for hook in group.hooks:
                            notes = ["async"] if hook.async_ else []  # fire and forget
                            notes += [f"{hook.timeout:g}s"] if hook.timeout != DEFAULT_TIMEOUT else []
                            where = f"{event}{f' · {group.matcher}' if group.matcher else ''}"
                            p.message(f"{where}: {hook.command}" + (f"  [{', '.join(notes)}]" if notes else ""))
                for problem in hooks.problems:
                    p.message(f"  ! {problem}")
        else:
            p.message(f"/{cmd.name} arrives in phase {PHASE_NOTE[cmd.name]}")
        return False

    def _saved_list(self) -> str:
        """The saved contexts for /save's usage line: name, size, and the last prompt before it."""
        if not self.rt.loop.checkpoints:
            return ""
        rows = []
        for name, saved in self.rt.loop.checkpoints.items():
            last = next(
                (b.text for m in reversed(saved) if m.role is Role.USER for b in m.content if isinstance(b, TextBlock) and b.text.strip()),
                "",
            )
            rows.append(f"{name} ({len(saved)} messages{f', after {last.splitlines()[0][:40]!r}' if last else ''})")
        return " — saved here: " + "; ".join(rows)

    async def _compact_then_drain(self, compactor: Any, focus: str) -> None:
        await self._compact(compactor, focus)
        await self._drain_rest()  # input typed during compaction waits behind it, in order

    async def _btw_then_drain(self, question: str) -> None:
        await self._btw(question)
        await self._drain_rest()  # input typed during the side question waits behind it, in order

    def _start_btw(self, question: str) -> None:
        """A side question typed during a turn (`_submit_during_turn`): its own task, beside it."""
        task = asyncio.create_task(self._btw_beside(question))
        self.btw_tasks.add(task)
        task.add_done_callback(self.btw_tasks.discard)

    async def _btw_beside(self, question: str) -> None:
        """The side question beside a turn: sent at once, rendered apart. Nothing of the turn's
        is touched — the live buffer, the thinking pane, the activity — so the answer is buffered
        and printed as one block (`Printer.side_answer`), counted like any line: a ● recoloured
        after it reprints it. Its thinking is not shown; Ctrl-C reaches it through `_cancel`."""
        parts: list[str] = []
        error: str | None = None
        finished: TurnFinished | None = None
        started = time.monotonic()
        async for ev in self.rt.loop.ask(question):
            if isinstance(ev, TextDelta):
                parts.append(ev.text)
            elif isinstance(ev, LoopError):
                error = ev.message
            elif isinstance(ev, TurnFinished):
                finished = ev
            elif isinstance(ev, RetryScheduled):  # a plain line, counted: safe beside an open ●
                self.printer.message(
                    self._color(
                        f"  btw: retry {ev.attempt} in {ev.delay_s:.1f}s — {ev.reason}",
                        self.printer.theme.dim_code,
                    )
                )
        if finished is not None:
            self.printer.side_answer("".join(parts), finished, time.monotonic() - started, error)

    async def _btw(self, question: str) -> None:
        """A side question (`AgentLoop.ask`): rendered like a turn, but nothing is kept — the
        transcript, the turn counter and the totals stand, and its usage shows once, in the line
        that closes it. The prompt stays up; Ctrl-C cancels through the same task."""
        ticker = asyncio.create_task(self._ticker())
        try:
            async for ev in self.rt.loop.ask(question):
                await self.printer.handle(ev)
                self._invalidate()
        finally:
            ticker.cancel()
            self.model.stream_chars = 0
            self.model.set_activity(None)
            self._invalidate()

    async def _compact(self, compactor: Any, focus: str) -> None:
        """Runs like a turn: the prompt stays up, Ctrl-C cancels through the same task."""
        self.model.set_activity("compacting")
        self._invalidate()
        try:
            async for ev in compactor.compact(self.rt.loop, focus=focus):
                await self.printer.handle(ev)
        except asyncio.CancelledError:
            self.printer.message(self._color("compaction cancelled", self.printer.theme.dim_code))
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
        self._sessions = None  # a new or resumed session changes /resume's list
        self.model.session_id = self.rt.session.id
        self.model.tokens_in = self.model.tokens_out = self.model.cache_read = 0
        self.model.cost_usd = 0.0
        self.model.ctx_used = self.rt.loop.context_used
        self.model.turn = self.rt.loop.turn
        self.model.api_turn = 0
        for note in await self.rt.connect_mcp():
            self.printer.message(self._color(f"metro: {note}", self.printer.theme.dim_code))
        self._refresh_mcp_status()


def _age(started: float) -> str:
    """Seconds since `started`, as `12s` or `3m05s`."""
    secs = int(time.monotonic() - started)
    return f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def _agent_glyph(rec: SubAgent, theme: Any) -> tuple[str, str]:
    """A sub-agent's state as a glyph and the prompt_toolkit style to show it in: running in the
    accent, paused in the warning colour, waiting dim."""
    if rec.state == "running":
        return "▸", theme.accent
    if rec.state == "paused":
        return "⏸", theme.warn
    return "⋯", theme.dim
