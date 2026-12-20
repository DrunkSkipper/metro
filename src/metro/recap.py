"""The turn's recap: two dim `↳` rows under the usage line — a count and the answer's own opening.

The count is the transcript's (it knows better than the model does): how many tool calls the turn
made, how many of them failed — no tool names, no commands, no checks (the user, 2026-12-05: "cut all
the verbose data - only number of tool calls without tool names, no checks"). The summary is the
answer's first sentences, verbatim: measured over the sessions' turns, the opening already says what
is done and what stands open ("Done in the tree — make check green. Nothing is deployed yet: the
daemon is still the 12:51 build") — 116 of 135 turns with four steps or more named something open or
ready in the message itself — so no second model call is made to restate it. A prose-only turn has
a count of nothing to list and no recap rows. Pure text: no terminal, no I/O.

The summary row changed on 2026-12-06 (the user: "does not look correct", then "2" — a model
summary): on the real turns the opening was the status opener, not the result ("make check is green…",
"Sent (1/1)…", raw markdown). `summarise` asks the fast model for one line at the turn's end, after
the answer is on screen — never on the prompt's path — and the line is kept on the final assistant
message (`Message.recap`, in the record), so the renderers read it back as they read the usage. A
turn whose summary has not landed yet, or never will (a provider down), shows the old opening.

One warning row closes the ledger of a turn whose last edit went unchecked (`UNCHECKED`,
`unchecked_edit`): said only where the project names a check — and never a `✓` for a checked one.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from metro.prompts import RECAP_PROMPT
from metro.text import display_tool_name, split_hook_note
from metro.tools.bash import is_check
from metro.types import Message, RawBlock, Role, ToolResultBlock, ToolUseBlock, is_prompt, user_message

_SUMMARY_LINES = 3  # the answer's opening: this many lines, the first paragraph at most
_SUMMARY_CHARS = 360
_QUESTION_CHARS = 200  # the prompt that started the turn, one row
RECAP_CHARS = 200  # the model's line: cut here, at a sentence's end
RECAP_TIMEOUT_S = 8.0  # the recap must never hold the prompt: past this, the row is the old opening
_TRAIL = re.compile(r"[\s:;,—-]+$")
_MARK = re.compile(r"^\[from telegram\] ?")  # `prompts.TELEGRAM_MARK`: the model's, never the recap's
_LOOP = re.compile(r'^\[loop\] Continue the plan — the next bullet is: "(.*)"\.')  # `repl.LOOP_PROMPT`'s opening


def _pairs(messages: Sequence[Message]) -> list[tuple[ToolUseBlock, ToolResultBlock | None]]:
    """Every tool use of the turn with its result (the next user message's block of the same id)."""
    uses: list[ToolUseBlock] = []
    results: dict[str, ToolResultBlock] = {}
    for m in messages:
        for b in m.content:
            if isinstance(b, ToolUseBlock):
                uses.append(b)
            elif isinstance(b, ToolResultBlock):
                results[b.tool_use_id] = b
    return [(u, results.get(u.id)) for u in uses]


def count_line(messages: Sequence[Message]) -> str | None:
    """`12 tool calls · 1 failed` — or None for a turn that made none."""
    pairs = _pairs(messages)
    if not pairs:
        return None
    failed = sum(1 for _, res in pairs if res is not None and res.is_error)
    calls = f"{len(pairs)} tool call{'s' if len(pairs) != 1 else ''}"
    return f"{calls} · {failed} failed" if failed else calls


_FILE_KEYS = ("path", "file_path", "notebook_path")  # a call's file arguments, whichever a tool names
_SEARCH = ("Grep", "Glob", "glob")  # the old name too (a recorded turn); their `path` is a directory searched, not a file read
_MAX_TOOLS, _MAX_FILES = 5, 3  # the breakdown's: the rest is `…` and `+2`


def breakdown_line(messages: Sequence[Message]) -> str | None:
    """The count row as the conversation window draws it for a turn whose tool rows it folded (the user,
    2026-12-11: "collapse all tool outputs … single line with files read, tools used"): the count, then the
    tools by how often, each with the files its calls named — `14 tool calls · 1 failed · Read 5 (a.py,
    b.py, c.py +2) · Bash 4 · Update 1 (d.py)`. None for a turn that made none, as `count_line`."""
    line = count_line(messages)
    if line is None:
        return None
    counts: dict[str, int] = {}  # a tool and how often, in order of first appearance
    files: dict[str, list[str]] = {}
    for call, _ in _pairs(messages):
        counts[call.name] = counts.get(call.name, 0) + 1
        named = files.setdefault(call.name, [])
        arg = call.input if isinstance(call.input, dict) else {}
        if call.name not in _SEARCH:
            for key in _FILE_KEYS:
                if isinstance(arg.get(key), str) and (name := Path(arg[key]).name) and name not in named:
                    named.append(name)
    order = list(counts)
    parts = []
    for name in sorted(order, key=lambda n: -counts[n])[:_MAX_TOOLS]:
        part = f"{display_tool_name(name)} {counts[name]}"
        if files[name]:
            part += (
                f" ({', '.join(files[name][:_MAX_FILES])}{f' +{len(files[name]) - _MAX_FILES}' if len(files[name]) > _MAX_FILES else ''})"
            )
        parts.append(part)
    return line + " · " + " · ".join(parts) + (" · …" if len(order) > _MAX_TOOLS else "")


EDITS = ("Write", "Update")  # the tools whose success is a changed file — a created one carries no hunks (`diff`), so the name is read
DOCS = (".md", ".txt", ".rst")  # prose: an edit to one is no code edit (`unchecked_edit`, 2026-12-19 — every
# docs-only turn after a green check raised the row, and a warning that is usually false is read no more)
UNCHECKED = "⚠ last edit unchecked"


def edit_unchecked(calls: Iterable[tuple[bool, bool]]) -> bool:
    """Over a turn's calls in order, each `(edited, checked)`: is an edit still open at the end — did no check
    that passed come after it? One fold for both readers, the live messages (`unchecked_edit`) and the
    records (`stats`)."""
    open_edit = False
    for edited, checked in calls:
        if edited:
            open_edit = True
        elif checked:
            open_edit = False
    return open_edit


def unchecked_edit(messages: Sequence[Message], check: str | None) -> bool:
    """Did the turn's last edit go unchecked — said only where the project declares a check (`check`; None:
    nothing is claimed, whatever ran)? Read off the transcript: an edit is a write tool's result that is not
    an error, a check a `Bash` call that is one (`tools.bash.is_check`) and did not fail. Nothing for a turn
    that only read, and no `✓` for a checked one (the user, 2026-12-05: no checks in the ledger). An edit to
    prose (`DOCS`, by the path the call names) is not an edit here: nothing a check runs was changed."""

    def flags(call: ToolUseBlock, res: ToolResultBlock | None) -> tuple[bool, bool]:
        if res is None or res.is_error:
            return False, False  # refused, failed or never answered: nothing changed, nothing was checked
        if call.name in EDITS:
            return not str(call.input.get("path") or call.input.get("file_path") or "").endswith(DOCS), False
        return False, call.name == "Bash" and is_check(str(call.input.get("command") or ""), check)

    return bool(check) and edit_unchecked(flags(call, res) for call, res in _pairs(messages))


def summary_lines(answer: str) -> list[str]:
    """The answer's opening, as it was written: the first paragraph, up to `_SUMMARY_LINES` lines and
    `_SUMMARY_CHARS` — a lead that is one long sentence is kept whole, one that runs past the budget is
    cut at a sentence's end. Markdown markers are left as they are (the rows are rendered as the
    answer is)."""
    text = answer.strip()
    if not text:
        return []
    first = text.split("\n\n", 1)[0].strip()
    lines = [ln for ln in first.split("\n") if ln.strip()][:_SUMMARY_LINES]
    out: list[str] = []
    used = 0
    for ln in lines:
        if used + len(ln) > _SUMMARY_CHARS and out:
            break  # a full line over the budget ends the summary
        if len(ln) > _SUMMARY_CHARS:
            ln = _cut_sentence(ln, _SUMMARY_CHARS)
        out.append(_TRAIL.sub("", ln))
        used += len(ln) + 1
    return [ln for ln in out if ln]


def question_line(prompt: str) -> str | None:
    """`asked: <the turn's prompt>` — the user's own words, one row, the first non-empty line and a
    sentence's cut past `_QUESTION_CHARS` (the user, 2026-12-05: "what was the question being answered
    should be included"). A `> ` quote (the Claude-to-Claude convention) and the slash of a command
    are kept as written: the row is a quote. A Telegram prompt's mark (`[from telegram]`) is not: it is
    for the model (2026-12-06) — as is a note the harness put under the prompt (`split_hook_note`)."""
    prompt = _MARK.sub("", split_hook_note(prompt)[0].strip(), count=1)
    if loop := _LOOP.match(prompt):  # a `/loop` hand-over: the bullet it gave, not the harness's wording for the model
        return f'asked: loop → "{loop.group(1)}"'
    first = next((ln.strip() for ln in prompt.split("\n") if ln.strip()), "")
    if not first:
        return None
    if len(first) > _QUESTION_CHARS:
        first = _cut_sentence(first, _QUESTION_CHARS)
    return f"asked: {_TRAIL.sub('', first)}"


def _cut_sentence(text: str, budget: int) -> str:
    """A line past the budget ends at its last sentence's end within the budget — wherever that is (a
    first sentence of 22 characters is the recap; the detail after it is not); with none, at a word."""
    cut = text[:budget]
    ends = [cut.rfind(mark) for mark in (". ", "! ", "? ", ".\n")]
    at = max(ends)
    return cut[: at + 1].rstrip() if at >= 0 else _TRAIL.sub("", cut) + "…"


def recap_answer(messages: Sequence[Message]) -> Message | None:
    """The turn's answer: the last assistant message without a call — what the recap summarises
    (`Repl._recap`) and what carries its line (`Message.recap`)."""
    return _answer_of(messages)


def _answer_of(messages: Sequence[Message]) -> Message | None:
    """The turn's answer: the last assistant message without a call."""
    for m in reversed(messages):
        if m.role is Role.ASSISTANT and not any(isinstance(b, ToolUseBlock) for b in m.content):
            return m
    return None


def summary_rows(answer: Message) -> list[str]:
    """The recap's summary rows for a finished turn: the fast model's line when the answer carries one
    (`Message.recap`), else the answer's own opening — a turn whose summary has not landed yet, or a
    session recorded before the feature. A line that is a single dash is the model saying there is
    nothing to recap: no rows."""
    if answer.recap:
        line = answer.recap.strip()
        if line in ("", "-"):
            return []
        return [line] if len(line) <= RECAP_CHARS else [_cut_sentence(line, RECAP_CHARS)]
    return summary_lines(answer.text)


class _Completer(Protocol):
    async def complete(self, *, model: str, system: str, messages: list[Message], max_tokens: int) -> Message: ...  # type: ignore[override]


@dataclass(slots=True)
class TurnSummary:
    line: str  # the recap's one line; "" = nothing to recap
    kind: str = ""  # what the prompt asked to be, when the reply said (`KINDS`)
    size: str = ""  # …and how much work it sounded like (`SIZES`)


async def summarise_turn(provider: _Completer, model: str, prompt: str, answer: str) -> TurnSummary:
    """The fast model's line on the turn (the user's choice, 2026-12-06: "2") and, from the same reply's second
    line, what the prompt asked to be (`RECAP_PROMPT`; 2026-12-08 — one request, never a second: the endpoint
    tolerates two at a time, and a turn's end already has this one). Bounded by `RECAP_TIMEOUT_S`, and a failure
    is an empty line — the recap row falls back to the answer's own opening; nothing here is ever a turn's error."""
    text = RECAP_PROMPT.strip()
    try:
        msg = await asyncio.wait_for(
            provider.complete(
                model=model,
                system=text,
                messages=[user_message(f"## The user's prompt\n{prompt.strip()}\n\n## The assistant's answer\n{answer.strip()}")],
                max_tokens=120,
            ),
            RECAP_TIMEOUT_S,
        )
    except Exception:
        return TurnSummary("")
    return TurnSummary(clean_line(msg.text), *(parse_kind(msg.text) or ("", "")))


async def summarise(provider: _Completer, model: str, prompt: str, answer: str) -> str:
    """The line alone (`summarise_turn`)."""
    return (await summarise_turn(provider, model, prompt, answer)).line


def clean_line(text: str) -> str:
    """The model's line as one plain row: the first non-empty line, its markdown gone (a leading
    bullet, bold, heading, backticks), whitespace squeezed. A bare dash is the model saying there is
    nothing to recap — kept as a dash, and `summarise`'s callers write no line for it: the answer's own
    opening stands, and nothing is recorded (2026-12-06: the dash was written as the turn's summary,
    and the resumed recap had no third row)."""
    line = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
    if line == "-":
        return ""
    line = re.sub(r"^#{1,6}\s+", "", line)
    line = re.sub(r"^[-*•]\s+", "", line)
    line = line.replace("**", "").replace("`", "")
    return _TRAIL.sub("", re.sub(r"\s+", " ", line))


KINDS = ("change", "fix", "review", "investigate", "docs", "release", "chat")
SIZES = ("small", "medium", "large")
_KIND_JSON = re.compile(r"\{[^{}]*\}")


def origin_of(prompt: str) -> str:
    """Where a turn's prompt came from, read off its mark (`prompts.TELEGRAM_MARK`): `telegram` or `terminal`."""
    return "telegram" if _MARK.match(prompt.strip()) else "terminal"


def parse_kind(text: str) -> tuple[str, str] | None:
    """The model's answer: `(kind, size)` from the first JSON object, each in its vocabulary — the size
    `medium` when missing or unknown — or None when no kind is in it."""
    match = _KIND_JSON.search(text)
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("kind") not in KINDS:
        return None
    size = data.get("size")
    return str(data["kind"]), str(size) if size in SIZES else "medium"


def recap_lines(
    messages: Sequence[Message],
    prompt: str = "",
    *,
    count: Callable[[Sequence[Message]], str | None] = count_line,
    check: str | None = None,
) -> list[str]:
    """A finished turn's recap rows: the question asked, the count, then the summary — the fast model's
    line when the answer carries one, else the answer's own opening (`summary_rows`). A turn that only
    talked has none; a turn whose only tools were the endpoint's own (a server-side `web_search`: a
    `RawBlock`, not a `ToolUseBlock`) has the question and the summary and no count — it did work, and
    the answer is worth its line (2026-12-05). `check`, the project's declared check: a turn whose last
    edit went unchecked ends with `UNCHECKED` (`unchecked_edit`)."""
    row = count(messages)  # the plain count; the conversation window's folded turn says what the calls were
    answer = _answer_of(messages)
    asked = [q] if (q := question_line(prompt)) else []
    summary = summary_rows(answer) if answer is not None else []
    if row is None:
        worked = any(isinstance(b, RawBlock) for m in messages for b in m.content)
        return [*asked, *summary] if worked else []  # the endpoint's tools alone: no count
    return [*asked, row, *summary, *([UNCHECKED] if unchecked_edit(messages, check) else [])]


def turn_recaps(
    messages: Sequence[Message],
    *,
    count: Callable[[Sequence[Message]], str | None] = count_line,
    check: str | None = None,
    open_: bool = False,
) -> dict[int, list[str]]:
    """Each turn's recap by the index of its last assistant message — the usage line's key, so the
    renderers draw the two together. A turn is prompt-to-prompt (`is_prompt`, the renderers'
    boundary); a turn that only talked has no entry.

    A turn whose last edit went unchecked ends with `UNCHECKED` (`check`, the project's declared check):
    with its other rows under its answer, or alone under the turn's last message when a cancel left no
    answer — where the usage line is. `open_`: the last turn is still running, and its warning waits for
    the close as the usage line does."""
    out: dict[int, list[str]] = {}
    turn: list[Message] = []
    question = ""
    answer_i: int | None = None  # the turn's answer — an assistant message without a call: the recap's key
    last_i: int | None = None  # …its last assistant message, a call's included: the usage line's

    def close(end: int, running: bool = False) -> None:
        nonlocal answer_i
        rows = recap_lines(turn, question, count=count, check=None if running else check) if answer_i is not None else []
        if answer_i is None and not running and unchecked_edit(turn, check):
            under = last_i  # `Printer.turn_usage_lines`' key: the results message, when the turn ended on a tool step
            if last_i is not None and end == last_i + 1 and messages[end].tool_results():
                under = end
            rows, answer_i = [UNCHECKED], under
        if rows and answer_i is not None:
            out[answer_i] = rows

    for i, m in enumerate(messages):
        if is_prompt(m):
            if last_i is not None:
                close(i - 1)
            turn, answer_i, last_i = [], None, None
            question = m.text  # the turn's prompt: what the recap says was asked
            continue
        turn.append(m)
        if m.role is Role.ASSISTANT:
            last_i = i
            if not any(isinstance(b, ToolUseBlock) for b in m.content):
                answer_i = i  # the turn's answer, never a call: a call's message is the recap of nothing yet
    if last_i is not None:
        close(len(messages) - 1, open_)
    return out
