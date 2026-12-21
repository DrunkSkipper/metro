"""The REPL: one live prompt (`layout.BottomPromptSession`) whose bottom toolbar is the status line.

The prompt stays up while a turn runs, at the bottom of the screen just above the toolbar. Turn
output goes through `patch_stdout`, so text scrolls *above* the prompt and the toolbar is always
the last line — no ANSI cursor tricks of our own, except `Printer._recolor`, which repaints a
finished call's `●` row from the cursor and ends at the same position. Enter during a turn: a
prompt joins it (echoed at once, the model reads it with the next tool results), a command queues
behind it silently (FIFO, `/queue` lists it) — its bold `> ` line is printed when the drain
dispatches it; `! command` runs in the shell at once — the output in whole under its echoed
line — and the command with its output go to the model as the next prompt; during a turn it
queues like a command; Ctrl-C cancels the running turn; permission asks are answered with
y / n / a at the same prompt. Accepted prompts are echoed as bold `> ` lines (prompt_toolkit
erases the input block on accept — under `scroll = metro`, the default, the conversation is a
window over the message list instead, and the wheel and the scrolling keys are metro's; under
`--scroll terminal` the prompt never asks for mouse reporting and the wheel is the terminal's,
scrolling its own scrollback); Ctrl-O opens the full transcript on the alternate screen
(`viewer.py`); Ctrl-T floats the effort slider (`widgets.py`) over the input block — modal
while open: h / l / arrows move, Enter sets, Esc cancels, every other key is swallowed. Typing
`/` completes commands, skills and argument values (`commands.py`, `completion.py`): a list of up
to `COMPLETION_ROWS` rows between the thinking row and the input's upper rule, which pushes the
scrolled output up while it is open; Tab / arrows pick, Enter runs what is in the input. One
`asyncio.run`.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import os
import shutil
import subprocess
import sys
import termios
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TextIO

from prompt_toolkit.application import get_app
from prompt_toolkit.data_structures import Point
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition, has_completions, is_done, vi_navigation_mode
from prompt_toolkit.formatted_text import StyleAndTextTuples, fragment_list_to_text
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, Float, Window
from prompt_toolkit.layout.containers import AnyContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.patch_stdout import patch_stdout

from metro import __version__
from metro.app import (
    Expanded,
    Runtime,
    build_runtime,
    build_skills,
    expand_slash,
    expand_slash_skill,
    prompt_parts,
    resume_runtime,
    sandbox_settings,
)
from metro.catalog import ModelCatalog
from metro.commands import (
    ARG_HINTS,
    COMMAND_HELP,
    COMMANDS,
    Command,
    from_telegram,
    help_text,
    parse_shell,
    parse_slash,
    shell_body,
    shell_prompt,
    slash_name,
    telegram_echo,
)
from metro.compact import Compactor
from metro.completion import SlashCompleter, Sources, completion_menu
from metro.config import (
    EFFORT_LEVELS,
    PERMISSION_MODES,
    Config,
    cwd_trusted,
    metro_dir,
    project_check,
    project_dirs,
    session_label,
    trust_file,
)
from metro.hooks import DEFAULT_TIMEOUT
from metro.init import MAX_STEPS as INIT_STEPS
from metro.init import clean as clean_draft
from metro.init import draft_prompt, inventory
from metro.instructions import candidate_docs
from metro.layout import BLOCK, GLYPH, SHELL, SHOWMODE, BottomPromptSession, file_history
from metro.loop import AgentLoop
from metro.mouse import WHEEL_ROWS, dispatch, wheel
from metro.prompts import own_checkout, status_question
from metro.recap import (
    RECAP_TIMEOUT_S,
    UNCHECKED,
    breakdown_line,
    origin_of,
    recap_answer,
    recap_lines,
    summarise_turn,
    summary_rows,
    turn_recaps,
    unchecked_edit,
)
from metro.render import Printer, always_choice
from metro.restart import (
    RESTART_DRAFT_ENV as RESTART_DRAFT_ENV,
)  # re-exported: the tests name them from here
from metro.restart import (
    RESTART_EFFORT_ENV as RESTART_EFFORT_ENV,
)
from metro.restart import RESTART_ENV as RESTART_ENV
from metro.restart import RESTART_MCP_ENV as RESTART_MCP_ENV
from metro.restart import RESTART_MODE_ENV as RESTART_MODE_ENV
from metro.restart import RESTART_TG_ENV as RESTART_TG_ENV
from metro.restart import RESTART_TG_RUN_ENV as RESTART_TG_RUN_ENV
from metro.restart import RestartCarry
from metro.rewind import SHOW_MAX
from metro.sandbox import startup_note
from metro.scroll import Scroll, WindowReader
from metro.session import (
    NullSession,
    SessionError,
    SessionMeta,
    find_session,
    format_usage,
    last_plan,
    list_sessions,
    session_row,
)
from metro.sound import ATTENDED_S, PLAY_TIMEOUT_S, muted, play, set_muted
from metro.status import (
    StatusModel,
    compacted_row,
    human_tokens,
    metro_status,
    render_toolbar,
    retry_row,
    split_activity,
    status_facts,
)
from metro.telegram_api import code_span
from metro.telegram_ui import MCPBus, TelegramInbox, question_answer, question_done, question_post, question_reply, telegram_daemon_url
from metro.text import cut, cwidth, display_tool_name, safe_text
from metro.theme import BUILT_INS, theme_from_file
from metro.tools import ReadOnlyView, ToolRegistry, session_only
from metro.tools.agent import SubAgent
from metro.tools.skill import SkillTool
from metro.transcript import (
    answered_turns,
    echo_lines,
    markdown_lines,
    note_lines,
    render_transcript_lines,
    rich_color_system,
    tool_outcomes,
    tool_paths,
    tool_results,
    ui_color_depth,
    viewer_style,
)
from metro.types import (
    CompactionFinished,
    ImageBlock,
    LoopError,
    Message,
    ModeChanged,
    PermissionRequest,
    Plan,
    ProgressUpdate,
    QuestionRequest,
    RetryScheduled,
    Role,
    TextBlock,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    ToolResultBlock,
    TurnFacts,
    TurnFinished,
    TurnStarted,
    TurnStep,
    UserInjected,
)
from metro.viewer import ViewerCache, show_transcript
from metro.widgets import (
    DENIED_HINT,
    DENY_HINT,
    QUESTION_HINT,
    TYPED_HINT,
    TYPING_HINT,
    agents_menu,
    answer_box,
    answer_height,
    effort_slider,
    question_box,
    queue_menu,
    resume_menu,
    rewind_menu,
)
from metro.worktree import (
    Worktree,
    WorktreeError,
)
from metro.worktree import (
    create as create_worktree,
)
from metro.worktree import (
    drop as drop_worktree,
)
from metro.worktree import (
    merge as merge_worktree,
)
from metro.worktree import (
    status as worktree_status,
)

LOOP_TURNS = 12  # `/loop` bare: turns at most, until a stop or `/loop off`
LOOP_PROMPT = (
    '[loop] Continue the plan — the next bullet is: "{step}". Do it, mark it done with Progress as you '
    "finish it (the plan as it stands, its `done` moved), and stop when the bullet is done: the next one "
    "is the next turn."
)

_EXIT = object()
_TRANSCRIPT = object()  # Ctrl-O: the prompt returns this to open the transcript view
_AGENT_HISTORY = object()  # Enter in the sub-agent menu: open that sub-agent's transcript
_RESTART = object()  # the turn task's end: the sources changed, the prompt returns this to restart
_INPUT = object()  # a Telegram message arrived while the prompt was idle: the loop dispatches it before re-prompting
_NOTICES = object()  # a background task ended while the prompt was idle: the loop prints its row and re-prompts
_QUIT_AGAIN_S = 3.0  # Ctrl-C or Ctrl-D on an empty prompt warns once; the second press within this quits
RESUME_PICK_ROWS = 12  # the `/resume` picker's rows: this directory's recent sessions, newest first (H12)
COMPLETION_ROWS = 6  # rows of the / popup above the input's rule (fewer when the list is shorter)
# the restart's carry: its names and its two ends live in `metro.restart` (the tests read the names from here)


def source_fingerprint(sources: Path | None) -> dict[str, tuple[int, int]] | None:
    """The `.py` files under metro's package by (mtime, size) — what a turn that edited the sources
    changes; None with no checkout to read (a frozen or plain install: never restarts itself)."""
    if sources is None or not sources.is_dir():
        return None
    out: dict[str, tuple[int, int]] = {}
    for path in sorted(sources.rglob("*.py")):
        st = path.stat()
        out[str(path.relative_to(sources))] = (st.st_mtime_ns, st.st_size)
    return out


def startable(root: Path) -> str | None:
    """None when the sources import — `python -c 'import …'` from the checkout, this interpreter, in a
    subprocess — else the error's last line: a tree that does not import would die on arrival, so a
    restart into it is refused. Every module the REPL pulls in lazily (`cli.py` imports them on the
    verb) is named: `metro.cli` alone would pass a syntax error in `repl.py`, the file self-changes
    touch most."""
    modules = (
        "cli",
        "repl",
        "layout",
        "commands",
        "completion",
        "widgets",
        "mouse",
        "transcript",
        "viewer",  # since 2026-12-06: the Ctrl-O viewer, split out of transcript — a broken tree must be refused
        "scroll",  # … and `Scroll`, where a scrolled surface is
        "render",
        "doctor",
        "telegram_ui",
    )
    code = "import " + ", ".join(f"metro.{m}" for m in modules)
    try:
        done = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"{type(e).__name__}: {e}"
    if done.returncode == 0:
        return None
    return (done.stderr.strip().splitlines() or ["import failed"])[-1]


def restart_argv(resume: str | None) -> list[str]:
    """The command that starts metro again as it was started, for `os.execve`: this interpreter,
    `-m metro` (a frozen build re-execs itself), this process's flags — any `--resume` dropped, the
    session named afresh. A one-shot prompt has no REPL to restart from."""
    args: list[str] = []
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):  # `--resume X` loses X with it; `--resume --no-mcp` (the id is "latest") loses the flag's word only
        arg = argv[i]
        if arg == "--resume":
            i += 2 if i + 1 < len(argv) and not argv[i + 1].startswith("-") else 1
            continue
        if arg.startswith("--resume="):
            i += 1
            continue
        args.append(arg)
        i += 1
    if resume is not None:
        args += ["--resume", resume]
    return [sys.executable, *args] if getattr(sys, "frozen", False) else [sys.executable, "-m", "metro", *args]


class _ExitSignal(Exception):
    pass


class _TranscriptSignal(Exception):
    pass


class _AgentHistorySignal(Exception):
    """The prompt returned `_AGENT_HISTORY`: show the sub-agent's transcript, then re-prompt."""

    pass


class _RestartSignal(Exception):
    """The prompt returned `_RESTART`: a `/restart`, or a turn changed the sources (`auto_restart`)."""

    pass


class _NoticesSignal(Exception):
    """The prompt returned `_NOTICES`: a background task ended while the prompt was idle — its row is
    printed and the prompt returns (never a turn of its own: a notice is the harness's word)."""

    pass


