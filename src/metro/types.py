"""Provider-neutral data model: blocks, messages, usage, tools, decisions and events.

The only shared vocabulary: loop, session, compaction and UI never import `anthropic`.
Assistant messages are append-only (never edited, thinking blocks never stripped).
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class Role(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class StopReason(StrEnum):
    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    STOP_SEQUENCE = "stop_sequence"
    PAUSE_TURN = "pause_turn"
    REFUSAL = "refusal"
    UNKNOWN = "unknown"
    INTERRUPTED = "interrupted"  # metro's own, as UNKNOWN: a stream cut by Ctrl-C, its text kept (`AgentLoop._keep_cut_text`)
    DEGENERATE = "degenerate"  # … a stream the guard stopped: for repeating itself, or a runaway tool input (`_guard_input`)

    @classmethod
    def parse(cls, value: str | None) -> StopReason:
        try:
            return cls(value) if value else cls.UNKNOWN
        except ValueError:
            return cls.UNKNOWN


# --- content blocks -------------------------------------------------------------


@dataclass(slots=True)
class TextBlock:
    text: str


@dataclass(slots=True)
class ThinkingBlock:
    thinking: str
    signature: str = ""


@dataclass(slots=True)
class ToolUseBlock:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(slots=True)
class ToolResultBlock:
    tool_use_id: str
    content: str
    is_error: bool = False
    summary: str = ""  # the tool's one line for the frontends ("" = the content's first lines)
    diff: str = ""  # a write tool's hunks for display; the model's content carries their ranges
    duration_ms: float | None = None  # how long the call took; the frontends' row under its result
    truncated: bool = False  # the content shown to the model was cut: the `· truncated` note
    images: tuple[
        ImageBlock, ...
    ] = ()  # pictures the model can see with the text (`Read` of an image, an MCP result); the record names their files
    markdown: bool = (
        False  # the content is prose for the reader (the Agent tool's report): the frontends draw it as the model's own text, whole
    )


@dataclass(slots=True)
class RawBlock:
    """A block metro does not model natively (redacted_thinking, server tools, ...), kept as-is."""

    type: str
    data: dict[str, Any]


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
MAX_IMAGE_B64 = 5 * 1024 * 1024  # base64 characters (about 3.7 MB a picture): a larger one is named in the result, not carried


def _image_ext(media_type: str) -> str:
    return {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}.get(media_type, ".img")


@dataclass(slots=True)
class ImageBlock:
    """A picture the model can see — `Read` of an image file, an MCP tool's image result, a photo from the
    chat: the media type and base64 bytes on the wire (`block_to_dict`). In the record the bytes are a file
    beside the session (`SessionStore._keep_images`: `<id>.images/NNNN.<ext>`), named here as `file`; a
    replayed one carries `path` and reads them back on demand (`load`). Until 2026-12-08 an image was dropped
    with "images arrive in a later phase" — the endpoint describes a picture in a prompt and in a tool result
    alike (a probe of that day)."""

    media_type: str
    data: str = ""
    file: str = ""  # the record's: the file's name in the session's pictures directory
    bytes: int = 0  # as read, before base64
    path: Path | None = None  # where `file` lives: set by `session.replay`

    def load(self) -> str:
        """The base64 bytes — from `path` when the record gave a file; "" when it is gone."""
        if not self.data and self.path is not None and self.file:
            try:
                raw = (self.path / self.file).read_bytes()
            except OSError:
                return ""
            self.bytes = len(raw)
            self.data = base64.b64encode(raw).decode()
        return self.data


Block = TextBlock | ThinkingBlock | ToolUseBlock | ToolResultBlock | ImageBlock | RawBlock


def block_to_dict(b: Block, *, for_wire: bool = True) -> dict[str, Any]:
    """A block as the API takes it; `for_wire=False` is the session record, which also keeps what
    the frontends read back (a result's `summary` and `diff`) — the API never sees those."""
    if isinstance(b, RawBlock):
        return dict(b.data)
    if isinstance(b, ImageBlock):
        if for_wire:
            return {"type": "image", "source": {"type": "base64", "media_type": b.media_type, "data": b.load()}}
        return {"type": "image", "media_type": b.media_type, "file": b.file, "bytes": b.bytes}  # the bytes are a file beside the session
    match b:
        case TextBlock(text=text):
            return {"type": "text", "text": text}
        case ThinkingBlock(thinking=t, signature=s):
            return {"type": "thinking", "thinking": t, "signature": s}
        case ToolUseBlock(id=i, name=n, input=inp):
            return {"type": "tool_use", "id": i, "name": n, "input": inp}
        case ToolResultBlock(
            tool_use_id=tid, content=c, is_error=err, summary=s, diff=d, duration_ms=ms, truncated=cut, images=imgs, markdown=prose
        ):
            out: dict[str, Any] = {"type": "tool_result", "tool_use_id": tid, "content": c}
            if imgs and for_wire:
                # the endpoint's shape (probed 2026-12-08): a result's content is a list when it carries pictures
                out["content"] = [*([{"type": "text", "text": c}] if c else []), *[block_to_dict(i) for i in imgs]]
            if err:
                out["is_error"] = True
            if not for_wire:
                if s:
                    out["summary"] = s
                if d:
                    out["diff"] = d
                if ms is not None:
                    out["duration_ms"] = ms
                if cut:
                    out["truncated"] = True
                if imgs:
                    out["images"] = [block_to_dict(i, for_wire=False) for i in imgs]  # a new key, as the recap's: an older record has none
                if prose:
                    out["markdown"] = True  # a new key, as the images': an older record has none
            return out
    return {"type": "text", "text": ""}


def block_from_dict(d: dict[str, Any]) -> Block:
    match d.get("type"):
        case "text":
            return TextBlock(d.get("text", ""))
        case "thinking":
            return ThinkingBlock(d.get("thinking", ""), d.get("signature", ""))
        case "tool_use":
            inp = d.get("input")
            if isinstance(inp, dict) and len(inp) == 1 and isinstance(inp.get("_raw"), str):
                inp = {"_raw": bound_raw(inp["_raw"])}  # a record written before the bound
            elif not isinstance(inp, dict):
                # the SDK's tolerant parser can hand back a partial/scalar value at max_tokens
                inp = {"_raw": inp}
            return ToolUseBlock(d.get("id", ""), d.get("name", ""), inp)
        case "image":
            return ImageBlock(str(d.get("media_type", "")), "", str(d.get("file", "")), int(d.get("bytes") or 0))
        case "tool_result":
            content = d.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            return ToolResultBlock(
                d.get("tool_use_id", ""),
                content,
                bool(d.get("is_error", False)),
                d.get("summary", ""),
                d.get("diff", ""),
                float(d["duration_ms"]) if d.get("duration_ms") is not None else None,
                bool(d.get("truncated", False)),
                tuple(
                    ImageBlock(str(i.get("media_type", "")), "", str(i.get("file", "")), int(i.get("bytes") or 0))
                    for i in d.get("images") or []
                    if isinstance(i, dict)
                ),
                bool(d.get("markdown", False)),
            )
        case other:
            return RawBlock(other or "unknown", dict(d))


RAW_KEEP = 2000  # a cut call's partial input keeps this many characters at each end
RAW_LIMIT = 2 * RAW_KEEP + 64  # a bounded one is shorter, its note counted: bounding twice is a no-op


def bound_raw(text: str) -> str:
    """A cut call's partial input, kept to its head and tail around a note of how much is left out — at
    the assembler, and again when a record is read back (`block_from_dict`), so it is its own fixed point
    (`RAW_LIMIT`). Nothing reads it back — the wire sends the step as a stand-in pair and the call is
    answered as cut — and a runaway one is huge: 32.5M chars of whitespace in a session file of 40 MB
    (2026-12-11)."""
    if len(text) <= RAW_LIMIT:
        return text
    return f"{text[:RAW_KEEP]}\n… [{len(text) - 2 * RAW_KEEP} chars omitted …]\n{text[-RAW_KEEP:]}"


def cut_input(joined: str) -> dict[str, Any]:
    """A tool call's input from its JSON as the stream sent it, in pieces: the value when it is an object; a
    cut one — the response ended inside it, or the guard closed the stream on a runaway — the text under
    `_raw`, bounded (`bound_raw`)."""
    try:
        value = json.loads(joined)
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {"_raw": bound_raw(joined)}


# --- usage / cost ---------------------------------------------------------------


@dataclass(slots=True)
class Prices:
    """USD per million tokens."""

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0


@dataclass(slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens

    @property
    def next_context(self) -> int:
        """What the prompt after this response carries: its whole input plus its output."""
        return self.total_input + self.output_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens + other.cache_creation_input_tokens,
        )

    def cost_usd(self, prices: Prices) -> float:
        return (
            self.input_tokens * prices.input + self.output_tokens * prices.output + self.cache_read_input_tokens * prices.cache_read
        ) / 1e6

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Usage:
        d = d or {}
        return cls(
            input_tokens=int(d.get("input_tokens") or 0),
            output_tokens=int(d.get("output_tokens") or 0),
            cache_read_input_tokens=int(d.get("cache_read_input_tokens") or 0),
            cache_creation_input_tokens=int(d.get("cache_creation_input_tokens") or 0),
        )


# --- messages -------------------------------------------------------------------


@dataclass(slots=True)
class Message:
    role: Role
    content: list[Block]
    id: str = field(default_factory=new_id)
    ts: float = field(default_factory=time.time)
    stop_reason: StopReason | None = None
    usage: Usage | None = None
    api_turn: int | None = None
    recap: str = ""  # the fast model's one line on the answer (`recap.summarise`), kept with it — the recap row reads it back

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextBlock))

    def tool_uses(self) -> list[ToolUseBlock]:
        return [b for b in self.content if isinstance(b, ToolUseBlock)]

    @property
    def ran_server_tools(self) -> bool:
        """The endpoint's own tools ran in this step (`server_tool_use`, `mcp_tool_use` — Z.ai's web search
        and fetch): the usage it reports carries *their* context too. Recorded 2026-12-19: one search's step
        reported 1.76M cache-read tokens under a 346k prompt — five times the context, and the compaction
        it triggered cut a transcript that did not need it. Such a step's count is not the prompt's
        (`context_count`)."""
        return any(isinstance(b, RawBlock) and b.type in ("server_tool_use", "mcp_tool_use") for b in self.content)

    @property
    def context_count(self) -> int | None:
        """What the prompt after this response carries — the model's own count, when the step's usage is the
        prompt's (see `ran_server_tools`); None on a step whose count would mislead: the caller keeps the
        last clean one."""
        if self.usage is None or self.ran_server_tools:
            return None
        return self.usage.next_context

    def tool_results(self) -> list[ToolResultBlock]:
        return [b for b in self.content if isinstance(b, ToolResultBlock)]

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "role": self.role.value,
            "content": [block_to_dict(b, for_wire=False) for b in self.content],
            "ts": self.ts,
        }
        if self.stop_reason is not None:
            d["stop_reason"] = self.stop_reason.value
        if self.usage is not None:
            d["usage"] = self.usage.to_dict()
        if self.api_turn is not None:
            d["api_turn"] = self.api_turn
        if self.recap:
            d["recap"] = self.recap  # a new key, never a changed shape: an older record has none
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Message:
        return cls(
            role=Role(d["role"]),
            content=[block_from_dict(b) for b in d.get("content", [])],
            id=d.get("id") or new_id(),
            ts=float(d.get("ts") or time.time()),
            stop_reason=StopReason.parse(d["stop_reason"]) if d.get("stop_reason") else None,
            usage=Usage.from_dict(d["usage"]) if d.get("usage") else None,
            api_turn=d.get("api_turn"),
            recap=str(d.get("recap") or ""),
        )


