"""AgentLoop: one user turn = stream -> (tools)* -> answer, keeping the transcript valid.

Invariants: every tool_use gets exactly one tool_result in the immediately following user message
(success, error, denial or interruption); a stream cut by Ctrl-C leaves its text as a message whose stop
reason is `interrupted` — never its thinking, never a half-written call (`_keep_cut_text`); a stream that
repeats itself ends the turn (`DegenerateOutput`), the text before the loop kept; a response that bursts
into tool calls ends it the same way, none run (`ToolBurst`); a call's input that runs away into whitespace
is cut, answered as cut, and the turn goes on (`_RunawayInput`); the pairing is asserted before every API call.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import itertools
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from metro import rewind
from metro.auto_mode import ShadowVerdict
from metro.hooks import HookOutcome, Hooks
from metro.permissions import PermissionPolicy
from metro.prompts import (
    HOOK_CONTEXT_NOTE,
    INJECTED_NOTE,
    NOTICE_NOTE,
    SIDE_QUESTION_PROMPT,
    STOP_HOOK_CONTINUATIONS,
    STOP_HOOK_NOTE,
    date_note,
)
from metro.provider import Provider, ProviderError, backoff_delay, wrap_stream_error
from metro.prune import DEFAULT_KEEP_INPUT_TURNS, DEFAULT_KEEP_RESULTS_TURNS, DEFAULT_KEEP_THINKING_TURNS, wire_messages
from metro.rewind import Snapshots
from metro.session import SessionSink
from metro.tools import (
    Tool,
    ToolContext,
    ToolRegistry,
    always_asks,
    asks_question,
    coerce_args,
    exits_plan,
    read_only_call,
    summary_of,
    validate_args,
)
from metro.types import (
    Allow,
    Ask,
    AskResult,
    Block,
    Decision,
    Deny,
    HookNotice,
    ImageBlock,
    LoopError,
    Message,
    MessageDone,
    MessageStart,
    ModeChanged,
    NoticeDelivered,
    PermissionDecided,
    PermissionRequest,
    Prices,
    ProgressUpdate,
    ProviderEvent,
    QuestionRequest,
    RetryScheduled,
    Role,
    SpendNotice,
    StepUsage,
    StopReason,
    TextBlock,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolCallFinished,
    ToolCallStarted,
    ToolInputDelta,
    ToolOutput,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    ToolUseStart,
    TurnFinished,
    TurnStarted,
    TurnStep,
    UIEvent,
    Usage,
    UserInjected,
    cut_input,
    preview_of,
    user_message,
)

if TYPE_CHECKING:
    from metro.compact import Compaction

MAX_STREAM_ATTEMPTS = 6
MAX_RETRY_AFTER = 60.0


class PairingError(AssertionError):
    pass


def assert_pairing(messages: Sequence[Message]) -> None:
    for i, m in enumerate(messages):
        uses = m.tool_uses()
        if m.role is not Role.ASSISTANT or not uses:
            continue
        nxt = messages[i + 1] if i + 1 < len(messages) else None
        if nxt is None or nxt.role is not Role.USER:
            raise PairingError(f"message {i} has tool_use blocks without a following tool_result turn")
        got = {b.tool_use_id for b in nxt.tool_results()}
        want = {b.id for b in uses}
        if got != want:
            raise PairingError(f"tool_use/tool_result mismatch at message {i}: {want ^ got}")


class Compactor(Protocol):
    """What the loop needs of `compact.Compactor`: the trigger, the run, and what the last run
    spent (the summary request is billed on `fast_model`, never through this loop's `_stream`)."""

    fast_model: str | None
    last: Compaction | None

    def should_compact(self, loop: AgentLoop) -> bool: ...

    def should_compact_turn_end(self, loop: AgentLoop) -> bool: ...

    def compact(self, loop: AgentLoop, *, focus: str = "") -> AsyncIterator[UIEvent]: ...


class MaxTurnsReached(Exception):
    pass


# -- the degenerate-stream guard ----------------------------------------------------------------
# A model that comes off the rails loops: "I must stop" line after line, a phrase over and over, then
# word salad (the user, 2026-12-06 — two minutes of it before Ctrl-C, none of it in the record). One
# line or phrase three times over back to back is nothing a sane stream does: of 3010 real assistant
# texts none repeated one even twice (a scan of ~/.metro/sessions, 2026-12-06). Looked at this often, over this
# much of each channel's tail. On by default (the user's choice, 2026-12-08): over the record the rules fire on the
# two runaways, on one real text loop and on seven thoughts of the one session that quoted fixtures.
# The other loop is a vocabulary that thins out (2026-12-07, session 62f66774): 240k chars of the answer
# text rotating a dozen short lines — `Go.`, `Final.`, `End.` — and never one line twice in a row, so the
# phrase rules see nothing. The text's last `VOCAB_LINES` lines drawing on fewer than `VOCAB_DISTINCT`
# distinct ones is that: the runaway had 14 where the eleven recorded texts as long have 106-153. Text
# alone — the sample's channel.
GUARD_EVERY_CHARS = 40
GUARD_WINDOW = 600
VOCAB_LINES = 200
VOCAB_DISTINCT = 40
DEFAULT_MAX_TOOL_CALLS = 32  # `Config.max_tool_calls`'s default: a response with more tool calls than this ends the turn
BURST_SAMPLE = 5  # a `tool_burst` record keeps this many of a burst's calls: a name and an input
BURST_SAMPLE_CHARS = 200  # …an input cut at this many characters
# A call's input that runs away into whitespace (2026-12-11, session 15b6398c): one `Update` turned into
# spaces at char 168 of its JSON and streamed 64k output tokens — 16.8 minutes — before `max_tokens` cut it.
# The guard read the text and the thinking alone, and its rules want a word: a run of spaces has none. Of
# 25,941 whole recorded calls the longest run of whitespace in an input is 68 chars (a diagram in a `Write`).
INPUT_WHITESPACE_RUN = 1000
RUNAWAY_INPUT_NOTE = "tool input cut: it ran away into whitespace; re-issue the call"


def _has_word(s: str) -> bool:
    """Four letters or digits in a row: what a loop's unit has and layout has not — `}`, `---`,
    `</div>`, the cells of a table row."""
    return re.search(r"[^\W_]{4,}", s) is not None


def repeating_unit(text: str) -> str:
    """What the end of `text` is stuck repeating — one line, a phrase of up to 12 words, a short word
    six times over, or a run of characters in a script with no spaces to split by (CJK) — or "".
    The last line and word may be still streaming: looked at again without them, so the phase the
    look lands on does not matter (the probe of 2026-12-06 missed a twelve-character line twice that
    way). Table rows are left alone: three alike in a row is a table; so is a glued ASCII run — a
    number, an ellipsis."""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    words = " ".join(text.split()).split(" ")
    unit = _unit(text, lines, words)
    if unit or not text or text[-1].isspace():
        return unit
    half_line, half_word = (lines[-1] if lines else ""), (words[-1] if words else "")
    unit = _unit(text, lines[:-1], words[:-1])
    if not unit:
        return ""
    # ... and only if the stream is still in the loop: the half-streamed line is the start of another
    # copy, or the half-streamed word the start of one of its words. `Then` after the third copy is a
    # new sentence, not a loop (the probe of 2026-12-06)
    return unit if unit.startswith(half_line) or any(w.startswith(half_word) for w in unit.split(" ")) else ""


def _first_copy(text: str, unit: list[str]) -> str:
    """The rotation of a periodic tail's phrase whose repeating run starts earliest in `text` — the copy
    the stream was on when the loop began, which is what `before_loop` keeps up to (the tail alone
    shows `must stop I`: the look landed mid-phrase). No run of any rotation matches `text` as it is
    written: the phrase as the tail has it."""
    best, best_start = " ".join(unit), len(text)
    for i in range(len(unit)):
        name = " ".join(unit[i:] + unit[:i])
        runs = list(re.finditer(re.escape(name) + r"(?:\s*" + re.escape(name) + r"){2,}", text))
        if runs and runs[-1].start() < best_start:
            best, best_start = name, runs[-1].start()
    return best


def _unit(text: str, lines: list[str], words: list[str]) -> str:
    if len(lines) >= 3 and lines[-1] == lines[-2] == lines[-3] and not lines[-1].startswith("|") and _has_word(lines[-1]):
        return lines[-1]
    for k in range(1, min(12, len(words) // 3) + 1):
        unit = words[-k:]
        if unit[0].startswith("|") or unit[-1].endswith("|"):
            continue
        if words[-2 * k : -k] == unit and words[-3 * k : -2 * k] == unit and any(_has_word(w) for w in unit):
            return _first_copy(text, unit)
    if len(words) >= 6 and len(words[-1]) >= 3 and words[-1].isalnum() and words[-6:] == [words[-1]] * 6:
        return words[-1]
    flat = " ".join(text.split())
    for width in range(2, min(80, len(flat) // 3) + 1):
        unit = flat[-width:]
        if " " in unit or unit.isascii() or not _has_word(unit):
            continue  # a script with spaces is the word rules'; a glued ASCII run is a number, an ellipsis
        for cut in range(width):  # the last copy may be still streaming
            if flat.endswith(unit[:cut]) and flat[: len(flat) - cut].endswith(unit * 3):
                return unit
    return ""


def before_loop(text: str, unit: str) -> str:
    """`text` up to and including the first copy of `unit` in the last run of it — what the transcript
    keeps of a degenerate stream. The loop is gone, and so is what came after it: the guard looks every
    `GUARD_EVERY_CHARS`, so some of the salad that follows a loop has always arrived by then."""
    runs = list(re.finditer(re.escape(unit) + r"(?:\s*" + re.escape(unit) + r"){2,}", text))
    return text[: runs[-1].start()] + unit if runs else text


def thin_vocabulary(lines: list[tuple[int, str]]) -> int:
    """Where a text stopped saying anything new: the offset of the first line of the loop, or -1. `lines` is
    the text so far, a non-blank line an entry — `(offset, text)`. The last `VOCAB_LINES` entries drawing
    on fewer than `VOCAB_DISTINCT` distinct ones is the loop; its own lines are the deeper tail's (half the
    window — its head may still be the sound text before the loop); the sound lines at the window's head are
    skipped and the start walked back over every line before it that belongs to them. What came before that
    offset is kept."""
    if len(lines) < VOCAB_LINES:
        return -1
    window = lines[-VOCAB_LINES:]
    if len({text for _, text in window}) >= VOCAB_DISTINCT:
        return -1
    loop = {text for _, text in lines[-(VOCAB_LINES // 2) :]}
    first = len(lines) - VOCAB_LINES
    while first < len(lines) and lines[first][1] not in loop:  # the window's head: still the sound text before the loop
        first += 1
    while first > 0 and lines[first - 1][1] in loop:
        first -= 1
    return lines[first][0]


class DegenerateOutput(Exception):
    """The stream is repeating itself (`repeating_unit`): the turn ends with what came before the loop
    kept (`AgentLoop._keep_before_loop`) and nothing of it sent back."""

    def __init__(self, unit: str, channel: str, keep_upto: int | None = None) -> None:
        super().__init__(f"degenerate output: the model repeats {unit[:60]!r} in its {channel} — stopped")
        self.unit = unit
        self.channel = channel
        self.keep_upto = keep_upto  # a thin vocabulary: what came before this offset is kept, `before_loop` aside

    @classmethod
    def thin(cls, lines: list[tuple[int, str]]) -> DegenerateOutput:
        """The text's vocabulary thinned out (`thin_vocabulary` on `lines`, which hit): the turn ends the
        same way, the text up to where the loop began kept."""
        distinct = len({text for _, text in lines[-(VOCAB_LINES // 2) :]})  # the loop's own lines, as `thin_vocabulary` reads them
        err = cls("", "text", thin_vocabulary(lines))
        err.args = (f"degenerate output: the last {VOCAB_LINES} lines of its text draw on {distinct} distinct ones — stopped",)
        return err


class ToolBurst(Exception):
    """One response with more tool calls than `max_tool_calls`: nothing a parallel batch does (of 10,162
    recorded responses the largest holds 12) and what a model off the rails does (4,648 calls in one
    response, 2026-12-05 — answered one by one, and their errors rode on the session's next 815 steps).
    The turn ends as a degenerate stream's does: the response's text kept, none of its calls run or kept.

    Cut while it streams (`cut`): at the start of its (cap + 1)-th call, the stream closed there. Until
    2026-12-10 the count was compared on the finished response alone — and a 1,134-call one streamed for
    8 minutes, ~65k tokens, before the cap could act. A response that arrives whole, its calls never
    announced one by one, is still caught after the fact. `distinct`: how many different calls the burst
    held (1 is the same one over and over); `sample`: the first few, for the `tool_burst` record."""

    def __init__(self, count: int, cap: int, response: Message, *, cut: bool = False, calls: Sequence[tuple[str, str]] = ()) -> None:
        what = f"more than {cap} tool calls in one response — the stream was cut at call {count}, none run"
        if not cut:
            what = f"{count} tool calls in one response (more than {cap}) — stopped, none run"
        super().__init__(f"degenerate output: {what}")
        self.count = count
        self.cap = cap
        self.response = response
        self.cut = cut
        whole = [(name, body) for name, body in calls if body]
        self.distinct = len(set(whole))
        self.sample = [[name, body[:BURST_SAMPLE_CHARS]] for name, body in whole[:BURST_SAMPLE]]


def _cut_response(st: _TurnState) -> Message:
    """What a burst's cut response holds for the transcript: the text it had written (the thinking is never
    kept) and no usage — the endpoint reports a response's with its end, and this one never came."""
    text = "".join(st.text)
    return Message(role=Role.ASSISTANT, content=[TextBlock(text)] if text.strip() else [], usage=Usage())


class _RunawayInput(Exception):
    """A call's input ran away into whitespace (`INPUT_WHITESPACE_RUN`): the guard closed the stream on it.
    Never leaves `_stream` — the step is answered as a cut one and the turn goes on (`_cut_input_response`)."""

    def __init__(self, name: str, run: int) -> None:
        super().__init__(f"{name}: a run of {run} whitespace characters in its input")
        self.name = name
        self.run = run


def whitespace_run(run: int, piece: str) -> int:
    """The run of whitespace the input channel ends on once `piece` follows a run of `run` characters."""
    return run + len(piece) if not piece.rstrip() else len(piece) - len(piece.rstrip())


def _cut_input_response(st: _TurnState) -> Message:
    """What the step holds for the transcript when the guard closed its stream on a runaway input: the text
    it had written and its calls — a finished one as it was, the runaway one its partial input under `_raw`,
    bounded (`types.cut_input`) — the stop reason `degenerate`, and no usage: the endpoint reports a
    response's with its end, and the loop reads a message's as the context's count. Answered as a
    `max_tokens` cut is (`_steps`): nothing runs, the model re-issues."""
    text = "".join(st.text)
    blocks: list[Block] = [TextBlock(text)] if text.strip() else []
    blocks += [ToolUseBlock(call_id, name, cut_input(joined)) for call_id, name, joined in st.calls]
    return Message(role=Role.ASSISTANT, content=blocks, stop_reason=StopReason.DEGENERATE)


@dataclass
class _TurnState:
    final: Message | None = None
    usage: Usage = field(default_factory=Usage)
    api_turns: int = 0
    stop: StopReason = StopReason.UNKNOWN
    chars: int = 0  # what the current step streamed: text, thinking, tool input — the frontends' estimate of its output
    text: list[str] = field(default_factory=list)  # the current step's text: what a cancelled stream leaves (`_keep_cut_text`)
    text_tail: str = ""  # the guard's window on each channel (`_guard`): the last `GUARD_WINDOW` characters
    thought_tail: str = ""
    text_lines: list[tuple[int, str]] = field(
        default_factory=list
    )  # the text so far, a non-blank line an entry — `(offset, text)`: the vocabulary look (`_guard`)
    text_line: str = ""  # the line still streaming
    text_offset: int = 0  # where it starts in the step's text
    unchecked: int = 0  # characters since the guard last looked
    spend_next: int = 0  # the `[spend] warn_tokens` crossing this turn announces next (0 = off): each doubling
    calls: list[list[str]] = field(default_factory=list)  # the current response's calls as they start: `[id, name, input json]`
    input_runs: dict[str, int] = field(default_factory=dict)  # the whitespace run each call's input ends on, by call id (`_guard_input`)
    extra_usage: Usage = field(default_factory=Usage)  # not this loop's own requests:
    # compaction summaries, sub-agents (the Agent tool's `ToolOutput.usage`)
    extra_cost: float = 0.0
    extra_api_turns: int = 0  # a sub-agent's requests (`ToolOutput.api_turns`): the usage line's
    # count is requests made, not this loop's alone


MAX_TURNS_REACHED = "max turns reached"  # the LoopError's opening words; tools.agent rewrites them

LIVE_TAIL = 600  # the live text and thinking a status question carries, their last characters


def _squash(text: str) -> str:
    """One line of any text: its runs of whitespace one space — a fact of this moment is a line, never a block."""
    return " ".join(text.split())


def _call_brief(call: list[str]) -> str:
    """`name (argument)` for a running call (`_TurnState.calls`: `[id, name, input json]`): the one argument
    a call is about where the tool has one — a command, a path, a pattern — else its input; one line, cut.
    An input still streaming is not JSON yet: shown as it stands."""
    raw = call[2] if len(call) > 2 else ""
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = raw
    if isinstance(data, dict):
        arg = next(
            (data[key] for key in ("command", "path", "pattern", "query", "text", "operation") if isinstance(data.get(key), str)), None
        )
        arg = _squash(arg) if arg is not None else _squash(json.dumps(data, ensure_ascii=False, default=str))
    else:
        arg = _squash(str(data))
    return f"{call[1]} ({arg[:100]}{'…' if len(arg) > 100 else ''})"


def _result_preview(content: str, summary: str = "", width: int = 160) -> str:
    """A tool's result for the REPL, a line or two: the tool's own `summary` when it declared one
    (the write tools' summary line, Bash's two lines without its timing), else the content's first
    lines (`tools.summary_of`). The loop never parses a result by tool name — a tool says what
    its result is (`summary`, `diff`), the frontends read it."""
    return summary if summary else summary_of(content, width)


def _with_hook_context(text: str, context: str, event: str) -> str:
    """A user message with a hook's context under it, marked as not the user's (`HOOK_CONTEXT_NOTE`)."""
    return f"{text}\n\n{HOOK_CONTEXT_NOTE.format(event=event, text=context)}" if context else text


def _with_note(text: str, note: str) -> str:
    """A user message with the harness's own note under it (`prompts.date_note`): an empty note adds nothing."""
    return f"{text}\n\n{note}" if note else text


class AgentLoop:
    def __init__(
        self,
        *,
        provider: Provider,
        model: str,
        system: str,
        session: SessionSink,
        tools: ToolRegistry | None = None,
        permissions: PermissionPolicy | None = None,  # None = no policy at all: everything runs
        compactor: Compactor | None = None,
        context: ToolContext | None = None,
        max_turns: int | None = None,  # None = no cap (the default): Ctrl-C is the brake
        degenerate_guard: bool
        | str = True,  # "off" | "text" | "both" (`config.guard_level`), a bare True both: a stream repeating itself ends the turn
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,  # a response with more calls ends the turn; 0 = no cap
        max_tokens: int = 64_000,
        prices: dict[str, Prices] | None = None,
        spend_warn_tokens: int = 0,
        fast_model: str | None = None,
        messages: list[Message] | None = None,
        on_activity: Callable[[str | None], None] | None = None,
        resume_gate: asyncio.Event | None = None,  # a sub-agent's pause: awaited before each step
        hooks: Hooks | None = None,  # lifecycle hooks; None for a sub-loop (SubagentStop is the parent's)
        redact: Callable[[str], str] | None = None,  # the known secrets (`metro.redact`): named in a result, never shown
        checkpoints: dict[str, list[Message]] | None = None,  # saved contexts, replayed from a transcript
        keep_thinking_turns: int = DEFAULT_KEEP_THINKING_TURNS,  # what the wire keeps of earlier turns (`prune.py`); 0 = everything
        keep_results_turns: int = DEFAULT_KEEP_RESULTS_TURNS,
        keep_input_turns: int = DEFAULT_KEEP_INPUT_TURNS,
        thinking_last_step: bool = False,
        check: str
        | None = None,  # the project's declared check (`config.project_check`): the closing row's `⚠ last edit unchecked` reads it
    ) -> None:
        self.provider = provider
        self.model = model
        self.fast_model = fast_model or model
        self.system = system
        self.session = session
        self.tools = tools or ToolRegistry()
        self.permissions = permissions
        self.compactor = compactor
        self.ctx = context or ToolContext(root=Path.cwd())
        self.checkpoints = dict(checkpoints or {})  # name -> the message list when saved
        self.max_turns = max_turns or None
        self.degenerate_guard = degenerate_guard
        self.redact = redact
        self.max_tool_calls = max_tool_calls or None  # 0: no cap
        self.max_tokens = max_tokens
        self.prices = prices or {}
        self.messages: list[Message] = list(messages or [])
        self.turn = 0
        self.turn_first = len(self.messages)  # the running turn's first message: its slice is `messages[turn_first:]` — moved by a
        # mid-turn compaction (`compact.py`, the one cut), so a front-end never holds an index of its own (2026-12-19)
        self.usage = Usage()
        self.cost_usd = 0.0
        self._unpriced_said: set[str] = set()  # the models said to have no prices, once each a session
        self.spend_warn_tokens = int(spend_warn_tokens)  # `[spend] warn_tokens` (config → app): 0 = off
        self.side_usage = Usage()  # the side questions' (`/btw`): the whole system prompt each — shown by /usage apart, never a turn's
        self.side_cost_usd = 0.0
        self.side_questions = 0
        self.context_used = 0  # tokens the next prompt will carry (last response usage)
        self._active_tools = 0
        self._on_activity = on_activity
        self._injected: list[str] = []  # prompts sent mid-turn, not yet delivered
        # the runtime's (`Runtime._apply_tool_changes`): what changed between two requests — a server's tool
        # list — a word to the model with that step's results, and a row
        self.before_step: Callable[[], Awaitable[Sequence[str]]] | None = None
        self._notices: list[str] = []  # the harness's own (`notify`): a background task that ended, not yet delivered
        self.notice_event: asyncio.Event | None = None  # set when one lands: the frontends' idle prompt waits on it (never a poll)
        self.running = False  # a turn is under way (`run_turn`): what the frontend's notes say
        self.rewind: Snapshots | None = None  # the last finished turn's two trees (`metro.rewind`): what `/rewind` puts back
        self._rewind_start: str | None = None  # the running turn's, taken as the turn begins
        self._rewind_said = False  # "not a git tree" or a git failure: asked once, then never again
        self._rewind_why = ""  # …and the reason, said by `/rewind` when asked
        self._gate = resume_gate  # None for the session's own loop: it is never paused
        self.hooks = hooks
        self.hook_context = ""  # what SessionStart's hooks printed: context for the first turn
        self._turn_st: _TurnState | None = None  # the running turn's state (`run_turn`): `streamed_chars` reads it
        self.keep_thinking_turns = keep_thinking_turns
        self.keep_results_turns = keep_results_turns
        self.keep_input_turns = keep_input_turns
        self.thinking_last_step = thinking_last_step
        self.check = check

    def wire(self) -> list[Message]:
        """The transcript as a request sends it (`prune.wire_messages`): earlier turns' thinking and big
        results left out, an old big call input cut to its head. `self.messages` and the session record
        keep everything."""
        return wire_messages(
            self.messages,
            keep_thinking_turns=self.keep_thinking_turns,
            keep_results_turns=self.keep_results_turns,
            keep_input_turns=self.keep_input_turns,
            thinking_last_step=self.thinking_last_step,
        )

    # -- plumbing -------------------------------------------------------------------

    @property
    def streamed_chars(self) -> int:
        """What the running turn's current step has streamed so far (text, thinking, tool input):
        the frontends' live estimate of the step's output, which the API counts only when the
        message is done (`StepUsage`). A side question's stream (`ask`) runs beside the turn and
        is not this."""
        return self._turn_st.chars if self._turn_st is not None else 0

    @property
    def last_cached_input(self) -> int:
        """What the last request found in (or wrote to) the cache — its total input less its
        uncached input — from the last message that carries a usage: what a frontend resumes its
        cached-prefix estimate from (`StatusModel.resume_from`), so `↓` can stand in for a request's
        uncached part before the API reports it. 0 when nothing was requested yet."""
        last = next((m for m in reversed(self.messages) if m.usage is not None), None)
        return last.usage.total_input - last.usage.input_tokens if last is not None else 0

    @property
    def on_activity(self) -> Callable[[str | None], None] | None:
        """The frontend's ear: told what the loop is doing (`thinking…`, `⏵ executing <tool>`,
        `waiting for permission: …`, `auto-check: <tool>`) and None when it goes idle. A frontend
        built around an existing loop (the REPL on a resumed runtime, Telegram) sets it."""
        return self._on_activity

    @on_activity.setter
    def on_activity(self, fn: Callable[[str | None], None] | None) -> None:
        self._on_activity = fn

    def _activity(self, text: str | None) -> None:
        if self._on_activity is not None:
            self._on_activity(text)

    def _append(self, message: Message) -> None:
        self.messages.append(message)
        self.session.append_message(message)

    def _error(self, message: str, *, kind: type[BaseException] | None = None) -> LoopError:
        """A turn's failure as the event the frontends show — and a `turn_error` record: the
        transcript says why a turn ended, which `turn_end`'s `stop_reason` alone cannot. `kind`: the
        exception it came from (`LoopError.kind`)."""
        self.session.append("turn_error", turn=self.turn, message=message)
        return LoopError(message, kind)

    def _degenerate_artifact(self, st: _TurnState, kind: str, what: str) -> str:
        """The whole degenerate stream as a file under metro's home — an artifact to read (the user, 2026-12-18:
        "write degenerate output to some file in metro dir as an artifact"): the transcript keeps the sound text
        before the loop and none of the loop, the record a burst's first five calls, so what the model actually
        wrote was lost with the turn. `<id>.degenerate/NNN-<kind>.txt` beside the session's transcript: a header
        (the turn, the model, the guard's reason), the thinking, the text, every call's whole input — each part
        whole, whatever it weighed; the thinking is the guard's window of it (the loop keeps a tail alone).
        Redacted as every result is; never for a sub-agent (no session file), never
        written on a failure to write. Returns the path, or "" — the `turn_error` line names it."""
        path = getattr(self.session, "path", None)
        if path is None:
            return ""
        text = "".join(st.text)
        calls = "\n\n".join(f"● {name} [{call_id}]\n{body}" for call_id, name, body in st.calls)
        body = f"""# degenerate output — {what}

session {self.session.id} · turn {self.turn} · model {self.model} · {dt.datetime.now().isoformat(timespec="seconds")}

## thinking (the last {len(st.thought_tail)} chars)

{st.thought_tail}

## text ({len(text)} chars)

{text}

## tool calls ({len(st.calls)})

{calls}
"""
        redacted = self.redact(body) if self.redact is not None else body
        try:
            out = path.with_suffix(".degenerate")
            out.mkdir(parents=True, exist_ok=True)
            n = 1 + sum(1 for p in out.iterdir() if p.name.startswith(f"{self.turn:03d}-"))
            target = out / f"{self.turn:03d}-{kind}-{n}.txt"
            target.write_text(redacted, encoding="utf-8")
        except OSError:
            return ""
        return str(target)

    def _hook_notices(self, outcome: HookOutcome) -> list[HookNotice]:
        """A hook run's non-blocking troubles as events: said once, the turn goes on — and kept in
        the transcript (`hook_error`), the dim line being gone with the scrollback."""
        notices = []
        for error in outcome.errors:
            self.session.append("hook_error", event=outcome.event, message=error)
            notices.append(HookNotice(f"{outcome.event} hook: {error}"))
        return notices

    # -- mid-turn prompts ----------------------------------------------------------------

    def inject(self, text: str) -> None:
        """A prompt the user sent while the turn runs. It reaches the model with the next tool
        results (`_run_tools` appends it to that message, so the tool_use/tool_result pairing
        stands); if the turn ends first it stays pending for the frontend
        (`take_pending_injections`)."""
        self._injected.append(text)

    @property
    def pending_injections(self) -> list[str]:
        return list(self._injected)

    def take_pending_injections(self) -> list[str]:
        pending, self._injected = self._injected, []
        return pending

    def clear_injections(self) -> None:
        self._injected.clear()

    def replace_injection(self, index: int, text: str) -> None:
        """One prompt waiting for the next step's results, in its place with other words (`/queue edit`)."""
        self._injected[index] = text

    def remove_injection(self, index: int) -> None:
        """One waiting prompt taken back before the model reads it (`/queue drop`)."""
        del self._injected[index]

    def notify(self, text: str) -> None:
        """A notice of the harness's own — a background task that ended (`tools.tasks`). While a turn runs
        it reaches the model with the next tool results, after the user's, in its own words (`NOTICE_NOTE`):
        it is not the user's and must not read as a prompt. Unlike an injection it never starts a turn: one
        that lands between prompts waits in the same list for the frontends (`pending_notices`), a row.
        The frontends are woken by `notice_event` — an event, never a polling sleep: under the suite's
        `fast_sleep` a poll is a hot loop that starves the event loop (2026-12-11, a test hung)."""
        self._notices.append(text)
        if self.notice_event is not None:
            self.notice_event.set()

    @property
    def pending_notices(self) -> list[str]:
        """The notices not yet delivered: with the next tool results while a turn runs, else the frontends' rows."""
        return list(self._notices)

    def take_pending_notices(self) -> list[str]:
        """The waiting notices, and the wake cleared — atomically with the take: one that lands after is
        the next wake, never lost between the take and the clear."""
        pending, self._notices = self._notices, []
        if self.notice_event is not None:
            self.notice_event.clear()
        return pending

    # -- saved contexts: /save <name>, /resume <name> -------------------------------------------

    def save_context(self, name: str) -> int:
        """A named checkpoint of the context — the message list as it is now, a `checkpoint`
        record so a later resume of the session has it too. Returns its size."""
        self.checkpoints[name] = list(self.messages)
        self.session.append("checkpoint", name=name, messages=len(self.messages))
        return len(self.messages)

    def resume_context(self, name: str) -> bool:
        """Back to a saved context: the message list as it was, the context usage as a resumed
        session reads it (the last response's), a `restore` record so a later resume lands here
        too — whatever came after the checkpoint is behind, a compaction included. The files on
        disk are whatever they are: this is the conversation, not the tree. False when no such
        context exists."""
        saved = self.checkpoints.get(name)
        if saved is None:
            return False
        self.messages[:] = list(saved)
        last = next((m for m in reversed(self.messages) if m.context_count is not None), None)
        self.context_used = last.context_count if last is not None else 0
        self.session.append("restore", name=name)
        return True

    def prices_for(self, model: str) -> Prices:
        """A model's prices: the table's entry, its family's (`glm-5.4[1m]`, `zai/glm-5.4`, an upper-case id —
        the stem before a `[`, after a `/`, lowercased), and zero otherwise — said once a session below, so an
        id nobody priced is a row and not a silent $0.0000 (every cost was one until 2026-12-20)."""
        if model in self.prices:
            return self.prices[model]
        stem = model.rsplit("/", 1)[-1].split("[", 1)[0].strip().lower()
        return self.prices.get(stem, Prices())

    def _spend_crossed(self, st: _TurnState) -> SpendNotice | None:
        """`[spend] warn_tokens` (H31): context re-sent this turn — input and cache reads, a rate limit's
        unit, not a bill's (the user: "I only have rate limits, no pricing can be applied") — past its
        threshold and the last crossing's doubling. Off by default; a row, never an end."""
        if not self.spend_warn_tokens:
            return None
        sent = st.usage.input_tokens + st.usage.cache_read_input_tokens
        if sent < (st.spend_next or self.spend_warn_tokens):
            return None
        at = self.spend_warn_tokens
        while at <= sent:  # the next crossing: the next doubling of the threshold past what was sent
            at *= 2
        st.spend_next = at
        return SpendNotice(sent, st.api_turns, at)

    def say_unpriced(self, model: str) -> str | None:
        """The row for a model with no prices, once a session per id: the first turn on it, at its end."""
        if model in self.prices or model.rsplit("/", 1)[-1].split("[", 1)[0].strip().lower() in self.prices:
            return None
        if model in self._unpriced_said:
            return None
        self._unpriced_said.add(model)
        return f'no prices for `{model}`: its cost reads $0 — `[prices."{model}"]` in the config names them'

    # -- the turn -------------------------------------------------------------------

    async def run_turn(self, user_text: str, images: Sequence[ImageBlock] = ()) -> AsyncIterator[UIEvent]:
        if self.running:
            # one turn at a time: a second turn's prompt lands between this turn's tool_use message and
            # its results, and the transcript fails `assert_pairing` from there on (2026-12-06: a Telegram
            # message taken under a turn started one — every later turn of that session died at the check)
            yield self._error(f"a turn is already running (turn {self.turn}): this prompt was not appended")
            yield TurnFinished(StopReason.UNKNOWN, Usage(), 0.0, 0, False, self.context_used)
            return
        self.turn += 1
        self.running = True
        self.session.append("turn_start", turn=self.turn)
        self.turn_first = len(self.messages)
        await self._snapshot_start()  # the tree as the turn found it (`/rewind`)
        yield TurnStarted(self.turn)
        st = _TurnState()
        self._turn_st = st  # `streamed_chars` reads the turn's, never a side question's
        cancelled = False
        try:
            blocked = False
            if self.hooks is not None:  # the prompt may be refused, or given context
                outcome = await self.hooks.run("UserPromptSubmit", {"prompt": user_text})
                for notice in self._hook_notices(outcome):
                    yield notice
                blocked = outcome.blocked
                if not blocked:
                    user_text = _with_hook_context(user_text, outcome.context, "UserPromptSubmit")
            if blocked:
                st.stop = StopReason.UNKNOWN
                yield self._error(f"prompt blocked by a UserPromptSubmit hook: {outcome.message}")
            else:
                if self.hook_context:  # SessionStart's hooks: context for the first turn only
                    user_text = _with_hook_context(user_text, self.hook_context, "SessionStart")
                    self.hook_context = ""
                user_text = _with_note(
                    user_text, date_note(self.system, dt.date.today())
                )  # a session on a later day: the prompt's `Date:` is stale
                self._append(user_message(user_text) if not images else user_message(blocks=[TextBlock(user_text), *images]))
                if self.compactor is not None and self.compactor.should_compact(self):
                    async for ev in self._compact(st):
                        yield ev
                for attempt in range(STOP_HOOK_CONTINUATIONS + 1):
                    async for ev in self._steps(st):
                        yield ev
                    # a Stop hook may send the model on (Claude Code's `decision: block`): its
                    # reason becomes the next user message, a bounded number of times
                    if self.hooks is None or st.stop is not StopReason.END_TURN:
                        break
                    outcome = await self.hooks.run("Stop", {"stop_hook_active": attempt > 0})
                    for notice in self._hook_notices(outcome):
                        yield notice
                    if not outcome.blocked:
                        break
                    if attempt == STOP_HOOK_CONTINUATIONS:
                        yield self._error(f"a Stop hook keeps blocking ({outcome.reason[:200]}): stopping")
                        break
                    self._append(user_message(STOP_HOOK_NOTE.format(reason=outcome.reason)))
        except asyncio.CancelledError:
            cancelled = True
        except MaxTurnsReached:
            st.stop = StopReason.UNKNOWN
            yield self._error(f"{MAX_TURNS_REACHED} ({self.max_turns}); raise --max-turns", kind=MaxTurnsReached)
        except DegenerateOutput as e:
            st.stop = StopReason.UNKNOWN
            self._keep_before_loop(st, e)
            artifact = self._degenerate_artifact(st, "loop", str(e))
            yield self._error(str(e) + (f" — the whole stream: {artifact}" if artifact else ""), kind=DegenerateOutput)
        except ToolBurst as e:
            st.stop = StopReason.UNKNOWN
            self._keep_burst(st, e)
            if not e.cut:  # a response that arrived whole: its calls were never streamed into `st.calls`
                st.calls = [[b.id, b.name, json.dumps(b.input)] for b in e.response.tool_uses()]
                st.text = [e.response.text]
            artifact = self._degenerate_artifact(
                st, "burst", f"{e.count} tool calls in one response (the cap is {e.cap}), {e.distinct} distinct"
            )
            self.session.append(
                "tool_burst",
                turn=self.turn,
                count=e.count,
                cap=e.cap,
                cut=e.cut,
                distinct=e.distinct,
                sample=e.sample,
            )  # what the burst was: the `turn_error` line has the count alone, and the calls are not kept
            yield self._error(str(e) + (f" — the whole stream: {artifact}" if artifact else ""), kind=ToolBurst)
        except ProviderError as e:
            st.stop = StopReason.UNKNOWN
            yield self._error(str(e), kind=type(e))
        except PairingError as e:
            st.stop = StopReason.UNKNOWN
            yield self._error(f"transcript invariant violated: {e}", kind=PairingError)
        except Exception as e:
            st.stop = StopReason.UNKNOWN
            yield self._error(f"{type(e).__name__}: {e}", kind=type(e))
        finally:
            if cancelled:
                self._keep_cut_text(st)  # first: a message that landed whole gets its calls answered below
            self._close_open_tool_uses(
                "Interrupted: the turn was cancelled" if cancelled else "Interrupted: the turn ended before this tool call completed"
            )
            self._turn_st = None
        self.running = False
        total = st.usage + st.extra_usage
        cost = st.usage.cost_usd(self.prices_for(self.model)) + st.extra_cost
        self.usage = self.usage + total
        self.cost_usd += cost
        self.session.append(
            "turn_end",
            turn=self.turn,
            stop_reason=st.stop.value,
            cancelled=cancelled,
            usage=total.to_dict(),
            cost_usd=round(cost, 6),
            api_turns=st.api_turns,
        )
        yield TurnFinished(
            st.stop, total, cost, st.api_turns + st.extra_api_turns, cancelled, self.context_used, self.say_unpriced(self.model) or ""
        )
        if self.compactor is not None and not cancelled and st.stop is StopReason.END_TURN and self.compactor.should_compact_turn_end(self):
            # the soft ceiling: the turn is closed and its answer on screen — the next prompt starts on a
            # summarised context, instead of the turn after it compacting at the cliff, mid-flight
            async for ev in self._compact(st):
                yield ev
        await self._snapshot_end()  # the tree as the turn left it: after the answer, before the next prompt's own start

    async def _snapshot_start(self) -> None:
        """The tree as the turn found it (`metro.rewind`): off the prompt's path, a tree hash and nothing else.
        Outside a git tree, or when git fails: nothing, silently — the reason is kept and `/rewind` says it when
        asked (`_rewind_why`). Never `notify`, whose notices ride the next tool results as words for the model
        (2026-12-12, the first cut said "not a git tree" to the model as a prompt, on every first turn)."""
        self._rewind_start = None
        if self._rewind_said:
            return
        gitdir = rewind.git_dir(self.ctx.root)
        if gitdir is None:
            self._rewind_said, self._rewind_why = True, rewind.SAID_NO_GIT
            return
        try:
            self._rewind_start = await rewind.take_async(self.ctx.root, gitdir, "start")
        except (RuntimeError, OSError) as e:
            self._rewind_said, self._rewind_why = True, f"rewind: unavailable in this tree — {e}"

    async def _snapshot_end(self) -> None:
        """The tree as the turn left it: with the start's, the pair `/rewind` offers. A turn with no start
        snapshot (the first of a session outside a tree) has none to pair with."""
        start, self._rewind_start = self._rewind_start, None
        if start is None or self._rewind_said:
            return
        gitdir = rewind.git_dir(self.ctx.root)
        if gitdir is None:
            return
        try:
            self.rewind = Snapshots(start, await rewind.take_async(self.ctx.root, gitdir, "end"), turn=self.turn)
        except (RuntimeError, OSError):
            self.rewind = None  # nothing to offer this turn: said by the command when asked (`nothing to rewind`)

    async def rewind_last(self) -> tuple[bool, str]:
        """`/rewind`: the last finished turn's edits put back, refused while a path it touched changed after it
        (the user's rule, 2026-12-12). Returns (done, what to say)."""
        pair = self.rewind
        if pair is None or pair.end is None:
            if self._rewind_why:
                return False, self._rewind_why  # outside a tree, or git failed: said when asked, never unasked
            return False, "nothing to rewind: no finished turn with a snapshot"
        gitdir = rewind.git_dir(self.ctx.root)
        if gitdir is None:
            return False, "cannot rewind: no longer in a git tree"
        try:
            now = await rewind.take_async(self.ctx.root, gitdir, "now")
            clash = await asyncio.to_thread(rewind.conflict, self.ctx.root, pair.start, pair.end, now)
            if clash:
                return False, (
                    "cannot rewind: changed since that turn ended — "
                    + ", ".join(sorted(clash)[:8])
                    + (f", and {len(clash) - 8} more" if len(clash) > 8 else "")
                    + ". Put them back, or commit them and rewind by hand"
                )
            wrote = await asyncio.to_thread(rewind.restore, self.ctx.root, gitdir, pair.start, pair.end)
        except (RuntimeError, OSError) as e:
            return False, f"rewind failed: {e}"
        finally:
            rewind.clean(gitdir)
        self.rewind = None  # the turn is undone: the pair is spent
        return (
            True,
            f"rewound the last turn: {len(wrote)} path{'s' if len(wrote) != 1 else ''} put back (the transcript keeps what was undone)",
        )

    async def rewind_paths(self, paths: Sequence[str]) -> tuple[bool, str, list[str]]:
        """`/rewind <path>…` (N5, 2026-12-19): the named paths of the last finished turn put back, the rest kept —
        `rewind_last`'s rule on them alone (a path changed since the turn ended is refused by name). The pair
        stays while paths of the turn remain, so the whole-turn form still has them; each path is a `rewind`
        record. Returns (done, what to say, the paths written)."""
        pair = self.rewind
        if pair is None or pair.end is None:
            return False, (self._rewind_why or "nothing to rewind: no finished turn with a snapshot"), []
        gitdir = rewind.git_dir(self.ctx.root)
        if gitdir is None:
            return False, "cannot rewind: no longer in a git tree", []
        turn_paths = await asyncio.to_thread(rewind.between, self.ctx.root, pair.start, pair.end)
        wanted = [p for p in paths if p in turn_paths]
        unknown = [p for p in paths if p not in turn_paths]
        if not wanted:
            return False, "nothing to rewind: the last turn did not change " + ", ".join(unknown[:8]), []
        try:
            now = await rewind.take_async(self.ctx.root, gitdir, "now")
            clash = await asyncio.to_thread(rewind.conflict, self.ctx.root, pair.start, pair.end, now)
            hit = clash & set(wanted)
            if hit:
                return (
                    False,
                    (
                        "cannot rewind: changed since that turn ended — "
                        + ", ".join(sorted(hit)[:8])
                        + (f", and {len(hit) - 8} more" if len(hit) > 8 else "")
                        + ". Put them back, or commit them and rewind by hand"
                    ),
                    [],
                )
            wrote = await asyncio.to_thread(rewind.restore, self.ctx.root, gitdir, pair.start, pair.end, set(wanted))
            after = await rewind.take_async(self.ctx.root, gitdir, "after")  # the tree as the restore left it
        except (RuntimeError, OSError) as e:
            return False, f"rewind failed: {e}", []
        finally:
            rewind.clean(gitdir)
        for path in wrote:
            self.session.append("rewind", path=path, turn=pair.turn)
        # spent when the tree holds nothing of the turn. The tree says it, not this call's list: a path an earlier
        # call put back is not "left", or the picker would offer it again (2026-12-19, the test caught that)
        left = set(turn_paths) & await asyncio.to_thread(rewind.between, self.ctx.root, pair.start, after)
        if not left:
            self.rewind = None  # every path of the turn is back: the pair is spent
        note = f" · the last turn did not change: {', '.join(unknown[:4])}" if unknown else ""
        return True, f"rewound {len(wrote)} path{'s' if len(wrote) != 1 else ''}: {', '.join(wrote[:8])}{note}", wrote

    async def diff_last(self) -> tuple[str, list[str]]:
        """`/diff`: the last finished turn's patch (`rewind.patch` of its pair) and the paths it names. The pair
        is not spent: a diff reads. Empty paths — a turn that changed no file — are an empty patch."""
        pair = self.rewind
        if pair is None or pair.end is None:
            return "", []
        paths = sorted(await asyncio.to_thread(rewind.between, self.ctx.root, pair.start, pair.end))
        text, _ = await asyncio.to_thread(rewind.patch, self.ctx.root, pair.start, pair.end)
        return text, paths

    async def rewind_candidates(self) -> tuple[list[str], str]:
        """The last finished turn's paths, for the picker (`/rewind` bare over several, N5): the pair not spent,
        nothing read from the worktree. Empty with the reason when there is nothing to rewind."""
        pair = self.rewind
        if pair is None or pair.end is None:
            return [], self._rewind_why or "nothing to rewind: no finished turn with a snapshot"
        return sorted(await asyncio.to_thread(rewind.between, self.ctx.root, pair.start, pair.end)), ""

    def live_facts(self) -> list[str]:
        """What the harness knows of this moment, for a question asked beside the turn (`/status`): whether a
        turn runs and which, the current step's text and thinking so far (their tails) and the calls it has
        issued — read off the running state, never a wait and never a change. The transcript holds what has
        finished: a step is appended when it ends, so what it is doing now is only here."""
        if not self.running:
            return ["no turn is running"]
        st = self._turn_st
        facts = [f"a turn is running: turn {self.turn}"]
        if st is None:
            return facts
        text = _squash("".join(st.text))
        if text:
            facts.append(f"the model's text in this step ends: {'…' if len(text) > LIVE_TAIL else ''}{text[-LIVE_TAIL:]}")
        thought = _squash(st.thought_tail)
        if thought:
            facts.append(f"its thinking ends: {thought[-LIVE_TAIL:]}")
        if st.calls:
            facts.append("the current step's calls: " + "; ".join(_call_brief(c) for c in st.calls))
        return facts

    async def ask(self, text: str, *, transcript: bool = False) -> AsyncIterator[UIEvent]:
        """A side question (`/btw`): one streamed answer under this loop's system prompt and model,
        no tools, no transcript — nothing is appended or recorded, and no turn's totals move: its
        spend is the side questions' own (`side_usage`, `side_cost_usd`, `side_questions`), counted
        here as every frontend goes through this one path. The events are a turn's, so a frontend
        renders and cancels it like one; `self.turn` does not move. A frontend drains it through
        `collect_ask`, the one collector. With `transcript` (`/status`) the request carries the
        conversation as a turn would next send it (`wire()`), the question as its last message and the
        system prompt untouched — the model reads the session it is in, and the endpoint's cache of it
        still holds; as with any side question nothing of it stays."""
        yield TurnStarted(self.turn)
        st = _TurnState()
        cancelled = False
        try:
            async for ev in self._stream(
                st,
                messages=[*self.wire(), user_message(text)] if transcript else [user_message(text)],
                tools=[],
                system=self.system if transcript else self.system + SIDE_QUESTION_PROMPT,
                activity=False,  # the turn's indicator is the truth while this runs beside it
            ):
                yield ev
        except asyncio.CancelledError:
            cancelled = True
        except DegenerateOutput as e:
            yield LoopError(str(e))
        except ProviderError as e:
            yield LoopError(str(e))
        except Exception as e:  # as run_turn: a fault becomes a line, never a task that dies silently
            yield LoopError(f"{type(e).__name__}: {e}")
        msg = st.final
        usage = msg.usage if msg is not None and msg.usage is not None else Usage()
        stop = (msg.stop_reason if msg is not None else None) or StopReason.UNKNOWN
        cost = usage.cost_usd(self.prices_for(self.model))
        self.side_usage = self.side_usage + usage
        self.side_cost_usd += cost
        self.side_questions += 1
        yield TurnFinished(
            stop, usage, cost, 1, cancelled, usage.next_context
        )  # one step: `st.api_turns` is `_steps`'s, which a side question never runs

    async def collect_ask(self, text: str, on_event: Callable[[UIEvent], None] | None = None, *, transcript: bool = False) -> AskResult:
        """A side question, drained — the one collector (a frontend never writes its own `async for` over
        `ask`: three had, and one had drifted — a stopped `/oneshot` posted its partial text as the
        answer, 2026-12-09); `transcript` is `ask`'s own flag (`/status`). Every event goes to `on_event`
        as it comes (a frontend's own rows: the retry line, a redraw). The outcome is read off the events,
        so it is the same for every consumer: the text as streamed (a cancelled stream's partial answer
        included), the error line, the `TurnFinished` (None when the stream broke before one) and the
        wall-clock seconds."""
        started = time.monotonic()
        parts: list[str] = []
        error: str | None = None
        finished: TurnFinished | None = None
        async for ev in self.ask(text, transcript=transcript):
            if isinstance(ev, TextDelta):
                parts.append(ev.text)
            elif isinstance(ev, LoopError):
                error = ev.message
            elif isinstance(ev, TurnFinished):
                finished = ev
            if on_event is not None:
                on_event(ev)
        return AskResult("".join(parts), error, finished, time.monotonic() - started)

    async def wrap_up(self, note: str) -> Message:
        """One last step without tools, for a sub-agent that ran out of its steps (`tools.agent`):
        the note goes under the transcript as a user message and the answer is appended after it,
        so the history view shows both; nothing is run. Its request goes through `_stream` (retries,
        the wire view) and is not counted in any turn's usage — the caller accounts for it. A
        `ProviderError` the retries could not get past is the caller's to report; the note stays in
        the list either way."""
        st = _TurnState()
        self._append(user_message(note))
        async for _ in self._stream(st, tools=[]):
            pass
        final = st.final
        if final is None:
            raise ProviderError("the wrap-up stream closed without a message")
        self._append(final)
        return final

    async def _steps(self, st: _TurnState) -> AsyncIterator[UIEvent]:
        consecutive_bad = 0
        for api_turn in itertools.count(1):
            if self._gate is not None:
                await self._gate.wait()  # paused from the sub-agent menu: no step starts until
                # resumed; the step under way (its API call, its tools) finished first
            if self.max_turns is not None and api_turn > self.max_turns:
                raise MaxTurnsReached
            assert_pairing(self.messages)
            st.api_turns = api_turn
            if self.before_step is not None:  # between two requests, never inside one: the tool list is the head of the cache
                for note in await self.before_step():
                    self.notify(note)
            yield TurnStep(api_turn, self.context_used)
            async for ev in self._stream(st):
                yield ev
            msg = st.final
            assert msg is not None
            msg.api_turn = api_turn
            calls = [ToolCall(b.id, b.name, b.input) for b in msg.tool_uses()]
            if self.max_tool_calls and len(calls) > self.max_tool_calls:
                # a burst: nothing a parallel batch does. Answered call by call it is a transcript that never
                # gets smaller (2026-12-05) — none of it runs, none of it is appended but the text. `_stream` cuts
                # one as it starts; this is the response that arrived whole, its calls never announced one by one
                st.usage = st.usage + (msg.usage or Usage())
                if (count := msg.context_count) is not None:
                    self.context_used = count
                st.text.clear()
                raise ToolBurst(
                    len(calls), self.max_tool_calls, msg, calls=[(b.name, json.dumps(b.input, ensure_ascii=False)) for b in msg.tool_uses()]
                )
            self._append(msg)
            st.text.clear()  # in the list now: a later cancel has nothing of this step to keep
            st.usage = st.usage + (msg.usage or Usage())
            if (notice := self._spend_crossed(st)) is not None:
                yield notice
            if (count := msg.context_count) is not None:  # a server-tool step's usage is not the prompt's
                self.context_used = count
            stop = msg.stop_reason or StopReason.UNKNOWN
            calls = [ToolCall(b.id, b.name, b.input) for b in msg.tool_uses()]
            runaway = stop is StopReason.DEGENERATE and bool(calls)  # the guard's cut (`_RunawayInput`): never the endpoint's own
            if stop is StopReason.MAX_TOKENS or runaway:
                consecutive_bad += 1
                if not calls:
                    st.stop = stop
                    return
                # a truncated tool input must never run: answer with errors, let the model re-issue
                note = RUNAWAY_INPUT_NOTE if runaway else "tool input truncated at max_tokens; re-issue with smaller args"
                self._append(user_message(blocks=[ToolResultBlock(c.id, note, True) for c in calls]))
                if consecutive_bad >= 2:
                    if runaway:
                        raise ProviderError("two consecutive responses were cut on a runaway tool input")
                    raise ProviderError("two consecutive responses hit max_tokens")
                continue
            if stop is StopReason.PAUSE_TURN and not calls:
                # nothing of ours to run: re-send unchanged (bounded); with tool calls it is a step
                consecutive_bad += 1
                if consecutive_bad >= 2:
                    raise ProviderError("two consecutive pause_turn responses")
                continue
            if stop is StopReason.UNKNOWN:
                raise ProviderError("response without a stop_reason")
            if not calls:
                st.stop = stop
                return
            consecutive_bad = 0
            async for ev in self._run_tools(calls, st):
                yield ev
            if self.compactor is not None and self.compactor.should_compact(self):
                async for ev in self._compact(st):
                    yield ev

    async def _compact(self, st: _TurnState) -> AsyncIterator[UIEvent]:
        """Summarize (the compactor's events), after the PreCompact hooks had their say."""
        compactor = self.compactor
        assert compactor is not None
        self._activity("compacting")  # the row says so, and carries the % while the summary streams
        if self.hooks is not None:
            outcome = await self.hooks.run("PreCompact", {"trigger": "auto", "custom_instructions": None})
            for notice in self._hook_notices(outcome):
                yield notice
        async for ev in compactor.compact(self):
            yield ev
        # the summary request is billed on the fast model: kept with the turn's other outside spend
        last = compactor.last
        if last is not None:
            st.extra_usage = st.extra_usage + last.usage
            st.extra_cost += last.usage.cost_usd(self.prices_for(compactor.fast_model or self.fast_model))

    async def _stream(
        self,
        st: _TurnState,
        *,
        messages: list[Message] | None = None,  # a turn: the transcript; ask(): the question
        tools: Sequence[ToolSpec] | None = None,
        system: str | None = None,
        activity: bool = True,  # ask() beside a turn: the toolbar stays the turn's
    ) -> AsyncIterator[UIEvent]:
        attempt = 0
        st.chars = 0  # counted per step; a retry restarts a stream that showed no text
        st.text.clear()
        st.text_tail = st.thought_tail = ""  # the guard's windows start empty too
        st.text_lines.clear()  # and the text's lines, with the one still streaming
        st.text_line = ""
        st.text_offset = 0
        st.unchecked = 0
        while True:
            shown = False
            stream: AsyncIterator[ProviderEvent] | None = None
            st.calls.clear()  # each attempt is a response of its own
            st.input_runs.clear()
            try:
                if activity:
                    self._activity("thinking…")
                stream = self.provider.stream(
                    model=self.model,
                    system=self.system if system is None else system,
                    messages=self.wire() if messages is None else messages,
                    tools=self.tools.specs() if tools is None else tools,
                    max_tokens=self.max_tokens,
                )
                async for ev in stream:
                    if isinstance(ev, ToolUseStart):
                        st.calls.append([ev.id, ev.name, ""])
                        if self.max_tool_calls and len(st.calls) > self.max_tool_calls:
                            # a burst, cut as it starts (2026-12-10: 1,134 calls streamed for 8 minutes, ~65k tokens,
                            # before the finished response could be counted). The tripping call has no input yet
                            raise ToolBurst(
                                len(st.calls),
                                self.max_tool_calls,
                                _cut_response(st),
                                cut=True,
                                calls=[(c[1], c[2]) for c in st.calls[:-1]],
                            )
                    elif isinstance(ev, ToolInputDelta):
                        for call in reversed(st.calls):
                            if call[0] == ev.id:
                                call[2] += ev.partial_json
                                self._guard_input(st, ev)  # may end the stream: the input ran away
                                break
                    if isinstance(ev, MessageStart):
                        yield StepUsage(ev.usage, done=False)
                    elif isinstance(ev, MessageDone):
                        st.final = ev.message
                        yield StepUsage(ev.message.usage or Usage(), done=True)
                        st.chars = 0  # the step's output is the API's count now, no longer an estimate
                    else:
                        if isinstance(ev, (TextDelta, ThinkingDelta, ToolInputDelta)):
                            # on screen only once text was streamed: thinking is buffered (the viewer's, a
                            # Ctrl-O away) and a call's input is not drawn until it is whole — so a failure
                            # after thinking alone is retried (the user, 2026-12-05: a turn stalled by the
                            # machine's sleep ended as `StreamInterrupted` with nothing on screen)
                            shown = shown or isinstance(ev, TextDelta)
                            st.chars += len(ev.text if isinstance(ev, (TextDelta, ThinkingDelta)) else ev.partial_json)
                        if isinstance(ev, TextDelta):
                            st.text.append(ev.text)  # what a cancelled stream leaves behind
                        if isinstance(ev, (TextDelta, ThinkingDelta)):
                            self._guard(st, ev)  # may end the stream: it is repeating itself
                            yield ev
                return
            except _RunawayInput as e:
                # the guard closed the stream on a runaway input (`_guard_input`): a cut step, as `max_tokens`
                # leaves one — answered, never run, the model re-issues — and the turn goes on
                self._degenerate_artifact(st, "runaway-input", f"{e}")
                st.final = _cut_input_response(st)
                yield StepUsage(Usage(), done=True)
                st.chars = 0
                return
            except ProviderError as e:
                err = wrap_stream_error(e, shown)
                retry_after = err.retry_after
                if not err.retryable or attempt >= MAX_STREAM_ATTEMPTS:
                    raise err from None
                attempt += 1
                wait = backoff_delay(attempt)
                if retry_after:
                    try:
                        wait = min(float(retry_after), MAX_RETRY_AFTER)
                    except ValueError:
                        pass
                self.session.append(
                    "retry", turn=self.turn, attempt=attempt, delay_s=round(wait, 1), reason=str(err)
                )  # provider flakiness, on the record
                yield RetryScheduled(attempt, round(wait, 1), str(err))
                await asyncio.sleep(wait)
            finally:
                if stream is not None and (close := getattr(stream, "aclose", None)) is not None:
                    # a stream the loop left early — a degenerate loop, a burst cut — is closed here, not left to
                    # the collector: its connection is what keeps the endpoint generating. A finished or a
                    # cancelled one is closed already, and this costs nothing there
                    with contextlib.suppress(Exception):
                        await close()
                if activity:
                    self._activity(None)

    async def _run_tools(self, calls: list[ToolCall], st: _TurnState) -> AsyncIterator[UIEvent]:
        """Run one step's calls. `st` collects what the step spent on the model outside this loop
        (the permission classifier, a sub-agent): those requests never pass through `_stream`, so
        their usage is added here."""
        tools = [self.tools.get(c.name) for c in calls]
        # questions first (`tools.asks_question`), one at a time in model order: nothing of the step
        # that depends on an answer starts before it is given, and two are never on screen together
        answered: dict[int, tuple[ToolOutput, float]] = {}
        for i, (call, tool) in enumerate(zip(calls, tools, strict=True)):
            spec = asks_question(tool, call.input) if tool is not None else None
            if spec is None:
                continue
            fut: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
            self._activity(f"waiting for an answer: {spec.question[:60]}")
            start = time.monotonic()
            try:
                yield QuestionRequest(call, spec, fut)
                answer = await fut
            finally:
                self._activity(None)
            answered[i] = (spec.result(answer), (time.monotonic() - start) * 1000)
            if (
                answer == spec.default
                and bool(spec.default)
                and exits_plan(tool)
                and self.permissions is not None
                and self.permissions.mode == "plan"
            ):
                # the plan is approved — the recommended option taken: plan mode ends here, and what the model does next is
                # decided under the mode it was entered from (a step that asks carries nothing else) (2026-12-08)
                self.permissions.mode = self.permissions.plan_from or "ask"
                yield ModeChanged(self.permissions.mode)
        # permissions first, in model order: prompts appear in order and one `n` blocks nothing else.
        # The rules, then the hooks, then the user (2026-12-10 — until then the hooks ran after the asks, and a
        # hook's `ask` could only be a deny): a call the rules deny never reaches a hook; a hook's `deny` is
        # final; its `ask` is the user's question, whatever the rules said; its `allow` a bypass of theirs; its
        # `updatedInput` the call as it will run — validated again before anything runs.
        by_rule: list[Decision] = []
        for call, tool in zip(calls, tools, strict=True):
            by_rule.append(Allow("default") if tool is None else await self._decide(call, tool))
        pre: dict[int, HookOutcome] = {}
        if self.hooks is not None:
            candidates = [i for i, d in enumerate(by_rule) if not isinstance(d, Deny)]  # the rules' denial never reaches a hook
            pre, pre_notices = await self._pre_tool_use(calls, tools, candidates)
            for notice in pre_notices:  # model order, before the questions they may have asked for
                yield notice
        rewritten: dict[int, str] = {}  # a hook's updatedInput that broke the schema: refused like any input
        for i, outcome in pre.items():
            if outcome.updated_input is not None and tools[i] is not None:
                if (err := validate_args(tools[i], outcome.updated_input)) is not None:
                    rewritten[i] = f"invalid arguments (a PreToolUse hook's updatedInput): {err}"
                else:
                    calls[i] = dataclasses.replace(calls[i], input=outcome.updated_input)
        for i, call in enumerate(calls):  # a number written as text is the number from here on (`coerce_args`)
            if tools[i] is not None and (typed := coerce_args(tools[i], call.input)) is not call.input:
                calls[i] = dataclasses.replace(call, input=typed)  # a copy: the transcript's block keeps what was sent
        decisions: list[Decision] = []
        for i, (call, tool) in enumerate(zip(calls, tools, strict=True)):
            if tool is None:
                decisions.append(Allow("default"))
                continue
            if i in rewritten:
                decisions.append(Deny(rewritten[i]))
                continue
            if i in pre and pre[i].blocked and pre[i].decision != "ask":  # a hook's deny: the user is not asked, the call does not run
                decisions.append(Deny(pre[i].reason or pre[i].message or "denied by a hook"))
                continue
            d = by_rule[i]
            if i in pre and pre[i].decision == "ask":
                d = Ask(preview_of(tool.name, call.input), reason=str(pre[i].reason or "a hook asks"))
            elif i in pre and pre[i].decision == "allow" and isinstance(d, Ask):
                d = Allow("hook")  # a hook's allow is a bypass: the rules' question is not asked
            if isinstance(d, Ask):
                fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                self._activity(f"waiting for permission: {tool.name} {d.preview[:60]}")
                if self.hooks is not None:  # the user's attention: Claude Code's two events
                    ask = {
                        "tool_name": tool.name,
                        "tool_input": call.input,
                        "message": f"metro needs your permission to use {tool.name}",
                    }
                    for event in ("PermissionRequest", "Notification"):
                        outcome = await self.hooks.run(event, ask, tool_name=tool.name)
                        for notice in self._hook_notices(outcome):
                            yield notice
                try:
                    req = PermissionRequest(call, d.preview, fut, d.reason, always=not always_asks(tool, call.input) and i not in pre)
                    yield req
                    allowed = await fut
                finally:
                    self._activity(None)
                # the user's words on a no ride the result (N9): the model reads why, and changes course. The
                # result is "Permission denied: <reason>" — the bare reason is the old text, kept byte for byte
                d = Allow("asked") if allowed else Deny(f"by the user: {req.denied_why}" if req.denied_why else "Permission denied by user")
            decisions.append(d)
        self._account_auto(st)
        for i, (call, d) in enumerate(zip(calls, decisions, strict=True)):
            yield PermissionDecided(
                call.id,
                isinstance(d, Allow),
                d.source if isinstance(d, Allow) else "hook" if i in pre and pre[i].blocked and pre[i].decision != "ask" else "rule",
                d.reason,
            )
        results: list[ToolResultBlock | None] = [None] * len(calls)
        run: list[int] = []
        for i, (call, tool, d) in enumerate(zip(calls, tools, decisions, strict=True)):
            if i in answered:  # asked and answered above: its result is the answer
                pass
            elif isinstance(d, Deny):
                results[i] = ToolResultBlock(call.id, f"Permission denied: {d.reason}", True)
            elif tool is None:
                results[i] = ToolResultBlock(call.id, f"unknown tool: {call.name}", True)
            elif (err := validate_args(tool, call.input)) is not None:
                why = f"invalid arguments: {err}"
                if getattr(tool, "deferred", False) and tool.input_schema.get("required"):
                    # a deferred tool called before its arguments were loaded (the probe, 2026-12-10: with no
                    # loader in sight the model sends `{}` again and again): the schema travels with the refusal
                    why += f" — its arguments: {json.dumps(tool.input_schema, ensure_ascii=False, separators=(',', ':'))}"
                results[i] = ToolResultBlock(call.id, why, True)
            elif getattr(tool, "deferred", False) and not call.input:
                # a deferred tool called empty — and nothing required, so the call validates: its schema never
                # reached the model (the wire carries an empty one), `{}` is a guess. Refused, the schema riding
                # with it as a missing key's does (2026-12-12: it ran on its defaults)
                results[i] = ToolResultBlock(
                    call.id,
                    f"{tool.name} was called before its arguments were loaded — LoadArguments brings them"
                    f" — its arguments: {json.dumps(tool.input_schema, ensure_ascii=False, separators=(',', ':'))}",
                    True,
                )
            else:
                run.append(i)
        for i in run:
            yield ToolCallStarted(
                calls[i].id,
                calls[i].name,
                calls[i].input,
                preview_of(calls[i].name, calls[i].input),
            )
        hook_denied = {i for i, o in pre.items() if o.blocked and o.decision != "ask"} | set(rewritten)
        for i in sorted([*hook_denied, *answered]):  # model order, as the ones that run are announced
            yield ToolCallStarted(calls[i].id, calls[i].name, calls[i].input, preview_of(calls[i].name, calls[i].input))
        finished: dict[int, tuple[ToolOutput, float]] = dict(answered)
        post_notes: list[HookNotice] = []

        async def one(i: int) -> None:
            out, ms = await self._run_tool(tools[i], calls[i])
            if self.hooks is not None:  # PostToolUse sees the result; a block or its context is told to the model
                outcome = await self.hooks.run(
                    "PostToolUse",
                    {"tool_name": calls[i].name, "tool_input": calls[i].input, "tool_response": out.content},
                    tool_name=calls[i].name,
                )
                post_notes.extend(self._hook_notices(outcome))
                if outcome.blocked or outcome.context:
                    said = (
                        outcome.reason or outcome.message if outcome.blocked else outcome.context
                    )  # a JSON block's reason, an exit 2's stderr
                    out = self._redacted(dataclasses.replace(out, content=f"{out.content}\n\n[PostToolUse hook] {said}".strip()))
                elif out.is_error and self.hooks.has("PostToolUseFailure"):  # metro's own: a call that failed, its error to the hook
                    failed = await self.hooks.run(
                        "PostToolUseFailure",
                        {"tool_name": calls[i].name, "tool_input": calls[i].input, "error": out.content[:2000]},
                        tool_name=calls[i].name,
                    )
                    post_notes.extend(self._hook_notices(failed))
            finished[i] = (out, ms)

        blocked = {i: o.reason or o.message or "denied by a hook" for i, o in pre.items() if o.blocked and o.decision != "ask"}
        blocked.update(rewritten)  # a rewrite that broke the schema: refused as an input is

        # read-only calls are parallel-safe; everything else runs sequentially in model order
        read_only = [i for i in run if read_only_call(tools[i], calls[i].input)]
        rest = [i for i in run if not read_only_call(tools[i], calls[i].input)]
        if read_only:
            await asyncio.gather(*(one(i) for i in read_only))
        for i in rest:
            await one(i)
        for notice in post_notes:
            yield notice
        for i, reason in blocked.items():  # a hook's denial or a broken rewrite: the call's answer, as a run's is
            finished[i] = (self._redacted(ToolOutput(f"Blocked by a PreToolUse hook: {reason}", True, summary="blocked by a hook")), 0.0)
        for i in sorted([*run, *blocked, *answered]):  # model order, the blocked ones answered like the rest
            out, ms = finished[i]
            if out.usage is not None:  # a sub-agent's spend, on this loop's model
                st.extra_usage = st.extra_usage + out.usage
                st.extra_cost += out.usage.cost_usd(self.prices_for(self.model))
            st.extra_api_turns += out.api_turns
            results[i] = ToolResultBlock(
                calls[i].id,
                out.content,
                out.is_error,
                out.summary,
                out.diff,
                ms,
                out.truncated,
                images=tuple(out.images),
                markdown=out.markdown,
            )
            d = decisions[i]
            self.session.append(
                "tool_result",
                tool_use_id=calls[i].id,
                name=calls[i].name,
                is_error=out.is_error,
                truncated=out.truncated,
                duration_ms=round(ms),
                permission="hook" if i in blocked else d.source if isinstance(d, Allow) else "rule",
            )
            if out.kind == "check":  # the project's check, run (the tool says so): passed or failed, how long — a record of its own
                self.session.append("check", turn=self.turn, tool_use_id=calls[i].id, ok=not out.is_error, duration_ms=round(ms))
            if out.plan is not None:  # the model published the turn's plan: a record, and the frontends' row
                self.session.append("progress", turn=self.turn, steps=list(out.plan.steps), done=out.plan.done, note=out.plan.note)
                yield ProgressUpdate(out.plan)
            yield ToolCallFinished(
                calls[i].id,
                calls[i].name,
                out.is_error,
                _result_preview(out.content, out.summary),
                ms,
                out.truncated,
                diff=out.diff,
            )
        blocks: list[Block] = [r for r in results if r is not None]
        for text in self.take_pending_injections():  # after the results: the pairing comes first
            blocks.append(TextBlock(INJECTED_NOTE.format(text=text)))
            yield UserInjected(text)
        for text in self.take_pending_notices():  # then the harness's own, in its own words
            blocks.append(TextBlock(NOTICE_NOTE.format(text=text)))
            yield NoticeDelivered(text)
        self._append(user_message(blocks=blocks))

    async def _pre_tool_use(
        self, calls: list[ToolCall], tools: list[Tool | None], candidates: list[int]
    ) -> tuple[dict[int, HookOutcome], list[HookNotice]]:
        """The PreToolUse hooks, one run a call, all at once (as Claude Code runs them), over the calls the
        rules did not deny: `({index: outcome}, notices)`, only what is not a plain pass kept — the caller
        reads deny, ask, allow and `updatedInput` off it."""
        outcomes = await asyncio.gather(
            *(
                self.hooks.run("PreToolUse", {"tool_name": calls[i].name, "tool_input": calls[i].input}, tool_name=calls[i].name)
                for i in candidates
            )
        )
        pre: dict[int, HookOutcome] = {}
        notices: list[HookNotice] = []
        for i, outcome in zip(candidates, outcomes, strict=True):
            notices.extend(self._hook_notices(outcome))
            if outcome.blocked or outcome.decision is not None or outcome.updated_input is not None:
                pre[i] = outcome
        return pre, notices

    async def _decide(self, call: ToolCall, tool: Tool) -> Decision:
        if self.permissions is None:
            return Allow("yolo")
        request = next(
            (m.text for m in reversed(self.messages) if m.role is Role.USER and not m.tool_results()),
            "",
        )
        self._active_tools += 1
        self._activity(f"auto-check: {tool.name}")
        try:
            d = await self.permissions.decide_async(call, tool, self.ctx, request)
        finally:
            self._active_tools -= 1
            if self._active_tools == 0:
                self._activity(None)
        if getattr(d, "raw", ""):  # the classifier's own words, kept whole: a verdict read back is one explained
            self.session.append(
                "auto_verdict",
                turn=self.turn,
                tool_use_id=call.id,
                decision="allow" if isinstance(d, Allow) else "deny" if isinstance(d, Deny) else "ask",
                reason=d.reason.removeprefix("auto mode: "),  # the classifier's words as it wrote them: the prefix is the row's
                raw=d.raw,
            )
        return d

    def _account_auto(self, st: _TurnState) -> None:
        """Classifier calls are billed on their own model; kept with the turn's other outside
        spend, so the usage line and the record count every request the turn made."""
        auto = self.permissions.auto if self.permissions is not None else None
        if auto is None or not auto.turn_usage.total_input:
            return
        usage, auto.turn_usage = auto.turn_usage, Usage()
        st.extra_usage = st.extra_usage + usage
        st.extra_cost += usage.cost_usd(self.prices_for(auto.model))

    def _record_shadow(self, row: ShadowVerdict) -> None:
        """A sink on the shadow classifier (`attach_shadow`, bound by the runtime): one `shadow_verdict` record
        per landed verdict, beside the deciding one's `auto_verdict` — the audit log holds both, and the turn
        it landed in. Nothing is shown: the shadow never decided anything. A verdict that lands after its turn
        is recorded under the turn then running (or the last one's number): its own prompt is in the sample file."""
        self.session.append(
            "shadow_verdict",
            turn=self.turn,
            tool=row.tool,
            remote=row.remote,
            remote_reason=row.remote_reason,
            local=row.local,
            local_reason=row.local_reason,
            agree=row.agree,
            remote_ms=row.remote_ms,
            local_ms=row.local_ms,
            shadow_model=row.shadow_model,
            raw=row.local_raw,
        )

    async def _run_tool(self, tool: Tool, call: ToolCall) -> tuple[ToolOutput, float]:
        start = time.monotonic()
        self._active_tools += 1
        self._activity(f"⏵ executing {tool.name}")  # the bar names the tool; the call line has the rest
        try:
            out = await tool.run(call.input, self.ctx)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            out = ToolOutput(f"{type(e).__name__}: {e}", is_error=True)
        finally:
            # concurrent read-only tools: the activity clears when the last one finishes
            self._active_tools -= 1
            if self._active_tools == 0:
                self._activity(None)
        return self._redacted(out), (time.monotonic() - start) * 1000

    def _redacted(self, out: ToolOutput) -> ToolOutput:
        """A tool's result with the known secrets named instead of shown (`metro.redact`): the one place a
        result is formed, so nothing of them reaches the transcript, the wire or the screen."""
        if self.redact is None:
            return out
        return dataclasses.replace(
            out,
            content=self.redact(out.content),
            summary=self.redact(out.summary) if out.summary else out.summary,
            diff=self.redact(out.diff) if out.diff else out.diff,
        )

    def _keep_cut_text(self, st: _TurnState) -> None:
        """What a stream cut by Ctrl-C had written stays in the transcript (the user, 2026-12-06: "transcript
        from the cancelled turn is not shown" — it was the front-end's buffer alone, and the window draws
        from the list). The text alone: an unfinished thinking block has no signature to be resent with,
        and a call cut in its input never ran. `StopReason.INTERRUPTED` marks it, in the record too: a
        usage line from the list alone says `[cancelled]`, live and on resume."""
        text = "".join(st.text)
        if text.strip():
            self._append(
                Message(
                    role=Role.ASSISTANT,
                    content=[TextBlock(text)],
                    stop_reason=StopReason.INTERRUPTED,
                    usage=Usage(),
                    api_turn=st.api_turns,
                )
            )

    def _keep_before_loop(self, st: _TurnState, err: DegenerateOutput) -> None:
        """A degenerate stream's text stays in the transcript — up to the first copy of what it was
        repeating, when the loop was in the text — with the stop reason `degenerate`; the loop itself is
        never sent back to the model. A loop in the thinking alone keeps the text as it was written."""
        text = "".join(st.text)
        if err.keep_upto is not None:
            text = text[: err.keep_upto]  # a thin vocabulary: up to where the loop began
        elif err.channel == "text":
            text = before_loop(text, err.unit)
        if text.strip():
            self._append(
                Message(
                    role=Role.ASSISTANT,
                    content=[TextBlock(text)],
                    stop_reason=StopReason.DEGENERATE,
                    usage=Usage(),
                    api_turn=st.api_turns,
                )
            )

    def _keep_burst(self, st: _TurnState, err: ToolBurst) -> None:
        """A burst's response: its text stays in the transcript with the stop reason `degenerate` and its
        own usage (the tokens were spent); none of its calls, so no results — nothing ran."""
        msg = err.response
        if msg.text.strip():
            self._append(
                Message(
                    role=Role.ASSISTANT,
                    content=[TextBlock(msg.text)],
                    stop_reason=StopReason.DEGENERATE,
                    usage=msg.usage,
                    api_turn=st.api_turns,
                )
            )

    def _guard(self, st: _TurnState, ev: TextDelta | ThinkingDelta) -> None:
        """The degenerate-stream guard: every `GUARD_EVERY_CHARS` of a channel, is its tail repeating
        itself — and the text's, has its vocabulary thinned out? `degenerate_guard`: "off" never;
        "text" the answer text alone; "both" (a bare `True`) the thinking too. A call's input has its
        own look, `_guard_input`."""
        level = self.degenerate_guard
        if not level or level == "off":
            return
        in_text = isinstance(ev, TextDelta)
        if not in_text and level is not True and level != "both":
            return
        tail = ((st.text_tail if in_text else st.thought_tail) + ev.text)[-GUARD_WINDOW:]
        if in_text:
            st.text_tail = tail
            st.text_line += ev.text  # a landed line is an entry for the vocabulary look: where it starts, stripped
            while "\n" in st.text_line:
                line, st.text_line = st.text_line.split("\n", 1)
                if line.strip():
                    st.text_lines.append((st.text_offset, line.strip()))
                st.text_offset += len(line) + 1
        else:
            st.thought_tail = tail
        st.unchecked += len(ev.text)
        if st.unchecked < GUARD_EVERY_CHARS:
            return
        st.unchecked = 0
        unit = repeating_unit(tail)
        if unit:
            raise DegenerateOutput(unit, "text" if in_text else "thinking")
        if in_text and len(st.text_lines) >= VOCAB_LINES and thin_vocabulary(st.text_lines) >= 0:
            raise DegenerateOutput.thin(st.text_lines)

    def _guard_input(self, st: _TurnState, ev: ToolInputDelta) -> None:
        """A call's input that runs away into whitespace (`INPUT_WHITESPACE_RUN`): the stream is closed
        there, as a burst's is — under every level but "off", for no sane input comes near it. The text
        guard's repeat rules are not applied to inputs: code being written repeats legitimately."""
        if not self.degenerate_guard or self.degenerate_guard == "off":
            return
        run = whitespace_run(st.input_runs.get(ev.id, 0), ev.partial_json)
        st.input_runs[ev.id] = run
        if run >= INPUT_WHITESPACE_RUN:
            raise _RunawayInput(next((c[1] for c in st.calls if c[0] == ev.id), ""), run)

    def _close_open_tool_uses(self, reason: str) -> None:
        """Guarantee the transcript never ends in unanswered tool_use blocks (resume safety)."""
        if not self.messages or self.messages[-1].role is not Role.ASSISTANT:
            return
        uses = self.messages[-1].tool_uses()
        if uses:
            self._append(user_message(blocks=[ToolResultBlock(u.id, reason, True) for u in uses]))
