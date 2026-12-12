"""What one request is made of: the system prompt's parts, the instructions by file, the tools by owner, the
conversation — sized in characters and estimated tokens, against the context window. `/context`'s table
(2026-12-11; B1 of `notes/reviews/harness-gaps-2026-12-10.md`), and the start's note when the prompt is
over a budget. Read-only: nothing here asks the provider.

The token count is an estimate, chars ÷ `CHARS_PER_TOKEN` (3.8: calibrated on a `/btw`'s 27.5k tokens for
105k chars, the README's number; ±10 %). The model's own count is `loop.context_used`, the last response's
usage — the toolbar's %. This module says *where* it goes."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CHARS_PER_TOKEN = 3.8  # the estimate's divisor: English prose and code, measured on a `/btw` (±10 %)
PROMPT_BUDGET = 50_000  # tokens: past it the start says so (the sweep's G1 acceptance: "under 50k")


@dataclass(slots=True)
class Piece:
    name: str
    chars: int
    note: str = ""  # where it came from, a file's path


@dataclass(slots=True)
class ContextReport:
    prompt: list[Piece]  # the system prompt's parts, in order
    instructions: list[Piece]  # the instructions by file
    tools: list[Piece]  # the tools by owner (metro's own, an MCP server's)
    deferred: int
    conversation: Piece  # the transcript as the wire sends it now
    limit: int  # the context window, tokens
    used: int  # the model's own count of the last request (its usage), 0 before the first

    @property
    def prompt_tokens(self) -> int:
        return est_tokens(sum(p.chars for p in self.prompt))

    @property
    def tools_tokens(self) -> int:
        return est_tokens(sum(p.chars for p in self.tools))

    @property
    def first_request_tokens(self) -> int:
        """What the first request of a fresh session carries before its first word: prompt + tools."""
        return self.prompt_tokens + self.tools_tokens


def est_tokens(chars: int) -> int:
    return round(chars / CHARS_PER_TOKEN)


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def build_report(
    parts: list[tuple[str, str]],
    docs: list[tuple[Path, str, str]],
    tool_groups: dict[str, int],
    *,
    deferred: int,
    conversation_chars: int,
    limit: int,
    used: int,
) -> ContextReport:
    return ContextReport(
        prompt=[Piece(name, len(text)) for name, text in parts],
        instructions=[Piece(kind, len(text), str(path)) for path, kind, text in docs],
        tools=[Piece(name, chars) for name, chars in sorted(tool_groups.items(), key=lambda kv: -kv[1])],
        deferred=deferred,
        conversation=Piece("conversation", conversation_chars),
        limit=limit,
        used=used,
    )


def tool_groups(specs: list, weight_of: Callable[[object], int]) -> dict[str, int]:
    """The tools' weight by owner: metro's own (`mcp__<server>__…` is a server's, the rest metro's)."""
    groups: dict[str, int] = {}
    for spec in specs:
        name = spec[0] if isinstance(spec, tuple) else spec.name
        owner = name.split("__")[1] if name.startswith("mcp__") and name.count("__") >= 2 else "metro"
        groups[owner] = groups.get(owner, 0) + weight_of(spec)
    return groups


def spec_chars(spec: object) -> int:
    """One tool as the wire sends it: its name, its description and its input schema (`ToolRegistry.weight`'s
    count for one)."""
    return len(spec.name) + len(spec.description) + len(json.dumps(spec.input_schema, separators=(",", ":")))


def conversation_chars(messages: list) -> int:
    """The transcript as the wire sends it, counted: each text block, each tool call's input and each tool
    result's content (`types.block_to_dict`'s shape, as characters) — an estimate's input, as the rest."""
    from metro.types import block_to_dict

    return sum(len(json.dumps(block_to_dict(b), ensure_ascii=False, default=str)) for m in messages for b in m.content)


def format_report(r: ContextReport, *, turn: int | None = None) -> list[str]:
    """The rows `/context` prints: the prompt's parts with a bar, the instructions by file, the tools by
    owner, the conversation against the window. A part over a third of the prompt is marked."""
    lines = ["context · what one request is made of (tokens estimated: chars ÷ 3.8)"]
    total = sum(p.chars for p in r.prompt) or 1
    lines.append(f"system prompt · {_k(r.prompt_tokens)} tokens")
    for p in r.prompt:
        share = p.chars / total
        bar = "█" * round(share * 24)
        mark = "  ← a third of the prompt" if share >= 1 / 3 else ""
        lines.append(f"  {bar:<24} {_k(est_tokens(p.chars)):>6}  {p.name}{mark}")
    if r.instructions:
        lines.append("instructions by file:")
        for p in sorted(r.instructions, key=lambda p: -p.chars):
            lines.append(f"  {_k(est_tokens(p.chars)):>6}  {p.note}  ({p.name})")
    lines.append(f"tools · {_k(r.tools_tokens)} tokens" + (f" · {r.deferred} deferred (no schema until used)" if r.deferred else ""))
    for p in r.tools:
        lines.append(f"  {_k(est_tokens(p.chars)):>6}  {p.name}")
    lines.append(
        f"first request of a fresh session · {_k(r.first_request_tokens)} tokens"
        + ("  ← over the 50k budget" if r.first_request_tokens > PROMPT_BUDGET else "")
    )
    pct = r.used / r.limit * 100 if r.limit else 0.0
    lines.append(
        f"conversation · {_k(est_tokens(r.conversation.chars))} tokens as sent now · "
        f"model's count {pct:.0f}% of {_k(r.limit)} ({_k(r.used)})" + (f" · turn {turn}" if turn is not None else "")
    )
    return lines


def start_note(r: ContextReport) -> str | None:
    """A word at the session's start when a fresh request is over the budget: the largest part named, so the
    fix is in sight. None under it."""
    if r.first_request_tokens <= PROMPT_BUDGET:
        return None
    worst = max(r.prompt + r.tools, key=lambda p: p.chars)
    budget = PROMPT_BUDGET // 1000
    return (
        f"context: a fresh request is {_k(r.first_request_tokens)} tokens — over the {budget}k budget; "
        f"the largest part is {worst.name} ({_k(est_tokens(worst.chars))})"
    )