@dataclass(slots=True)
class ModelInfo:
    """One model of the provider's list (`Provider.list_models`): the id the API takes, the name the
    endpoint shows for it, when it was released — what `/model` offers."""

    id: str
    name: str = ""
    created_at: str = ""


def user_message(text: str | None = None, *, blocks: list[Block] | None = None) -> Message:
    if blocks is None:
        blocks = [TextBlock(text or "")]
    return Message(role=Role.USER, content=blocks)


SUMMARY_OPEN = "<summary>"


def summary_message(text: str, *, id: str | None = None) -> Message:
    """The compaction summary as the transcript's first user message (kept on a replay through
    its `summary_id`); `is_summary` tells it apart from a turn of the user's own."""
    m = user_message(f"{SUMMARY_OPEN}\n{text.strip()}\n</summary>")
    if id is not None:
        m.id = id
    return m


def is_summary(m: Message) -> bool:
    return m.role is Role.USER and m.text.startswith(SUMMARY_OPEN)


def is_prompt(m: Message) -> bool:
    """A prompt of the user's own — a user message that is neither a results message nor a
    compaction summary, and not empty: the renderers' turn boundary."""
    return m.role is Role.USER and not m.tool_results() and not is_summary(m) and bool(m.text.strip())


# --- tools ----------------------------------------------------------------------