class _InputSignal(Exception):
    """The prompt returned `_INPUT`: a Telegram message ended it — dispatched as the next turn before
    the prompt returns (the draft survives, as the detours' does); under a running turn it waits for it."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


@dataclass
class Popups:
    """Which popup is open over the input block — one at a time, by construction: `current` names it
    (`effort`, `agents`, `queue`, `rewind`, `resume`, `btw`) or None, and `index` is the menus' pick
    (`Repl.effort_pick`, `Repl.agents_pick`, …). The names stay readable and writable — a value opens, None / False
    closes — so no opener has another to clear: until 2026-12-09 each of the three cleared the other
    two by hand, and a fourth would have had three to forget."""

    current: str | None = None
    index: int = 0

    @property
    def effort(self) -> int | None:
        return self.index if self.current == "effort" else None

    @effort.setter
    def effort(self, index: int | None) -> None:
        if index is None:
            if self.current == "effort":
                self.current = None  # closing what is not open closes nothing
            return
        self.current, self.index = "effort", index

    @property
    def agents(self) -> int | None:
        return self.index if self.current == "agents" else None

    @agents.setter
    def agents(self, index: int | None) -> None:
        if index is None:
            if self.current == "agents":
                self.current = None
            return
        self.current, self.index = "agents", index

    @property
    def queue(self) -> int | None:
        return self.index if self.current == "queue" else None

    @queue.setter
    def queue(self, index: int | None) -> None:
        if index is None:
            if self.current == "queue":
                self.current = None
            return
        self.current, self.index = "queue", index

    @property
    def rewind(self) -> int | None:
        return self.index if self.current == "rewind" else None

    @rewind.setter
    def rewind(self, index: int | None) -> None:
        if index is None:
            if self.current == "rewind":
                self.current = None
            return
        self.current, self.index = "rewind", index

    @property
    def resume(self) -> int | None:
        return self.index if self.current == "resume" else None

    @resume.setter
    def resume(self, index: int | None) -> None:
        if index is None:
            if self.current == "resume":
                self.current = None
            return
        self.current, self.index = "resume", index

    @property
    def btw(self) -> bool:
        return self.current == "btw"

    @btw.setter
    def btw(self, open_: bool) -> None:
        if open_:
            self.current = "btw"
        elif self.current == "btw":
            self.current = None

    @property
    def none_open(self) -> bool:
        return self.current is None

    def open_effort(self, index: int) -> None:
        self.effort = index

    def open_agents(self, index: int = 0) -> None:
        self.agents = index

    def open_btw(self) -> None:
        self.btw = True


class Repl:
    def __init__(
        self,
        cfg: Config,
        cwd: Path,
        *,
        runtime: Runtime | None = None,
        out: TextIO | None = None,
        history: Any = None,
        sources_dir: Path | None = None,
        restart_command: list[str] | None = None,
        worktree: Worktree | None = None,
    ) -> None:
        self.cfg = cfg
        self.cwd = cwd
        self.worktree = worktree  # a session's own git worktree (`--worktree`, `/worktree`): /exit asks what becomes of it
        self._worktree_asking = False  # that menu was put up: a second Ctrl-D or /exit ends the session
        self.out = out
        self.rt = runtime or build_runtime(cfg, cwd, on_activity=self._on_activity)
        self._bind_runtime()
        self.carry = RestartCarry.from_env()  # what a restarting predecessor handed over — read once, here (`metro.restart`)
        self.restart_command = restart_command  # what `os.execve` runs; None = `restart_argv` (the pty fixture names its own child)
        own = own_checkout()
        self._sources_dir = sources_dir if sources_dir is not None else (own / "src" / "metro" if own is not None else None)
        self._sources = source_fingerprint(self._sources_dir)
        self._turn_sources = self._sources  # the turn's start, set again per turn (`_turn`)
        self._sources_dirty = False  # a Ctrl-C'd turn wrote the sources: the next clean turn's end restarts
        self.restart_why: str | None = None  # set by /restart, or by a turn that changed the sources
        self._runtime_closed = False
        pc = cfg.active_provider()
        self.model = StatusModel(
            cwd=cwd,
            session_id=self.rt.session.id,
            provider=pc.name,
            model=pc.model,
            effort=pc.effort,
            mode=cfg.permission_mode,
            ctx_limit=pc.context_limit,
            muted=muted(),  # the file's: a restart keeps the mute, and the toolbar says so from the first frame
        )
        if self.restart_effort in EFFORT_LEVELS:
            # a restart's successor starts at the effort the user had picked live, not the file's default
            # (the user, 2026-12-05: "effort should be saved between restarts")
            self.rt.provider.effort = self.restart_effort
            self.model.effort = self.restart_effort
        if self.restart_mode in PERMISSION_MODES:
            # the mode the user picked live: a restart is the same session resumed. Until 2026-12-11 every turn
            # that changed the sources put it back in the startup mode — yolo came back as auto, and asked again
            # (the user: "yolo mode still asks"; the record: `permission: yolo` before a resume, `auto` after)
            self._apply_mode(self.restart_mode)
        # a resumed transcript already carries context, totals and turns: show them from the start
        self.model.resume_from(self.rt.loop)
        # The prompt's bottom toolbar is the status line; output must reach patch_stdout, so the
        # printer writes to whatever sys.stdout is at call time — unless metro scrolls (`scroll =
        # metro`): then nothing is printed, the conversation window renders the message list and the
        # printer keeps only metro's own rows (`Printer.lines`).
        self.metro_scroll = cfg.scroll == "metro"
        self.scroll = Scroll()  # where the window is: one owner for the state and its questions (`scroll.py`)
        self._window_reader: WindowReader | None = None  # over the conversation window, built on the first ask (`_reader`)
        self._convo_key: tuple[Any, ...] | None = None  # what the memoised conversation lines were built from
        self._convo_lines: list[StyleAndTextTuples] = []
        self._convo_done: list[
            tuple[Message, list[StyleAndTextTuples], bool]
        ] = []  # the finished messages' lines (and whether rendered pinned), kept across rebuilds
        self._convo_head = 0  # `Printer.lines` before the first message: the banner, said above the transcript
        self._tail_line: str | None = None  # a resumed/restarted line waiting for the head to be anchored (`metro`)
        self._echoed: list[str] = []  # under `metro`: inputs echoed before their message is in the list
        self._shell_at: set[int] = set()  # the message index each `! command`'s output precedes: the prompt's dim copy is left out
        # the Ctrl-O viewer's rows per message (thinking included), warmed in the background from the
        # end backwards (`viewer.ViewerCache`); its callbacks read the runtime and the printer as
        # they are — both change under it (a swap, `/theme`)
        self.viewer = ViewerCache(
            messages=lambda: self.rt.loop.messages,
            printer=lambda: self.printer,
            stopping=lambda: self.exiting,
            # the usage line and the recap that close each turn: the window's own builders, read per ask
            # (the Printer is built on the next line, and `/model` changes the prices)
            closing=lambda: (
                self.printer.turn_usage_lines(self.rt.loop.messages, self.rt.loop.prices_for(self.rt.loop.model)),
                turn_recaps(self.rt.loop.messages, check=self.rt.loop.check, open_=self.rt.loop.running),
            ),
        )
        self.printer = Printer(
            out,
            ask=self._ask,
            question=self._ask_question,
            context_limit=pc.context_limit,
            code_theme=cfg.code_theme,
            theme=cfg.theme,
            ground=True,  # the theme's text colour and ground under every printed row
            silent=self.metro_scroll,
            # a note is filed after the last message, before whatever comes next — while a turn runs
            # (the reply that follows it) and idle too: a `-1` tail note stayed under every later
            # turn, a post-turn compaction's stats three turns later still at the bottom (2026-12-03)
            at=lambda: len(self.rt.loop.messages) if self.rt is not None else -1,
        )
        self.printer.tool_names = frozenset(self.rt.loop.tools.names())  # a tool named in prose wears the tool colour
        self.pending: PermissionRequest | None = None
        self.question: QuestionRequest | None = None  # the Question tool's open menu, one at a time (`_ask_question`)
        self.denying = False  # `n` on an ask (N9): the line is the reason field — Enter denies with it, Esc denies without
        self._denied_draft = ""  # the prompt's text before the line became the reason field: back after the deny
        self.question_pick = 0  # its picked row: an index into the options; past the last, `Type something`
        self.question_typing = False  # Enter chose `Type something`: the line is the answer field, digits included
        self.question_first = 0  # the first option row shown (↑/↓ past `QUESTION_ROWS`)
        self._question_draft = ""  # the line's own text while a question is open, back in it after
        self.turn_task: asyncio.Task | None = None
        self.in_shell = False  # a `! command` is running: the turn task is not the loop's yet
        self.btw_tasks: set[asyncio.Task[None]] = set()  # side questions beside a turn
        self.sounds: set[asyncio.Task[None]] = set()  # the cues in flight, never on a turn's path
        self.sound_pending: str | None = None  # the cue a running turn owes at its end ("error"), or None
        self._recap_task: asyncio.Task[str] | None = None  # the turn's summary in flight: drained on the way out
        self.queue: deque[str] = deque()  # inputs waiting behind the running turn (FIFO)
        self.turn_origin = "terminal"  # where the running turn's prompt came from: its asks and its answer go back there
        self.tg_mirror = self.restart_tg  # `/tg` (Ctrl-G): every reply goes to the chat as well as here — a restart's successor keeps it
        self.telegram: TelegramInbox | None = None  # the REPL's ear on the daemon, when one is configured
        self.telegram_bus: MCPBus | None = None  # its own connection: never the turn's client (calls wait behind calls in flight)
        self.inbox_bus_factory: Callable[[], MCPBus] = lambda: MCPBus(url=telegram_daemon_url(self.cfg, self.cwd))  # the tests replace it
        self._telegram_ask: PermissionRequest | None = None  # the ask waiting for a tap (one at a time)
        self._telegram_ask_msg = ""  # its message id in the chat, for the decision edit
        self._telegram_question: QuestionRequest | None = None  # the question whose menu is in the chat (one at a time)
        self._telegram_question_msg = ""  # its message id, edited to the answer
        self._telegram_typing_msg = ""  # the message that awaits a typed reply (`Type something`), "" until one is posted
        self._tg_progress_msg = ""  # the turn's status line in the chat (`Progress`): "" until one is posted
        self._tg_said: list[str] = []  # the turn's text so far: an ask sends what came before it to the chat first (`_lead_to_chat`)
        self._tg_note = ""  # the mirror's first line, on the turn's first message to the chat
        self._turn_images: list[ImageBlock] = []  # a Telegram message's photo: the next turn's prompt carries it (2026-12-08)
        self._telegram_models_msg = ""  # the chat's model picker, its message id for the `→ <id>` edit
        self._telegram_taken: list[str] = []  # Telegram messages the inbox took and the loop has not run: the next turn each
        self._telegram_ids: list[
            tuple[str, int] | None
        ] = []  # beside each taken message, its (chat, message id): what tells a re-handed one already run
        self._turn_tg: tuple[str, int] | None = None  # the message the input under way came from: run when it ends (`_tg_ran`)
        self._quit_at = 0.0  # the first quit key on an empty prompt: a warning, not an exit
        self.last_prompt: str | None = None
        self.exit_code = 0
        self.turn_cancelled = False  # the turn that just ended was Ctrl-C'd: it never auto-restarts (the user stopped it)
        # `/loop` (2026-12-20): the plan goes on by itself — the next bullet is the next turn, until a stop
        self.loop_left = 0  # turns the loop may still start; 0 = off
        self.loop_step: str | None = None  # the bullet the turn that runs was given (the stuck check: did `done` move?)
        self.loop_done_before = 0
        self.last_plan: Plan | None = None  # the last plan the model published (`ProgressUpdate`): what `/loop` works —
        # the status line's row is the turn's and is cleared at its end; the plan outlives the turn
        self._restore_plan()  # …and the process: a resume, a restart's successor, comes back on the session's last one
        self.exiting = False
        self.serialize_prompts = False  # tests: wait for a turn before returning the next input
        self._tasks: set[asyncio.Task] = set()
        self._schedules_task: asyncio.Task[None] | None = None  # the session's tick over the schedules, one a session
        self._draft = ""  # typed text kept across the Ctrl-O detour
        self.popups = Popups()  # the effort slider, the sub-agents menu and the /btw answer box, one at a time
        self.rewind_paths: list[str] = []  # the picker's rows: the last turn's paths still to keep or put back (N5)
        self.resume_metas: list[SessionMeta] = []  # the `/resume` picker's sessions (H12) and their rows
        self.resume_rows: list[str] = []
        self.btw_answer: list[StyleAndTextTuples] = []  # the /btw box's rows (markdown fragments), empty = nothing to show
        self.btw_scroll = 0  # the first of them shown (`j`/`k` while the box is open)
        self.btw_cancelled = False  # Ctrl-C cut the answer: the box's title says `⏹`
        self.btw_kind = "btw"  # the box's title: whose answer it shows (`/btw`, `/status`)
        self.btw_deferred = False  # an answer that ended under a waiting ask: shown when it is answered (`_show_btw`)
        self._agent_history: SubAgent | None = None  # the one Enter opened, for the detour
        self._drawn = {self.rt.session.id}  # sessions whose rows this screen shows (live or replayed)
        self.theme = cfg.status  # the toolbar's [status] theme; the colours' theme is printer.theme
        self._input_control: BufferControl | None = None  # set once the prompt exists
        self._sessions: list[tuple[str, str]] | None = None  # /resume choices, read once per prompt
        self._injected_raw: dict[str, str] = {}  # an injected prompt → what was typed (/queue shows)
        self.completer = SlashCompleter(
            Sources(
                # alphabetical like the skills: /help's order is not one a user can guess
                commands={c: COMMAND_HELP[c] for c in sorted(COMMANDS)},
                arg_hints=ARG_HINTS,
                skills=lambda: [(s.qualified_name, s.description) for s in self.rt.skills.all()],
                prompts=lambda: [(p.command, p.description) for p in self.rt.mcp.all_prompts()] if self.rt.mcp is not None else [],
                sessions=self._session_choices,
                models=self._model_choices,
                levels=EFFORT_LEVELS,
                themes=tuple(BUILT_INS) + tuple(cfg.themes),
            )
        )
        # The toolbar Window carries `class:bottom-toolbar` (prompt_toolkit default: `reverse`):
        # the style drops reverse video, paints the toolbar row with the theme's ground and puts
        # the colour theme's text colour and ground under the whole block (`_ui_style`).
        self.pt = BottomPromptSession(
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
            floats=[
                self._effort_float(),
                self._agents_float(),
                self._btw_float(),
                self._queue_float(),
                self._rewind_float(),
                self._resume_float(),
            ],
            menu=self._completion_menu(),
            agents_bar=self._agents_bar_widget(),
            # the rows the open `/btw` box wants: the block reserves them (a float cannot leave the block)
            popup_height=lambda: (
                answer_height(self.btw_answer, self.btw_scroll, cancelled=self.btw_cancelled, height=self._btw_rows())
                if self.popups.btw
                else 0
            ),
            completer=self.completer,
            # only `/` inputs complete: ordinary typing never spawns a completer task
            complete_while_typing=self._slash_input(),
            reserve_space_for_menu=0,  # prompt_toolkit's menu is dropped; the popup is a block row
            enable_open_in_editor=False,
            # under `metro` the block is not erased on accept: the next prompt starts from the top row
            # (`Printer.home`) and its first frame redraws the same rows — erasing them first is the blink
            erase_when_done=not self.metro_scroll,  # accepted prompts become `> ` lines; the block never lingers
            # the wheel is metro's only under `scroll = metro` (the conversation window takes the
            # notches); otherwise the prompt never asks for mouse reporting and the wheel is the
            # terminal's, scrolling its own scrollback
            mouse_support=Condition(lambda: self.metro_scroll),
            conversation=self._conversation_lines if self.metro_scroll else None,  # the rows above the block, read per frame
            conversation_cursor=self._conversation_cursor,  # the Window scrolls to keep this line visible: the bottom row we want
        )
        # the slider covers the input row: no cursor blinking beside the box while it is open
        control = self.pt.app.layout.current_control
        assert isinstance(control, BufferControl)
        self._input_control = control
        control.show_cursor = Condition(lambda: self.effort_pick is None and not self.popups.btw)
        # any edit disarms the quit warning (Ctrl-C, Ctrl-D): the exit takes two presses with
        # nothing typed between them, also when what was typed was deleted again
        self.pt.default_buffer.on_text_changed += self._disarm_quit
        if self.restart_draft:  # a restart carried the draft across: it is on the line again, never dispatched
            self.pt.default_buffer.insert_text(self.restart_draft)
        self._last_screen: Any = None  # under `metro`: the frame the previous prompt ended on, with its size
        if self.metro_scroll:
            # Each prompt is a new `Application.run`, and two things in prompt_toolkit's exit path
            # would move the screen under the conversation window. The done-state redraw moves the
            # cursor below the layout with `\r\n` — on the last row that scrolls the page up one
            # row per Enter; it is skipped (the block is not erased either, and the next prompt's
            # first frame redraws the input row in place). And the renderer resets after the run, so
            # its next first frame has no previous screen and erases from the cursor down — with
            # the cursor at the top row, the whole conversation, for a frame (the blink). Keep the
            # last screen across the reset and give it back before the next prompt: a diff render.
            app = self.pt.app
            renderer = app.renderer
            orig_reset = renderer.reset
            orig_redraw = app._redraw

            def stashing_reset(*args: Any, **kwargs: Any) -> None:
                self._last_screen = (renderer._last_screen, renderer._last_size)
                orig_reset(*args, **kwargs)

            def redraw(render_as_done: bool = False) -> None:
                orig_redraw(render_as_done=False)  # the done-state cursor move below the layout scrolls the page

            renderer.reset = stashing_reset  # type: ignore[method-assign]
            app._redraw = redraw  # type: ignore[method-assign]

    # -- the popups -----------------------------------------------------------------------

    @property
    def effort_pick(self) -> int | None:  # the slider's index while open: what the bindings and the widgets read
        return self.popups.effort

    @effort_pick.setter
    def effort_pick(self, index: int | None) -> None:
        self.popups.effort = index

    @property
    def agents_pick(self) -> int | None:
        return self.popups.agents

    @agents_pick.setter
    def agents_pick(self, index: int | None) -> None:
        self.popups.agents = index

    @property
    def queue_pick(self) -> int | None:
        return self.popups.queue

    @queue_pick.setter
    def queue_pick(self, index: int | None) -> None:
        self.popups.queue = index

    @property
    def rewind_pick(self) -> int | None:
        return self.popups.rewind

    @rewind_pick.setter
    def rewind_pick(self, index: int | None) -> None:
        self.popups.rewind = index

    @property
    def resume_pick(self) -> int | None:
        return self.popups.resume

    @resume_pick.setter
    def resume_pick(self, index: int | None) -> None:
        self.popups.resume = index

    # -- the restart's carry: the names the class and the tests read, over the one object (`metro.restart`) --

    @property
    def restarted(self) -> bool:
        return self.carry.restarted

    @restarted.setter
    def restarted(self, value: bool) -> None:
        self.carry.restarted = value

    @property
    def restart_draft(self) -> str | None:
        return self.carry.draft

    @restart_draft.setter
    def restart_draft(self, value: str | None) -> None:
        self.carry.draft = value

    @property
    def restart_effort(self) -> str | None:
        return self.carry.effort

    @restart_effort.setter
    def restart_effort(self, value: str | None) -> None:
        self.carry.effort = value

    @property
    def restart_tg(self) -> bool:
        return self.carry.tg_mirror

    @property
    def restart_mode(self) -> str | None:
        return self.carry.mode

    @property
    def restart_mcp_off(self) -> list[str]:
        return self.carry.mcp_off

    @property
    def _tg_run(self) -> dict[str, int]:
        return self.carry.tg_run

    @_tg_run.setter
    def _tg_run(self, value: dict[str, int]) -> None:
        self.carry.tg_run = value

    # -- bindings -----------------------------------------------------------------------

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()
        slider = Condition(lambda: self.effort_pick is not None)  # the effort popup is open
        agents = Condition(lambda: self.agents_pick is not None)  # the sub-agent menu is open
        queue = Condition(lambda: self.queue_pick is not None)  # the queue picker is open
        rewind = Condition(lambda: self.rewind_pick is not None)  # the rewind picker is open (`/rewind`, N5)
        resume = Condition(lambda: self.resume_pick is not None)  # the session picker is open (a bare `/resume`, H12)
        # the bindings a modal popup must not let through: the session picker's Enter is its own, and the rewind
        # picker's is swallowed (until 2026-12-20 a bare Enter there submitted the empty buffer behind it)
        plain = ~slider & ~agents & ~resume & ~rewind
        emacs = Condition(lambda: self.pt.app.editing_mode == EditingMode.EMACS)

        @kb.add("enter", filter=plain)
        def _enter(event: Any) -> None:
            buf = event.app.current_buffer
            if buf.text.rstrip().endswith("\\"):  # backslash continuation
                buf.delete_before_cursor(1)
                buf.insert_text("\n")
            else:
                buf.validate_and_handle()

        # Esc + Enter is Meta+Enter under emacs only. Under vim a binding that starts with Escape
        # makes prompt_toolkit hold every Esc back as a possible prefix until the next key or its
        # one-second `timeoutlen`: normal mode (the cursor step left, the `-- NORMAL --` words)
        # would land a key late, and Esc then Enter would insert a newline instead of accepting.
        @kb.add("escape", "enter", filter=plain & emacs)
        @kb.add("c-j", filter=plain)
        def _newline(event: Any) -> None:
            event.app.current_buffer.insert_text("\n")

        # Ctrl-D quits — except under `scroll = metro` in vim's normal mode, where it is vim's
        # half-page and the scroll bindings below take it
        metro = Condition(lambda: self.metro_scroll)
        vi_nav = vi_navigation_mode & metro
        # scrolled, with nothing on the line: `q` follows from insert mode too (the footer says so)
        scrolled_empty = metro & Condition(lambda: not self.scroll.following and not self.pt.default_buffer.text)

        @kb.add("c-d", filter=plain & ~vi_nav)
        def _ctrl_d(event: Any) -> None:
            self._ctrl_d(event.app.current_buffer, event.app)

        @kb.add("c-c", filter=plain)
        def _ctrl_c(event: Any) -> None:
            self._ctrl_c(event.app.current_buffer, event.app)

        @kb.add("c-o", filter=plain)
        def _ctrl_o(event: Any) -> None:
            event.app.exit(result=_TRANSCRIPT)  # the loop shows the transcript, then re-prompts

        # under `scroll = metro` the conversation window above the block is scrolled by metro: the
        # wheel (a notch is `mouse.WHEEL_ROWS` lines, as in the viewer), PgUp/PgDn in both modes, and
        # vim's scrolling keys in normal mode — j/k stay the history there. `q`, `G` or a notch down
        # at the end follow again: the window goes back to the end and tracks new output.
        @kb.add("pageup", filter=plain & metro)
        @kb.add("c-u", filter=plain & vi_nav)
        @kb.add("c-b", filter=plain & vi_nav)
        def _scroll_up(event: Any) -> None:
            self._scroll_conversation(-self._half_page())

        @kb.add("pagedown", filter=plain & metro)
        @kb.add("c-d", filter=plain & vi_nav)
        @kb.add("c-f", filter=plain & vi_nav)
        def _scroll_down(event: Any) -> None:
            self._scroll_conversation(self._half_page())

        @kb.add("q", filter=plain & vi_nav)
        @kb.add("q", filter=plain & scrolled_empty & ~vi_nav)
        @kb.add("G", filter=plain & vi_nav)
        @kb.add("end", filter=plain & metro)
        def _follow_again(event: Any) -> None:
            self._follow_conversation()

        @kb.add("g", "g", filter=plain & vi_nav)
        @kb.add("home", filter=plain & metro)
        def _to_top(event: Any) -> None:
            self._scroll_conversation(-(10**6))

        @kb.add(Keys.Vt100MouseEvent, filter=plain & metro)
        def _wheel(event: Any) -> Any:
            notch = wheel(event.data)
            if notch:
                self._scroll_conversation(-notch * WHEEL_ROWS)
                return None
            return dispatch(event)  # clicks and drags stay prompt_toolkit's

        # the effort slider, a popup over the input: Ctrl-T opens it (again: closes, nothing
        # applied); h / l / arrows move the pick, Enter sets it, Esc and Ctrl-C leave the level
        # as it was. Everything else is swallowed below.
        @kb.add("c-t")
        def _ctrl_t(event: Any) -> None:
            self._toggle_effort_slider()

        @kb.add("c-s")
        def _ctrl_s(event: Any) -> None:
            self._toggle_sound()  # the mute, kept across restarts: a row says which way it went

        # the Telegram mirror (`/tg`): Ctrl-G flips it, a row says which way it went; the footer names it
        @kb.add("c-g")
        def _ctrl_g(event: Any) -> None:
            self._toggle_tg_mirror()

        # the sub-agent menu, a popup over the input: Ctrl-A, /agents or ↓ on the empty prompt opens
        # it; j / k move the pick (off the top: closed), Enter opens that sub-agent's transcript,
        # p pauses or resumes it, x cancels it, Esc and Ctrl-C close it. Everything else is
        # swallowed below.
        @kb.add("c-a", filter=~slider)
        def _ctrl_a(event: Any) -> None:
            self._toggle_agents_menu()

        @kb.add("j", filter=queue)
        @kb.add("down", filter=queue)
        def _queue_down(event: Any) -> None:
            self._queue_move(1)

        @kb.add("k", filter=queue)
        @kb.add("up", filter=queue)
        def _queue_up(event: Any) -> None:
            self._queue_move(-1)

        @kb.add("enter", filter=queue)
        def _queue_enter(event: Any) -> None:
            self._queue_edit()

        @kb.add("x", filter=queue)
        @kb.add("d", filter=queue)
        def _queue_drop_key(event: Any) -> None:
            self._queue_drop_picked()

        @kb.add("c", filter=queue)
        def _queue_clear_key(event: Any) -> None:
            self._queue_clear_all()
            self.queue_pick = None
            self._invalidate()

        @kb.add("escape", filter=queue)
        @kb.add("c-c", filter=queue)
        def _queue_close(event: Any) -> None:
            self.queue_pick = None
            self._invalidate()

        # the rewind picker (`/rewind` over a turn that changed several paths): j / k move, x puts the picked
        # path back, a every path, Enter the picked one and closes, esc keeps all — the queue picker's shape
        @kb.add("j", filter=rewind)
        @kb.add("down", filter=rewind)
        def _rewind_down(event: Any) -> None:
            self._rewind_move(1)

        @kb.add("k", filter=rewind)
        @kb.add("up", filter=rewind)
        def _rewind_up(event: Any) -> None:
            self._rewind_move(-1)

        @kb.add("x", filter=rewind)
        def _rewind_one(event: Any) -> None:
            self._tasks.add(asyncio.ensure_future(self._rewind_put_back(picked=True)))

        @kb.add("a", filter=rewind)
        def _rewind_all(event: Any) -> None:
            self._tasks.add(asyncio.ensure_future(self._rewind_put_back(all=True)))

        @kb.add("escape", filter=rewind)
        @kb.add("c-c", filter=rewind)
        def _rewind_close(event: Any) -> None:
            self.rewind_pick = None
            self._invalidate()

        # the session picker (a bare `/resume`, H12): j / k move, Enter resumes the picked one, esc keeps this
        # session — the rewind picker's shape

        @kb.add("j", filter=resume)
        @kb.add("down", filter=resume)
        def _resume_down(event: Any) -> None:
            self._resume_move(1)

        @kb.add("k", filter=resume)
        @kb.add("up", filter=resume)
        def _resume_up(event: Any) -> None:
            self._resume_move(-1)

        @kb.add("enter", filter=resume)
        def _resume_enter(event: Any) -> None:
            self._tasks.add(asyncio.ensure_future(self._resume_picked()))

        @kb.add("escape", filter=resume)
        @kb.add("c-c", filter=resume)
        def _resume_close(event: Any) -> None:
            self.resume_pick = None
            self._invalidate()

        @kb.add(Keys.Any, filter=resume)  # modal: nothing reaches the buffer behind the picker
        def _swallow_resume(event: Any) -> None:
            pass

        @kb.add(Keys.Any, filter=queue)  # modal: nothing reaches the buffer behind the picker
        def _swallow_queue(event: Any) -> None:
            pass

        @kb.add("j", filter=agents)
        @kb.add("down", filter=agents)
        def _agents_down(event: Any) -> None:
            self._agents_move(1)

        @kb.add("k", filter=agents)
        @kb.add("up", filter=agents)
        def _agents_up(event: Any) -> None:
            self._agents_move(-1)

        # ↓ on an empty prompt while sub-agents are in flight opens the menu on the first of them;
        # ↑ (or k) on the top one closes it again (`_agents_move`) — the cursor is back in the
        # prompt. With nothing in flight or something typed, ↓ keeps prompt_toolkit's own meaning.
        empty_prompt = Condition(lambda: not self.pt.default_buffer.text)
        in_flight = Condition(lambda: bool(self.rt.agents.active))

        @kb.add("down", filter=plain & empty_prompt & in_flight)
        def _agents_from_prompt(event: Any) -> None:
            self._toggle_agents_menu()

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

        # the /btw answer box: modal like the slider; j/k scroll a long answer
        btw = Condition(lambda: self.popups.btw)

        @kb.add("escape", filter=btw)
        @kb.add("enter", filter=btw)
        @kb.add("q", filter=btw)
        @kb.add("c-c", filter=btw)
        def _close_btw(event: Any) -> None:
            self._close_btw()

        @kb.add("j", filter=btw)
        @kb.add("down", filter=btw)
        def _btw_down(event: Any) -> None:
            self._scroll_btw(1)

        @kb.add("k", filter=btw)
        @kb.add("up", filter=btw)
        def _btw_up(event: Any) -> None:
            self._scroll_btw(-1)

        @kb.add("pagedown", filter=btw)
        def _btw_page_down(event: Any) -> None:
            self._scroll_btw(self._btw_rows())

        @kb.add("pageup", filter=btw)
        def _btw_page_up(event: Any) -> None:
            self._scroll_btw(-self._btw_rows())

        @kb.add(Keys.Any, filter=btw)  # modal: the buffer behind it is not edited
        def _swallow_btw(event: Any) -> None:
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
        @kb.add("escape", filter=emacs & has_completions)
        def _cancel_completion(event: Any) -> None:
            event.app.current_buffer.cancel_completion()

        @kb.add("backspace", filter=self._slash_input() & ~vi_navigation_mode & plain)
        def _backspace(event: Any) -> None:
            buf = event.app.current_buffer
            buf.save_to_undo_stack()
            buf.delete_before_cursor(event.arg)
            buf.start_completion()

        # Esc is vim's normal-mode key, so a permission ask is answered with y / n / a only — and `a` only
        # where it grants something: a call that asks whatever the grants say offers none (`PermissionRequest.always`)
        pending = Condition(lambda: self.pending is not None) & plain

        def offered(key: str) -> Condition:
            # dead while the reason line is open (N9): a typed `y` in "why not" allowed the call — the pty
            # scenario lost the y of its reason to the allow key and the ask came back for the next call
            return (
                pending
                & ~Condition(lambda: self.denying)
                & Condition(lambda: self.pending is not None and (key != "a" or self.pending.always))
            )

        for key, value in (("y", "allow"), ("a", "always")):

            @kb.add(key, filter=offered(key))
            def _answer(event: Any, value: str = value) -> None:
                self._answer(value)

        @kb.add("n", filter=offered("n"))
        def _deny(event: Any) -> None:
            self._deny_open()

        # `n` opened the reason line (N9): Enter denies with the line's words, Esc without them. No `n`-again —
        # a reason may start with n ("not this file"), and the first keystroke of it must be text (the pty
        # scenario typed "not this one" and lost its n to a bare deny)
        denying = pending & Condition(lambda: self.denying)

        @kb.add("enter", filter=denying)
        def _deny_send(event: Any) -> None:
            self._deny_close(self.pt.default_buffer.text.strip())

        @kb.add("escape", filter=denying)
        def _deny_bare(event: Any) -> None:
            self._deny_close("")

        # the Question tool's menu (`Repl._ask_question`): rows right above the input, the line under it
        # the answer field. Picking — nothing typed: ↑/↓ and a digit move the pick (`0` is `Type
        # something`), Enter takes it, Esc skips. Text typed is the answer and Enter sends it; a line
        # starting with `/` or `!` is a command, as ever, and is not intercepted
        question = Condition(lambda: self.question is not None) & plain & ~btw
        picking = question & Condition(self._question_picking)
        typed = question & ~Condition(self._question_picking) & ~Condition(self._question_command)

        @kb.add("down", filter=picking)
        def _question_down(event: Any) -> None:
            self._question_move(1)

        @kb.add("up", filter=picking)
        def _question_up(event: Any) -> None:
            self._question_move(-1)

        for digit in "1234567890":

            @kb.add(digit, filter=picking)
            def _question_digit(event: Any, digit: str = digit) -> None:
                self._question_goto(len(self.question.spec.options) if digit == "0" else int(digit) - 1)

        @kb.add("enter", filter=picking)
        def _question_choose(event: Any) -> None:
            self._question_enter()

        @kb.add("enter", filter=typed)
        def _question_typed(event: Any) -> None:
            self._question_send()

        @kb.add("escape", filter=question & Condition(lambda: not self.pt.default_buffer.text))
        def _question_skip(event: Any) -> None:
            self._question_escape()

        return kb

    # -- plumbing -------------------------------------------------------------------------

    def _ui_style(self) -> Any:
        """prompt_toolkit's style for the prompt block: the `[status]` toolbar rule and, under
        it, the colour theme's text colour and ground — the base rule of `toolbar_style` — plus
        the input row's `!` shell class (`layout.SHELL`) in the theme's `shell` colour. `/theme`
        assigns the result to `app.style`; the app reads its style per render, so the swap is live."""
        t = self.printer.theme
        # a style dict's keys are bare class names; the style strings say `class:<name>`
        rules: dict[str, str] = {SHELL.removeprefix("class:"): t.shell} if t.shell else {}
        if self.metro_scroll:  # the conversation window wears the viewer's block classes (its base rule is toolbar_style's own)
            rules = {**{k: v for k, v in viewer_style(t).items() if k}, **rules}
        return self.theme.toolbar_style(fg=t.fg, bg=t.bg, rules=rules or None)

    def _prompt_message(self) -> Any:
        """The prompt glyph, preceded by layout rows that must stay right above the input: what
        the turn is doing (`… thinking… 12s`, `⏵ executing Bash 3s`) with the current step's
        token count (`↓ in · ↑ out`: this API turn's — never a running sum — its *uncached* input
        as the API reports it or, until it does, the context the prompt carried less the cached
        prefix; its output as the API counts it once the message is done, until then estimated
        from its chars; a count not known yet is left out), and, while a permission ask is pending,
        the question itself — never a printed line, so it cannot be pushed around by anything that
        scrolls. No thinking tail: the block shows completed text only (2026-12-03, the user's call —
        the tail line was the one row of the block that streamed); the thought is Ctrl-O's."""
        rows: list[tuple[str, str]] = []
        width = shutil.get_terminal_size().columns - 2
        mark, activity = split_activity(self.model.activity_text())
        tokens_in, tokens_out = self.model.step_counts(self.rt.loop.streamed_chars)
        # a count the API has not reported yet (Z.ai's message_start, a first request's context) is
        # left out, not shown as 0
        tokens = " · ".join(f"{arrow} {human_tokens(n)}" for arrow, n in zip(("↓", "↑"), (tokens_in, tokens_out), strict=True) if n)
        if mark:
            yellow, dim = self.theme.pt_style("yellow"), self.theme.pt_style("dim")
            rows.append((yellow, cut(f"{mark} {activity}", width - cwidth(tokens) - 3 if tokens else width)))
            if tokens:
                rows.append((dim, f" · {tokens}"))
            rows.append(("", "\n"))
            if self.model.plan:  # the `Progress` tool's: where the turn is in its plan, one dim row under the activity
                rows.append((dim, cut(f"▸ {self.model.plan}", width)))
                rows.append(("", "\n"))
        if self.pending is not None:
            question = self.printer.theme.warn_style  # a prompt_toolkit style string, not ANSI
            policy = self.rt.loop.permissions
            always = f" {always_choice(policy, self.pending.call)}" if self.pending.always else ""
            if self.denying:
                rows.append(
                    (self.theme.pt_style("dim"), cut((DENIED_HINT if self.pt.default_buffer.text else DENY_HINT).strip() + "\n", width))
                )
            else:
                rows.append((question, f"  Allow? [y]es [n]o{always} · a no may say why\n"))  # N9: `n` opens the reason line
        if self.question is not None:  # the Question tool's menu: a box of rows above the line, which is its answer field
            text = self.pt.default_buffer.text
            hint = TYPED_HINT if text else TYPING_HINT if self.question_typing else QUESTION_HINT
            box = question_box(
                self.question.spec,
                self.question_pick,
                self.question_first,
                self.printer.theme.dim,
                width=width,
                height=shutil.get_terminal_size().lines,
                hint=hint,
                fg=self.printer.theme.fg,
                color=rich_color_system(),
                code_theme=self.cfg.code_theme,
                theme=self.printer.theme,
            )
            rows.extend((*box, ("", "\n")))
        if not rows:
            return GLYPH
        return [*rows, ("", GLYPH)]

    def _showmode(self) -> StyleAndTextTuples:
        """Vim's mode in vim's own showmode words, written over the lower rule of the outline at
        its left — vim puts them on its last line, the one above the ruler; nothing under emacs,
        where the rule stays plain. The words are bold and not dim: the rule's style is the
        window's, the fragment's own comes last."""
        app = self.pt.app
        words = SHOWMODE.get(app.vi_state.input_mode) if app.editing_mode == EditingMode.VI else None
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
            "read-only": "⏵ read-only mode · only read-only tools run",
            "plan": "⏵ plan mode · nothing changes until a plan is approved (/plan again leaves it)",
        }.get(mode, f"⏵ {mode} mode")
        colour = {"auto": self.theme.pt_style("yellow"), "yolo": "ansibrightred", "read-only": self.theme.pt_style("cyan")}.get(mode, dim)
        rows: StyleAndTextTuples = []
        if self.metro_scroll and not self.scroll.following:
            rows += [(self.theme.pt_style("yellow"), " ↑ scrolled · q to follow"), (dim, " ·")]
        keys = " · Shift+Tab cycles · Ctrl-O transcript · Ctrl-T effort · Ctrl-S sound"
        if self.telegram is not None:  # the mirror is the inbox's to flip: with none, the footer names no key for it
            keys += f" · Ctrl-G tg {'on' if self.tg_mirror else 'off'}"
        return [
            *rows,
            ("", "  "),
            (colour, text),
            (dim, keys + " · /help"),
        ]

    def _cycle_permission_mode(self) -> None:
        """Shift+Tab: auto → ask → yolo → auto, for the rest of the session (read-only is `/permissions`
        and the Telegram `/mode` — one key-press should not land on it; plan is `/plan`: from it one press
        goes back to the mode it was entered from)."""
        policy = self.rt.loop.permissions
        if self.model.mode == "plan":
            mode = (policy.plan_from if policy is not None else "") or "auto"
        else:
            modes = ("auto", "ask", "yolo")
            mode = modes[(modes.index(self.model.mode) + 1) % len(modes)] if self.model.mode in modes else "auto"
        self._apply_mode(mode)

    def _apply_mode(self, mode: str) -> None:
        """The mode for the rest of the session: the config's, the live policy's, the status line's — and,
        through `RESTART_MODE_ENV`, what a restart's successor starts in (a `/restart` built from the
        original argv alone came back in the startup mode; 2026-12-11)."""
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
        begins. Shown only while the input has the focus, the list is open and no popup
        covers the block; prompt_toolkit's own menu floats at the cursor inside the input
        container and is dropped in `_create_layout`."""

        def focused() -> bool:
            control = self._input_control
            return control is not None and get_app().layout.current_control is control

        popup = completion_menu(self.theme, max_rows=COMPLETION_ROWS)
        open_ = Condition(focused) & has_completions & ~is_done & Condition(lambda: self.popups.none_open)  # no popup over the block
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

    def _model_choices(self) -> list[tuple[str, str]]:
        """`/model ` values: `refresh`, then the endpoint's models as the catalog has them. The
        completion never waits — a stale list is fetched behind the popup and offered when it lands
        (`_models_arrived`) — and until one was fetched, or from a provider that lists none, the
        configured names are what is offered."""
        catalog = self.rt.catalog
        listed = [(m.id, m.name) for m in catalog.peek().models] if catalog is not None else []
        if catalog is not None:
            catalog.warm()
        if not listed:
            pc = self.cfg.active_provider()
            named = {pc.model, pc.fast_model, pc.auto_mode_model, *self.cfg.prices}
            listed = [(n, "configured") for n in sorted(named) if n]
        return [("refresh", "ask the endpoint again"), *listed]

    def _bind_runtime(self) -> None:
        """What hangs off the runtime, hung on this Repl: the callbacks stored on the runtime's own objects.
        Called for the first runtime and again for each one `_swap` brings — until 2026-12-12 these were wired in
        `__init__` alone, and a `/clear` left the new catalog's list never re-offered, the sub-agents' bar without
        its `on_change`, and the notice watcher on the old loop (`_watch_notices`)."""
        if self.rt.catalog is not None:
            self.rt.catalog.on_update = self._models_arrived  # a fetched list re-offers itself in an open `/model ` popup
        self.rt.agents.on_change = self._agents_changed  # the bar, the menu: redraw on every change
        self.rt.loop.on_activity = self._on_activity  # an injected runtime (tests) reports too
        if self.rt.loop.notice_event is None:
            self.rt.loop.notice_event = asyncio.Event()  # a notice that lands before the watcher runs still wakes it

    def _restore_plan(self) -> None:
        """The plan is the session's, not the process's: the last one published (`progress` records) is where a resume
        and a restart's successor come back, so `/loop` finds it without a new `Progress` (2026-12-20: the first plan
        meant for a loop died with the process that published it, at the restart its own fix brought)."""
        path = getattr(self.rt.session, "path", None)  # a NullSession has none: nothing published, nothing to find
        self.last_plan = last_plan(path) if path is not None else None

    def _models_arrived(self) -> None:
        """A fetched list landed: an open `/model ` popup offers it now, its completion run again;
        anything else on the line is left alone."""
        self._invalidate()
        app = getattr(self.pt, "app", None)
        buffer = getattr(app, "current_buffer", None)
        if buffer is not None and getattr(app, "is_running", False) and buffer.text.startswith("/model"):
            buffer.start_completion()

    def _toggle_effort_slider(self) -> None:
        """Ctrl-T: open the slider at the current level, or close it without applying."""
        if self.effort_pick is not None:
            self.effort_pick = None
        else:
            current = self.model.effort
            self.popups.open_effort(EFFORT_LEVELS.index(current) if current in EFFORT_LEVELS else 0)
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
        row = Window(FormattedTextControl(self._agents_bar), height=1, dont_extend_height=True, style=BLOCK)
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
        out.append((t.dim, "   ↓ or Ctrl-A manage"))
        return out

    def _queue_float(self) -> Float:
        """The queue picker (`/queue`): a menu over the input block, one row an input waiting behind the turn
        (the user, 2026-12-12: "add a feature to edit queued prompt messages"). Its keys are bound under the
        condition of its being open, so nothing is swallowed while it is closed."""
        popup = queue_menu(self._queue_menu_rows, self.printer.theme.dim)
        open_ = Condition(lambda: self.queue_pick is not None)
        return Float(left=0, right=0, bottom=0, content=ConditionalContainer(popup, filter=open_))

    def _queue_items(self) -> list[tuple[str, int, str]]:
        """What waits behind the turn, as `/queue` numbers it — three places (N10, 2026-12-19): the prompts
        handed to it and not yet shown to the model (`"in"`, their place in the loop's list, and what was
        typed), the inputs queued for after it (`"q"`), and the Telegram messages the inbox took under it
        (`"tg"`: the next turn each, seen nowhere until now). The toolbar's `N queued` counts the second alone."""
        pending = self.rt.loop.pending_injections
        return (
            [("in", i, self._injected_raw.get(t, t)) for i, t in enumerate(pending)]
            + [("q", i, t) for i, t in enumerate(self.queue)]
            + [("tg", i, t) for i, t in enumerate(self._telegram_taken)]
        )

    @staticmethod
    def _queue_where(kind: str) -> str:
        """A row's note, by where the item waits: how it reaches the model."""
        return {"in": "joins the running turn", "q": "runs after this one", "tg": "from telegram · the next turn"}[kind]

    def _queue_menu_rows(self) -> list[StyleAndTextTuples]:
        """One row an item, each cut to the box's inner width so no row wraps or clips; the picked one in
        reverse video."""
        items = self._queue_items()
        inner = shutil.get_terminal_size().columns - 4
        pick = min(self.queue_pick or 0, len(items) - 1)
        return (
            [
                [("reverse" if n == pick else self.printer.theme.fg, cut(f" {n + 1}. {text}", inner).ljust(inner))]
                for n, (_kind, _i, text) in enumerate(items)
            ]
            if items
            else []
        )

    def _queue_move(self, delta: int) -> None:
        items = self._queue_items()
        if self.queue_pick is None or not items:
            return
        self.queue_pick = max(0, min(len(items) - 1, self.queue_pick + delta))
        self._invalidate()

    def _queue_edit(self) -> None:
        """enter: the picked item goes on the prompt line as `/queue edit <n> <its text>` — the line is the editor
        (metro's one real text input, all its keys) — and the picker closes; saved, the command opens it again."""
        items = self._queue_items()
        if self.queue_pick is None or not items:
            self.queue_pick = None
            return
        n = min(self.queue_pick, len(items) - 1) + 1
        self.queue_pick = None
        self._prefill(f"/queue edit {n} {items[n - 1][2]}")
        self._invalidate()

    def _prefill(self, text: str) -> None:
        """A command's words on the prompt line, ready to be changed and sent — the way a restart's draft comes back."""
        self.pt.default_buffer.insert_text(text)

    def _queue_drop_picked(self) -> None:
        items = self._queue_items()
        if self.queue_pick is not None and items and self._queue_drop(min(self.queue_pick, len(items) - 1) + 1):
            self.queue_pick = 0 if self._queue_items() else None
        self._invalidate()

    def _queue_set(self, number: int, text: str) -> bool:
        """`/queue edit <n> <text>`: item n in its place with other words. False: there is no item n."""
        items = self._queue_items()
        if not 1 <= number <= len(items):
            return False
        pending, i, _old = items[number - 1]
        if pending == "in":
            self._injected_raw.pop(self.rt.loop.pending_injections[i], None)
            self.rt.loop.replace_injection(i, text)
            self._injected_raw[text] = text
        elif pending == "q":
            self.queue[i] = text
        else:
            self._telegram_taken[i] = text
            self._telegram_ids[i] = None  # its old id would read as run (a restart's guard): the edited words are a new prompt
        self._invalidate()
        return True

    def _queue_drop(self, number: int) -> bool:
        """`/queue drop <n>`, and the picker's x: item n taken back before the model or the drain reads it."""
        items = self._queue_items()
        if not 1 <= number <= len(items):
            return False
        pending, i, _old = items[number - 1]
        if pending == "in":
            self._injected_raw.pop(self.rt.loop.pending_injections[i], None)
            self.rt.loop.remove_injection(i)
        elif pending == "q":
            del self.queue[i]
            self.model.queued = len(self.queue)
        else:
            self._telegram_taken.pop(i)
            if self._telegram_ids:
                self._telegram_ids.pop(i)
        if not self._queue_items():
            self.queue_pick = None  # the list is empty: nothing left to pick, the box goes
        self._invalidate()
        return True

    def _queue_clear_all(self) -> int:
        """`/queue clear`, and the picker's c: all three kinds dropped — how many."""
        dropped = len(self.queue) + len(self.rt.loop.pending_injections) + len(self._telegram_taken)
        self.queue.clear()
        self.rt.loop.clear_injections()
        self._injected_raw.clear()
        self._telegram_taken.clear()
        self._telegram_ids.clear()
        self.model.queued = 0
        self.queue_pick = None  # the box goes with the list
        self._invalidate()
        return dropped

    def _rewind_float(self) -> Float:
        """The rewind picker (`/rewind` over several paths, N5): a menu over the input block, one row a path the
        last turn changed, the picked one in reverse video — the queue picker's shape."""
        popup = rewind_menu(self._rewind_menu_rows, self.printer.theme.dim)
        open_ = Condition(lambda: self.rewind_pick is not None)
        return Float(left=0, right=0, bottom=0, content=ConditionalContainer(popup, filter=open_))

    def _rewind_menu_rows(self) -> list[StyleAndTextTuples]:
        inner = shutil.get_terminal_size().columns - 4
        pick = min(self.rewind_pick or 0, max(0, len(self.rewind_paths) - 1))
        return [
            [("reverse" if n == pick else self.printer.theme.fg, cut(f" {n + 1}. {path}", inner).ljust(inner))]
            for n, path in enumerate(self.rewind_paths)
        ]

    def _rewind_move(self, delta: int) -> None:
        if self.rewind_pick is None or not self.rewind_paths:
            return
        self.rewind_pick = max(0, min(len(self.rewind_paths) - 1, self.rewind_pick + delta))
        self._invalidate()

    async def _rewind_put_back(self, *, picked: bool = False, all: bool = False) -> None:
        """x: the picked path back; a: every path — the turn's whole edit, as the bare `/rewind` would. What is
        refused (a path changed since the turn) is said and stays in the list; the box closes when none is
        left, and after `a` or a refusal the report goes where a command's does."""
        if self.rewind_pick is None or not self.rewind_paths:
            return
        paths = list(self.rewind_paths) if all else [self.rewind_paths[min(self.rewind_pick, len(self.rewind_paths) - 1)]]
        done, text, wrote = await self.rt.loop.rewind_paths(paths)
        self.rewind_paths = [p for p in self.rewind_paths if p not in wrote]
        if not self.rewind_paths or not done:
            self.rewind_pick = None
            await self._report(text)
        else:
            self.rewind_pick = min(self.rewind_pick, len(self.rewind_paths) - 1)
        self._invalidate()

    def _resume_float(self) -> Float:
        """The session picker (`/resume` with no argument, H12): a menu over the input block, one row a recent
        session of this directory — its first prompt, its age, its turns — the picked one in reverse video;
        the rewind picker's shape."""
        popup = resume_menu(self._resume_menu_rows, self.printer.theme.dim)
        open_ = Condition(lambda: self.resume_pick is not None)
        return Float(left=0, right=0, bottom=0, content=ConditionalContainer(popup, filter=open_))

    def _resume_menu_rows(self) -> list[StyleAndTextTuples]:
        inner = shutil.get_terminal_size().columns - 4
        pick = min(self.resume_pick or 0, max(0, len(self.resume_rows) - 1))
        return [
            [("reverse" if n == pick else self.printer.theme.fg, cut(f" {n + 1}. {row}", inner).ljust(inner))]
            for n, row in enumerate(self.resume_rows)
        ]

    def _resume_move(self, delta: int) -> None:
        if self.resume_pick is None or not self.resume_rows:
            return
        self.resume_pick = max(0, min(len(self.resume_rows) - 1, self.resume_pick + delta))
        self._invalidate()

    async def _resume_picked(self) -> None:
        """Enter: the picked session resumed as `/resume <id>` would; Esc: closed, this session kept. A picker
        that found nothing says so and never opened."""
        if self.resume_pick is None or not self.resume_metas:
            return
        meta = self.resume_metas[min(self.resume_pick, len(self.resume_metas) - 1)]
        self.resume_pick = None
        self._invalidate()  # the box goes at once: the resume is a rebuild, and a fault in it is said, never lost in a task
        try:
            await self._resume_session(meta)
        except Exception as e:
            await self._report(f"cannot resume {meta.id}: {type(e).__name__}: {e}")

    def _agents_float(self) -> Float:
        """The sub-agent menu as a full-width Float over the input block's bottom rows, like the
        effort slider: as tall as its rows (the title, one per sub-agent, the key hint)."""
        popup = agents_menu(self._agents_menu_rows, self.printer.theme.dim)
        open_ = Condition(lambda: self.agents_pick is not None)
        return Float(left=0, right=0, bottom=0, content=ConditionalContainer(popup, filter=open_))

    def _btw_rows(self) -> int:
        """The `/btw` box's height in answer rows: half the screen, less its frame (the user, 2026-12-10 —
        a fixed twelve rows was a slit on a tall terminal and most of a small one); never fewer than four."""
        return max(4, self.pt.app.output.get_size().rows // 2 - 3)

    def _btw_float(self) -> Float:
        """The `/btw` answer as a box over the input block (the effort slider's place): the answer as
        markdown in a frame, half the screen tall (`_btw_rows`), `j`/`k` scroll a long one. Open while
        `popups.btw` is set — set when a side question ends (idle or beside a turn), so the answer
        never moves the conversation window; Esc / Enter / `q` close it."""
        popup = answer_box(
            lambda: self.btw_answer,
            lambda: self.btw_scroll,
            self.printer.theme.dim,
            lambda: self.btw_cancelled,
            self._btw_rows,
            lambda: self.btw_kind,
        )
        open_ = Condition(lambda: self.popups.btw)
        return Float(left=0, right=0, bottom=0, content=ConditionalContainer(popup, filter=open_))

    def _show_btw(self, text: str, error: str | None, *, cancelled: bool = False, kind: str = "btw", title: str = "btw") -> None:
        """A side question ended: its answer in the box (an error in the theme's red; `⏹` in the
        title when Ctrl-C cut it — the partial answer is shown, marked), scrolled to its top, the
        other popups closed. While an ask or a Question waits the box stays shut — a modal over the
        keys that answer it — and the answer is shown when they are answered (`_btw_yield`). `title` is
        the box's own (`/btw`, `/status`); the init draft shows through this box untitled by its kind."""
        rows: list[StyleAndTextTuples] = [[("class:transcript.error", f"✗ {error}")]] if error is not None else []
        if text:
            rows = markdown_lines(
                text,
                color=rich_color_system(),
                code_theme=self.cfg.code_theme,
                width=shutil.get_terminal_size().columns - 4,
                theme=self.printer.theme,
            )
        if not rows:
            rows = [([], "(no answer)")]
        self.btw_answer = [list(r) for r in rows]
        self.btw_cancelled = cancelled
        self.btw_kind = title
        self.btw_scroll = 0
        if self.pending is not None or self.question is not None:
            # an ask is waiting: the box would swallow the keys that answer it — the answer waits too
            self.btw_deferred = True
            self.printer.note(f"  {kind} answered — shown when the waiting ask is answered")
            self._invalidate()
            return
        self.popups.open_btw()
        self._invalidate()

    def _btw_yield(self) -> None:
        """An ask or a Question is about to wait: a side view, never a liability — the `/btw` box closes, as
        the viewer does. Its swallow-all is the last of a key's matches (`Keys.Any` sorts last in
        prompt_toolkit), so over a waiting ask it ate the `y`/`n`/`a` that answer it, and the turn
        stalled until the box was closed (the `/btw` sweep, A1; 2026-12-09)."""
        if self.popups.btw:
            self._close_btw()
        self.queue_pick = None  # the picker too: over a waiting ask its swallow-all would eat the y/n
        self.resume_pick = None  # the session picker (H12): the same swallow-all, the same reason

    def _btw_show_deferred(self) -> None:
        """The ask is answered: a side answer that ended under it is shown now."""
        if self.btw_deferred:
            self.btw_deferred = False
            self.popups.open_btw()
            self._invalidate()

    def _scroll_btw(self, rows: int) -> None:
        self.btw_scroll = max(0, self.btw_scroll + rows)
        self._invalidate()

    def _close_btw(self) -> None:
        self.popups.btw = False
        self._invalidate()

    def _agents_menu_rows(self) -> list[StyleAndTextTuples]:
        """One sub-agent per row, each cut to the box's inner width (the terminal's, less the
        frame) so no row wraps or clips: the glyph, number and description, then the state, the
        steps and the age — the description gives way first."""
        t = self.printer.theme
        inner = shutil.get_terminal_size().columns - 4
        rows: list[StyleAndTextTuples] = []
        for i, rec in enumerate(self.rt.agents.active):
            glyph, style = _agent_glyph(rec, t)
            mark = "reverse" if i == self.agents_pick else style
            tail = f" {rec.state} · {rec.steps} steps · {_age(rec.started)} "
            head = cut(f" {glyph} {rec.id}  {rec.description}", max(inner - len(tail), 12))
            rows.append([(mark, head.ljust(max(inner - len(tail), len(head)))), (mark, tail)])
        return rows

    def _toggle_agents_menu(self) -> None:
        """Ctrl-A, `/agents` or ↓ on the empty prompt: open the menu on the first sub-agent in
        flight, or close it."""
        if self.agents_pick is not None:
            self.agents_pick = None
        elif self.rt.agents.active:
            self.popups.open_agents()
        else:
            self.printer.message("no sub-agents running")
        self._invalidate()

    def _agents_selected(self) -> SubAgent | None:
        active = self.rt.agents.active
        if self.agents_pick is None or self.agents_pick >= len(active):
            return None
        return active[self.agents_pick]

    def _agents_move(self, delta: int) -> None:
        """j / k: move the pick, clamped to the ends — and off the top: ↑ (k) on the first sub-agent
        closes the menu, the cursor back in the prompt, the way ↓ on the empty prompt opened it."""
        if self.agents_pick is None:
            return
        if delta < 0 and self.agents_pick == 0:
            self.agents_pick = None
        else:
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
        viewer; q returns to the prompt (the turn, and the sub-agent, ran on meanwhile). Its rows are
        rendered whole, in the foreground (a sub-agent's transcript is short); the Printer is held
        while the viewer owns the terminal, and a fault is the viewer's to report, never the
        session's (`_show_transcript`)."""
        rec, self._agent_history = self._agent_history, None
        if rec is None or rec.loop is None:
            return
        try:
            lines = render_transcript_lines(
                rec.loop.messages,
                color=rich_color_system(),
                code_theme=self.printer.code_theme,
                theme=self.printer.theme,
                tool_names=self._tool_names(rec.loop),
            )
            self.printer.suspend()
            try:
                await show_transcript(
                    lines,
                    title=f" sub-agent {rec.id} · {rec.description[:48]} ",
                    theme=self.printer.theme,
                )
            finally:
                self.printer.resume()
        except Exception as e:
            self._say_now(f"sub-agent transcript failed: {type(e).__name__}: {e}")

    def _set_keys(self, mode: str) -> None:
        self.pt.app.editing_mode = EditingMode.VI if mode == "vi" else EditingMode.EMACS
        self.cfg = replace(self.cfg, editing_mode=mode)

    def _set_effort(self, level: str) -> None:
        """The live effort: read per request, so a running turn picks it up too."""
        if level not in EFFORT_LEVELS:
            self.printer.message(f"effort must be one of {', '.join(EFFORT_LEVELS)}")
            return
        self.rt.provider.effort = level
        self.model.effort = level
        self.restart_effort = level  # a restart hands it to the successor (the user, 2026-12-05: "effort should be saved between restarts")
        self._invalidate()

    def _invalidate(self) -> None:
        app = getattr(getattr(self, "pt", None), "app", None)  # the prompt session may not exist yet: a carried mode is applied before it
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    # -- the conversation window (`scroll = metro`) ------------------------------------------------

    def _reader(self) -> WindowReader | None:
        """The conversation window's last render for `Scroll`: one reader over the window, read on each
        ask — always the last frame's (no frame yet: `shown` is 0, and the questions say so). None
        where there is no conversation window."""
        window = self.pt.conversation_window
        if window is None:
            return None
        if self._window_reader is None or self._window_reader.window is not window:
            self._window_reader = WindowReader(window)
        return self._window_reader

    def _conversation(self) -> StyleAndTextTuples:
        """What the rows above the block show under `scroll = metro`: the transcript as the viewer
        renders it — no thinking: the block has the live tail, Ctrl-O the rest — the answer streaming
        so far, then metro's own rows (`Printer.lines`): those before the first message (the banner,
        the resumed line) above it; a row kept while a turn ran — a denial, a hook notice, a `!`
        command's output — where it happened, before the message that followed it (`Printer.lines`
        carries each row's `at`); the rest (a usage line, an idle note) under it. One formatted text with
        newlines, as the control wants; memoised on what can change it
        (the message count, the live buffer's length, the notes' count, the theme), since the control
        asks on every frame — and the finished messages' lines are kept across rebuilds (`_convo_done`):
        a streaming delta changes the live text alone, and re-rendering 500 messages per delta was
        half of the slow frames (32 ms; the control's per-frame split was the other). While following,
        the cursor line — what the Window scrolls to — is the last one, whatever the rows do."""
        printer = self.printer
        loop, loop_running = self.rt.loop, self.rt.loop.running
        messages = loop.messages
        # a finished turn with an answer folds its tool rows (`[repl] collapse_tools`; the user, 2026-12-11):
        # its recap's count row says what they were — the tools, the files — and Ctrl-O has every row (no
        # `check` in that call: a turn's closing warning is no answer, and folds nothing)
        folded = answered_turns(messages, turn_recaps(messages)) if self.cfg.collapse_tools else frozenset()
        recaps = (  # the turn's ledger; its last row warns of an unchecked edit, withheld while the turn runs
            turn_recaps(messages, count=breakdown_line, check=loop.check, open_=loop_running)
            if folded
            else turn_recaps(messages, check=loop.check, open_=loop_running)
        )
        # what can change the rows in place, beside the counts: the turn's closing usage line (held while
        # the turn runs; a frame is drawn under a Stop hook slower than the ticker, 2026-12-07) and the
        # recap — the fast model's line lands on the answer after the turn's last frame (until today the
        # window kept the answer's opening then). The recap lines as they stand, per answer: a resume
        # replays a `recap` record onto an earlier answer
        key = (
            len(messages),
            len(printer.lines),
            len(self._echoed),
            printer.code_theme,
            id(printer.theme),
            loop_running,
            tuple(recaps.values()),  # the recap lines as they stand — what the rows are drawn from
        )  # not the live text: the window shows whole answers
        if key != self._convo_key:
            top = self._top_text() if not self.scroll.following else None  # scrolled: the row shown at the top, to keep it there
            notes = printer.lines
            usage = printer.turn_usage_lines(messages, loop.prices_for(loop.model))
            if loop_running and usage:
                usage.pop(len(messages) - 1, None)  # the open turn gets its line when it closes, as the printed one
            at: dict[int, list[int]] = {}  # message index → the kept rows that precede it (a row kept mid-turn)
            for n, (_, _, where, *_) in enumerate(notes):  # a row is (text, dim, at[, kind]): the kind is optional
                if n >= self._convo_head and where >= 0:
                    at.setdefault(min(where, len(messages)), []).append(n)
            shell_at = self._shell_at  # the message indices of the `!` runs' prompts: their dim copy is left out, their output under them
            pinned = {where: (0, 0) for where in shell_at}
            # a `!` run's output stands under its own prompt — the result under its call, as the printed
            # REPL has it and as every tool's is. Until 2026-12-07 it stood above: kept before the prompt's
            # message existed and filed at the index that message took (the viewer's sweep, A7; the user's
            # choice). Its row leaves the "precede" map for `under`: spliced into its prompt's own lines,
            # right under the `> !` row — after the message would be below the prompt's leading blank
            under: dict[int, list[int]] = {}
            for i in shell_at:
                for n in list(at.get(i, [])):
                    if notes[n][2] == i:  # the run's own row: it named this prompt's index from before the message existed
                        at[i].remove(n)
                        under.setdefault(i, []).append(n)
                if not at.get(i):
                    at.pop(i, None)
            under_rows = {i: note_lines([notes[n] for n in ns]) for i, ns in under.items()}
            done = self._convo_done
            keep = 0  # the prefix that is still the same objects, all but the last message (the live one) — and drawn with the
            # rows it has now: the usage line (withheld while the turn ran) and the recap (landing after)
            while (
                keep < len(done)
                and keep < len(messages) - 1
                and messages[keep] is done[keep][0]
                and done[keep][2] == (keep in pinned)
                and done[keep][3] == (usage.get(keep), recaps.get(keep), keep in folded)
            ):
                keep += 1
            done = done[:keep]
            paths = tool_paths(messages)  # once per rebuild: a result rendered alone finds its call's file
            outcomes = tool_outcomes(messages)  # … and its outcome: a finished call's ● green or red
            blocks = tool_results(messages)  # … and its result, drawn directly under it
            for i in range(keep, len(messages) - 1):  # message by message: each turn's usage line closes it
                done.append(
                    (
                        messages[i],
                        self._message_lines(
                            messages[i],
                            usage.get(i),
                            pinned=i in pinned,
                            paths=paths,
                            outcomes=outcomes,
                            blocks=blocks,
                            recap=recaps.get(i),
                            under=under_rows.get(i),
                            fold=i in folded,
                        ),
                        i in pinned,
                        (usage.get(i), recaps.get(i), i in folded),  # what its rows were drawn with
                    )
                )
            self._convo_done = done
            body: list[StyleAndTextTuples] = []
            for i in range(len(messages)):
                body += note_lines(
                    [notes[n] for n in at.get(i, [])]
                )  # what happened before this message: a denial, a notice, a `!` output — whole rows, their kind with them
                body += (
                    done[i][1]
                    if i < len(done)
                    # whole answers only: the live message renders without its text until it is done —
                    # streamed, re-rendered and re-laid-out on every delta, it crawled and the eye read
                    # it twice (the user, 2026-12-03); the block's row says what the turn is doing
                    else self._message_lines(
                        messages[i],
                        usage.get(i),
                        live="",
                        pinned=i in pinned,
                        paths=paths,
                        outcomes=outcomes,
                        blocks=blocks,
                        recap=recaps.get(i),
                        under=under_rows.get(i),
                    )
                )
            # after the last message: a resumed or restarted line (`Printer.tail_note`), filed at the
            # message count — an index the loop above never visits, so it vanished (2026-12-03)
            body += note_lines([notes[n] for n in at.get(len(messages), [])])
            taken = {n for ns in at.values() for n in ns} | {n for ns in under.values() for n in ns}
            # the rest under it: a note kept while nothing ran, since the head
            tail = note_lines([row for n, row in enumerate(notes[self._convo_head :], start=self._convo_head) if n not in taken])
            lines = [*note_lines(notes[: self._convo_head]), *body, *echo_lines(self._echoed), *tail]
            self._convo_lines = lines
            self._convo_key = key
            if top is not None:
                self._keep_top(top)

    def _top_text(self) -> str:
        """The text of the row the window shows at the top while scrolled (`scroll.first`), or ""."""
        if self.scroll.following or not (0 <= self.scroll.first < len(self._convo_lines)):
            return ""
        return fragment_list_to_text(self._convo_lines[self.scroll.first])

    def _keep_top(self, top: str) -> None:
        """After a rebuild while scrolled: the row that was at the top is found again — `scroll.first` is
        an index into a list whose earlier part grew (a message's usage line when its turn closed, a
        `[denied]` or hook note filed before the viewport, a `!` output), so the same index showed a
        later row and the transcript crept under the reader (the user, 2026-12-03). `Scroll.keep_top`:
        the nearest match, outward from the old index; not found (it scrolled out, or a blank row), the
        index as it was."""
        lines = self._convo_lines
        self.scroll.keep_top(top, self.scroll.first, len(lines), lambda i: fragment_list_to_text(lines[i]))

    def _conversation_lines(self) -> list[StyleAndTextTuples]:
        """The conversation window's lines for the control (`_conversation`, memoised): read per frame,
        handed to the Window as they are — no joined text to split again, no copy."""
        self._conversation()
        return self._convo_lines

    def _message_lines(
        self,
        m: Message,
        usage_line: str | None,
        *,
        live: str = "",
        pinned: bool = False,
        paths: dict[str, str] | None = None,
        outcomes: dict[str, bool] | None = None,
        blocks: dict[str, ToolResultBlock] | None = None,
        recap: list[str] | None = None,
        under: list[StyleAndTextTuples] | None = None,
        fold: bool = False,
    ) -> list[StyleAndTextTuples]:
        """One message as the conversation window shows it: the viewer's rows (no thinking), the turn's
        usage line under the message that closed it, the live answer text under the last one. `pinned`:
        a `! command`'s run whose output the window has as metro's own rows — `under`, spliced right
        under the `> !` row, before the usage line; the dim copy the viewer carries is left out, so it
        is not shown twice. `paths`: the whole list's
        `tool_paths` — rendered alone, a result would never find the call whose file it edited, and
        a diff's code would go untokenised (2026-12-03, the user: "still no coloring of code in diff
        parts")."""
        lines = render_transcript_lines(
            [m],
            live_text=live,
            color=rich_color_system(),
            code_theme=self.printer.code_theme,
            theme=self.printer.theme,
            thinking=False,
            shell_output=not pinned,
            tool_names=self._tool_names(self.rt.loop),
            paths=paths if paths is not None else tool_paths(self.rt.loop.messages),
            outcomes=outcomes if outcomes is not None else tool_outcomes(self.rt.loop.messages),
            blocks=blocks if blocks is not None else tool_results(self.rt.loop.messages),
            fold=fold,
        )
        closing = [(usage_line, True)] if usage_line else []
        closing += [(f"  ↳ {line}", True) for line in recap or []]  # the turn's ledger under its usage line
        if under:  # a `!` run's output: under its own prompt, a unit with it — as a call with its result
            head = (
                lines[:-1] if lines and fragment_list_to_text(lines[-1]) == "" else lines
            )  # the prompt's closing blank goes after the pair
            return [*head, *under, *lines[len(head) :], *note_lines(closing)]
        return [*lines, *note_lines(closing)] if closing else lines

    def _tool_names(self, loop: AgentLoop) -> frozenset[str]:
        """The loop's tool names, for the renderers: a tool named in the model's prose (`` `Bash` ``)
        wears the tool colour (`text.model_markdown`); a sub-agent's own registry for its history."""
        return frozenset(loop.tools.names())

    def _conversation_cursor(self) -> Point:
        """The Window's cursor line: the row the window must have at its bottom. A Window with line
        wrapping scrolls only to keep its cursor visible (`_scroll_when_linewrapping` ignores
        `get_vertical_scroll`), and in one direction per cursor line: the offset is raised to what
        keeps a cursor *below* the window visible (the cursor's line becomes the last whole row) and
        lowered only as far as a cursor *above* it (the cursor's line becomes the first). So the
        cursor sits on the first line to show after a scroll up, on the last line that fits below it
        after a scroll down (`_cursor_line`), and on the very last line while following. The offset's
        The offset's preset lives in `_follow_conversation` — once per follow, in rows.
        Raised only by the rule, from the last render's heights, a long transcript's first frames
        under-counted the wrapped rows and the window crawled down a screen at a time (the user,
        2026-12-03; the pty resume scenario keeps every frame and none may show the head without the
        end) — hence the preset, in rows, when a follow begins."""
        line = self._cursor_line()
        return Point(0, line)

    def _cursor_line(self) -> int:
        """The cursor's line for the window as the REPL wants it — `Scroll.cursor()`'s answer over the last
        render: the last line while following; the first line to show after a scroll up; the last line
        that fits in the window below it after a scroll down."""
        return self.scroll.cursor(len(self._convo_lines), self._reader())

    def _follow_conversation(self) -> None:
        """The window to the end, and following from here on: the cursor line is the last one, whatever
        the rows do — and the offset starts *at* the end, preset once here (on `G`, on resume, when a
        scroll reaches the end), never per frame: a preset on every invalidation fought the cursor
        rule as the wrapped heights settled between frames, and the window crept a row at a time
        while idle, and `G` never landed (the user, 2026-12-04). The preset is `Scroll.preset`: past the
        end, once — the next render clamps to the exact end. Without a render yet (the first frame),
        the rule raises the offset itself from the cursor line."""
        self.scroll.follow()
        self._conversation()
        self.scroll.preset(self._reader(), len(self._convo_lines))

    def _scroll_conversation(self, lines: int) -> None:
        """The window up (`lines` negative) or down from where it is; down past the end follows again.
        `Scroll.scroll_by()` over the state — not the last render: notches arrive in batches (three
        packets before any frame), and each would otherwise move from the same stale frame."""
        reader = self._reader()
        if reader is None:
            return  # no conversation window (`scroll = terminal`)
        self._conversation()
        if self.scroll.scroll_by(lines, len(self._convo_lines), reader):
            self._follow_conversation()
        self._invalidate()

    def _half_page(self) -> int:
        reader = self._reader()
        return max(1, reader.shown // 2) if reader is not None and reader.shown else 10

    def _on_activity(self, text: str | None) -> None:
        self.model.set_activity(text)
        self._invalidate()

    def _disarm_quit(self, buffer: Any) -> None:
        self._quit_at = 0.0

    def _quit(self, app: Any, key: str) -> None:
        """Ctrl-C or Ctrl-D on an empty prompt: a warning first — "press it again to quit" — and
        the second press within `_QUIT_AGAIN_S` quits. A Ctrl-C that cleared the line and the one
        after it are one gesture, not a decision to leave (the clearing press does not arm it);
        any edit disarms (`_disarm_quit`), so an exit a slip of the finger started does not happen."""
        now = time.monotonic()
        if now - self._quit_at < _QUIT_AGAIN_S:
            app.exit(result=_EXIT)
        else:
            self._quit_at = now
            self.printer.note(self.printer.colorize(self.printer.theme.dim_code, f"press {key} again to quit"))
            app.invalidate()

    def _ctrl_c(self, buffer: Any, app: Any) -> None:
        """Ctrl-C: cancels what runs (the turn, a side question, the queue); with text on the line
        it clears it — the usual "abort this input" — and only on an empty prompt does it ask
        about leaving (`_quit`): never a silent exit."""
        if self._running():
            self._cancel()
        elif buffer.text:
            buffer.reset()
        else:
            self._quit(app, "Ctrl-C")

    def _ctrl_d(self, buffer: Any, app: Any) -> None:
        """EOF on the prompt: a character when there is text, else the quit guard (`_quit`)."""
        if buffer.text.strip():
            self._quit_at = 0.0
            buffer.delete(1)
        else:
            self._quit(app, "Ctrl-D")

    def _running(self) -> bool:
        turn = self.turn_task is not None and not self.turn_task.done()
        return turn or bool(self.btw_tasks)

    def _turn_running(self) -> bool:
        """A turn task is under way (a `! command`'s included). Not `_running`: a side question alone is
        nothing to wait for — a Telegram message may run beside it, as a typed prompt may."""
        return self.turn_task is not None and not self.turn_task.done()

    def _cancel(self) -> None:
        if self._running():
            for t in self.btw_tasks:  # a side question goes with the turn it was asked beside
                t.cancel()
            if self.turn_task is not None and not self.turn_task.done():
                self.turn_cancelled = True  # the task's CancelledError never reaches `_turn`'s loop: set here
                self.turn_task.cancel()
            dropped = len(self.queue) + len(self.rt.loop.pending_injections)
            self.queue.clear()
            self.rt.loop.clear_injections()  # a clarification is dropped with the turn it joined
            self._injected_raw.clear()
            self.model.queued = 0
            note = f"cancelled ({dropped} queued dropped)" if dropped else "cancelled"
            self.printer.note(note)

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
        self.denying = False
        if not req.future.done():
            req.future.set_result(value != "deny")
        self._invalidate()

    def _deny_open(self) -> None:
        """`n` on an ask: the line becomes the reason field (N9). What was typed on the prompt is kept for
        after; the ask's row says what Enter and Esc do."""
        if self.pending is None:
            return
        self.denying = True
        self._denied_draft = self.pt.default_buffer.text
        self.pt.default_buffer.reset()
        self._invalidate()

    def _deny_close(self, why: str) -> None:
        """Enter with the reason on the line, or Esc: the ask denied — with the words when there are any."""
        req = self.pending
        if req is not None and not req.future.done():
            req.denied_why = why
        self.denying = False
        self.pt.default_buffer.reset()
        self.pt.default_buffer.insert_text(self._denied_draft)
        self._answer("deny")

    async def _ask(self, req: PermissionRequest) -> bool:
        # the chat gets every ask when the REPL receives Telegram ("report to tg": the user may be
        # away from the terminal, 2026-12-03) — and the terminal gets every ask too, a Telegram-origin
        # turn's included (the user, 2026-12-05: "duplicate permission requests to repl, even when sent
        # to tg, user may answer in repl"); whichever side answers first resolves the one future, the
        # other's answer is ignored (`_close_telegram_ask` edits the message to the decision)
        self._btw_yield()
        to_chat = self.telegram is not None and self.rt.mcp is not None
        to_terminal = sys.stdin.isatty()
        if not to_chat and not to_terminal:
            return False  # the Printer has already explained; scripts never hang on a prompt
        posted: asyncio.Task[None] | None = None
        if to_chat:
            posted = asyncio.ensure_future(self._post_telegram_ask(req))
        try:
            if to_terminal:
                self.pending = req  # the question is a layout row right above the input (see _prompt_message)
                self._invalidate()
                self._cue("ask", req.preview)  # the ask's cue, unless the user is here
            return await req.future
        finally:
            if posted is not None:
                await posted  # the message is out: edit it to the decision below, whatever resolved it
            self.pending = None
            self._invalidate()
            if to_chat:
                await self._close_telegram_ask(req)
            self._btw_show_deferred()

    async def _post_telegram_ask(self, req: PermissionRequest) -> None:
        """The ask to the chat: Allow / Deny, and Always where a grant would hold (a call that asks whatever
        the grants say offers none), a tap's callback resolves it (`_telegram_callback`). The message id is
        kept for `_close_telegram_ask`."""
        mcp = self.rt.mcp
        assert mcp is not None
        await self._lead_to_chat()  # the lead-in first: the ask reads after it
        call_id = req.call.id
        why = f"\n*auto-check: {req.reason}*" if req.reason else ""
        # a tap is the answer; a typed reply is the no and its why (N9)
        text = f"⚠ **{display_tool_name(req.call.name)}**\n{code_span(req.preview)}{why}\n_Reply to deny, with the reason_"
        buttons = [["Allow", f"allow:{call_id}"], ["Deny", f"deny:{call_id}"]]
        if req.always:  # no "always" for a call that asks whatever the grants say (`!host`, a push): it would cover nothing
            buttons.append(["Always (session)", f"always:{call_id}"])
        self._telegram_ask = req  # what a tap's callback resolves
        if self.turn_origin == "telegram":
            self.model.set_activity(f"waiting · {display_tool_name(req.call.name)} — Telegram or here")
            self._invalidate()
        out = await mcp.call("telegram", "ask_permission", {"text": text, "buttons": buttons, "session": self._tg_session()})
        self._telegram_ask_msg = out.content.strip() if not out.is_error else ""

    async def _close_telegram_ask(self, req: PermissionRequest) -> None:
        """The ask resolved — by a tap or by the terminal: the message edited to the decision, its
        buttons cleared; a tap that came anyway is answered (its toast) and ignored."""
        mcp = self.rt.mcp
        assert mcp is not None
        self._telegram_ask = None
        decided = req.future.done() and not req.future.cancelled()
        decision = (
            (f"DENY: {req.denied_why}" if req.denied_why else "DENY") if not (decided and req.future.result()) else "ALLOW"
        )  # Ctrl-C: a deny
        msg_id, self._telegram_ask_msg = getattr(self, "_telegram_ask_msg", ""), ""
        if msg_id.isdigit():
            await mcp.call(
                "telegram",
                "edit_telegram",
                {
                    "message_id": int(msg_id),
                    "text": f"⚠ **{display_tool_name(req.call.name)}**\n→ {decision}",
                    "clear_keyboard": True,
                    "session": self._tg_session(),
                },
            )
        if self.turn_origin == "telegram":
            self.model.set_activity(None)
        self._invalidate()

    # -- the Progress tool's status line ----------------------------------------------------------------

    def _telegram_progress(self, plan: Plan) -> None:
        """With the inbox on, the turn's plan is one status line in the chat, edited in place as it moves
        (`post_status`, then `edit_telegram` — the message id kept for the turn, `_send_progress`). A task:
        never on the prompt's path, and a chat that cannot be reached loses a line, never a turn."""
        if self.telegram is None or self.rt.mcp is None:
            return
        task = asyncio.ensure_future(self._send_progress(plan))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send_progress(self, plan: Plan) -> None:
        text = f"▸ {code_span(plan.line())}"  # the model's words: a code span, so no markdown of its own
        try:
            if self._tg_progress_msg.isdigit():
                await self.rt.mcp.call(
                    "telegram", "edit_telegram", {"message_id": int(self._tg_progress_msg), "text": text, "session": self._tg_session()}
                )
                return
            out = await self.rt.mcp.call("telegram", "post_status", {"text": text})
        except Exception:
            return
        self._tg_progress_msg = "" if out.is_error else out.content.strip()

    # -- the Question tool's menu ---------------------------------------------------------------------

    def _prompt_live(self) -> bool:
        """A prompt is up and has not returned: what is on the line is the user's draft. After Enter the
        accepted text stays in the buffer an instant — a prompt typed mid-turn is on its way into the loop
        (`_submit_during_turn`), not a draft to put back; `app.future` is the prompt's."""
        app = getattr(self.pt, "app", None)
        return app is not None and app.is_running and app.future is not None and not app.future.done()

    async def _ask_question(self, req: QuestionRequest) -> str | None:
        """The chat gets the menu when the inbox is on (`_post_telegram_question`) and the terminal when
        there is one (`_ask_question_here`) — a Telegram-origin turn's included: as the asks go both
        ways ("report to tg"). Whoever answers first wins: the one future resolves, the other side's menu
        closes with a row saying what answered it, and the chat's message is edited to the choice. `""`
        only where nobody could be asked."""
        self._btw_yield()
        to_chat = self.telegram is not None and self.rt.mcp is not None
        posted = asyncio.ensure_future(self._post_telegram_question(req)) if to_chat else None
        try:
            return await self._ask_question_here(req)
        finally:
            if posted is not None:
                await posted  # the message is out: edited to the answer below, whatever resolved it
                await self._close_telegram_question(req)

    async def _ask_question_here(self, req: QuestionRequest) -> str | None:
        """The terminal's menu: a box right above the input, and the line under it is the answer field
        (`_prompt_message`, the `question` bindings): the line's own text waits in `_question_draft`
        and is back when the question is over. The future is the loop's, whichever way the wait ended:
        an option's label or the typed text; None = skipped; "" = nobody could be asked — no terminal
        to ask on."""
        if not sys.stdin.isatty():
            return ""  # no terminal: nobody could be asked on this side
        labels = [o.label for o in req.spec.options]
        self.question, self.question_typing, self.question_first = req, False, 0
        self.question_pick = labels.index(req.spec.default) if req.spec.default in labels else 0
        buf = self.pt.default_buffer
        self._question_draft = ""
        if self._prompt_live():
            self._question_draft, buf.text = buf.text, ""  # the line is the answer field: its own text waits
        self._invalidate()
        self._cue("ask", req.spec.question)
        try:
            return await req.future
        finally:
            self._question_close()

    def _question_close(self) -> None:
        """The question is over — answered, skipped, or its turn cancelled: the line's own text is back,
        in the live prompt or as the draft the next one opens with."""
        self.question, self.question_typing = None, False
        self._btw_show_deferred()
        text, self._question_draft = self._question_draft, ""
        if text:
            # answered from elsewhere under a half-typed line: the line keeps what is on it
            if self._prompt_live():
                if not self.pt.default_buffer.text:
                    self.pt.default_buffer.text = text
            else:
                self._draft = text
        self._invalidate()

    def _question_picking(self) -> bool:
        """The menu has the keys: nothing on the line, and Enter has not chosen `Type something`."""
        return not self.question_typing and not self.pt.default_buffer.text

    def _question_command(self) -> bool:
        """What is on the line is a `/command` or `! shell`, not an answer: Enter dispatches it as ever."""
        return self.pt.default_buffer.text.lstrip().startswith(("/", "!"))

    def _question_scroll(self) -> None:
        """The picked option is on the page: the box pages by rows and asks `widgets.question_first` on every
        render, so there is nothing to keep here but the redraw (until 2026-12-08 it counted option rows)."""
        self._invalidate()

    def _question_move(self, delta: int) -> None:
        """↑/↓: the pick moves, off one end onto the other (the last row is `Type something`)."""
        if self.question is None:
            return
        self.question_pick = (self.question_pick + delta) % (len(self.question.spec.options) + 1)
        self._question_scroll()
        self._invalidate()

    def _question_goto(self, index: int) -> None:
        """A digit: option `n` is the row `n - 1`, `0` the `Type something` row; one past the last option
        does nothing."""
        if self.question is None or not 0 <= index <= len(self.question.spec.options):
            return
        self.question_pick = index
        self._question_scroll()
        self._invalidate()

    def _question_enter(self) -> None:
        """Enter on an option: its label is the answer. On `Type something`: the line under the box is the
        answer field from now on, so a digit goes to it and not to the pick."""
        if self.question is None:
            return
        if self.question_pick < len(self.question.spec.options):
            self._question_resolve(self.question.spec.options[self.question_pick].label)
        else:
            self.question_typing = True
            self._invalidate()

    def _question_send(self) -> None:
        """Enter with an answer on the line: the text is the answer, verbatim — and it leaves the line,
        which is the prompt's again (the text typed before the question comes back to it)."""
        buf = self.pt.default_buffer
        text = buf.text
        buf.text = ""
        self._question_resolve(text.strip())

    def _question_escape(self) -> None:
        """Esc with nothing typed: on the line (`Type something`) it is back to the menu; else the
        question is skipped — an error result, and the model decides and says so."""
        if self.question_typing:
            self.question_typing = False
            self._invalidate()
        else:
            self._question_resolve(None)

    def _question_resolve(self, answer: str | None) -> None:
        req, self.question = self.question, None
        if req is not None and not req.future.done():
            req.future.set_result(answer)
        self._invalidate()

    # -- lifecycle ------------------------------------------------------------------------

    def _show_notices(self) -> None:
        """The loop's pending notices as kept rows — a background task that ended between prompts. Drained
        here and in `_run_then_drain`; never a turn of its own (an injection is one)."""
        for text in self.rt.loop.take_pending_notices():
            self.printer.note(f"  ⏹ {safe_text(text)}")

    def _stop_tasks(self) -> None:
        """The tasks nobody owns: cancelled, so the way out is theirs too (2026-12-12: the set was never
        cancelled — a comment said the exit did it, and `asyncio.run`'s shutdown was what did). The inbox's
        handshake in its backoff, the notice watcher, a toast: `gather`ed in `run()`'s `finally` after the
        turn and the side answers (`_gather_tasks`); a sub-agent is the registry's to stop."""
        for task in list(self._tasks):
            if not task.done():
                task.cancel()

    async def _gather_tasks(self) -> None:
        """Until the tasks `_stop_tasks` cancelled have ended, bounded: a task that swallows a cancel waits out
        the bound, and the exit goes on."""
        pending = [t for t in self._tasks if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=2.0)

    def _watch_notices(self) -> None:
        """The loop's notices wake an idle prompt: when one waits and no turn runs, the prompt returns
        `_NOTICES` — as a taken Telegram message ends it (`_telegram_end_prompt`) — so the row lands at
        once and the user's draft survives. Waits on the loop's `notice_event`, never a polling sleep (a
        poll is a hot loop under the suite's `fast_sleep`); under a turn the notice rides the next tool
        results, and the event stays set for the next idle prompt.
        The loop is read on every look, never caught once: a `/clear` swaps in a runtime with an event of
        its own (`_bind_runtime`), and a watcher on the first one's woke for nothing ever after — and until
        2026-12-12 the branch for a notice under a turn waited on `self._idle`, an attribute the class never
        had, so the watcher died with an AttributeError on the first task that ended under a turn."""
        loop = self.rt.loop
        if loop.notice_event is None:
            loop.notice_event = asyncio.Event()

        async def watch() -> None:
            while not self.exiting:
                loop = self.rt.loop
                if loop.notice_event is None:
                    loop.notice_event = asyncio.Event()
                await loop.notice_event.wait()
                if self.exiting:
                    return
                app = self.pt.app
                if loop.pending_notices and not self._turn_running() and app.is_running:
                    if app.future is not None and not app.future.done():
                        app.exit(result=_NOTICES)
                    await asyncio.sleep(0)  # let the loop's iteration print the row before the next look
                else:
                    # under a turn: the next tool results carry it, and `_turn_over` sets the event again
                    await self._wait_turn_over()

        task = asyncio.ensure_future(watch())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _wait_turn_over(self) -> None:
        """Until the turn under way has ended, bounded by the REPL's life. The notice rode the turn's tool
        results (`loop.py`: the harness's notices go with them), and `_turn_over` sets the event again for
        the prompt that follows."""
        task = self.turn_task
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)  # the turn ends by itself, by a cancel: never re-raised here
        else:
            await asyncio.sleep(0)  # yield: the event's wait returned, and something may have set it meanwhile

    async def run(self) -> int:
        if self.restarted and self.metro_scroll:
            self.printer.hard_clear()  # the window has the whole transcript: the predecessor's last frame is not worth the scrollback
        elif (
            self.cfg.clear_screen and not self.restarted
        ):  # a restart's successor under `terminal` keeps the page on screen: it is the context
            self.printer.clear_screen()
        if not self.restarted:  # a restart's successor prints no banner: it says `restarted metro …` instead
            self._banner()
        self._welcome()
        if self.carry.tasks:  # a successor with a predecessor's sandboxed tasks still running: back on the registry, their age whole
            for row in await self.rt.tasks.reattach(self.carry.tasks):
                self.printer.note(row)
            self.carry.tasks = []  # adopted or said: never carried twice
        try:
            for note in await self.rt.connect_mcp():
                self.printer.note(f"metro: {note}")
            for name in self.restart_mcp_off:  # the predecessor's `/mcp off`: the successor starts without them too
                self.printer.note(f"mcp: {await self.rt.mcp_switch(name, on=False)}")
            self.printer.tool_names = frozenset(
                self.rt.loop.tools.names()
            )  # the servers' names too: a tool named in prose wears the tool colour
            for note in await self.rt.session_start():
                self.printer.note(f"metro: {note}")
            if (sandbox_note := startup_note(sandbox_settings(self.rt.cfg, self.cwd, trusted=self.rt.trusted))) is not None:
                self.printer.note(f"metro: {sandbox_note}")  # where Bash runs, said once at the start
            if (budget_note := self._context_budget_note()) is not None:
                self.printer.note(f"metro: {budget_note}")  # a fresh request over the budget: the largest part named
            self._refresh_mcp_status()
            self._anchor_head()  # the banner, the MCP and hook notes: the head
            if self._tail_line is not None:  # the resumed or restarted line, under `metro`: after the transcript, not above it
                self.printer.note(self._tail_line)  # idle: filed at the transcript's end, above the first prompt that follows
                self._tail_line = None
            self._start_inbox()
            self.viewer.schedule_warm()  # the viewer's rows, rendered before the first Ctrl-O
            self._watch_notices()  # a background task ending while the prompt is idle: its row at once
            self._watch_schedules()  # a schedule due while this session is open: fired, its row here
            while not self.exiting:
                if self.serialize_prompts:
                    await self._wait_idle()
                await asyncio.to_thread(self.model.refresh_git)  # two git calls: off the event loop, as the session scan is
                if self.restart_why is not None and not self._running():  # due between prompts: no app was up to exit
                    if await self._restart(self.restart_why, carry_draft=False):
                        break
                    continue
                if not self._running():
                    self.model.set_activity(None)  # a turn still running keeps its indicator
                self._sessions = None  # /resume completes the sessions as they are now
                self._invalidate()
                try:
                    # a taken message between prompts, or parked under a turn: dispatched as the prompt's
                    if self._telegram_taken and not self._turn_running():
                        raise _InputSignal(self._telegram_taken[0])
                    text = await self._prompt()
                except _ExitSignal:
                    if await self._leave():
                        break
                    continue  # a worktree's menu is up: the prompt shows it, and its answer ends the session
                except _InputSignal as sig:
                    if self._telegram_taken[:1] != [sig.text]:
                        self._telegram_taken.append(sig.text)  # ended with a message the loop was not holding: it is now
                        self._telegram_ids.append(None)
                    if self._turn_running():
                        # taken under a running turn — the idle poll in flight when the turn began came
                        # back with it: the turn after this one, never a second one on the loop (2026-12-06:
                        # its prompt landed between a tool_use message and its results, and every later
                        # turn of that session failed the pairing check). Its end ends the prompt again.
                        continue
                    text = self._telegram_taken.pop(0)
                    source = self._telegram_ids.pop(0) if self._telegram_ids else None
                    if source is not None and source[1] <= self._tg_run.get(source[0], 0):
                        # the daemon handed back a message this session ran before a restart: a successor is given its
                        # predecessor's last take again, run or not (`Router.take`), and the exec cut the poll that would
                        # have said so (2026-12-09: one instruction ran three times)
                        self.printer.note(f"↘ from telegram · message {source[1]} already ran before the restart: not again")
                        if self.telegram is not None:
                            self.telegram.photos.pop(text, None)
                        continue
                    self._turn_tg = source
                    self._turn_images = (
                        self.telegram.photos.pop(text, []) if self.telegram is not None else []
                    )  # its photo, if one: the prompt's picture
                    # a Telegram message the inbox took: as if typed — the
                    # note row says where it came from, the turn's asks go back to the chat
                    self.printer.note("↘ from telegram")
                    self.turn_origin = "telegram"
                    # the mark is the model's (`prompts.TELEGRAM_MARK`): a prompt — one that joins a turn, queues,
                    # or runs now — carries it on the wire; a `/command` or `! shell` never does (it is not sent
                    # to the model, and a marked `/model` would not parse). Nor a `/skill` or an MCP
                    # `/server:prompt`: the line resolves, and what it resolves to is the prompt, marked
                    # there (`_resolved`). The echo shows the typed words.
                    resolved = self._prompt_command(text) or self._skill_command(text)
                    as_typed = parse_slash(text) is not None or text.startswith("!") or resolved
                    marked = text if as_typed else from_telegram(text)
                    if not self._running() and not self.metro_scroll:
                        self._echo(
                            telegram_echo(marked) or marked
                        )  # the `> ` row the prompt loop would have printed; under `metro` the message list has it
                    if await self._run_input(marked, drain=False):
                        break
                    if not self._running():  # a `/command`, not a turn: no turn's end resets the origin — the next typed turn asks here
                        self.turn_origin = "terminal"
                        self._turn_images = []  # and the command's photo is nobody's prompt
                        self._tg_ran()  # the command ran here and now: done, as a turn's end has it
                    continue
                except _RestartSignal:
                    if not await self._restart(self.restart_why or "requested"):
                        self._draft = self.pt.default_buffer.text  # refused: the prompt returns, the line with it
                        continue
                    break
                except _TranscriptSignal:
                    await self._show_transcript()
                    continue
                except _AgentHistorySignal:
                    await self._show_agent_history()
                    continue
                except _NoticesSignal:
                    self._show_notices()  # a background task ended: its row, and the prompt again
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
                if self.restart_why is not None and not self._running():  # /restart at an idle prompt
                    if await self._restart(self.restart_why):
                        break
                    continue  # refused: the REPL goes on
        finally:
            self.exiting = True
            self._release_terminal()  # a restart that never exec'd
            self._stop_tasks()  # the inbox's handshake, the notice watcher, a toast: cancelled, gathered below
            if self.telegram is not None:
                self.telegram.stop()
            if self.telegram_bus is not None:
                await self.telegram_bus.stop()
            self.viewer.cancel()  # the viewer's background render: not needed on the way out
            if self._running():
                self._cancel()
            await self._wait_idle()
            await self._drain_recap()  # the turn's summary, still in flight: its record before the session closes
            await self._drain_cues()  # … and its cue, still sounding
            await self._gather_tasks()
            if not self._runtime_closed:  # a restart closed it on its way out (SessionEnd's reason: "restart")
                await self.rt.aclose("exit")
            for row in self.rt.last_task_rows:  # a background task the close stopped on the way out: said, never silent
                self.printer.note(row)
            # the conversation goes into the terminal's scrollback (under `metro` the window held it;
            # `Printer.replay` prints its rows as the `terminal` mode's did), then the last line says
            # how to come back to it (a session that recorded nothing was never saved — no way back)
            if self.metro_scroll:
                self.printer.to_scrollback(self._conversation_lines(), self.pt.app.style)
            if self.rt.session.started:
                sid = self.rt.session.id
                resume = f"resume: metro --resume {sid}  ·  the latest here: metro --resume  ·  all of them: metro sessions"
                self.printer.announce(resume) if self.metro_scroll else self.printer.note(resume)
            if self.worktree is not None and not self._worktree_asking:  # nobody was asked (no terminal): kept, and said
                self._say_now(f"worktree kept: {self.worktree.path} · /worktree end merge|drop finishes it")
        return self.exit_code

    def _start_inbox(self) -> None:
        """The REPL's ear on the Telegram daemon (`TelegramInbox`), when one is configured for it and
        `--no-telegram` was not given: a record the inbox takes while the prompt is idle ends the
        prompt with `_InputSignal` and runs as the next turn; a callback resolves the pending ask;
        one taken under a turn waits for it (`_telegram_input`), and the inbox stays on its heartbeat
        until the loop has run what it took (`_telegram_busy`).
        The inbox has its OWN connection to the daemon (`MCPBus(url=…)`, its own manager): on the
        REPL's client, a call waits behind any call in flight, and a turn keeps that client busy —
        the heartbeat never got through while a turn ran, the tap waited for the sweep (2026-12-04:
        "the same place for the 5th time"). Started in a task of its own: the handshake is async."""
        if self.cfg.no_telegram or self.cfg.no_mcp or self.rt.mcp is None:
            return
        if not telegram_daemon_url(self.cfg, self.cwd):
            return
        bus = self.inbox_bus_factory()  # the tests hand in a fake; the real one is the daemon's own connection
        # a restart's successor polls under the key its predecessor did, when a `/clear` left that another
        # session's: the chat's default in the daemon is the key, and one nothing polls holds it to its TTL
        key = self.carry.tg_session or self.rt.session.id
        self.telegram = TelegramInbox(
            bus.manager,
            key,
            busy=self._telegram_busy,
            on_input=self._telegram_input,
            on_callback=self._telegram_callback,
            on_record=self._telegram_record,
            on_message=self._telegram_reply,
            commands=self._tg_commands,
            on_error=self._say_now,  # a failed poll is a row in the transcript, never a print above the prompt
            name=self._tg_name(),  # on every poll: the daemon names the `/sessions` row from a session's first touch
        )
        self.telegram_bus = bus
        bus.session = key
        bus.name = self._tg_name()  # `<dir> · <session>`: a REPL's sends named it "metro" in the chat until 2026-12-18
        if self.rt.mcp is not None:
            self.rt.mcp.decorate = self._tg_decorate  # the model's own sends to the chat are stamped with it too
        self._tasks.add(asyncio.ensure_future(self._connect_inbox(bus)))  # the handshake in its own task; a failure is said, never fatal

    def _tg_commands(self) -> list[tuple[str, str]]:
        """The session's commands for the chat's `/` menu: its MCP prompts in Telegram's spelling
        (`server_prompt` — `McpPrompt.flat`), the description its server declared. Read by the inbox on
        every poll; the daemon sets the chat's list when they change (2026-12-09: typed in full they ran,
        and the menu knew nothing of them)."""
        mcp = self.rt.mcp
        if mcp is None:
            return []
        return [(p.flat, p.description or f"the {p.server} server's {p.name} prompt") for p in mcp.all_prompts()]

    def _telegram_busy(self) -> bool:
        """The inbox's `busy`: a turn runs — or a taken message is not run yet. The turn a message starts
        is a task the prompt loop spawns after its next resume, and in that window the inbox polled
        idle again: for the 40 s of that poll the daemon handed it the chat's next message under a
        running turn (2026-12-06)."""
        return self._running() or bool(self._telegram_taken)

    def _tg_session(self) -> str:
        """The key the daemon routes by — the one the inbox polls under, and so the one a keyboard is posted
        under: a tap routes to the session that posted it. The process's, not the runtime's: a `/clear`
        swaps the session under the inbox (`_swap`) and the inbox goes on polling under the id it was
        built with, so a keyboard posted under the new session's id sent its taps to a session nothing
        polls — the daemon swept each at once (2026-12-08: "No metro instance took a button press" on a
        question's `Type something`, every button dead from a `/clear` until a restart, while plain
        messages — the chat's default, the old id — kept arriving)."""
        return self.telegram.session if self.telegram is not None else self.rt.session.id

    def _tg_name(self) -> str:
        """What the chat knows this session as — its row in `/sessions`, the first line of its messages: the
        project's directory and the session's id (`session_label`). A REPL's sends carried no name until
        2026-12-18, and the daemon's default named every one of them "metro"."""
        return session_label(self.cwd, self._tg_session())

    def _tg_decorate(self, server: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """The model's own `send_telegram` is stamped with the session's name when it carries no header; an
        explicit one stands — the first line is the sender's to choose."""
        if server == "telegram" and tool == "send_telegram" and not str(args.get("header") or "").strip():
            return {**args, "header": self._tg_name()}
        return args

    async def _connect_inbox(self, bus: MCPBus) -> None:
        """The inbox's handshake to the daemon, then its loop. A daemon that is down — or restarting under
        the handshake (a rebuild from a terminal turn, while a Telegram message was on its way) — is said
        once and retried with a backoff, for as long as the REPL lives: until 2026-12-09 this returned after
        one failure with "the inbox retries in the background", and nothing did — the successor of a
        restart sat ten minutes deaf, its chat's messages answered "no longer live" at the sweep."""
        backoff = 1.0
        said = False
        while True:
            try:
                await bus.start()
                break
            except asyncio.CancelledError:
                raise  # the exit cancels `_tasks` (2026-12-12: until then nothing did — the runner's shutdown ended it)
            except Exception as e:
                if not said:
                    self._say_now(f"telegram: the daemon is unreachable ({e}) — retrying every few seconds")
                    said = True
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15)
        if self.telegram is not None and not self.exiting:
            self.telegram.start()
            if said:
                self._say_now("telegram: the daemon is back — the inbox is listening")

    def _telegram_input(self, text: str, source: tuple[str, int] | None = None) -> None:
        """A Telegram message the inbox took: the next input, as if typed. It joins `_telegram_taken`,
        whose first ends the prompt with it (`app.exit(_InputSignal)`, as a queued `/exit` does) when the
        prompt is up and no turn runs under it; between prompts, or under a turn, it waits — the top of
        the loop dispatches it when no turn runs, `_turn_over` ends the prompt with it once the turn
        under way is over. Never queued behind an Enter: at an idle prompt it *is* the next turn; never
        a second turn on one loop (2026-12-06).

        **A plain message under a running turn joins the turn**, as a typed prompt does (`inject`: with the
        next tool results, marked `INJECTED_NOTE`) — not the turn after it. Until 2026-12-09 it waited
        there (the pairing rule above, read too widely), and the user watched a 36-minute turn end before
        the clarification reached the model. A `/command` or `! shell` still waits: nothing of them can be
        injected. Its Telegram mark travels with it; its id is marked run, so a restart's successor is
        not handed it again. A photo waits for the next turn with its caption, as before: the loop's
        injection carries words, and a picture rides a turn's prompt."""
        if self.exiting:
            return
        head, _, rest = text.partition(" ")  # `/status@bot focus` as the chat may spell it
        if self._turn_running() and head.split("@")[0].lower() == "/status":
            # out-of-band (2026-12-19, the user: "make /status be sent out-of-band"): beside the running turn, as a
            # typed one is, and answered in the chat whatever the turn's origin — it was asked there
            self._echo(text)
            self._tg_ran_one(source)
            self._start_btw(self._status_question(rest.strip()), "status", transcript=True, from_chat=True)
            return
        if self._running() and text and not text.startswith(("/", "!")) and not (self.telegram and self.telegram.photos.get(text)):
            marked = from_telegram(text)  # a prompt on the wire: it carries the mark
            self._echo(telegram_echo(marked) or marked, self._injection_note())
            self.rt.loop.inject(marked)
            self._injected_raw[marked] = telegram_echo(marked) or marked
            self._tg_ran_one(source)
            return
        self._telegram_taken.append(text)
        self._telegram_ids.append(source)
        self._invalidate()  # a new waiting prompt: `/queue`'s picker, if open, grows (the pty scenario: it stayed at one row)
        self._telegram_end_prompt()

    def _tg_ran_one(self, source: tuple[str, int] | None) -> None:
        """One Telegram message ran (an injected one, outside any turn of its own): its id kept for the
        restart's successor, as `_tg_ran` keeps the running turn's."""
        if source is not None:
            chat, mid = source
            self._tg_run[chat] = max(self._tg_run.get(chat, 0), mid)

    def _telegram_record(self, rec: dict[str, Any]) -> None:
        """A message the inbox took, whole: its words are the next input, and its chat and message id go beside
        them — the daemon hands a restart's successor its predecessor's last take again, run or not, and the id
        is what tells the two apart."""
        if self.exiting:
            return
        chat, mid = str(rec.get("chat_id") or ""), str(rec.get("message_id") or "")
        source = (chat, int(mid)) if chat and mid.isdigit() else None
        text = (rec.get("text") or "").strip()
        if rec.get("edited"):
            # the user edited a message the inbox took (N10, 2026-12-19; the daemon sends an edit on to the taker).
            # Still waiting in `_telegram_taken`: its new words replace the old in their place — one message reaches
            # the model. Otherwise it is the turn under way's own words, or it ran already: never a second prompt
            waiting = next((i for i, s in enumerate(self._telegram_ids) if s == source), None) if source else None
            if waiting is not None:
                self._telegram_taken[waiting] = text
                self._telegram_ids[waiting] = None  # its id would read as run before a restart: the new words are a new prompt
                self.printer.note(f"↘ from telegram · message {mid} edited in the chat: its new words wait in its place")
                self._invalidate()  # the picker's row, if open, shows the new words
            else:
                ran = "it is the turn under way" if self._turn_tg == source else "it ran already"
                self.printer.note(f"↘ from telegram · message {mid} was edited in the chat — not again: {ran}")
            return
        self._telegram_input(text, source)

    def _tg_ran(self) -> None:
        """The Telegram message the input under way came from has run — a turn's end, or a command that ran
        inline: its id is kept for the restart's successor (`tg_carry`, `_restart`)."""
        if self._turn_tg is not None:
            chat, mid = self._turn_tg
            self._tg_run[chat] = max(self._tg_run.get(chat, 0), mid)
            self._turn_tg = None

    def tg_carry(self) -> str:
        """What a restart's successor needs of this process's Telegram (`RESTART_TG_RUN_ENV`): `chat:id` per
        chat, the last message it ran."""
        return ",".join(f"{chat}:{mid}" for chat, mid in sorted(self._tg_run.items()))

    def _telegram_end_prompt(self) -> None:
        """End the prompt with the first taken Telegram message — when one waits and no turn runs under
        the prompt (under a turn a message is the *next* turn: it waits for `_turn_over`). A prompt
        already ending (a typed Enter won the race) leaves it to the loop's next iteration."""
        app = self.pt.app
        if not self._telegram_taken or self._turn_running() or not app.is_running:
            return
        if app.future is not None and not app.future.done():
            app.exit(result=_InputSignal(self._telegram_taken[0]))

    def _telegram_callback(self, rec: dict[str, Any]) -> None:
        """A tap on a permission ask's button (`<decision>:<call id>`): the ask's future resolves; a tap
        on the model picker's (`model:<id>`): the model is set; on a question's menu: it is answered
        (`_telegram_tap_question`). The daemon is answered either way so the tap shows its toast."""
        data = str(rec.get("data") or "")
        if data.startswith("model:"):
            task = asyncio.ensure_future(self._telegram_pick_model(rec))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return
        action, _, call_id = data.partition(":")
        if (question := self.pending_question_for(call_id)) is not None:
            self._telegram_tap_question(rec, question, action)
            return
        req = self.pending_ask_for(call_id)
        mcp = self.rt.mcp
        if mcp is not None and rec.get("callback_id"):
            task = asyncio.ensure_future(
                mcp.call("telegram", "answer_callback", {"callback_id": rec["callback_id"], "text": action.capitalize()})
            )
            self._tasks.add(task)  # the toast: fire-and-forget, but kept so it is not garbage-collected mid-flight
            task.add_done_callback(self._tasks.discard)
        if req is None or req.future.done():
            # a tap on an ask that is gone (resolved in the terminal, or the turn that asked ended):
            # the message is closed so it is never tappable again — the probe of 2026-12-04 left its
            # buttons standing after two ignored taps
            if mcp is not None and str(rec.get("message_id") or "").isdigit():
                expired = {"message_id": int(rec["message_id"]), "text": "→ expired", "clear_keyboard": True, "session": self._tg_session()}
                task = asyncio.ensure_future(mcp.call("telegram", "edit_telegram", expired))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return
        if action == "always" and self.rt.loop.permissions is not None:
            self.rt.loop.permissions.grant(req.call)
        # the terminal showed the question too: say what answered it — a tap resolved it from the chat,
        # and the row vanishing with no word looked like nothing happened (the user, 2026-12-05)
        self.printer.note(f"  → {display_tool_name(req.call.name)}: {action} via Telegram")
        req.future.set_result(action in ("allow", "always"))

    async def _telegram_pick_model(self, rec: dict[str, Any]) -> None:
        """A tap on the chat's model picker: the model from the next request on, the message edited to
        `→ <id>` with its buttons gone, the tap answered. A tap on a picker the session left behind
        still sets a model — the data names one, never a secret — and says which; a stale id fails
        loudly on the next request, as `/model <id>` does."""
        model = str(rec.get("data") or "")[len("model:") :]
        mcp = self.rt.mcp
        if mcp is not None and rec.get("callback_id"):
            await mcp.call("telegram", "answer_callback", {"callback_id": rec["callback_id"], "text": model})
        self._set_model(model)
        msg_id, self._telegram_models_msg = getattr(self, "_telegram_models_msg", ""), ""
        if mcp is not None and msg_id.isdigit():
            await mcp.call(
                "telegram",
                "edit_telegram",
                {"message_id": int(msg_id), "text": f"Model: `{model}`", "clear_keyboard": True, "session": self._tg_session()},
            )

    def pending_ask_for(self, call_id: str) -> PermissionRequest | None:
        req = self._telegram_ask
        return req if req is not None and req.call.id == call_id else None

    def pending_question_for(self, call_id: str) -> QuestionRequest | None:
        """The open question a tap's `<row>:<call id>` names, if it is still waiting."""
        req = self._telegram_question
        return req if req is not None and req.call.id == call_id and not req.future.done() else None

    async def _post_telegram_question(self, req: QuestionRequest) -> None:
        """The question's menu to the chat (`question_post`): a button an option, `Type something`, Skip;
        the message id is kept for `_close_telegram_question`, a tap names the call
        (`_telegram_callback`)."""
        mcp = self.rt.mcp
        assert mcp is not None
        await self._lead_to_chat()  # the lead-in first: the question reads after it
        text, buttons = question_post(req.spec, req.call.id)
        self._telegram_question, self._telegram_typing_msg = req, ""
        if self.turn_origin == "telegram":
            self.model.set_activity("waiting for an answer — Telegram or here")
            self._invalidate()
        out = await mcp.call(
            "telegram",
            "ask_permission",
            {"text": text, "buttons": [list(b) for b in buttons], "session": self._tg_session(), "one_a_row": True},
        )
        self._telegram_question_msg = out.content.strip() if not out.is_error else ""

    def _telegram_tap_question(self, rec: dict[str, Any], req: QuestionRequest, action: str) -> None:
        """A tap on the chat's menu: an option is the answer, `skip` a dismissal — the terminal's box closes
        with a row saying what answered it — and `type` posts the message that awaits a typed reply
        (`_post_telegram_typing`), both menus open meanwhile. The toast is the button's own text."""
        labels = {str(n): o.label for n, o in enumerate(req.spec.options)} | {"type": "⌨ Type something", "skip": "✕ Skip"}
        mcp = self.rt.mcp
        if mcp is not None and rec.get("callback_id"):
            task = asyncio.ensure_future(
                mcp.call("telegram", "answer_callback", {"callback_id": rec["callback_id"], "text": labels.get(action, action)})
            )
            self._tasks.add(task)  # the toast: fire-and-forget, but kept so it is not garbage-collected mid-flight
            task.add_done_callback(self._tasks.discard)
        if action == "type":
            task = asyncio.ensure_future(self._post_telegram_typing(req))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return
        answer = question_answer(req.spec, action)  # None: skip, or a row that names no option
        self._question_answered(req, answer, "  → skipped via Telegram" if answer is None else f"  → {answer} via Telegram")

    def _question_answered(self, req: QuestionRequest, answer: str | None, note: str) -> None:
        """The chat answered: the future resolves, and the terminal's box closes with it — a kept row says
        what answered it, as a tap on an ask does."""
        self.printer.note(note)
        if self.question is req:
            self._question_resolve(answer)
        elif not req.future.done():
            req.future.set_result(answer)

    async def _post_telegram_typing(self, req: QuestionRequest) -> None:
        """`Type something` was tapped: a message that awaits a typed reply goes out (`force_reply`), and the
        reply to it is the answer (`_telegram_reply`). The menus stay open: an option tapped meanwhile
        answers too, and this message is edited to the choice with the question's."""
        mcp = self.rt.mcp
        if mcp is None:
            return
        out = await mcp.call(
            "telegram",
            "ask_permission",
            {"text": question_reply(req.spec), "buttons": [], "session": self._tg_session(), "force_reply": True},
        )
        if not out.is_error and req is self._telegram_question:
            self._telegram_typing_msg = out.content.strip()

    def _telegram_reply(self, rec: dict[str, Any]) -> bool:
        """A message the inbox brought under a turn, answering a message that awaits one: the typed answer
        to the open question — or a typed reply to the chat's permission ask, which is a denial with those
        words (N9: the buttons are the allow, the keyboard the no and its why) — True, and the inbox lets it
        be. Anything else (a `/command` or `! shell`, a reply whose question is gone) is the next input, as any
        Telegram message under a turn is."""
        ask = self._telegram_ask
        if (
            ask is not None
            and not ask.future.done()
            and self._telegram_ask_msg
            and str(rec.get("reply_to") or "") == self._telegram_ask_msg
        ):
            text = str(rec.get("text") or "").strip()
            if text and not text.startswith(("/", "!")):
                self.printer.note(f"  → {display_tool_name(ask.call.name)}: denied via Telegram — {text.partition(chr(10))[0][:60]}")
                ask.denied_why = text
                if self.pending is ask:
                    self._answer("deny")
                else:
                    ask.future.set_result(False)
                return True
        req = self._telegram_question
        if req is None or req.future.done() or not self._telegram_typing_msg:
            return False
        if str(rec.get("reply_to") or "") != self._telegram_typing_msg:
            return False
        text = str(rec.get("text") or "").strip()
        if not text or text.startswith(("/", "!")):
            return False
        self._question_answered(req, text, f"  → {text.partition(chr(10))[0][:60]} via Telegram")
        return True

    async def _close_telegram_question(self, req: QuestionRequest) -> None:
        """The question is over — answered from either side, skipped, or its turn cancelled: the chat's
        message, and the one that awaited a typed reply, say what was chosen, their buttons gone."""
        mcp = self.rt.mcp
        assert mcp is not None
        self._telegram_question = None
        decided = req.future.done() and not req.future.cancelled()
        text = question_done(req.spec, req.future.result()) if decided else f"❓ {req.spec.question}\n→ cancelled"
        msgs = (self._telegram_question_msg, self._telegram_typing_msg)
        self._telegram_question_msg = self._telegram_typing_msg = ""
        for msg_id in msgs:
            if msg_id.isdigit():
                await mcp.call(
                    "telegram",
                    "edit_telegram",
                    {"message_id": int(msg_id), "text": text, "clear_keyboard": True, "session": self._tg_session()},
                )
        if self.turn_origin == "telegram":
            self.model.set_activity(None)
        self._invalidate()

    async def _prompt(self) -> str:
        self._offer_startup()  # once, from the real prompt: where a key can answer the menu (a stand-in's never gets it)
        if self.effort_pick is not None:
            self._cancel_effort_slider()  # the prompt ended under an open slider (a queued /exit)
        if self.metro_scroll:
            self.printer.home()  # the layout owns the whole screen: it starts at the top row, not where the block left the cursor
            renderer = self.pt.app.renderer
            if self._last_screen is not None:
                # a diff against the last frame, no erase — with its size: the renderer drops the
                # screen when the size differs, and the reset had nulled the size too
                renderer._last_screen, renderer._last_size = self._last_screen
        try:
            # raw=True: the proxy's default goes through Vt100_Output.write, which replaces every
            # ESC with '?', so the Printer's own ANSI printed as `?[2m…?[0m` (untrusted text is
            # stripped in text.safe_text instead)
            with patch_stdout(raw=True):
                result = await self.pt.prompt_async(default=self._draft)
        except (EOFError, KeyboardInterrupt):
            raise _ExitSignal from None
        self._draft = ""
        self.cfg.sound.last_key = time.monotonic()  # the prompt returned: the user is here — a turn ending within `ATTENDED_S` is watched
        if result is _EXIT:
            raise _ExitSignal
        if result is _RESTART:
            raise _RestartSignal from None
        if result is _TRANSCRIPT:
            self._draft = self.pt.default_buffer.text  # what was typed survives the detour
            raise _TranscriptSignal from None
        if result is _NOTICES:
            self._draft = self.pt.default_buffer.text  # what was typed survives, as the detours' does
            raise _NoticesSignal from None
        if result is _AGENT_HISTORY:
            self._draft = self.pt.default_buffer.text
            raise _AgentHistorySignal from None
        if isinstance(result, _InputSignal):
            self._draft = self.pt.default_buffer.text  # what was typed survives, as the detours' does
            raise result
        return str(result)

    async def _show_transcript(self) -> None:
        """Ctrl-O: everything so far — prompts, full thinking, calls with results, the live turn,
        refreshed while the viewer is open. The Printer's writes wait behind it (`suspend`): the
        viewer owns the terminal, and a row written now would land on it. The lines come from the
        per-message cache the warm-up fills (`ViewerCache.lines`): a cold open rendered every thinking
        block through rich at once — 1.3 s on a 777-message session — and the 0.4 s poll re-rendered
        the lot each time; now the first frame joins the warmed tail, the rest renders in the
        background while the viewer is open (a dim row says how much is still coming), and the poll is
        a key compare. A fault anywhere in it is caught: a note, back to the prompt — until 2026-12-07
        it left the prompt loop uncaught and ended the session (the viewer's sweep, A2)."""
        self.viewer.open = True  # the warm-up may render past the tail until the viewer closes
        self.viewer.schedule_warm()
        try:
            try:
                self.printer.suspend()  # inside the try: an exception from here or from the first `lines()`
                # must still resume — else every later row is held in `_held` for the rest of the session (a lead
                # of the architecture sweep, 2026-12-06)
                await show_transcript(
                    self.viewer.lines(),
                    title=f" transcript · session {self.rt.session.id[:8]} ",
                    theme=self.printer.theme,
                    refresh=self.viewer.lines,
                    leave=self._a_question_waits,
                )
            finally:
                self.printer.resume()
                self.viewer.closed()
        except Exception as e:
            self._say_now(f"transcript viewer failed: {type(e).__name__}: {e}")

    def _a_question_waits(self) -> bool:
        """A permission ask or the `Question` tool's menu is up: the Ctrl-O viewer closes so the prompt
        block can draw it (an ask under the open viewer was invisible in the terminal — the turn waited,
        nothing said so; the viewer's sweep, A3). Asked by the viewer on its beat and as the filter of
        every motion."""
        return self.pending is not None or self.question is not None

    def _reset_caches(self) -> None:
        """Another message list is in place (a swapped runtime, a resumed context): the rows rendered
        for the old one go — the caches check identity too, but holding another session's rows is
        memory for nothing."""
        self.viewer.reset()
        self._convo_key = None
        self._convo_done = []
        self._echoed.clear()  # another list: nothing of this screen's is placed in it
        self._shell_at.clear()

    def _compacted(self, ev: CompactionFinished) -> None:
        """A compaction just cut the message list under the kept rows and the `!` marks (`_shell_at`) —
        both name message indices, so both move with the messages (`Printer.refile`). Before the
        Printer keeps the compaction's own row: that one is filed after the cut and does not move."""
        cut = ev.summarized
        self.printer.refile(cut, head=self._convo_head)
        self._shell_at = {where - cut + 1 for where in self._shell_at if where >= cut}
        self._convo_key = None

    def _anchor_head(self) -> None:
        """A transcript begins — at the start of `run`, behind `/clear`, `/resume` — and everything
        said so far is its head: the banner, the swap's own notes (the MCP servers reconnect and say
        so again), the line naming the session. Under `scroll = metro` the head sits above the
        messages and scrolls away with them; as tail notes they stood under every output for the
        rest of the session."""
        self._convo_head = len(self.printer.lines)
        self._convo_key = None

    # -- restart: the sources are live in a new process, the session kept ---------------------------------

    def _sources_changed(self) -> bool:
        """The fingerprint moved *during this turn* (it edited metro's own `.py` files — by a write
        tool, a shell command, a checkout): the end against the turn's start, not the last look. Two
        REPLs share one tree, and against the last look the other's edits restarted this one on every
        turn it ended, writes or not (a read-only turn restarted after the parallel session's commit,
        2026-12-04). The baseline is remembered too, so a refused restart is not retried every turn
        until the tree changes again."""
        now = source_fingerprint(self._sources_dir)
        changed = now is not None and now != self._turn_sources
        self._sources = now
        return changed

    def _restart_if_due(self) -> None:
        """The turn task's end: a `/restart` queued behind the turn, or (`auto_restart`) a turn that
        changed the sources, restarts now — `app.exit(_RESTART)` from here, as a queued `/exit` does,
        so it runs between prompts with the terminal restored by prompt_toolkit (an `execve` under a
        live prompt would leave the tty in raw mode). A draft on the line does not hold it back: the
        text is carried to the successor (`RESTART_DRAFT_ENV`), which puts it on the line again."""
        # a cancelled turn never auto-restarts: the user stopped it, and a restart is a continuation
        # they did not ask for — the sources it wrote are picked up by the next turn that ends on its
        # own (the user: "metro is restarted on ctrl-c, when cancelling the turn", 2026-12-03). A
        # `/restart` queued behind the turn still goes: that one was asked for.
        if (
            self.restart_why is None
            and self.cfg.auto_restart
            and not self.turn_cancelled
            and (self._sources_dirty or self._sources_changed())
        ):
            self.restart_why = "the sources changed"
            self._sources_dirty = False
        elif self.restart_why is None and self.turn_cancelled and self._sources_changed():
            # a Ctrl-C'd turn may have written sources before the stop: not a restart now, but the tree
            # moved — the next turn that ends on its own brings it in (`_sources_dirty`). Said, not
            # silent: two hours of cancelled turns left the REPL on an old tree with nothing on screen
            # (2026-12-04). A `/restart` typed now queues behind whatever runs (`_drain_rest`).
            self._sources_dirty = True
            self._say_now(
                "the sources changed during the cancelled turn — /restart loads them now, or the next turn that ends on its own will"
            )
        app = self.pt.app
        if self.restart_why is None or self.exiting or self._running() or not app.is_running:
            return
        app.exit(result=_RESTART)

    def _hold_terminal(self) -> None:
        """A restart's exit runs with no prompt up, and the terminal as the prompt left it — cooked mode,
        where the line discipline turns an Enter into a newline: a prompt typed in that second reached the
        successor as words on its line, unsubmitted, waiting for a keystroke (the README said so,
        2026-12-05; seen in the pty 2026-12-07 — two prompts merged into one draft). Until the exec: no
        canonical lines, no echo, an Enter kept an Enter — the successor's prompt reads each key as the
        terminal sends it and submits. Output is left alone (a note still ends its line); an exit under
        the hold releases it (`_release_terminal`: `run`'s finally, the exec's failure)."""
        self._tty_attrs: list[Any] | None = None
        try:
            fd = sys.stdin.fileno()
            attrs = termios.tcgetattr(fd)
        except (AttributeError, OSError, ValueError, termios.error):
            return  # no terminal (a pipe, a test): nothing to hold
        held = list(attrs)
        held[0] &= ~termios.ICRNL
        held[3] &= ~(termios.ICANON | termios.ECHO)
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(fd, termios.TCSANOW, held)
            self._tty_attrs = attrs

    def _release_terminal(self) -> None:
        """The terminal as it was before `_hold_terminal` — a restart that did not happen."""
        attrs, self._tty_attrs = getattr(self, "_tty_attrs", None), None
        if attrs is not None:
            with contextlib.suppress(termios.error, OSError, ValueError):
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, attrs)

    async def _restart(self, why: str, *, carry_draft: bool = True) -> bool:
        """Replace this process by `metro --resume <id>` (`restart_argv`, this start's flags): the
        session is closed as an exit closes it — SessionEnd hooks with the reason, MCP down — the
        terminal is left as it is: under `scroll = terminal` the page on screen is the context the
        successor keeps (it finds `RESTART_ENV`, clears nothing, prints no banner, and says
        `restarted metro …` under this note); under `scroll = metro` the successor clears like a
        fresh start and its conversation window has the list. A draft on the line goes along
        (`RESTART_DRAFT_ENV`). `os.execve` hands over the same tty. The sources are import-checked
        first: a tree that does not import is refused — said on the terminal, whatever the scroll
        mode (under `metro` the window may not get another frame) — and False comes back: the REPL
        goes on. True when the process is on its way out (the exec, or its failure). Between prompts
        only: the prompt_toolkit app is not running."""
        root = own_checkout()
        if root is not None and (error := await asyncio.to_thread(startable, root)) is not None:
            # under `metro` a kept row, not a raw line: the window owns the screen between prompts and
            # the next frame painted over an `announce` — a refused restart was invisible, and the
            # REPL went a day on an old tree without saying so (2026-12-03)
            self.printer.note(f"not restarting: the sources do not import — {error}")
            self._say_now(f"not restarting: the sources do not import — {error}")
            self.restart_why = None
            self._turn_sources = source_fingerprint(self._sources_dir)  # the turn's baseline moves on: the same tree does not ask again
            return False
        sid = self.rt.session.id if self.rt.session.started else None  # nothing recorded: a fresh session, nothing to resume
        self.exiting = True
        self._hold_terminal()
        # the turn that brought the restart owes a summary and a cue: both are drained here, bounded —
        # the exec below is the process's last act, and neither could finish after it (2026-12-07)
        await self._drain_recap()
        await self._drain_cues()
        await self.rt.aclose("restart")
        self._runtime_closed = True
        self.carry.tasks = list(self.rt.carried_tasks)  # the sandboxed tasks still running: the successor re-attaches to them by name
        for row in self.rt.last_task_rows:
            self.printer.note(row)  # a host task stopped here: a process group cannot cross the exec — said, never silent
        # what was on the line goes along — unless no prompt is up (a restart that came due between
        # prompts): the buffer then still holds the accepted input, which is no draft
        self.restart_draft = (self.pt.default_buffer.text or None) if carry_draft else None
        self.printer.note(f"restarting metro ({why})" + (f" · session {sid}" if sid else ""))
        argv = list(self.restart_command) if self.restart_command is not None else restart_argv(sid)
        # the live effort goes along when the user had moved it off what the successor would start with
        self.carry.effort, self.carry.mode = self.model.effort, self.model.mode
        self.carry.tg_mirror, self.carry.mcp_off = self.tg_mirror, list(self.rt.mcp_off)
        # the inbox's routing key goes along when it is not the session resumed: the successor polls under it at
        # once, where a new key left the chat's default a dead one for the daemon's TTL (`RESTART_TG_SESSION_ENV`)
        self.carry.tg_session = self.telegram.session if self.telegram is not None and self.telegram.session != sid else None
        if self.carry.effort not in EFFORT_LEVELS:
            self.carry.effort = None
        env = self.carry.to_env(default_mode=self.rt.cfg.permission_mode, default_effort=self.cfg.active_provider().effort)
        try:
            os.execve(argv[0], argv, {**os.environ, **env})
        except OSError as e:
            self._say_now(f"restart failed: {e} · metro exits here; `metro --resume {sid or ''}` starts it again")
            self.exit_code = 1
            self._release_terminal()  # the process ends here after all: the terminal as it was
        return True

    def _say_now(self, text: str) -> None:
        """A line between prompts that must reach the terminal whatever the scroll mode: under `metro`
        the window may not get another frame (a refused restart, an exit)."""
        if self.metro_scroll:
            self.printer.announce(text)
        else:
            self.printer.message(text)

    def _start_turn(self, text: str) -> None:
        self._spawn_turn(self._drain(text))

    def _spawn_turn(self, run: Coroutine[Any, Any, None]) -> None:
        """The turn task, watched: its end is when a `/restart` queued behind the turn or a turn that
        changed the sources restarts (`_restart_if_due`)."""
        self.turn_task = asyncio.create_task(run)
        self.turn_task.add_done_callback(lambda _: self._turn_over())
        if self.telegram is not None:
            self.telegram.kick()  # a turn starts under the inbox's park: the next beat goes out now, not after the pulse

    def _turn_over(self) -> None:
        """The turn task's end: a `/restart` queued behind the turn, or a turn that changed the sources,
        restarts (`_restart_if_due`); a Telegram message that waited under the turn ends the prompt
        with it (`_telegram_end_prompt`: the next turn); and the inbox is kicked off whatever it waits
        in — no turn runs now, so its next poll is an idle one unless a taken message still waits."""
        self._tg_ran()  # first: what this turn ran is its successor's to know (`_restart` carries it)
        self._restart_if_due()
        # a restart goes first: what was taken is the daemon's to hand the successor (its pending, to a new client)
        if self.restart_why is None:
            self._telegram_end_prompt()
        if self.telegram is not None:
            self.telegram.kick()
        if self.rt.loop.pending_notices and self.rt.loop.notice_event is not None:
            self.rt.loop.notice_event.set()  # a notice that waited under the turn: the idle prompt's row, at once

    def _enqueue(self, text: str) -> None:
        """Enter during a turn: a command waits behind it, and a dim row says so at once — `(queued #n: … —
        waits for the turn)`, the toolbar counting it too. Until 2026-12-18 it was silent (the user: "commands,
        starting with ! are silently queued with no repl line"): Enter cleared the line and nothing said the
        command was taken. The `> ` line is still printed when the drain dispatches it — a command dropped with
        the queue (Ctrl-C) was asked for and never ran: its row says the first, the cancel note the second. A
        prompt is not queued: it joins the turn (`_inject`)."""
        self.queue.append(text)
        self.model.queued = len(self.queue)
        self._invalidate()
        line = safe_text(text).splitlines()[0] if text else ""
        self.printer.note(f"  (queued #{len(self.queue)}: {line[:96]}{'…' if len(line) > 96 else ''} — waits for the turn)")

    async def _drain(self, text: str) -> None:
        """The first input, then everything queued meanwhile, in order. This task *is* the turn
        task, so Ctrl-C cancels whatever runs here and the queue is dropped with it."""
        if await self._run_then_drain(self._run_input(text, drain=True)):
            self.exiting = True

    async def _run_then_drain[T](self, run: Awaitable[T]) -> T:
        """`run`, then whatever was queued meanwhile (`_drain_rest`). The queue is dropped and its
        counter cleared however `run` ends — even when it raised: a stale queue would run on the
        next Enter, and the toolbar would keep showing "N queued" at an idle prompt."""
        try:
            result = await run
            await self._drain_rest()
            await self._loop_continue()
            return result
        finally:
            self.queue.clear()
            self.model.queued = 0
            self.turn_origin = (
                "terminal"  # the backstop: `_turn` resets it at the turn's end, the prompt loop where a Telegram `/command` ran
            )
            self._invalidate()

    async def _loop_continue(self) -> None:
        """`/loop`'s hand-over (2026-12-20): after a turn and its queue, the plan's next bullet is the
        next turn, and again after that one — the chain goes on until a stop, each looped turn run as
        a turn of its own (its queue drained first, as any turn's). The stops, each said: every bullet
        done; the turn was cancelled, or ended in an error; the plan did not move (the same bullet
        again — stuck); a cap (`loop_left`). An ask never stops it: the turn asked, the user answered,
        the turn ended — the loop goes on (the user's pick: "Pause at an ask, then continue")."""
        while self.loop_left:
            plan = self.last_plan
            if plan is None or plan.done >= len(plan.steps):
                await self._loop_off("the plan is done")
                return
            if self.turn_cancelled or self.exit_code not in (0, None):
                await self._loop_off("cancelled" if self.turn_cancelled else "the turn ended in an error")
                return
            if self.loop_step is not None and plan.done == self.loop_done_before:
                await self._loop_off(f'stuck: "{self.loop_step}" again')  # `done` did not move past the bullet given
                return
            step = plan.steps[plan.done]
            self.loop_left -= 1
            self.loop_step, self.loop_done_before = step, plan.done
            await self._drain_rest()  # what the user queued during the turn runs before the loop's next one
            await self._run_input(LOOP_PROMPT.format(step=step), drain=True)
            if self.loop_left == 0:
                await self._loop_off("the cap (12 turns; /loop N raises it)")
                return

    async def _loop_off(self, why: str) -> None:
        self.loop_left = 0
        self.loop_step = None
        self.printer.note(f"  loop off — {why}")
        self._invalidate()

    async def _cmd_loop(self, args: str) -> bool:
        """`/loop`: the plan goes on by itself — each bullet done hands the model the next, until a stop
        (the user, 2026-12-20: "so i don't need to tell you go every time a bullet point is complete").
        Bare `/loop`: on, 12 turns at most; `/loop N`: on, N at most; `/loop off`: off. The plan as it
        stands when switched on is the one it works."""
        words = args.split()
        if words and words[0] in ("off", "stop"):
            await self._loop_off("asked")
            return False
        cap = LOOP_TURNS
        if words:
            if not words[0].isdigit():
                self.printer.note(f"  /loop [N|off] — not {words[0]!r}")
                self._invalidate()
                return False
            cap = int(words[0])
        plan = self.last_plan
        if plan is None or not plan.steps or plan.done >= len(plan.steps):
            self.printer.note("  loop: no plan to continue — publish one with Progress first")
            self._invalidate()
            return False
        self.loop_left = cap
        self.loop_step = None  # a fresh run: the stuck check starts with the bullet it hands over
        self.printer.note(f"  loop on · {cap} turns at most · {plan.done}/{len(plan.steps)} done · next: {plan.steps[plan.done]}")
        self._invalidate()
        return False

    async def _drain_rest(self) -> None:
        """Run whatever was queued meanwhile; also what was typed during a compaction, and the
        prompts that joined a turn but never reached it. A queued item is echoed as it is
        dispatched — never at Enter — so the transcript shows a command only once it runs; an
        injected prompt was echoed when it was sent. Again and again until nothing is left: a turn
        run here can itself collect injections, a queued `/compact` or `/btw` too."""
        if self.btw_tasks:  # the drain renders through `handle` — one live buffer — so a side
            await asyncio.gather(*self.btw_tasks, return_exceptions=True)  # question goes first
        for text in self.rt.loop.take_pending_notices():  # a task that ended between prompts: a row, never a turn
            self.printer.note(f"  ⏹ {safe_text(text)}")
        while not self.exiting:
            progress = False
            for text in self.rt.loop.take_pending_injections():  # sent mid-turn, never delivered
                self._injected_raw.pop(text, None)
                if self.exiting:  # /exit: the turn ended first, and so does the REPL
                    break
                await self._turn(text)  # a turn of its own now, already echoed
                progress = True
            self.queue_pick = None  # the queue is being run: a picker over it closes
            while self.queue and not self.exiting:
                item = self.queue.popleft()
                self.model.queued = len(self.queue)
                self._invalidate()
                self._echo(item)  # under `metro`: a pending row, cleared once dispatched (its output says it)
                if await self._run_input(item, drain=True):
                    self.exiting = True
                self._echoed.clear()  # dispatched: its output (or its turn's message) says it now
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
        tool results — a clarification in time); a command — `! command` too, and an MCP
        `/server:prompt`, which asks a server — waits in the queue, in order."""
        cmd = parse_slash(text)
        if cmd is not None and cmd.name == "queue":
            self._echo(text)  # dispatched at once, like an idle input: under `metro` a kept row (a slash command)
            await self._command(cmd)  # manages the queue itself: acts now, mid-turn
        elif cmd is not None and cmd.name in ("btw", "status"):
            self._echo(text)  # as above: the kept `> /btw` row — its usage line under it; the answer is the box's
            if cmd.name == "status":
                self._start_btw(self._status_question(cmd.args), "status", transcript=True)
            elif cmd.args:
                self._start_btw(cmd.args)
            else:
                await self._command(cmd)  # the usage line
        elif cmd is None and not text.startswith("!") and not self._prompt_command(text):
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
        self._echo(raw, self._injection_note())
        self.rt.loop.inject(text)
        self._injected_raw[text] = raw  # what /queue shows: the typed form, not a skill's body
        if not self.metro_scroll:  # under `metro` the echo row carries the note
            self.printer.note(f"  ({self._injection_note()})")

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

    def _prompt_command(self, text: str) -> bool:
        """An MCP prompt by name — `/server:prompt`, or Telegram's `/server_prompt` (`MCPManager.by_command`,
        one reading of the line wherever it was typed). It asks a server for its messages, so under a turn it
        queues like a command (nothing of it can be injected), and from the chat it is not marked as a
        prompt — the typed line never reaches the model; what it fetches does, marked (`_resolved`)."""
        mcp = self.rt.mcp
        if mcp is None or not text.startswith("/"):
            return False
        name = slash_name(text)
        if ":" not in name and "_" not in name:
            return False  # a prompt's name has a colon or an underscore: the rest is not the servers' to answer
        return bool(mcp.by_command(name))

    def _skill_command(self, text: str) -> bool:
        """`/skill args` by name: a user-invocable skill. From the chat it goes as typed — the skill loads,
        and what it loads is the prompt (until 2026-12-09 the line was marked and sent as the prompt itself,
        so the model read `/skill args` as words). At the terminal, typed under a turn, it still joins it."""
        return self.rt.skills.for_user(slash_name(text)) is not None

    async def _expand(self, text: str) -> Expanded | None:
        """What to send for a `/…` input: a skill's instructions or an MCP prompt's messages (`expand_slash`,
        the one resolver); None for an unknown command or skill."""
        return await expand_slash(self.rt, text)

    async def _run_input(self, text: str, *, drain: bool) -> bool:
        """One input: `! command` runs in the shell here and now, then goes to the model as the
        user's prompt; a slash command runs now, `/<skill> args` and `/server:prompt args` resolve to
        their prompt (`_resolved`), the rest is a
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
            return await self._command(cmd)
        if text.startswith("/"):
            # resolved in the turn task from the start: an MCP prompt's fetch is a request to a server (a
            # skill's is instant), and the prompt stays live while it runs — Ctrl-C cancels it as a turn's.
            # What it resolves to goes to `_turn` directly, never through the dispatch again: a fetched
            # prompt that starts with `!` is the model's to read, not a shell command.
            if drain:
                await self._resolved(text)
            else:
                self._spawn_turn(self._run_then_drain(self._resolved(text)))
            return False
        if drain:
            await self._turn(text)
        else:
            self._start_turn(text)
        return False

    async def _resolved(self, text: str) -> None:
        """A `/skill args` or an MCP `/server:prompt args` as a turn: resolved (`_expand`), and what comes
        back is the prompt — marked when the line came from the chat, the line's photo and its pictures the
        turn's. What cannot be resolved is a row (to the chat too, when the line came from there), and no
        turn: its photo is nobody's prompt."""
        loaded = await self._expand(text)
        if loaded is None or loaded.error is not None:
            self._turn_images = []
            if loaded is None:
                self.printer.message(f"unknown command or skill: {text.split()[0]} — /help")
            else:
                await self._report(loaded.error)  # to the chat too when the line came from there
            return
        body = loaded.text
        if self.turn_origin == "telegram":
            body = from_telegram(body)  # a prompt on the wire: it carries the mark, the typed line did not
        self._turn_images += loaded.images
        await self._turn(body)

    async def _turn(self, text: str) -> None:
        self.last_prompt = text
        images, self._turn_images = self._turn_images, []  # taken once: a retried prompt does not resend its picture
        loop = self.rt.loop
        self._turn_sources = source_fingerprint(self._sources_dir)  # the turn's start: what its end is compared against
        self.turn_cancelled = False
        to_chat, mirror_note = self._reply_goes_to_chat()  # the prompt came from the chat, or the mirror is on (`/tg`)
        said = self._tg_said  # the text the model showed during the turn: an ask to the chat sends what came before it
        self._tg_note = mirror_note
        failure: str | None = None
        facts = TurnFacts()
        self.model.turn = loop.turn + 1
        self.model.api_turn = 0
        self._tg_progress_msg = ""  # a new turn posts its own status line in the chat
        self.model.set_activity("thinking…")
        self._invalidate()
        ticker = asyncio.create_task(self._ticker())
        try:
            async for ev in loop.run_turn(text, images=images):
                self.model.observe(ev, chars=loop.streamed_chars)  # the counts every front-end keeps
                facts.see(ev)  # the closing facts — the ✗ line, the exit code, the cue — read once, for every front-end
                if isinstance(ev, ProgressUpdate):  # the plan goes to the chat too: one status line, edited in place
                    self.last_plan = ev.plan  # kept past the turn: `/loop` works the last published plan
                    self._telegram_progress(ev.plan)
                elif isinstance(ev, ModeChanged):
                    self._apply_mode(ev.mode)  # a plan approved under the turn: the mode it was entered from is back
                if isinstance(ev, CompactionFinished):
                    self._compacted(ev)  # before the Printer keeps its row: filed after the cut, it does not move
                if isinstance(ev, TurnFinished) and ev.cancelled:
                    self.exit_code = facts.exit_code
                    self.turn_cancelled = True
                    self.sound_pending = None  # a cancelled turn is the user's own doing: no cue
                    if self.printer.silent and not any(m.role is Role.ASSISTANT for m in loop.messages[loop.turn_first :]):
                        # cut before a message landed — only thought, or nothing: the list closes no turn, so the
                        # window would show the prompt alone (the user, 2026-12-06). The line is kept for it, as
                        # the printed REPL prints it.
                        self.printer.note(self.printer._usage_line(ev))
                elif isinstance(ev, TurnFinished):
                    # owed at the turn's end, unless the user was here all along — and never over an
                    # error: the loop yields its `LoopError` first and `TurnFinished` after (loop.py)
                    self.sound_pending = self.sound_pending or facts.cue
                    if ev.note:
                        self.printer.note(f"  ⚠ {ev.note}")  # a kept row where it happened: a model with no prices
                elif isinstance(ev, LoopError):
                    self.exit_code = facts.exit_code
                    if to_chat:
                        failure = facts.failure
                    self.sound_pending = facts.cue
                if to_chat:
                    if isinstance(ev, TextDelta):
                        said.append(ev.text)
                    elif isinstance(ev, LoopError):
                        pass  # the failure was taken above, with the cue
                    elif isinstance(ev, TurnFinished) and ev.cancelled:
                        failure = facts.failure
                if isinstance(ev, UserInjected):  # its message is in the list now: its pending echo goes, the others stay
                    raw = self._injected_raw.pop(ev.text, None)
                    if raw is not None:
                        self._echoed = [row for row in self._echoed if not row.startswith(f"{raw}  (")]
                elif isinstance(ev, TurnStarted):
                    self._echoed.clear()
                if isinstance(ev, (TurnStarted, TurnStep)):
                    self.viewer.schedule_warm()  # a message landed: its thinking renders in the background
                await self.printer.handle(ev)
                self._invalidate()
        finally:
            ticker.cancel()
            self.printer.close_calls()  # a turn that died in the handler leaves its ●s to no one
            cue = self.sound_pending
            self.sound_pending = None
            # at the turn's end: a turn's end or an error, never a cancel. The notification's body is the ✗ line on
            # an error, else the answer's opening (`summary_rows`: the recap's line when one has landed) — read
            # here, never waited for: the recap is a model's call, fetched after
            self._cue(cue, self._cue_body(loop, facts) if cue else "")
            recap = await self._recap(loop, text)  # the fast model's line: kept on the answer, drawn under the usage
            if (
                not self.metro_scroll and loop.turn
            ):  # under `terminal`: the ledger after the usage line, the window renders it from the list
                for line in recap:
                    self.printer.note(f"  ↳ {line}")
            self.model.end_turn()
            self.model.set_activity(None)
            self.turn_origin = "terminal"  # the turn the origin belonged to is over: the next one's asks and answer are the terminal's
            self._invalidate()
        if to_chat:
            await self._answer_to_chat(
                "".join(said), failure, note=self._tg_note, unchecked=unchecked_edit(loop.messages[loop.turn_first :], loop.check)
            )
        self._tg_said, self._tg_note = [], ""  # the turn is over: an ask outside one leads into nothing

    async def _recap(self, loop: AgentLoop, prompt: str) -> list[str]:
        """The turn's summary (`recap.summarise`, the user's choice 2026-12-06: a model's line): fetched
        after the answer is on screen — under `metro` in a task of its own (the window re-renders when
        the line lands; the prompt is never held), under `terminal` awaited here, bounded by
        `RECAP_TIMEOUT_S` (the prompt is idle at a turn's end; the recap prints with the usage line, as
        it always did). Returns the rows to print under `terminal`; a turn with no answer to summarise
        returns its count alone."""
        rows = loop.messages[loop.turn_first :]
        answer = recap_answer(rows)
        if answer is None or answer.recap:
            return recap_lines(rows, prompt, check=loop.check)
        provider = self.rt.provider
        model = loop.fast_model or loop.model

        session = self.rt.session  # the turn's own: taken now, before a /clear swaps in another (2026-12-08)

        async def fetch() -> str:
            summary = await summarise_turn(provider, model, prompt, answer.text)
            line = summary.line
            if line:
                answer.recap = line
                session.append("recap", message_id=answer.id, recap=line)  # the audit log: what was written, for which answer
                self._invalidate()
            if summary.kind:  # what the prompt asked to be, and where it came from: a reading needs a turn's kind to count
                session.append("turn_kind", turn=loop.turn, kind=summary.kind, size=summary.size, origin=origin_of(prompt))
            return line

        if self.metro_scroll:
            self._recap_task = asyncio.ensure_future(fetch())  # kept by name: the way out drains it (`run`'s finally)
            self._tasks.add(self._recap_task)
            self._recap_task.add_done_callback(self._tasks.discard)
            return []
        await fetch()
        return recap_lines(rows, prompt, check=loop.check)  # the line if it landed, the answer's own opening if not

    async def _drain_recap(self) -> None:
        """The way out: a summary still in flight is awaited, bounded — a `/exit` right after a turn
        must not lose the line its record would have carried (2026-12-06: the resumed session's recap
        had no third row because the process left before the task wrote it)."""
        task, self._recap_task = self._recap_task, None
        if task is None or task.done():
            return
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), RECAP_TIMEOUT_S + 1)

    async def _drain_cues(self) -> None:
        """The way out: a cue still sounding is awaited, bounded — `afplay` needs a second for Glass, and
        the process left before it played (the user, 2026-12-07: "no sound was played on turn end":
        every turn that changed a source restarted the REPL at its end, and the `execve` came first).
        A turn's cue is created in the turn's `finally` and never awaited; here it is, at most
        `PLAY_TIMEOUT_S` — the same bound the player has."""
        pending = [t for t in self.sounds if not t.done()]
        if not pending:
            return
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), PLAY_TIMEOUT_S + 1)

    async def _lead_to_chat(self) -> None:
        """The text the model showed before an ask is sent to the chat before the ask (`_post_telegram_ask`,
        `_post_telegram_question`): the turn's answer is one message at its end (`_turn`) and an ask goes out the
        moment it is raised — until 2026-12-10 the lead-in waited in the answer, and "Reading go as…" landed
        after the compaction question it led into (the user). What is sent is taken: the answer holds what came
        after, and the mirror's note rides the turn's first message."""
        said = "".join(self._tg_said).strip()
        self._tg_said.clear()  # in place: `_turn`'s `said` is this same list
        if said:
            await self._answer_to_chat(said, None, note=self._tg_note)
            self._tg_note = ""

    async def _answer_to_chat(self, answer: str, failure: str | None, *, note: str = "", unchecked: bool = False) -> None:
        """A Telegram-originated turn's answer to the chat, as the Telegram front-end delivers it at its
        turn's end (`telegram_ui._turn`) — a `/compact` asked from the chat its report (`_compact`,
        `_report`) — and, with the mirror on, a typed turn's answer too: `note` is then its first line,
        where it came from (`_reply_goes_to_chat`). The text the model showed during the turn, then
        `⚠ last edit unchecked` (`unchecked`: the terminal's closing row), then `✗ …` when it ended in an
        error or was stopped. Until 2026-12-05 the asks went back and the answer
        did not: a `Status` sent from the chat was answered in the terminal alone (the user). A send that
        fails is said here — the chat's reader is waiting for it."""
        mcp = self.rt.mcp
        if mcp is None:
            return
        if mcp.dead:  # the daemon restarted under this turn: its client is dead for good — reopen it, bounded
            try:
                await asyncio.wait_for(self.rt.reconnect_mcp(), 10)
            except Exception as e:
                self.printer.note(f"telegram: the daemon is not back — {type(e).__name__}: {e}")
        answer = answer.strip()
        if note:
            answer = f"{note}\n\n{answer}" if answer else note
        for text in (answer, UNCHECKED if unchecked else None, f"✗ {failure}" if failure else None):
            if not text:
                continue
            try:
                out = await mcp.call("telegram", "send_telegram", {"text": text, "session": self._tg_session()})
            except Exception as e:  # the daemon down: said, never fatal to the turn's end
                self.printer.note(f"telegram: the answer was not sent — {type(e).__name__}: {e}")
                continue
            if out.is_error:
                self.printer.note(f"telegram: the answer was not sent — {out.content.strip()}")

    async def _shell(self, command: str) -> None:
        """`! command`: the bash tool's run, here and now — no permission ask (the user typed it).
        The output in whole under the echoed input (`Printer.shell_result`), then the command and
        the output go to the model as the user's prompt — a turn of its own (`_turn`). The toolbar
        ticks like a turn's; Ctrl-C kills the process group as it does a call's and is the same
        130; a fault in the tool is the `✗` line a turn's fault is, and no turn follows."""
        tool = self.rt.loop.tools.get("Bash")
        if tool is None:
            self.printer.message("no Bash tool in this session")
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
        self._shell_at.add(len(self.rt.loop.messages))  # the prompt of the turn it starts, the index it will have
        self._convo_key = None
        await self._turn(shell_prompt(command, body))

    async def _ticker(self) -> None:
        """The prompt block's row while a turn runs: elapsed seconds, the output estimate between
        deltas; prompt_toolkit redraws on invalidation."""
        while True:
            await asyncio.sleep(0.25)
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
        """The chrome at the top of a fresh screen: the version, the model, the directory, the mode —
        a restart's successor prints none of it (`run`): the predecessor's page is what the user sees."""
        pc = self.cfg.active_provider()
        self.printer.message(f"metro {__version__} · {pc.model} via {pc.name} · {self.cwd} · /help")
        if self.cfg.permission_mode == "yolo":
            t = self.printer.theme
            self.printer.message(
                self.printer.colorize("\x1b[1m" + t.error_code + t.diff_remove_bg_code, " yolo mode ")
                + self.printer.colorize(t.error_code, " every tool call runs without asking")
            )

    def _welcome(self) -> None:
        """What the loaded session has to say: the skills, the resumed or restarted line, the replay."""
        loaded = len(self.rt.skills)
        if loaded:
            self.printer.note(f"{loaded} skill(s) loaded (/skills)")
        loop = self.rt.loop
        if loop.messages or loop.turn:  # `metro --resume`: a transcript came along — say which, the screen is fresh
            line = (
                f"restarted metro {__version__} · session {self.rt.session.id} · {loop.turn} turns · {len(loop.messages)} messages"
                if self.restarted  # the predecessor's screen stays: its transcript rows are the context, the note says what happened
                else f"resumed session {self.rt.session.id} · {loop.turn} turns · {len(loop.messages)} messages"
            )
            if self.metro_scroll:
                self._tail_line = line  # said after the head is anchored: the window files it at the transcript's end
            else:
                self.printer.note(line)
            if not self.restarted:
                self._replay()

    def _replay(self) -> None:
        """The loaded transcript into the scrollback as the live REPL drew it (`Printer.replay`): a fresh
        screen knows nothing of it, and the terminal's scrollback is where the user scrolls — the wheel
        and Ctrl-O have the thinking. Under `scroll = metro` there is nothing to replay: the conversation
        window renders the message list itself."""
        if self.metro_scroll:
            return
        loop = self.rt.loop
        self.printer.replay(loop.messages, prices=loop.prices_for(loop.model), check=loop.check)

    def _echo(self, text: str, note: str = "") -> None:
        """A dispatched input becomes a `> ` transcript line on the theme's prompt bar: an idle
        one at once, an injected prompt when it is sent, a queued command when the drain picks
        it up — never while it merely waits, so a dropped command leaves nothing behind. Under
        `scroll = metro` nothing is printed: an idle prompt (or a `! command`) is in the message list
        at once (the window renders it), an injected prompt is a pending row of the window
        (`_echoed`) until its message lands there, and a slash command — which never becomes a
        message — is a kept row (`Printer.prompt_row`), filed where it ran above its output: without
        it the window showed `effort: low` and the `/btw` answer with no command above them
        (2026-12-03, the pty suite's port to the window)."""
        if self.metro_scroll:
            if note:
                self._echoed.append(f"{text}  ({note})")
                self._invalidate()  # shown at once: the next event may be the step's end, which clears it
            elif parse_slash(text) is not None:
                self.printer.prompt_row(text)
                self._invalidate()
            return  # a prompt: the message is in the list at once, the window renders it
        self.printer.prompt(text)

    # -- commands --------------------------------------------------------------------------

    async def _command(self, cmd: Command) -> bool:
        """Run a slash command's handler (`_HANDLERS`, one per name in `commands.COMMANDS`); True
        when the REPL should exit."""
        return await _HANDLERS[cmd.name](self, cmd.args)

    async def _cmd_exit(self, args: str) -> bool:
        """`/exit`, `/quit`. In a worktree of this session's own the question comes first (`_worktree_menu`): the
        prompt stays up with the menu as its box, and the answer ends the session."""
        return await self._leave()

    async def _leave(self) -> bool:
        """True when the REPL may end now; False when a worktree's menu was put up and the prompt must stay."""
        if self.worktree is None or self._worktree_asking:
            self.exiting = True
            return True
        self._worktree_asking = True
        task = asyncio.ensure_future(self._worktree_menu())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return False

    async def _worktree_menu(self) -> None:
        """`/exit` in a session's own worktree asks first (the user's choice, 2026-12-08): keep it, merge it into the
        main tree's branch — a fast-forward, only when that tree is clean — or drop it with its branch. Esc, a
        dismissal, words that name none of them, a terminal nobody can be asked on: kept. The Question tool's menu
        on a prompt of its own, so the chat is asked too when the inbox is on."""
        from metro.types import QuestionOption, QuestionSpec, ToolCall, new_id

        wt = self.worktree
        assert wt is not None
        try:
            held = await asyncio.to_thread(worktree_status, wt)
        except WorktreeError as e:
            held = f"its state unknown ({e})"
        spec = QuestionSpec(
            f"Leave the worktree {wt.branch} — {held}?",
            [
                QuestionOption("Keep", "left as it is: resume here, merge or remove it by hand later"),
                QuestionOption("Merge", "fast-forward the main tree to it, then remove the worktree (only when that tree is clean)"),
                QuestionOption("Drop", "remove the worktree and delete the branch: what is unmerged in it is lost"),
            ],
            "Keep",
        )
        answer = await self._ask_question(
            QuestionRequest(ToolCall(new_id(), "Question", {}), spec, asyncio.get_running_loop().create_future())
        )
        how = (answer or "").strip().lower()
        if how not in ("merge", "drop"):
            self._say_now(f"worktree kept: {wt.path} · {held}")
        else:
            try:
                self._say_now(await asyncio.to_thread(merge_worktree if how == "merge" else drop_worktree, wt))
            except WorktreeError as e:
                self._say_now(f"worktree kept: {e}")
        self.exiting = True
        app = self.pt.app
        if getattr(app, "is_running", False):
            app.exit(result=_EXIT)  # as the quit guard ends the prompt

    async def _cmd_worktree(self, args: str) -> bool:
        """`/worktree [name]`: the rest of the session in a worktree of its own (`metro.worktree`) — a fresh runtime
        there; the session before stays on disk. `/worktree end keep` says what it holds;
        `end merge` fast-forwards the main tree's branch to it and removes it; `end drop` removes it and its
        branch — the last two bring the session back to the main tree."""
        words = args.split()
        if words[:1] == ["end"]:
            return await self._worktree_end(" ".join(words[1:]))
        if self.worktree is not None:
            self.printer.message(f"already in a worktree: {self.worktree.path} ({self.worktree.branch})")
            return False
        try:
            wt = await asyncio.to_thread(create_worktree, self.cwd, words[0] if words else None)
        except WorktreeError as e:
            self.printer.message(f"/worktree: {e}")
            return False
        await self._move_session(
            wt.path, wt, f"worktree {wt.branch} at {wt.path} · from HEAD: the main tree's uncommitted work stays there"
        )
        return False

    async def _worktree_end(self, how: str) -> bool:
        """`/worktree end keep|merge|drop`: a merge or a drop is git's to refuse (a dirty main tree, a branch gone) —
        refused, the worktree is kept and the session stays in it."""
        wt = self.worktree
        if wt is None:
            self.printer.message("not in a worktree")
            return False
        if how in ("merge", "drop"):
            try:
                said = await asyncio.to_thread(merge_worktree if how == "merge" else drop_worktree, wt)
            except WorktreeError as e:
                self.printer.message(f"/worktree end {how}: {e} · the worktree is kept")
                return False
            await self._move_session(wt.repo, None, said)
            return False
        if how not in ("", "keep"):
            self.printer.message("usage: /worktree end keep|merge|drop")
            return False
        try:
            held = await asyncio.to_thread(worktree_status, wt)
        except WorktreeError as e:
            held = f"its state unknown ({e})"
        self.printer.message(f"worktree kept: {wt.path} · {held}")
        return False

    async def _move_session(self, cwd: Path, worktree: Worktree | None, said: str) -> None:
        """The session moves to another working tree — into a worktree of its own, or back to the main one: a fresh
        runtime there; the session before stays on disk; the status line's tree moves too."""
        old = self.rt.session.id if self.rt.session.started else None
        if self.rt.hooks is not None:  # CwdChanged (metro's own): the session leaves this tree — a project's hooks may want reloading
            outcome = await self.rt.hooks.run("CwdChanged", {"old_cwd": str(self.cwd), "new_cwd": str(cwd)})
            for notice in self.rt.loop._hook_notices(outcome):
                self.printer.note(notice.text)
        self.cwd, self.worktree = cwd, worktree
        self.model.cwd = cwd
        await self._rebuild(build_runtime(self.cfg, cwd, on_activity=self._on_activity), reason="worktree")
        back = f" (the session before: /resume {old})" if old else ""
        self.printer.message(f"{said}{back}")
        self._anchor_head()

    async def _cmd_plan(self, args: str) -> bool:
        """`/plan`: plan mode (2026-12-08) — the model reads and thinks and changes nothing until it presents a plan
        with `ExitPlanMode` and the user approves it; the approval returns to the mode plan was entered from.
        `/plan` again leaves it now. Shift+Tab from plan goes back the same way."""
        if self.model.mode == "plan":
            policy = self.rt.loop.permissions
            self._apply_mode((policy.plan_from if policy is not None else "") or "ask")
            self.printer.message(f"plan mode off · back in {self.model.mode} mode")
        else:
            self._apply_mode("plan")
            self.printer.message(
                "plan mode · nothing changes until a plan is approved: the model reads, thinks and presents one "
                "with `ExitPlanMode` · /plan again leaves it"
            )
        return False

    async def _cmd_restart(self, args: str) -> bool:
        """Between prompts the loop restarts at once (`run`); behind a turn, when it ends and the
        line is empty (`_restart_if_due`). The sources are import-checked there."""
        self.restart_why = "requested"
        return False

    async def _cmd_help(self, args: str) -> bool:
        self.printer.message(help_text())
        return False

    async def _cmd_clear(self, args: str) -> bool:
        await self._rebuild(build_runtime(self.cfg, self.cwd, on_activity=self._on_activity), reason="clear")
        self.printer.message("started a new session")
        self._anchor_head()
        return False

    def _context_report(self):
        """The report `/context` prints and the start's budget note reads: the parts as composed now, the
        instructions by file, the tools by owner, the conversation as the wire sends it."""
        from metro.context import build_report, conversation_chars, spec_chars, tool_groups
        from metro.instructions import load_instructions

        return build_report(
            prompt_parts(
                self.rt.cfg,
                self.cwd,
                skills=self.rt.skills,
                frontend="terminal",
                check=project_check(self.cfg, self.cwd, trusted=self.rt.trusted),
            ),
            [(d.path, d.kind, d.text) for d in load_instructions(self.cwd)],
            tool_groups(self.rt.loop.tools.specs(), spec_chars),
            deferred=len(self.rt.loop.tools.deferred()),
            conversation_chars=conversation_chars(self.rt.loop.wire()),
            limit=self.rt.cfg.active_provider().context_limit,
            used=self.rt.loop.context_used,
        )

    def _context_budget_note(self) -> str | None:
        """`metro.context.start_note`: said once at the start when a fresh request is over `PROMPT_BUDGET`.
        A runtime whose skills cannot be listed (a test's stand-in registry) says nothing: the note is a
        courtesy, never a reason for a start to fail."""
        from metro.context import start_note

        if not callable(getattr(self.rt.skills, "model_listing", None)):
            return None
        try:
            return start_note(self._context_report())
        except Exception:
            return None  # a note that cannot be built is skipped: the session starts the same

    def _cmd_context(self, args: str) -> bool:
        """`/context`: what one request is made of — the system prompt's parts, the instructions by file, the
        tools by owner, the conversation as the wire sends it — in estimated tokens (`metro.context`), the
        model's own count beside them. The parts are composed as they are now; a session resumed on an
        older prompt is told the two differ (a `/reload` since). B1 of the gaps sweep (2026-12-11)."""
        from metro.context import format_report

        report = self._context_report()
        for line in format_report(report, turn=self.rt.loop.turn):
            self.printer.message(safe_text(line))
        frozen = self.rt.loop.system
        if frozen and sum(p.chars for p in report.prompt) + len(report.prompt) - 1 != len(frozen):
            # composed as they are now, beside the frozen one: a resume's prompt predates a later `/reload`
            self.printer.message("  (the session's prompt was composed before a later change — /reload refreshes it)")
        return False

    async def _cmd_usage(self, args: str) -> bool:
        loop = self.rt.loop
        self.printer.message(
            f"turns {loop.turn} · in {loop.usage.total_input} · out {loop.usage.output_tokens} "
            f"· cache {loop.usage.cache_read_input_tokens}"
            + (f" · ${loop.cost_usd:.4f}" if loop.cost_usd else "")
            + f" · ctx {self.model.ctx_pct:.0f}% · session {self.rt.session.id}"
        )
        if loop.side_questions:
            # apart from the turns': a side question carries the whole system prompt, and no turn's totals
            self.printer.message(
                f"side questions {loop.side_questions} · in {loop.side_usage.total_input} · out {loop.side_usage.output_tokens}"
                f" · cache {loop.side_usage.cache_read_input_tokens}"
                + (f" · ${loop.side_cost_usd:.4f}" if loop.side_cost_usd else "")
                + " · not in the turns' totals"
            )
        return False

    async def _cmd_skills(self, args: str) -> bool:
        for skill in self.rt.skills.all():
            flag = "  (slash only)" if skill.disable_model_invocation else ""
            self.printer.message(f"{skill.qualified_name} [{skill.source}] — {skill.description[:100]}{flag}")
        if not len(self.rt.skills):
            self.printer.message("no skills found")
        return False

    async def _cmd_permissions(self, args: str) -> bool:
        policy = self.rt.loop.permissions
        info = policy.describe() if policy is not None else {"mode": self.model.mode, "session_grants": []}
        grants = ", ".join(info["session_grants"]) or "(none)"
        prefixes = f" · session bash prefixes: {', '.join(info.get('session_allow_bash', []))}" if info.get("session_allow_bash") else ""
        auto = policy.auto if policy is not None else None
        classifier = f" · classifier {auto.model}" if auto is not None and info["mode"] == "auto" else ""
        self.printer.message(f"mode {info['mode']}{classifier} · session grants: {grants}{prefixes}")
        scratch = info.get("scratch_paths") or []
        if scratch:
            self.printer.message(f"rm / mv inside {', '.join(scratch)} never ask")
        kept = info.get("deny_paths") or []
        if kept:
            self.printer.message(f"kept from the model: {', '.join(kept)}")
        return False

    async def _cmd_effort(self, args: str) -> bool:
        if not args:
            self.printer.message(
                f"effort: {self.model.effort} · {' / '.join(EFFORT_LEVELS)} (Ctrl-T opens the slider; applies from the next request)"
            )
        else:
            self._set_effort(args.strip())
            self.printer.message(f"effort: {self.model.effort} (applies from the next request)")
        return False

    async def _cmd_sound(self, args: str) -> bool:
        """The cues, and the mute (the user, 2026-12-06: "rework sound capability from hook to harness
        natural feature, together with mute ability"). `/sound off` writes `~/.metro/sound-muted` — a
        file, so a restart keeps it; `/sound on` removes it. `[sound]` in the config names the files, and
        `notify = true` adds a desktop notification to each cue, `notify = "asks"` to an ask alone — both
        silenced by the same lever."""
        arg = args.strip()
        if arg in ("on", "off"):
            self._set_muted(arg == "off")
        state = "muted" if muted() else ("on" if self.cfg.sound.enabled else "off ([sound] enabled = false)")
        self.printer.message(f"sound: {state}")
        if not muted() and self.cfg.sound.enabled:
            for event in ("turn_end", "ask", "error"):
                name = self.cfg.sound.files.get(event, "")
                self.printer.message(f"  {event}: {name.rsplit('/', 1)[-1] if name else 'the terminal bell'}")
            self.printer.message(f"  a turn answered within {ATTENDED_S:.0f}s of your last key is being watched: no cue")
        if self.cfg.sound.notify is True:
            self.printer.message("  a desktop notification with each cue ([sound] notify = true) — the same mute")
        elif self.cfg.sound.notify == "asks":
            self.printer.message('  a desktop notification on an ask alone ([sound] notify = "asks") — the same mute')
        self.printer.message("  /sound on|off · Ctrl-S")
        return False

    def _reply_goes_to_chat(self, kind: str = "") -> tuple[bool, str]:
        """Where a reply goes, and the first line that says in the chat where it came from: a prompt that
        came from the chat is answered there; with the mirror on (`tg_mirror`, `/tg`) every reply goes
        there as well as here (the user, 2026-12-08: "toggle sending all replies to both tg & repl"). The
        note is Markdown in the text, never the header — the header is the session's name in the chat's
        `/sessions` picker (`Daemon.send`). Decided once, as the reply's turn or question starts."""
        if self.turn_origin == "telegram":
            return True, f"*{kind}*" if kind else ""
        if not self.tg_mirror:
            return False, ""
        return True, "*" + " · ".join([kind, "↖ from the terminal"] if kind else ["↖ from the terminal"]) + "*"

    def _side_event(self, ev: Any, kind: str) -> None:
        """A side question's event as it comes (`collect_ask`): the retry's line, counted like any row —
        safe beside an open ● — and a redraw."""
        if isinstance(ev, RetryScheduled):
            self.printer.note(f"  {kind}: {retry_row(ev)}")
        self._invalidate()

    def _tg_row(self) -> str:
        state = "on · every reply goes to the chat as well as here" if self.tg_mirror else "off · a reply goes where its prompt came from"
        return f"tg: {state} (Ctrl-G, /tg)"

    def _set_tg_mirror(self, on: bool) -> bool:
        """The session's switch, and the row that says which way it went. Needs the chat's ear: with no
        inbox (no daemon configured, `--no-telegram`) the switch is not there to flip — said, and left as
        it was. Returns whether it now stands as asked."""
        if self.telegram is None:
            self.printer.message("tg: no Telegram inbox in this session — no daemon configured, or --no-telegram")
            return False
        self.tg_mirror = on
        self.printer.message(self._tg_row())
        self.printer.message(self.telegram.status())  # the inbox's own state: a mirror is only as good as its ear
        self._invalidate()  # the footer names the state
        return True

    def _toggle_tg_mirror(self) -> None:
        """Ctrl-G: `/tg` with no argument."""
        self._set_tg_mirror(not self.tg_mirror)

    async def _cmd_tg(self, args: str) -> bool:
        """`/tg [on|off]`: the session's Telegram mirror (Ctrl-G). Off, a reply goes where its prompt came
        from — a typed turn's answer is the terminal's alone, a chat prompt's comes back to the chat; on,
        every reply goes to both: a turn's answer and failure, a `/btw` answer, a command's report (`_report`).
        Asks and questions are both sides' already. Switched on from here, the chat hears the row — the
        proof the way is open. A restart's successor keeps the state (`RESTART_TG_ENV`)."""
        arg = args.strip()
        if arg not in ("", "on", "off"):
            self.printer.message("usage: /tg [on|off] — every reply to the Telegram chat as well as here")
            return False
        if not self._set_tg_mirror(not self.tg_mirror if not arg else arg == "on"):
            return False
        if self.turn_origin == "telegram" or (self.tg_mirror and arg != "off"):
            await self._answer_to_chat(self._tg_row(), None)
        return False

    def _cue_title(self) -> str:
        """The notification's title: the session's name as the chat knows it (`config.session_label`)."""
        return session_label(self.cwd, self.rt.session.id)

    def _cue_body(self, loop: AgentLoop, facts: TurnFacts) -> str:
        """The notification's text on a turn's end: the ✗ line on an error (or a cancel, which never cues),
        else the answer's opening — the recap's line when one has landed (`summary_rows`)."""
        if facts.failure:
            return facts.failure
        answer = recap_answer(loop.messages)
        return " ".join(summary_rows(answer)) if answer else ""

    def _cue(self, event: str | None, body: str = "") -> None:
        """The cue, in a task of its own — never on a turn's or an ask's path, and never a fault there:
        `play` answers None when nothing is to sound (muted, watched, off), and the task is dropped when
        done so the set never grows. `body` is the desktop notification's text (`[sound] notify`): the
        call's line on an ask, the answer's opening on a turn's end, the error on an error — the same
        decision as the sound's, the same mute."""
        if event is None:
            return
        task = play(event, self.cfg.sound, title=self._cue_title(), body=body)
        if task is None:
            return
        self.sounds.add(task)
        task.add_done_callback(self.sounds.discard)

    def _set_muted(self, on: bool) -> None:
        set_muted(on)
        self.model.muted = on  # the toolbar's 🔇
        self.printer.note("  sound muted" if on else "  sound on")
        self._invalidate()

    def _toggle_sound(self) -> None:
        self._set_muted(not muted())

    async def _cmd_keys(self, args: str) -> bool:
        mode = args.strip() or self.cfg.editing_mode
        if args.strip() and mode not in ("vi", "emacs"):
            self.printer.message("keys: vi or emacs")
        else:
            self._set_keys(mode)
            self.printer.message(f"keys: {mode}" + ("  (Esc → normal mode, j/k history, h/l…)" if mode == "vi" else ""))
        return False

    async def _cmd_agents(self, args: str) -> bool:
        self._toggle_agents_menu()
        return False

    async def _cmd_theme(self, args: str) -> bool:
        name = args.strip()
        themes = {**BUILT_INS, **self.cfg.themes}

        def say(text: str) -> None:  # theme names, paths and error text come from files: untrusted
            self.printer.message(safe_text(text))

        if not name:
            current = self.printer.theme.name
            say(
                "themes: "
                + "  ".join(f"{n}{' ●' if n == current else ''}" for n in themes)
                + "  — /theme <name> switches for this session (a file's theme is read again); [ui] theme keeps it;"
                f" a <name>.toml in {self.cfg.themes_dir}/ defines one"
            )
            return False
        path = self.cfg.theme_files.get(name)  # from a file: read again, an edit needs no restart
        if path is not None:
            try:
                others = {n: t for n, t in self.cfg.themes.items() if n != name}
                themes[name] = theme_from_file(path, others)
            except ValueError as e:
                say(f"theme: {e}")  # the file is broken: the session keeps its colours
                return False
            self.cfg.themes[name] = themes[name]
        elif name not in themes:
            say(f"theme: unknown {name!r} — {', '.join(themes)}")
            return False
        following = self.printer.code_theme == self.printer.theme.code_theme
        self.printer.theme = themes[name]
        if following:  # code blocks follow the theme unless something set them apart
            self.printer.code_theme = themes[name].code_theme
        self.pt.app.style = self._ui_style()  # the text colour and the ground follow too
        again = f" · read again from {path}" if path is not None else ""
        say(f"theme: {name} · code blocks: {self.printer.code_theme}{again}")
        return False

    async def _cmd_model(self, args: str) -> bool:
        """The current line, then the endpoint's models (`●` on the current one, its roles, its price
        where `[prices]` has it). `/model <id>` sets; `/model refresh` asks the endpoint again; a
        failed fetch keeps the list as it was and says why. A `/model` that came from Telegram is the
        chat's picker instead (`_post_telegram_models`): the list with a button a model, a tap sets it
        (the user, 2026-12-06: "it should allow to choose the current used model, models should be
        available from api endpoint")."""
        loop = self.rt.loop
        policy = loop.permissions
        classifier = f" · classifier: {policy.auto.model}" if policy is not None and policy.auto is not None else ""
        self.printer.message(f"model: {loop.model} (fast: {loop.fast_model}{classifier})")
        if args and args != "refresh":
            self._set_model(args)
            return False
        catalog = self.rt.catalog
        if catalog is None:
            self.printer.note("this provider lists no models")
            return False
        if self.turn_origin == "telegram" and not self.metro_scroll:
            await self._post_telegram_models(catalog)
            return False
        refresh = args == "refresh"
        if refresh or catalog.stale():
            self.printer.note("fetching the model list…")
        got = await catalog.get(refresh=refresh)
        if got.error:
            self.printer.note(f"model list unavailable: {got.error}" + (" — the list as it was" if got.models else ""))
        roles: dict[str, list[str]] = {}
        if loop.fast_model:
            roles.setdefault(loop.fast_model, []).append("fast")
        if policy is not None and policy.auto is not None and policy.auto.model:
            roles.setdefault(policy.auto.model, []).append("classifier")
        for m in got.models:
            price = self.cfg.prices.get(m.id)
            cost = f"  ${price.input:g} in / ${price.output:g} out per M" if price is not None else ""
            named = f"  {m.name}" if m.name and m.name != m.id else ""
            marks = "  ".join(roles.get(m.id, []))
            self.printer.message(f"  {'●' if m.id == loop.model else '○'} {m.id}{named}{'  ' + marks if marks else ''}{cost}")
        return False

    async def _post_telegram_models(self, catalog: ModelCatalog) -> None:
        """The chat's model picker, a `/model` that came from Telegram: the endpoint's list as a message
        with a button a model — `ask_permission`'s message, the tap routed back to this session
        (`_telegram_callback`, `model:<id>`), which sets it and edits the message to `→ <id>`. The list
        is the session's own fetch: the daemon has no provider key, only the Telegram ones."""
        mcp = self.rt.mcp
        if mcp is None:
            self.printer.note("telegram: no connection to the daemon — the list is the terminal's")
            await self._cmd_model("")  # the terminal's list, once
            return
        got = await catalog.get()
        loop = self.rt.loop
        head = f"Model: `{loop.model}`" + (f"\nmodel list unavailable: {got.error}" if got.error else "")
        buttons = [[f"{'● ' if m.id == loop.model else ''}{m.name or m.id}", f"model:{m.id}"] for m in got.models]
        if got.error:
            buttons = []  # nothing fetched, ever: no picker
        if not buttons:
            out = await mcp.call("telegram", "send_telegram", {"text": head, "session": self._tg_session()})
            if out.is_error:
                self.printer.note(f"telegram: the list was not sent — {out.content.strip()}")
            return
        out = await mcp.call("telegram", "ask_permission", {"text": head, "buttons": buttons, "session": self._tg_session()})
        self._telegram_models_msg = out.content.strip() if not out.is_error else ""

    def _set_model(self, model: str) -> None:
        """`/model <id>`: the model from the next request on — `AgentLoop.model` is read per request, so
        one in flight finishes on the model it began with. The id is taken as given: the endpoint's
        word on it is the next request's error. A `model` record in the session says when it changed,
        and a resume — a restart's successor too — comes back on it."""
        self.rt.loop.model = model
        self.model.model = model
        self.rt.session.append("model", model=model)
        self.printer.message(f"model set to {model} (the prompt cache resets on a model change)")
        self._invalidate()

    async def _cmd_reload(self, args: str) -> bool:
        skills = build_skills(self.cfg, self.cwd)
        skill_tool = self.rt.loop.tools.get("Skill")
        if isinstance(skill_tool, SkillTool):
            skill_tool.registry = skills
        self.rt.skills = skills
        self.rt.recompose_prompt()  # the check named too: composed without it, a reload dropped it from the prompt
        self.printer.message("reloaded instructions, memory index and skills (the prompt cache resets)")
        return False

    def _queue_rows(self) -> list[str]:
        """The numbered rows, as `/queue list` prints them and the chat is sent (a pending prompt with its note)."""
        return [
            f"{n}. {text[:60]}  ({self._queue_where(kind)})" if kind != "q" else f"{n}. {text}"
            for n, (kind, _i, text) in enumerate(self._queue_items(), 1)
        ]

    async def _cmd_queue(self, args: str) -> bool:
        """`/queue`: the picker over what waits behind the turn — j/k, enter to edit an item (it goes on the prompt
        line as `/queue edit <n> <text>`; saved, the picker opens again), x to drop it, c to clear all, esc to
        close. `edit <n> <text>` and `drop <n>` are the same without the picker, `list` the numbered rows — and
        from the chat the bare form is the list, sent back there: a picker has no screen in a chat."""
        p = self.printer
        word, _, rest = args.strip().partition(" ")
        rest = rest.strip()
        if word == "clear":
            p.note(f"queue cleared ({self._queue_clear_all()} dropped)")
        elif word == "drop" and rest.isdigit():
            p.note(f"queue: dropped item {rest}" if self._queue_drop(int(rest)) else f"queue: no item {rest} — /queue lists them")
        elif word == "edit" and rest[:1].isdigit():
            number, _, text = rest.partition(" ")
            if not text.strip():
                p.note("usage: /queue edit <n> <text>  — or /queue, and enter on the item")
            elif self._queue_set(int(number), text.strip()):
                p.note(f"queue: item {number} → {text.strip()[:80]}")
                if self._queue_items():  # the list again: another one to change
                    self.queue_pick = min(int(number) - 1, len(self._queue_items()) - 1)
            else:
                p.note(f"queue: no item {number} — /queue lists them")
        elif word == "list" or (word == "" and self.turn_origin == "telegram"):
            rows = self._queue_rows() or ["queue is empty"]
            for row in rows:
                p.message(row)
            if self.turn_origin == "telegram":  # typed in the chat: no picker to see there — the list goes back
                body = "\n".join(rows)
                await self._answer_to_chat(
                    f"```\n{body}\n```" if self._queue_items() else body, None
                )  # a code block: a queued prompt may hold Markdown's own characters
        elif word == "":
            self.queue_pick = 0 if self._queue_items() else None  # the picker, on the first of them
            if self.queue_pick is None:
                p.message("queue is empty")
            self._invalidate()
        else:
            p.note("usage: /queue [edit <n> <text>|drop <n>|list|clear]")
        return False

    async def _cmd_schedule(self, args: str) -> bool:
        """`/schedule`: the list. `"<cron>" <prompt>`: one added to the user's file, and the session's tick
        started. `rm`, `on` and `off` take its number in the list or its name. The words go to whoever asked
        (`_report`): the chat too."""
        from metro import schedules

        words = args.split()
        try:
            home = metro_dir()
            entries = schedules.load(home, self.cwd, trusted=self.rt.trusted)
            if words[:1] in (["rm"], ["on"], ["off"]):
                key = " ".join(words[1:]).strip()
                picked = [s for s in entries if s.name == key] or (
                    [entries[int(key) - 1]] if key.isdigit() and 1 <= int(key) <= len(entries) else []
                )
                if not picked:
                    await self._report(f"schedule: no entry {key!r}" + (" — /schedule lists them" if entries else ""))
                    return False
                for s in picked:
                    if words[0] == "rm":
                        schedules.remove(s)
                    else:
                        s.enabled = words[0] == "on"
                        schedules.save(s)
                await self._report(
                    "; ".join(f"schedule {s.name}: {words[0] if words[0] == 'rm' else ('on' if s.enabled else 'off')}" for s in picked)
                )
            elif args.strip():
                cron, prompt = schedules.parse_add(args)
                base = schedules.slug(prompt)
                name, n = base, 2
                while any(s.name == name for s in entries):
                    name, n = f"{base}-{n}", n + 1
                mode = self.cfg.permission_mode if self.cfg.permission_mode in ("auto", "yolo") else "auto"
                added = schedules.Schedule(
                    name, cron, prompt, str(self.cwd), mode, created=schedules.stamp(), path=home / schedules.FILENAME
                )
                schedules.save(added)
                self._watch_schedules()
                nxt = added.next()
                when = f"{nxt:%a %d %b %H:%M}" if nxt is not None else "never"
                await self._report(f"schedule {name}: {cron} · next {when} · in {self.cwd} · {mode}")
            else:
                rows = schedules.listing(entries)
                self._watch_schedules()  # a file edited by hand: looked at from now on
                for row in rows or ['no schedules — /schedule "<cron>" <prompt> adds one (minute hour day month weekday)']:
                    await self._report(row)
        except ValueError as e:
            await self._report(f"schedule: {e}")
        return False

    def _watch_schedules(self) -> None:
        """The session's tick over the schedules (`schedules.watch`), one task a session: started when an
        entry exists, cancelled on the way out with the other tasks. A fire's row is a kept row here and —
        the inbox on — the answer to the chat: a schedule is how the harness wakes the user (2026-12-12)."""
        from metro import schedules

        if self._schedules_task is not None and not self._schedules_task.done():
            return
        try:
            if not any(s.enabled for s in schedules.load(metro_dir(), self.cwd, trusted=self.rt.trusted)):
                return
        except ValueError as e:
            self.printer.note(f"schedules: {e}")
            return
        task = asyncio.create_task(
            schedules.watch(
                metro_dir(),
                self.cwd,
                trusted=self.rt.trusted,
                on_fire=self._schedule_fired,
                on_error=self.printer.note,
            )
        )
        self._schedules_task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _schedule_fired(self, row: str, answer: str, session_id: str) -> None:
        self.printer.message(row)  # a kept row, where it happened
        if answer:
            self.printer.note("  " + answer.strip().splitlines()[0][:200])
        if self.telegram is not None:
            back = f"\n\nresume: metro --resume {session_id}" if session_id else ""
            await self._answer_to_chat(f"{row}\n\n{answer[:1500]}{back}" if answer else row, None)

    async def _cmd_mcp(self, args: str) -> bool:
        mcp = self.rt.mcp
        words = args.split()
        if words[:1] in (["off"], ["on"]):
            if len(words) != 2:
                self.printer.message("usage: /mcp off|on <server>")
                return False
            return await self._mcp_switch(words[1], on=words[0] == "on")
        if args.strip() == "reload":
            return await self._mcp_reload()
        if mcp is None:
            self.printer.message("MCP is disabled (--no-mcp)")
        elif not mcp.connected:
            self.printer.message("MCP servers are not connected")
        else:
            if deferred := self.rt.loop.tools.deferred():
                self.printer.message(f"deferred: {len(deferred)} tool(s) ride without their arguments — LoadArguments brings them")
            if self.rt.mcp_off:
                self.printer.message(f"off this session: {', '.join(sorted(self.rt.mcp_off))} — /mcp on <server> brings one back")
            for line in mcp.report():
                self.printer.message(safe_text(line))  # server names and exception text are external
        return False

    async def _mcp_switch(self, name: str, *, on: bool) -> bool:
        """`/mcp off|on <server>`: between prompts, as a reload is — a turn running holds the wrappers it
        started with. The list on the wire changes once: the next request reads the prefix afresh."""
        if self._running():
            self.printer.message(f"a turn is running — /mcp {'on' if on else 'off'} waits for it")
            return False
        self.printer.note(f"mcp: {safe_text(await self.rt.mcp_switch(name, on=on))}")
        self._refresh_mcp_status()
        self.printer.tool_names = frozenset(self.rt.loop.tools.names())
        self._invalidate()
        return False

    async def _mcp_reload(self) -> bool:
        """`/mcp reload`: the config files as they are now — every server reconnected with its new
        spec (a `trust` edit in `mcp.json` included), the tools re-registered. Between prompts: a
        turn running holds the old wrappers, so it waits behind it as any command does."""
        if self._running():
            self.printer.message("a turn is running — /mcp reload waits for it")
            return False
        for note in await self.rt.reload_mcp():
            self.printer.note(f"mcp: {safe_text(note)}")
        if self.telegram is not None:
            self.telegram.kick()  # the chat's `/` menu lists the session's prompts: the next beat carries the new ones
        self._refresh_mcp_status()
        self.printer.tool_names = frozenset(self.rt.loop.tools.names())
        self._invalidate()
        for line in self.rt.mcp.report() if self.rt.mcp is not None else []:
            self.printer.message(safe_text(line))
        return False

    async def _cmd_sessions(self, args: str) -> bool:
        """`/sessions`: the recent sessions of this directory; `/sessions all`: every one, each
        with its directory. The id is what `/resume` and `metro --resume` take (a prefix or the random half will do)."""
        args = args.strip()
        if args and args != "all":
            self.printer.message("usage: /sessions [all]")
            return False
        every = args == "all"
        metas = list_sessions(cwd=None if every else self.cwd, limit=20)
        if not metas:
            self.printer.message("no sessions at all" if every else "no sessions for this directory")
        home = str(Path.home())
        for m in metas:
            where = f" · {m.cwd.replace(home, '~', 1) if m.cwd.startswith(home) else m.cwd}" if every else ""
            self.printer.message(
                f"{m.id}{where} · {m.frontend} · {m.turns} turns · "
                + format_usage(m.tokens_in, m.tokens_out, m.cache_read, m.cost_usd)
                + (f" · {m.first_prompt[:60]}" if m.first_prompt else "")
            )
        return False

    async def _cmd_resume(self, args: str) -> bool:
        if args and self.rt.loop.resume_context(args):  # a saved context by name
            n = len(self.rt.loop.messages)
            self.model.ctx_used = self.rt.loop.context_used
            self.model.cached = self.rt.loop.last_cached_input  # the restored branch's, not the abandoned one's
            self._reset_caches()
            self._invalidate()
            self.printer.message(f"resumed the context {args} ({n} messages)")
            self._anchor_head()
            return False
        if not args:  # bare `/resume`: a picker over this directory's recent sessions (H12, 2026-12-20) — the
            # latest alone goes straight there, as the bare command always did; the current session is no
            # candidate (resuming it is the state already here)
            metas = [m for m in list_sessions(cwd=self.cwd, limit=RESUME_PICK_ROWS + 1) if m.id != self.rt.session.id]
            if len(metas) > 1:
                self.resume_metas = metas[:RESUME_PICK_ROWS]
                self.resume_rows = [session_row(m) for m in self.resume_metas]
                self.resume_pick = 0
                self._invalidate()
                return False
            if not metas:
                self.printer.message("no other session of this directory to resume")
                return False
            meta = metas[0]
        else:
            try:  # a session by id
                meta = find_session(args)
            except SessionError as e:
                self.printer.message(f"cannot resume: {e}")
                return False
        await self._resume_session(meta)
        return False

    async def _resume_session(self, meta: SessionMeta) -> None:
        fresh = meta.id not in self._drawn  # a transcript this screen has not shown: draw it below
        await self._rebuild(resume_runtime(self.cfg, meta, cwd=self.cwd, on_activity=self._on_activity), reason="switch")
        self.printer.message(f"resumed {meta.id} ({len(self.rt.loop.messages)} messages)")
        self._anchor_head()
        if fresh:
            self._replay()

    async def _cmd_retry(self, args: str) -> bool:
        if not self.last_prompt:
            self.printer.message("nothing to retry")
            return False
        self.printer.message("retrying the last prompt")
        await self._like_a_turn(lambda: self._turn(self.last_prompt))
        return False

    async def _cmd_rewind(self, args: str) -> bool:
        """`/rewind`: the last finished turn's edits put back (`metro.rewind`) — refused, naming the paths, while
        one it would touch changed after that turn (the user's rule, 2026-12-12). The transcript stays: what
        was undone is still in it, and the context goes on from here as it is (a `/retry` or a new prompt
        follows on the tree as it now was).
        With paths (N5, 2026-12-19) those alone go back, the rest of the turn kept; bare, over a turn that
        changed several paths, a picker: a row a path, x one, a all, esc keeps every one."""
        named = args.split()
        if named:
            _, text, _ = await self.rt.loop.rewind_paths(named)
            await self._report(text)
            return False
        paths, _why = await self.rt.loop.rewind_candidates()
        if len(paths) > 1:
            self.rewind_paths = paths
            self.rewind_pick = 0
            self._invalidate()
            return False
        _, text = await self.rt.loop.rewind_last()
        await self._report(text)
        return False

    async def _cmd_diff(self, args: str) -> bool:
        """`/diff`: the last finished turn's patch — of the turn's two trees (`rewind.patch`), so what changed
        after it is not in it and nothing is read from the worktree. In the terminal up to `SHOW_MAX` chars,
        then the path of the whole patch kept under `.metro/scratch` (a file, for `Read` or a `git apply`).
        To the chat — asked from there, or the mirror on — the whole patch as **one document**, never text:
        a diff in parts is unreadable on a phone, and `**` in a hunk is Markdown's (the user, 2026-12-12:
        "the chat never sees what a turn changed"). A daemon without `send_file` (one built before it) gets
        the paths' row and a note, never a silence."""
        patch, paths = await self.rt.loop.diff_last()
        if not patch and not paths:
            await self._report("nothing to diff: no finished turn with a snapshot")
            return False
        if not paths:
            await self._report("the last turn changed no file")
            return False
        shown, kept = patch, ""
        if len(patch) > SHOW_MAX:
            stamp = self.rt.session.id[-8:] if self.rt.session.id else "turn"
            target = self.rt.loop.ctx.root / ".metro" / "scratch" / f"diff-{stamp}.patch"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(patch, encoding="utf-8")
            shown, kept = patch[:SHOW_MAX], f"\n… cut at {SHOW_MAX} chars — the whole patch: {target}"
        head = (
            f"the last turn's diff · {len(paths)} file{'s' if len(paths) != 1 else ''}: "
            + ", ".join(paths[:12])
            + (f", and {len(paths) - 12} more" if len(paths) > 12 else "")
        )
        self.printer.message(head)
        for line in shown.splitlines():
            self.printer.message(line)
        if kept:
            self.printer.note(kept.strip())
        if self._reply_goes_to_chat()[0]:
            await self._diff_to_chat(patch, paths, head)
        return False

    async def _diff_to_chat(self, patch: str, paths: list[str], head: str) -> None:
        """The patch as one document; its row (the head) under it as the caption. A daemon without the tool, or
        a send that fails, is said — never fatal, the terminal has the diff."""
        from metro.rewind import PATCH_MAX

        mcp = self.rt.mcp
        if mcp is None:
            self.printer.note("telegram: no connection to the daemon — the diff is the terminal's")
            return
        if mcp.dead:
            try:
                await asyncio.wait_for(self.rt.reconnect_mcp(), 10)
            except Exception as e:
                self.printer.note(f"telegram: the daemon is not back — {type(e).__name__}: {e}")
                return
        if len(patch) > PATCH_MAX:
            self.printer.note(f"telegram: the diff is {len(patch)} chars, over the {PATCH_MAX} sent as a file — the terminal's alone")
            return
        name = f"metro-diff-{self.rt.session.id[-8:] if self.rt.session.id else 'turn'}.patch"
        try:
            out = await mcp.call("telegram", "send_file", {"name": name, "text": patch, "session": self._tg_session()})
        except Exception as e:
            self.printer.note(f"telegram: the diff was not sent — {type(e).__name__}: {e}")
            await self._answer_to_chat(head, None)
            return
        if out.is_error:
            self.printer.note(f"telegram: the diff was not sent — {out.content.strip()}")
            await self._answer_to_chat(head, None)
            return
        self.printer.note(f"telegram: the diff sent as {name}")

    async def _cmd_compact(self, args: str) -> bool:
        compactor = self.rt.loop.compactor
        if compactor is None:
            await self._report("compaction is disabled (context limit 0)")
        elif compactor.split_index(self.rt.loop.messages) is None:
            await self._report("nothing to compact yet")
        else:
            await self._like_a_turn(lambda: self._compact(compactor, args))
        return False

    async def _report(self, text: str) -> None:
        """A command's own words to whoever asked: the terminal's row — and, asked from the chat, the
        chat's message. `/compact` is the first command that reports (2026-12-07: the user, "compacting
        success report should be duplicated to tg, if request originated there" — the chat saw `typing`,
        then nothing, and "did /compact run?" was answered from the session record)."""
        self.printer.message(text)
        if self._reply_goes_to_chat()[0]:  # asked from the chat, or the mirror on (`/tg`)
            await self._answer_to_chat(text, None)

    async def _cmd_btw(self, args: str) -> bool:
        await self._ask_side(args, "btw")
        return False

    async def _cmd_status(self, args: str) -> bool:
        """`/status [focus]` — the user, 2026-12-19: "sent out-of-band, like btw, but has access to current
        transcript - it answers the question 'current status'". A side question on the session itself: the
        transcript is its context (`AgentLoop.ask(transcript=True)`), nothing kept. From the chat the same
        name reaches this too (the same day: "rebuild daemon to use new /status"); the harness's own one
        line, the chat's `/status` until then, is `/metro_status`."""
        await self._like_a_turn(lambda: self._btw(self._status_question(args), "status", transcript=True))
        return False

    async def _cmd_metro_status(self, args: str) -> bool:
        """`/metro_status`: the harness's one line — the live status while a turn runs, the idle line otherwise
        (`status.metro_status`, the headless chat's too). Asked from the chat, answered there."""
        text = metro_status(self.model, cwd=self.cwd, mode=self.rt.loop.permissions.mode, chars=self.rt.loop.streamed_chars)
        self.printer.message(text)
        if self._reply_goes_to_chat()[0]:  # asked from the chat, or the mirror on (`/tg`)
            await self._answer_to_chat(text, None)
        return False

    def _status_question(self, focus: str = "") -> str:
        """The `/status` request: the harness's facts of this moment (`status.status_facts`: the loop's — the
        running turn and its live step — then the REPL's own rows: what the block says the turn does, the plan,
        the background tasks, the queue) and the question, with the user's words where the command carried any."""
        facts = status_facts(
            self.rt.loop,
            self.rt.tasks.rows(),
            activity=self.model.activity,
            plan=self.model.plan,
            queued=list(self.queue),
        )
        return status_question(facts, focus.strip())

    async def _cmd_oneshot(self, args: str) -> bool:
        """`/oneshot <question>`: the chat's name for a side question. The bot's command menu lists it as
        "ask outside the session; nothing is kept", but only the headless client ran it — in a REPL
        session the words went to the model as a prompt, tools and transcript and all (the `/btw`
        sweep, A3; 2026-12-09)."""
        await self._ask_side(args, "oneshot")
        return False

    async def _ask_side(self, question: str, kind: str) -> None:
        if not question:
            self.printer.message(f"usage: /{kind} <question> — answered outside the session, nothing kept")
            return
        await self._like_a_turn(lambda: self._btw(question, kind))

    async def _cmd_save(self, args: str) -> bool:
        if not args:
            self.printer.message(f"usage: /save <name> — keeps the context here; /resume <name> goes back to it{self._saved_list()}")
        else:
            n = self.rt.loop.save_context(args)
            self.printer.message(f"saved the context {args} ({n} messages)")
        return False

    async def _cmd_hooks(self, args: str) -> bool:
        hooks = self.rt.hooks
        if hooks is None:
            self.printer.message("hooks are off (--no-hooks)")
        elif not hooks.groups:
            self.printer.message("no hooks configured: no `hooks` table in ~/.metro/settings.json or the project's .metro/")
        else:
            for event, groups in hooks.groups.items():
                for group in groups:
                    for hook in group.hooks:
                        notes = ["async"] if hook.async_ else []  # fire and forget
                        notes += [f"{hook.timeout:g}s"] if hook.timeout != DEFAULT_TIMEOUT else []
                        where = f"{event}{f' · {group.matcher}' if group.matcher else ''}"
                        self.printer.message(f"{where}: {hook.command}" + (f"  [{', '.join(notes)}]" if notes else ""))
            for problem in hooks.problems:
                self.printer.message(f"  ! {problem}")
        return False

    def _offer_startup(self) -> None:
        """A folder new to metro is offered, once, what it lacks (`[repl] startup_offer`; the user, 2026-12-10:
        "add prompt to init & trust folder, if run from new project"). New: no `METRO.md` found for it, in
        it or above it — another tool's file is not read, so a folder with only that one is new too (pt-ngfw).
        The Question menu on the first
        prompt, a task of its own as `/exit`'s worktree menu is: the prompt comes up with the box, a key
        answers, and the answer runs `/trust` and `/init` as if typed. Asked from the real `_prompt`, once:
        a terminal nobody can ask on, a restart's successor and a session already recorded (a resume) get
        none."""
        if getattr(self, "_startup_offered", False):
            return
        self._startup_offered = True
        if not self.cfg.startup_offer or self.restarted or self.rt.session.started or not sys.stdin.isatty():
            return
        if any(p.is_file() for p, kind in candidate_docs(self.cwd) if kind != "global"):
            return
        task = asyncio.ensure_future(self._startup_menu())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _startup_menu(self) -> None:
        """The offer's menu and what its answer does: `Init + trust` runs `/trust`, then `/init` (its own
        confirm menu before a byte lands); `Trust only`, `Init only`, `Not now` what they say."""
        from metro.types import QuestionOption, QuestionSpec, ToolCall, new_id

        trusted = self.rt.trusted or cwd_trusted(self.cwd)
        init = QuestionOption("Init" if trusted else "Init + trust", "a `METRO.md` written by `/init` from the repository")
        options = [init]
        if not trusted:
            options += [
                QuestionOption("Trust only", "no `METRO.md`; this folder's project config (`.mcp.json`, hooks) loads"),
                QuestionOption("Init only", "a `METRO.md`; the folder stays untrusted"),
            ]
        options.append(QuestionOption("Not now", "nothing changes: `/init` and `/trust` stay a command away"))
        spec = QuestionSpec(
            "This folder has no instructions file for metro — write one?"
            if trusted
            else "This folder is new to metro: no instructions file, not trusted — set it up?",
            options,
            init.label,
            context="`/init` reads the repository with the read-only tools and offers a `METRO.md` for confirmation."
            + (
                " Trust lets the folder's own `.mcp.json` servers and hooks load: executable config, yours to grant." if not trusted else ""
            ),
        )
        answer = await self._ask_question(
            QuestionRequest(ToolCall(new_id(), "Question", {}), spec, asyncio.get_running_loop().create_future())
        )
        if answer in (None, "", "Not now"):
            return
        if answer in ("Init + trust", "Trust only"):
            await self._cmd_trust("")
        if answer in ("Init + trust", "Init", "Init only"):
            await self._cmd_init("")

    async def _cmd_trust(self, args: str) -> bool:
        """Mark this directory trusted (`config.trust_file`) and load what trust allows into *this*
        session (`Runtime.load_project_config`): the servers of `<cwd>/.mcp.json`, the project's settings
        hooks, the declared `check` — a cloned repo's own executable config, which no permission mode
        starts untrusted. The transcript, the context and the session id stay: the command swapped in a
        new session until 2026-12-08, and the conversation left the screen (the user: "trust command
        should not clear the session"). The marker lives under metro's home, not here (a repo cannot
        ship its own trust) and outside `allow_paths` (the model cannot grant it)."""
        if self.rt.trusted:  # this session loaded the project's config at its start
            self.printer.message(f"already trusted: {self.cwd}")
            return False
        if not cwd_trusted(self.cwd):
            trust_file(self.cwd).parent.mkdir(parents=True, exist_ok=True)
            trust_file(self.cwd).write_text(f"{self.cwd}\n")
        settings = [d / name for d in project_dirs(self.cwd) for name in ("settings.json", "settings.local.json")]
        if not (self.cwd / ".mcp.json").is_file() and not any(p.is_file() for p in settings):
            self.printer.message(f"trusted {self.cwd} (no project config here yet: nothing new to load)")
            self.rt.trusted = True  # the marker is written: a `.mcp.json` added later is `/mcp reload`'s to connect
            return False
        said = await self.rt.load_project_config()
        if self.telegram is not None:
            self.telegram.kick()  # a project's `.mcp.json` may carry prompts: the chat's `/` menu learns them at the next beat
        self.printer.message(f"trusted {self.cwd} · the project's config is live in this session")
        for line in said:
            self.printer.message(f"  {safe_text(line)}")  # server names and paths: external text
        self._refresh_mcp_status()
        self.printer.tool_names = frozenset(self.rt.loop.tools.names())
        self._invalidate()
        return False

    async def _cmd_untrust(self, args: str) -> bool:
        """`/untrust`: the marker gone (`config.trust_file`) and what it allowed out of *this* session
        (`Runtime.load_project_config(trusted=False)`) — `/trust`'s opposite, in place too: the project's
        servers, hooks, check and sandbox table leave, the transcript, the context and the id stay. A session
        that loaded none of it only loses the marker. The marker lives under metro's home, outside
        `allow_paths`: the model cannot take a trust away either."""
        marker = trust_file(self.cwd)
        if not marker.is_file() and not self.rt.trusted:
            self.printer.message(f"not trusted: {self.cwd}")
            return False
        marker.unlink(missing_ok=True)
        if not self.rt.trusted:  # trusted at the start by another rule (the chat's allowed dirs), or never: nothing of it is here
            self.printer.message(f"untrusted {self.cwd} (nothing of its config was loaded in this session)")
            return False
        said = await self.rt.load_project_config(trusted=False)
        if self.telegram is not None:
            self.telegram.kick()  # the project's prompts, if it had any, leave the chat's `/` menu at the next beat
        self.printer.message(f"untrusted {self.cwd} · the project's config left this session")
        for line in said:
            self.printer.message(f"  {safe_text(line)}")  # server names and paths: external text
        self._refresh_mcp_status()
        self.printer.tool_names = frozenset(self.rt.loop.tools.names())
        self._invalidate()
        return False

    async def _cmd_init(self, args: str) -> bool:
        """`/init`: this project's `METRO.md`, written by the model from the repository (`metro.init`,
        `Repl._init`): a bounded turn with the read-only tools, the file written as soon as the reading
        ends (the user, 2026-12-11: "don't need to confirm draft … write it on disk right away" — confirmed
        before writing until that day). An existing file is never written over — it says so; `/init local`
        writes `.metro/METRO.md`, the project-private one. The work is the turn task (`_like_a_turn`, as
        `/btw`'s is): until 2026-12-10 the handler awaited the model inside itself, holding the one loop
        that redraws and reads keys — the REPL froze, and the confirm menu then waited on a future nobody
        could answer (the user)."""
        if args.strip() not in ("", "local"):
            self.printer.message("usage: /init [local]")
            return False
        target = self.cwd / (".metro/METRO.md" if args.strip() == "local" else "METRO.md")
        if target.is_file():
            self.printer.message(f"{target.relative_to(self.cwd)} already exists — /init never writes over it: edit it by hand")
            return False
        await self._like_a_turn(lambda: self._init(target))
        return False

    def _init_reader(self) -> AgentLoop:
        """`/init`'s own loop — not `_reader`, which is the conversation window's adapter (the name shadowed
        it for an afternoon, 2026-12-11: the wheel's scroll crashed in every real terminal while the fast
        suite stayed green). The session's read-only tools, as a sub-agent's (`tools/agent.py`) — no shell,
        no writes, no `Agent`, no `Question`, the classifier never asked — over an empty context of its own,
        capped at `init.MAX_STEPS`. Nothing of the project is built or run: the model reads. A
        `PermissionRequest` is answered `False` in `_init`, so nothing outside the read-only set runs."""
        parent = self.rt.loop
        policy = copy.copy(parent.permissions)  # the rules, without the classifier
        if policy is not None:
            policy.auto = None
        return AgentLoop(
            provider=parent.provider,
            model=parent.model,
            fast_model=parent.fast_model,
            system=parent.system,
            session=NullSession(),  # the reading is not the transcript; its spend rides the turn's event
            tools=ToolRegistry(
                ReadOnlyView(t) if callable(getattr(t, "is_read_only_call", None)) and not t.is_read_only else t
                for t in parent.tools
                if (t.is_read_only or callable(getattr(t, "is_read_only_call", None)))
                and t.name != "Agent"
                and not callable(getattr(t, "question", None))
                and not getattr(t, "shows_progress", False)
                and not session_only(t)  # `Task`: the session's tasks are not the reader's to follow or stop
            ),
            permissions=policy,
            # the project is the reader's root: a relative `Read` resolves against it (the live probe, 2026-12-10:
            # with the session's context 21 of 62 calls went into metro's own checkout instead of the repository)
            context=dataclasses.replace(parent.ctx, root=self.cwd, read_files={}, read_texts={}),
            max_turns=INIT_STEPS,
            max_tokens=parent.max_tokens,
            prices=parent.prices,
            redact=parent.redact,
            degenerate_guard=parent.degenerate_guard,
            keep_thinking_turns=parent.keep_thinking_turns,
            keep_results_turns=parent.keep_results_turns,
            max_tool_calls=parent.max_tool_calls,
            on_activity=self.model.set_activity,
        )

    async def _init(self, target: Path) -> None:
        """`/init`'s work, as the turn task: the prompt stays live under it, so the block redraws while the
        model reads and the Question menu is answerable. Its steps are rows — `● Read (path)` with its
        `⎿` — filed after the command, as a turn's are. The draft is the reader's last message with text,
        as a sub-agent's answer is its loop's. Ctrl-C cancels through the task: nothing is written, and
        said. The write is the host's; the confirmation is its permission."""
        rel = target.relative_to(self.cwd)
        self.printer.message(f"reading the repository for {rel}…")
        ticker = asyncio.create_task(self._ticker())
        reader = self._init_reader()
        facts, finished = TurnFacts(), None
        started = time.monotonic()
        try:
            inv = await asyncio.to_thread(inventory, self.cwd, check=project_check(self.cfg, self.cwd, trusted=self.rt.trusted))
            args: dict[str, str] = {}  # each call's own preview by id: the finished event carries the result's
            async for ev in reader.run_turn(draft_prompt(inv)):
                facts.see(ev)
                if isinstance(ev, PermissionRequest):
                    ev.future.set_result(False)  # nothing outside the read-only set runs: what is not allowed is denied
                elif isinstance(ev, QuestionRequest):
                    ev.future.set_result("")
                elif isinstance(ev, TurnFinished):
                    finished = ev
                elif isinstance(ev, ToolCallStarted):
                    args[ev.id] = ev.preview
                elif isinstance(ev, ToolCallFinished):
                    # kept rows: the reader's messages are not the session's, so the window cannot draw them
                    self.printer.side_call(ev, args.pop(ev.id, ""))
                elif isinstance(ev, (TextDelta, TurnStarted, TurnStep, ModeChanged)):
                    pass  # the draft is shown whole at the end; a call's row comes with its result
                else:
                    await self.printer.handle(ev)  # a retry, a hook notice: kept rows already
            text = next((m.text for m in reversed(reader.messages) if m.role is Role.ASSISTANT and m.text.strip()), "")
            draft = clean_draft(text)
            if finished is not None:  # the usage line, under the reading, counted like any row
                self.printer.note(f"  init · {self.printer._usage_line(finished, time.monotonic() - started)}")
            if facts.failure and not text:
                self.printer.message(f"init: {facts.failure}")
                return
            if not draft.startswith("# ") or len(draft) < 80:
                self.printer.message("init: the draft came back unusable — nothing written")
                if text:
                    self._show_btw(text, None, kind="init draft")
                return
            # written at once (the user, 2026-12-11): the guard is the one before the reading — an existing
            # file is never written over — and the box that follows shows what landed
            await asyncio.to_thread(lambda: (target.parent.mkdir(parents=True, exist_ok=True), target.write_text(draft, encoding="utf-8")))
            self.printer.message(f"wrote {rel} ({draft.count(chr(10))} lines) — in the prompt from now on")
            await self._cmd_reload("")
            self._show_btw(draft, None, kind="init draft")  # what was written, to read: Esc closes it
        except asyncio.CancelledError:
            self.printer.note("init: cancelled — nothing written")
            raise
        finally:
            ticker.cancel()
            self.model.set_activity(None)
            self._invalidate()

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

    async def _like_a_turn(self, run: Callable[[], Awaitable[None]]) -> None:
        """A command that runs like a turn (`/retry`, `/compact`, `/btw`): the drain awaits it
        right there — that task *is* the turn task, so Ctrl-C reaches it — and from the prompt
        loop it becomes the turn task, the prompt staying live; either way what was typed
        meanwhile runs after it, in order (`_drain_rest`)."""
        if self.turn_task is asyncio.current_task():
            await run()
        else:
            self._spawn_turn(self._then_drain(run))

    async def _then_drain(self, run: Callable[[], Awaitable[None]]) -> None:
        await self._run_then_drain(run())

    def _start_btw(self, question: str, kind: str = "btw", *, transcript: bool = False, from_chat: bool = False) -> None:
        """A side question typed during a turn (`_submit_during_turn`): its own task, beside it — `/btw`, and
        `/status` with the session as its context (`transcript`). `from_chat`: one the chat asked under the
        turn, answered there whatever the turn's origin."""
        task = asyncio.create_task(self._btw_beside(question, kind, transcript=transcript, from_chat=from_chat))
        self.btw_tasks.add(task)
        task.add_done_callback(self.btw_tasks.discard)
        task.add_done_callback(lambda _: self._restart_if_due())  # a restart that waited for it

    async def _btw_beside(self, question: str, kind: str = "btw", *, transcript: bool = False, from_chat: bool = False) -> None:
        """The side question beside a turn: sent at once, its own task. Nothing of the turn's is touched —
        the live buffer, the thinking pane, the activity — the answer buffered and shown in the box when
        it ends (`_show_btw`: held while an ask waits), its usage a dim row under the question. Its
        thinking is not shown; Ctrl-C reaches it through `_cancel`."""
        to_chat, note = (
            (True, f"*{kind}*") if from_chat else self._reply_goes_to_chat(kind)
        )  # the turn's origin, and the mirror, as the question starts
        result = await self.rt.loop.collect_ask(question, lambda ev: self._side_event(ev, kind), transcript=transcript)
        self._show_btw(result.text, result.error, cancelled=result.cancelled, kind=kind, title=kind)
        if result.finished is not None:  # the usage line, under the question, counted like any row
            self.printer.note(f"  {kind} · {self.printer._usage_line(result.finished, result.seconds)}")
        if to_chat and (result.text or result.failure):
            await self._answer_to_chat(result.text, result.failure, note=note)

    async def _btw(self, question: str, kind: str = "btw", *, transcript: bool = False) -> None:
        """A side question from the idle prompt (`AgentLoop.ask`, drained by `collect_ask`): the answer in
        the box over the input block (`_show_btw`), nothing kept in the transcript — the turn counter and
        the turn's totals stand (its spend is the loop's `side_usage`, `/usage`), and its usage shows
        once, in a dim line under the question. Buffered, not streamed into the window: the box is the
        answer's one place. The prompt stays up; Ctrl-C cancels through the same task. `/status` rides
        here too, with the session as its context (`transcript`)."""
        to_chat, note = self._reply_goes_to_chat(kind)  # where the answer goes is decided as the question starts
        ticker = asyncio.create_task(self._ticker())
        try:
            result = await self.rt.loop.collect_ask(question, lambda ev: self._side_event(ev, kind), transcript=transcript)
        finally:
            ticker.cancel()
            self.model.set_activity(None)
        self._show_btw(result.text, result.error, cancelled=result.cancelled, kind=kind, title=kind)
        if result.finished is not None:  # the usage line, under the question, counted like any row
            self.printer.note(f"  {kind} · {self.printer._usage_line(result.finished, result.seconds)}")
        self._invalidate()
        if to_chat and (result.text or result.failure):  # asked from the chat, or the mirror on (`/tg`)
            await self._answer_to_chat(result.text, result.failure, note=note)

    async def _compact(self, compactor: Compactor, focus: str) -> None:
        """Runs like a turn: the prompt stays up, Ctrl-C cancels through the same task. Asked from the
        chat, its report goes back there as a turn's answer does: the row the terminal keeps
        (`compacted_row`), `✗ …` on a failure or a cancel (`_report`, `_answer_to_chat`)."""
        to_chat = self.turn_origin == "telegram"
        said: str | None = None
        failure: str | None = None
        self.model.set_activity("compacting")
        self._invalidate()
        ticker = asyncio.create_task(self._ticker())  # the elapsed seconds and the summary's % tick
        try:
            async for ev in compactor.compact(self.rt.loop, focus=focus):
                if isinstance(ev, CompactionFinished):
                    self._compacted(ev)
                    said = compacted_row(ev.before, ev.after)
                await self.printer.handle(ev)
                self.model.observe(ev)  # the % on the row while it streams, the cache gone after it
                self._invalidate()
        except asyncio.CancelledError:
            self.printer.note("compaction cancelled")
            failure = "compaction cancelled"
        except Exception as e:
            self.printer.message(f"compaction failed: {e}")
            failure = f"compaction failed: {e}"
        finally:
            ticker.cancel()
            self.model.ctx_used = self.rt.loop.context_used
            self.model.set_activity(None)
            self._invalidate()
        if to_chat:
            await self._answer_to_chat(said or "", failure)

    async def _rebuild(self, runtime: Runtime, *, reason: str = "exit") -> None:
        """Swap in a fresh runtime: end the old one with `reason` (the session_end record and the
        SessionEnd hooks, MCP down), reconnect, rebind.

        A Ctrl-C landing mid-swap (a queued /clear reconnecting MCP servers) waits for the swap
        and then takes effect: a half-swapped runtime is worse than a late cancel."""
        if self.loop_left:  # a loop is this runtime's plan: a new session (/clear, /resume) has none — said, never carried
            await self._loop_off("a new session")
        inside_drain = self.turn_task is asyncio.current_task()  # a queued /clear runs there
        task = asyncio.ensure_future(self._swap(runtime, wait_idle=not inside_drain, reason=reason))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _swap(self, runtime: Runtime, *, wait_idle: bool, reason: str = "exit") -> None:
        if wait_idle:  # from the prompt loop: let a running drain finish first
            await self._wait_idle()
        await self._drain_recap()  # a summary in flight belongs to the session ending: its last record, before `session_end` (2026-12-08)
        old_loop = self.rt.loop
        await self.rt.aclose(reason)
        stopped = self.rt.last_task_rows  # the tasks `aclose` stopped: said here — until 2026-12-12 no front-end read these rows
        self.rt = runtime
        self._bind_runtime()  # the callbacks on the new runtime's own objects: until 2026-12-12 a `/clear` left them unset
        self._restore_plan()  # the plan is the session's: the one swapped in comes back on its own last one
        if old_loop.notice_event is not None:
            old_loop.notice_event.set()  # the notice watcher, parked on the old loop's event: one look, and it reads the new loop
        for row in stopped:
            self.printer.note(row)
        self.printer.tool_names = frozenset(self.rt.loop.tools.names())
        self._reset_caches()
        self.last_prompt = None
        self._sessions = None  # a new or resumed session changes /resume's list
        self._drawn.add(self.rt.session.id)  # its rows are this screen's from here on
        # the live picks carry to the new runtime, as a restart's successor gets them (2026-12-05, 2026-12-11): a
        # swap is the same session continued. Until 2026-12-19 the mode came back by a side door (`_apply_mode`
        # rewrites `self.cfg`, the resume's config) and the effort not at all — Ctrl-T to `high`, `/clear`, and the
        # next turn ran at the file's `medium`, silently (A7)
        if self.restart_effort in EFFORT_LEVELS:
            self.rt.provider.effort = self.restart_effort  # `_set_effort` keeps it live
        if self.cfg.permission_mode in PERMISSION_MODES and self.rt.loop.permissions is not None:
            self.rt.loop.permissions.mode = self.cfg.permission_mode  # `_apply_mode` keeps it live
        self.model.session_id = self.rt.session.id
        self.model.tokens_in = self.model.tokens_out = self.model.cache_read = 0
        self.model.cost_usd = 0.0
        self.model.ctx_used = self.rt.loop.context_used
        self.model.turn = self.rt.loop.turn
        self.model.api_turn = 0
        self.model.cached = self.rt.loop.last_cached_input  # the new transcript's cached prefix, not the old one's
        for note in await self.rt.connect_mcp():
            self.printer.note(f"metro: {note}")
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


