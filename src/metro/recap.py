"""The turn's recap: two dim `↳` rows under the usage line — a count and the answer's own opening.

The count is the transcript's (it knows better than the model does): how many tool calls the turn
made, how many of them failed — no tool names, no commands, no checks (the user, 2026-12-05: "cut all
the verbose data - only number of tool calls without tool names, no checks"). The summary is the
answer's first sentences, verbatim: measured over the sessions' turns, the opening already says what
is done and what stands open ("Done in the tree — make check green. Nothing is deployed yet: the
daemon is still the 12:51 build") — 116 of 135 turns with four steps or more named something open or
ready in the message itself — so no second model call is made to restate it. A prose-only turn has
a count of nothing to list and no recap rows. Pure text: no terminal, no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from metro.types import Message, RawBlock, Role, ToolResultBlock, ToolUseBlock, is_prompt

_SUMMARY_LINES = 3  # the answer's opening: this many lines, the first paragraph at most
_SUMMARY_CHARS = 360
_QUESTION_CHARS = 200  # the prompt that started the turn, one row
_TRAIL = re.compile(r"[\s:;,—-]+$")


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
    are kept as written: the row is a quote."""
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


def recap_lines(messages: Sequence[Message], prompt: str = "") -> list[str]:
    """A finished turn's recap rows: the question asked, the count, then the answer's opening. A turn
    that only talked has none; a turn whose only tools were the endpoint's own (a server-side
    `web_search`: a `RawBlock`, not a `ToolUseBlock`) has the question and the summary and no count —
    it did work, and the answer is worth its line (2026-12-05)."""
    count = count_line(messages)
    answer = ""
    for m in reversed(messages):
        if m.role is Role.ASSISTANT and not any(isinstance(b, ToolUseBlock) for b in m.content):
            answer = m.text
            break
    asked = [q] if (q := question_line(prompt)) else []
    if count is None:
        worked = any(isinstance(b, RawBlock) for m in messages for b in m.content)
        return [*asked, *summary_lines(answer)] if worked else []  # the endpoint's tools alone: no count
    return [*asked, count, *summary_lines(answer)]


def turn_recaps(messages: Sequence[Message]) -> dict[int, list[str]]:
    """Each turn's recap by the index of its last assistant message — the usage line's key, so the
    renderers draw the two together. A turn is prompt-to-prompt (`is_prompt`, the renderers'
    boundary); a turn that only talked has no entry."""
    out: dict[int, list[str]] = {}
    turn: list[Message] = []
    last_i: int | None = None
    question = ""
    for i, m in enumerate(messages):
        if is_prompt(m):
            if last_i is not None:
                lines = recap_lines(turn, question)
                if lines:
                    out[last_i] = lines
            turn, last_i = [], None
            question = m.text  # the turn's prompt: what the recap says was asked
            continue
        turn.append(m)
        if m.role is Role.ASSISTANT and not any(isinstance(b, ToolUseBlock) for b in m.content):
            last_i = i  # the turn's answer, never a call: a call's message is the recap of nothing yet
    if last_i is not None:
        lines = recap_lines(turn, question)
        if lines:
            out[last_i] = lines
    return out