@dataclass(slots=True)
class ToolSpec:
    """Exactly what the model sees."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(slots=True)
class Plan:
    """The turn's plan and where it is — the model's, through the `Progress` tool: `steps` the plan (replaced
    whole when given again), `done` how many are finished, `note` what is being done now. One row to every
    front-end (`line`): the block above the prompt, the Telegram status line."""

    steps: tuple[str, ...] = ()
    done: int = 0
    note: str = ""

    def line(self) -> str:
        """`2/5 reading the router` — where in the plan, then the note or the step in progress; the note alone
        when there is no plan."""
        if not self.steps:
            return self.note
        current = self.steps[self.done] if self.done < len(self.steps) else ""
        return f"{min(self.done, len(self.steps))}/{len(self.steps)} {self.note or current}".rstrip()


@dataclass(slots=True)
class ToolOutput:
    content: str
    is_error: bool = False
    truncated: bool = False
    summary: str = ""  # one line for the frontends; "" = the content's first lines
    diff: str = ""  # a write tool's hunks for display; the model's content carries their ranges
    usage: Usage | None = None  # what the tool spent on the model itself (the Agent tool's
    # sub-agent): added to the turn's totals, since the loop never sees those requests
    api_turns: int = 0  # …and how many requests that was
    kind: str = ""  # "check": the project's check was run (the tool's word, never its name) — the loop records it as one
    plan: Plan | None = None  # the `Progress` tool's: the turn's plan and where it is — the loop's record and event
    images: list[ImageBlock] = field(
        default_factory=list
    )  # pictures the model can see (Read of an image, an MCP result): on the result, the wire and the record
    markdown: bool = False  # the content is prose for the reader: the frontends render it as the model's text (the Agent tool's report)


# --- permission decisions -------------------------------------------------------


@dataclass(slots=True)
class Allow:
    source: str = "rule"  # rule | session | yolo | default | asked | auto
    reason: str = ""
    raw: str = ""  # the auto-mode classifier's reply, whole, when it decided: the loop records it


@dataclass(slots=True)
class Deny:
    reason: str
    raw: str = ""


@dataclass(slots=True)
class Ask:
    preview: str
    reason: str = ""  # the auto-mode classifier's, when it was the one sending the call to the user
    raw: str = ""


Decision = Allow | Deny | Ask


# --- provider stream events -----------------------------------------------------


@dataclass(slots=True)
class MessageStart:
    usage: Usage


@dataclass(slots=True)
class TextDelta:
    text: str


@dataclass(slots=True)
class ThinkingDelta:
    text: str


@dataclass(slots=True)
class ToolUseStart:
    id: str
    name: str


@dataclass(slots=True)
class ToolInputDelta:
    id: str
    partial_json: str


@dataclass(slots=True)
class MessageDone:
    message: Message


ProviderEvent = MessageStart | TextDelta | ThinkingDelta | ToolUseStart | ToolInputDelta | MessageDone

# events that mean "text is already on screen" — a failure after them must not be auto-retried
DELTA_EVENTS = (TextDelta, ThinkingDelta, ToolInputDelta)


# --- UI events ------------------------------------------------------------------


@dataclass(slots=True)
class TurnStarted:
    turn: int


@dataclass(slots=True)
class TurnStep:
    api_turn: int
    context_used: int = 0  # the context the request carries (the last response's next_context)


@dataclass(slots=True)
class StepUsage:
    """A step's usage as the API reports it: `done` False at `message_start` — the request's input,
    what the model reads now — and True at `message_done`, its output too. The frontends' live
    token count of the running turn (`StatusModel.step_usage`)."""

    usage: Usage
    done: bool


@dataclass(slots=True)
class UserInjected:
    """A prompt the user sent while the turn ran, delivered to the model with the step's tool
    results (`AgentLoop.inject`); the frontends already echoed it."""

    text: str


@dataclass(slots=True)
class NoticeDelivered:
    """A notice delivered to the model with the step's tool results (`AgentLoop.notify`): the harness's
    own word, not the user's — a background task that ended. The frontends keep it as a row."""

    text: str


