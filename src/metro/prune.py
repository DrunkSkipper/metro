"""What the API is shown of an old transcript. `loop.messages` and the session record keep everything;
the wire drops what the model no longer needs — the thinking of earlier turns (of a turn's earlier steps
too under `thinking_last_step`), the body of a big tool
result from an older turn (its first lines stay, with a note of what was left out and how to get it
back), and from a turn before the previous one the body of a big call input (a `Write`'s content, an
`Update`'s strings: the largest part of a long session's context by 2026-12-12 — 28 % of what was
re-sent). `AgentLoop.wire` builds it per request from the message list alone: nothing to keep in step
across a resume, a compaction or a checkpoint.

Why (the transcripts of 2026-11-28..12-03: 44 sessions, 1.1B carried tokens): every step resends the
transcript, and two thirds of what was carried was earlier turns' history — roughly half of it old
thinking (resent thinking is billed as input: a thinking-dominated step's context growth equalled its
output) and old tool results, which the model fetched again anyway when it needed them. The pruned
set changes only where a prompt starts — a user message carrying no tool results — so the cached
prefix holds between prompts; a new prompt pays one uncached prefill of what precedes it.

A step cut at `max_tokens` — by the endpoint, or by the guard on a call's input that ran away into whitespace
(`AgentLoop._guard_input`) — is one stand-in pair on the wire, whatever the keeps (`_collapse_cut_steps`).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from metro.types import Block, Message, Role, StopReason, ThinkingBlock, ToolResultBlock, ToolUseBlock

PRUNE_MIN_CHARS = 500  # below this a result costs less to keep than to describe
PRUNE_HEAD_LINES = 3
PRUNE_HEAD_CHARS = 200
DEFAULT_KEEP_THINKING_TURNS = 1  # the current turn's thinking stays: the API wants the last step's with its tool_use
DEFAULT_KEEP_RESULTS_TURNS = 2  # the current and the previous turn's results stay whole
DEFAULT_KEEP_INPUT_TURNS = 2  # …and their call inputs; a big one before them keeps its head
INPUT_MIN_CHARS = 2_000  # below this an input costs less to keep than to describe

OMITTED = "… [{n} chars from an earlier turn omitted; call the tool again if you need them]"
INPUT_OMITTED = "… [{n} chars of an earlier turn's call omitted]"
CUT_NOTE = "[{n} tool call{s} cut at max_tokens — none ran; re-issue with smaller args]"
RUNAWAY_NOTE = "[{n} tool call{s} cut — its input ran away into whitespace; none ran; re-issue the call]"


def _collapse_cut_steps(messages: Sequence[Message]) -> list[Message]:
    """A step the endpoint cut at `max_tokens` — or the guard did, on a call's input that ran away
    (`AgentLoop._guard_input`, 2026-12-11: 32.5M chars of whitespace kept under `_raw`, seen by the estimate
    alone) — its calls answered as cut: on the wire one stand-in pair stands
    for the lot — the first call's id and name, an empty input, one result saying how many were cut. The
    partial inputs are never worth reading back, and a degenerate response is not worth carrying
    (2026-12-05: 4,648 calls in one response, and their errors ~128k tokens on each of the session's next 815
    steps). The transcript keeps every call. Found by the ids, not the error text: a pair the cancel or a
    repair closed is a cut step too. The list given is not touched."""
    out = list(messages)
    for i, m in enumerate(messages):
        # `degenerate` with calls is never the endpoint's: the guard's cut of a runaway input
        cut = m.stop_reason in (StopReason.MAX_TOKENS, StopReason.DEGENERATE)
        calls = m.tool_uses() if m.role is Role.ASSISTANT and cut else []
        if not calls or i + 1 >= len(out):
            continue
        after = out[i + 1]
        results = after.tool_results()
        if len(results) != len(calls) or {r.tool_use_id for r in results} != {c.id for c in calls}:
            continue
        blocks: list[Block] = []
        for b in m.content:
            if b is calls[0]:
                blocks.append(replace(b, input={}))
            elif not isinstance(b, ToolUseBlock):
                blocks.append(b)
        out[i] = replace(m, content=blocks)
        template = RUNAWAY_NOTE if m.stop_reason is StopReason.DEGENERATE else CUT_NOTE
        note = ToolResultBlock(calls[0].id, template.format(n=len(calls), s="" if len(calls) == 1 else "s"), True)
        out[i + 1] = replace(after, content=[note, *[b for b in after.content if not isinstance(b, ToolResultBlock)]])
    return out


def turn_numbers(messages: Sequence[Message]) -> list[int]:
    """The turn each message belongs to, counting from 0 at the first prompt: a user message without
    tool results starts one (a prompt, the compaction summary, a Stop hook's continuation); a results
    message — an injected prompt included — stays in the turn it answers. -1 before the first. A
    deliberately wider boundary than `types.is_prompt` (which leaves out the summary and empty
    prompts): what matters here is only that a view never changes between two results messages."""
    turns: list[int] = []
    current = -1
    for m in messages:
        if m.role is Role.USER and not m.tool_results():
            current += 1
        turns.append(current)
    return turns


def _stub(content: str, images: int = 0) -> str:
    head: list[str] = []
    size = 0
    for line in content.split("\n", PRUNE_HEAD_LINES)[:PRUNE_HEAD_LINES]:  # a big result is not split whole, per request
        if size >= PRUNE_HEAD_CHARS:
            break
        if size + len(line) > PRUNE_HEAD_CHARS:
            line = line[: PRUNE_HEAD_CHARS - size].rstrip() + "…"
        head.append(line)
        size += len(line) + 1
    kept = "\n".join(head)
    note = OMITTED.format(n=len(content) - len(kept) if kept else len(content))
    if images:  # a picture omitted is said beside the chars
        note = note.replace(" chars from", f" chars and {images} image{'s' if images != 1 else ''} from")
    return f"{kept}\n{note}" if kept else note


def _head(value: Any) -> Any:
    """A call's input with every string over PRUNE_HEAD_CHARS cut to its head and a note — through the lists
    and dicts it nests (`Update`'s `edits`)."""
    if isinstance(value, str):
        if len(value) <= PRUNE_HEAD_CHARS:
            return value
        return value[:PRUNE_HEAD_CHARS] + INPUT_OMITTED.format(n=len(value) - PRUNE_HEAD_CHARS)
    if isinstance(value, list):
        return [_head(v) for v in value]
    if isinstance(value, dict):
        return {k: _head(v) for k, v in value.items()}
    return value


def wire_messages(
    messages: Sequence[Message],
    *,
    keep_thinking_turns: int = DEFAULT_KEEP_THINKING_TURNS,
    keep_results_turns: int = DEFAULT_KEEP_RESULTS_TURNS,
    keep_input_turns: int = DEFAULT_KEEP_INPUT_TURNS,
    thinking_last_step: bool = False,
) -> list[Message]:
    """The transcript as this request sends it: the last `keep_thinking_turns` turns keep their thinking
    blocks (`thinking_last_step`: the last assistant message's alone), the last `keep_results_turns` turns
    their tool results in full, the last `keep_input_turns` turns their call inputs; 0 keeps everything of
    that kind (off). Only content changes — ids, roles, pairing and order are the transcript's, and the
    list given is not touched. A cut step is collapsed first, keeps off included: a partial input is not
    what the keeps are about."""
    messages = _collapse_cut_steps(messages)
    if keep_thinking_turns <= 0 and keep_results_turns <= 0 and keep_input_turns <= 0:
        return messages
    turns = turn_numbers(messages)
    current = turns[-1] if turns else 0
    first_kept_thinking = current - keep_thinking_turns + 1
    first_kept_results = current - keep_results_turns + 1
    first_kept_inputs = current - keep_input_turns + 1
    # `thinking_last_step`: a kept turn sends the last assistant message's thinking alone — the API asks for no more
    # (doctor, 2026-12-12). Off by default, the user's choice: a block removed from a message already sent breaks the
    # cache prefix there, and every step then re-sends one message and its result uncached — a loss at Z.ai's prices.
    last_assistant = max((i for i, m in enumerate(messages) if m.role is Role.ASSISTANT), default=-1)
    out: list[Message] = []
    for i, (m, t) in enumerate(zip(messages, turns, strict=True)):
        blocks: list[Block] = []
        changed = False
        for b in m.content:
            if (
                isinstance(b, ThinkingBlock)
                and keep_thinking_turns > 0
                and (t < first_kept_thinking or (i != last_assistant and thinking_last_step))
            ):
                changed = True
                continue
            if (
                isinstance(b, ToolResultBlock)
                and keep_results_turns > 0
                and t < first_kept_results
                and (len(b.content) > PRUNE_MIN_CHARS or b.images)
            ):
                # its pictures too: they were paid for once, in the turn that read them (2026-12-08)
                b = replace(b, content=_stub(b.content, images=len(b.images)), summary="", diff="", truncated=False, images=())
                changed = True
            if (
                isinstance(b, ToolUseBlock)
                and keep_input_turns > 0
                and t < first_kept_inputs
                and len(json.dumps(b.input, ensure_ascii=False)) > INPUT_MIN_CHARS
            ):
                # the body of an old call (a `Write`'s content, an `Update`'s strings): its head stays — the
                # file on disk is its state, the whole input the transcript's
                b = replace(b, input=_head(b.input))
                changed = True
            blocks.append(b)
        # a message left with nothing (thinking and no text or call) goes as it was: an empty
        # content is not a shape the API takes
        out.append(replace(m, content=blocks) if changed and blocks else m)
    return out