# every command's handler, by the name `commands.COMMANDS` lists: `/help`, the popup and the
# dispatch read one table; a command added there without a handler here fails at import
_HANDLERS: dict[str, Callable[[Repl, str], Awaitable[bool]]] = {
    "help": Repl._cmd_help,
    "mcp": Repl._cmd_mcp,
    "exit": Repl._cmd_exit,
    "quit": Repl._cmd_exit,
    "worktree": Repl._cmd_worktree,
    "plan": Repl._cmd_plan,
    "restart": Repl._cmd_restart,
    "clear": Repl._cmd_clear,
    "usage": Repl._cmd_usage,
    "context": Repl._cmd_context,
    "skills": Repl._cmd_skills,
    "permissions": Repl._cmd_permissions,
    "model": Repl._cmd_model,
    "reload": Repl._cmd_reload,
    "retry": Repl._cmd_retry,
    "rewind": Repl._cmd_rewind,
    "diff": Repl._cmd_diff,
    "sessions": Repl._cmd_sessions,
    "resume": Repl._cmd_resume,
    "compact": Repl._cmd_compact,
    "queue": Repl._cmd_queue,
    "loop": Repl._cmd_loop,
    "effort": Repl._cmd_effort,
    "sound": Repl._cmd_sound,
    "tg": Repl._cmd_tg,
    "keys": Repl._cmd_keys,
    "theme": Repl._cmd_theme,
    "agents": Repl._cmd_agents,
    "btw": Repl._cmd_btw,
    "status": Repl._cmd_status,
    "metro_status": Repl._cmd_metro_status,
    "oneshot": Repl._cmd_oneshot,
    "save": Repl._cmd_save,
    "hooks": Repl._cmd_hooks,
    "trust": Repl._cmd_trust,
    "untrust": Repl._cmd_untrust,
    "schedule": Repl._cmd_schedule,
    "init": Repl._cmd_init,
}
_unhandled = set(COMMANDS) - set(_HANDLERS)
if _unhandled:
    raise RuntimeError(f"commands without a handler: {', '.join(sorted(_unhandled))}")