@dataclass(slots=True)
class ToolCallStarted:
    id: str
    name: str
    input: dict[str, Any]
    preview: str


@dataclass(slots=True)
class PermissionRequest:
    """The loop awaits `future` (True = allow); the frontend resolves it. `reason` is the
    classifier's when its "ask" sent the call here (`Ask.reason`), shown with the question. `always`:
    whether `a` (always, this session) is offered — False for a call that asks whatever the grants say
    (`tools.always_asks`: `!host`, a push), where a grant would cover nothing."""

    call: ToolCall
    preview: str
    future: asyncio.Future[bool]
    reason: str = ""
    always: bool = True
    denied_why: str = ""  # the user's words on a no (N9, 2026-12-19): set by the front-end before it resolves False —
    # `n <words>` on a terminal, a typed reply to the chat's ask — and carried by the result ("Permission denied by
    # user: <words>"), so the model reads why and changes course instead of asking again the same way


@dataclass(slots=True)
class PermissionDecided:
    call_id: str
    allowed: bool
    source: str
    reason: str = ""


DISMISSED = "the user dismissed the question"
NOT_ANSWERED = "not answered: the user could not be asked"


@dataclass(slots=True)
class QuestionOption:
    label: str
    description: str = ""


@dataclass(slots=True)
class QuestionSpec:
    """What a `Question` call asks: the sentence, the options (a label and one line each) and the
    recommended one's label, if any (`QuestionSpec.from_args`). `context` is what makes the question
    answerable — the findings, the trade-offs, the numbers — and travels *in the question's own message*
    in every frontend, above the sentence (2026-12-09, the user: "first comes the question, after it is
    answered comes an explanation of the question" — the context was a separate message sent before the
    menu, and at the phone the menu sat on top, answerable before its explanation was read)."""

    question: str
    options: list[QuestionOption]
    default: str = ""
    context: str = ""

    @classmethod
    def from_args(cls, args: dict[str, Any]) -> QuestionSpec | None:
        """The spec a call's arguments make, or None when they make no question (no question, fewer
        than two options, a default that is not one of them): the loop asks nothing, and the call's
        `run` answers with the error."""
        question, raw = args.get("question"), args.get("options")
        if not isinstance(question, str) or not question.strip() or not isinstance(raw, list) or len(raw) < 2:
            return None
        options: list[QuestionOption] = []
        for item in raw:
            if not isinstance(item, dict) or not isinstance(item.get("label"), str) or not item["label"].strip():
                return None
            options.append(QuestionOption(item["label"], str(item.get("description") or "")))
        default = args.get("default")
        if default is not None and (not isinstance(default, str) or default not in {o.label for o in options}):
            return None
        context = args.get("context")
        if context is not None and not isinstance(context, str):
            return None
        return cls(question.strip(), options, default or "", (context or "").strip())

    def result(self, answer: str | None) -> ToolOutput:
        """The call's result for an answer: an option's label or the text the user typed, verbatim —
        the loop never parses it. None: the user dismissed the question. "": nobody could ask (a
        one-shot without a TTY) — the default when the call named one, and it says so. Otherwise
        both are errors: the model decides itself and says so."""
        if answer:
            return ToolOutput(answer, summary=f"→ {answer}")
        if answer == "" and self.default:  # only "": None is a dismissal, whatever there is
            return ToolOutput(f"{self.default}\n\n(the default: nobody could be asked)", summary=f"→ {self.default} · the default")
        why = DISMISSED if answer is None else NOT_ANSWERED
        return ToolOutput(why, True, summary=why)


