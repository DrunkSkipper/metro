"""What the API is shown of an old transcript. `loop.messages` and the session record keep everything;
the wire drops what the model no longer needs — the thinking of earlier turns, the body of a big tool
result from an older turn (its first lines stay, with a note of what was left out and how to get it
back). `AgentLoop.wire` builds it per request from the message list alone: nothing to keep in step
across a resume, a compaction or a checkpoint.

Why (the transcripts of 2026-11-28..12-03: 44 sessions, 1.1B carried tokens): every step resends the
transcript, and two thirds of what was carried was earlier turns' history — roughly half of it old
thinking (resent thinking is billed as input: a thinking-dominated step's context growth equalled its
output) and old tool results, which the model fetched again anyway when it needed them. The pruned
set changes only where a prompt starts — a user message carrying no tool results — so the cached
prefix holds between prompts; a new prompt pays one uncached prefill of what precedes it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from metro.types import Block, Message, Role, ThinkingBlock, ToolResultBlock

PRUNE_MIN_CHARS = 500  # below this a result costs less to keep than to describe
PRUNE_HEAD_LINES = 3
PRUNE_HEAD_CHARS = 200
DEFAULT_KEEP_THINKING_TURNS = 1  # the current turn's thinking stays: the API wants it with its tool_use
DEFAULT_KEEP_RESULTS_TURNS = 2  # the current and the previous turn's results stay whole

OMITTED = "… [{n} chars from an earlier turn omitted; call the tool again if you need them]"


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


def _stub(content: str) -> str:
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
    return f"{kept}\n{OMITTED.format(n=len(content) - len(kept))}" if kept else OMITTED.format(n=len(content))


def wire_messages(
    messages: Sequence[Message],
    *,
    keep_thinking_turns: int = DEFAULT_KEEP_THINKING_TURNS,
    keep_results_turns: int = DEFAULT_KEEP_RESULTS_TURNS,
) -> list[Message]:
    """The transcript as this request sends it: the last `keep_thinking_turns` turns keep their thinking
    blocks, the last `keep_results_turns` turns their tool results in full; 0 keeps everything of
    that kind (off). Only content changes — ids, roles, pairing and order are the transcript's, and
    the list given is not touched."""
    if keep_thinking_turns <= 0 and keep_results_turns <= 0:
        return list(messages)
    turns = turn_numbers(messages)
    current = turns[-1] if turns else 0
    first_kept_thinking = current - keep_thinking_turns + 1
    first_kept_results = current - keep_results_turns + 1
    out: list[Message] = []
    for m, t in zip(messages, turns, strict=True):
        blocks: list[Block] = []
        changed = False
        for b in m.content:
            if isinstance(b, ThinkingBlock) and keep_thinking_turns > 0 and t < first_kept_thinking:
                changed = True
                continue
            if isinstance(b, ToolResultBlock) and keep_results_turns > 0 and t < first_kept_results and len(b.content) > PRUNE_MIN_CHARS:
                b = replace(b, content=_stub(b.content), summary="", diff="", truncated=False)
                changed = True
            blocks.append(b)
        # a message left with nothing (thinking and no text or call) goes as it was: an empty
        # content is not a shape the API takes
        out.append(replace(m, content=blocks) if changed and blocks else m)
    return out