@dataclass(slots=True)
class QuestionRequest:
    """The loop awaits `future` (an option's label or the typed text; None = dismissed, "" = nobody
    could ask); the frontend resolves it, as it does a `PermissionRequest`."""

    call: ToolCall
    spec: QuestionSpec
    future: asyncio.Future[str | None]


@dataclass(slots=True)
class ToolCallFinished:
    id: str
    name: str
    is_error: bool
    preview: str
    duration_ms: float
    truncated: bool
    diff: str = ""  # the write tools' hunks under the preview; the frontends colour them


@dataclass(slots=True)
class ProgressUpdate:
    """The model published the turn's plan and where it is (the `Progress` tool): the frontends' one row —
    the block above the prompt, the Telegram status line; the loop's `progress` record comes with it."""

    plan: Plan


@dataclass(slots=True)
class ModeChanged:
    """The permission mode changed under the turn — a plan approved (`ExitPlanMode`): the mode it was entered
    from is back. The frontends' own copies of the mode follow it (2026-12-08)."""

    mode: str


@dataclass(slots=True)
class RetryScheduled:
    attempt: int
    delay_s: float
    reason: str


@dataclass(slots=True)
class SpendNotice:
    """A turn crossed `[spend] warn_tokens` (H31, 2026-12-20): context re-sent so far — input and cache
    reads, a rate limit's unit, not a bill's — its steps, and the next crossing (each doubling). Said
    once a crossing, by every front-end its own way; nothing is ended."""

    tokens: int
    steps: int
    next_at: int


@dataclass(slots=True)
class CompactionStarted:
    pass


@dataclass(slots=True)
class CompactionProgress:
    """The summary's chars so far against its expected length (`compact.expected_summary_chars`):
    the compaction's `% complete` — an estimate, as the step's output tokens are."""

    chars: int
    expected: int


@dataclass(slots=True)
class CompactionFinished:
    """The compaction is done: the context went from `before` to `after` tokens and the list was cut —
    its first `summarized` messages are one summary now (0 = not said: nothing moves). A front-end with
    rows filed by message index moves them by it (`Repl._compacted`)."""

    before: int
    after: int
    summarized: int = 0


@dataclass(slots=True)
class TurnFinished:
    stop_reason: StopReason
    usage: Usage
    cost_usd: float
    api_turns: int
    cancelled: bool
    context_used: int = 0  # tokens the next prompt will carry
    note: str = ""  # a row the frontends say under the turn's usage line (a model with no prices, 2026-12-20)


@dataclass(slots=True)
class LoopError:
    """A turn's failure as the frontends show it. `kind` is the exception it came from: a
    `ProviderError` says the endpoint failed, anything else a fault — a sub-agent's call tells its
    findings so far from a crash by it (`tools.agent`)."""

    message: str
    kind: type[BaseException] | None = None


@dataclass(slots=True)
class AskResult:
    """A side question's outcome, as `AgentLoop.collect_ask` — the one collector — reads it off the
    events: the answer's text as streamed (a cancelled stream's partial answer included), the error
    line when the stream failed, the `TurnFinished` (None when the stream broke before one), and the
    wall-clock seconds. What each frontend does with them stays its own: the box, the chat, the
    status post."""

    text: str = ""
    error: str | None = None
    finished: TurnFinished | None = None
    seconds: float = 0.0

    @property
    def cancelled(self) -> bool:
        return self.finished is not None and self.finished.cancelled

    @property
    def failure(self) -> str | None:
        """The ✗ line: the stream's error, or `cancelled` when a stop cut it — a turn's own words."""
        if self.error is not None:
            return self.error
        return "cancelled" if self.cancelled else None


CANCELLED_EXIT = 130  # a Ctrl-C'd turn: the shell's own code for a process killed by SIGINT


@dataclass(slots=True)
class TurnFacts:
    """What a run of the loop's events says at its end — read here, once, for every front-end (2026-12-12,
    the REPL's architecture sweep R4: five loops kept these by hand and drifted). `see(ev)` takes each event
    as it comes; at the end `failure` is the ✗ line (`None` when the run ended well), `exit_code` the process's
    (0, 1 on a `LoopError`, `CANCELLED_EXIT` on a cancelled turn), and `cue` the sound a terminal owes at the
    turn's end — `"error"` over all, a cancelled turn none (the user's own doing). What each front-end does
    with them stays its own: the box, the chat, the exit."""

    error: str | None = None
    cancelled: bool = False
    errored: bool = False

    def see(self, ev: UIEvent) -> None:
        if isinstance(ev, LoopError):
            self.error = ev.message
            self.errored = True
        elif isinstance(ev, TurnFinished):
            self.cancelled = ev.cancelled

    @property
    def failure(self) -> str | None:
        """The ✗ line: the loop's error, or `cancelled` when a stop cut the turn — as `AskResult.failure`."""
        if self.error is not None:
            return self.error
        return "cancelled" if self.cancelled else None

    @property
    def exit_code(self) -> int:
        if self.cancelled:
            return CANCELLED_EXIT
        return 1 if self.errored else 0

    @property
    def cue(self) -> str | None:
        """The sound owed at the turn's end: an error's over a turn's, a cancelled turn none."""
        if self.cancelled:
            return None
        return "error" if self.errored else "turn_end"


@dataclass(slots=True)
class HookNotice:
    """A lifecycle hook's non-blocking trouble (a timeout, a crash, a malformed entry): said
    once as a dim line, the turn goes on."""

    text: str


UIEvent = (
    TurnStarted
    | TurnStep
    | StepUsage
    | UserInjected
    | NoticeDelivered
    | TextDelta
    | ThinkingDelta
    | ToolCallStarted
    | PermissionRequest
    | PermissionDecided
    | QuestionRequest
    | ToolCallFinished
    | ProgressUpdate
    | ModeChanged
    | RetryScheduled
    | CompactionStarted
    | CompactionProgress
    | CompactionFinished
    | TurnFinished
    | LoopError
    | HookNotice
)


def preview_of(name: str, args: dict[str, Any]) -> str:
    """One-line human summary of a tool call for rendering and permission prompts."""
    if name == "Bash":
        s = str(args.get("command", ""))
    elif name == "Agent":  # its few words of description, never the whole prompt
        s = str(args.get("description", ""))
    elif name == "Question":  # the sentence asked, never the options' JSON
        s = str(args.get("question", ""))
    elif "path" in args:
        s = str(args.get("path", ""))
        extra = {k: v for k, v in args.items() if k != "path" and isinstance(v, (str, int, float, bool)) and len(repr(v)) <= 40}
        s = s + (" " + " ".join(f"{k}={v!r}" for k, v in extra.items()) if extra else "")
    else:
        import json

        s = json.dumps(args, ensure_ascii=False, default=str)
    s = " ".join(s.split())
    return s if len(s) <= 200 else s[:197] + "..."
