"""Context compaction: metering, trigger, boundary-safe split, fast-model summary, record.

Client-side on purpose (works on any provider). The split is the start of the k-th-from-last *real*
user message, so an assistant(tool_use) -> user(tool_result) pair is never cut. The summary becomes
the first user message; the full history stays in the transcript (`metro sessions <id> --dump`).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field

from metro.prompts import SUMMARY_PROMPT
from metro.provider import retry_call
from metro.types import (
    CompactionFinished,
    CompactionStarted,
    Message,
    Role,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UIEvent,
    Usage,
    block_to_dict,
    new_id,
    user_message,
)

RESULT_CHARS = 500


def render_transcript(messages: Sequence[Message]) -> str:
    """Compact text form of the dropped range for the summarizer."""
    lines: list[str] = []
    for m in messages:
        for b in m.content:
            if isinstance(b, TextBlock) and b.text.strip():
                lines.append(f"[{m.role.value}] {b.text.strip()}")
            elif isinstance(b, ToolUseBlock):
                args = json.dumps(b.input, ensure_ascii=False)
                lines.append(f"[assistant] → {b.name}({args[:300]})")
            elif isinstance(b, ToolResultBlock):
                text = " ".join(b.content.split())
                if len(text) > RESULT_CHARS:
                    text = text[:RESULT_CHARS] + "…"
                lines.append(f"[tool{' error' if b.is_error else ''}] {text}")
    return "\n".join(lines)


def estimate_tokens(messages: Sequence[Message]) -> int:
    total = 0
    for m in messages:
        for b in m.content:
            total += len(json.dumps(block_to_dict(b), ensure_ascii=False, default=str)) // 4
    return total


@dataclass
class Compaction:
    summary: str
    summary_id: str
    summarized_ids: list[str]
    kept_ids: list[str]
    before: int
    after: int
    usage: Usage = field(default_factory=Usage)


class Compactor:
    def __init__(
        self,
        *,
        limit: int,
        compact_at: float = 0.8,
        keep_turns: int = 2,
        fast_model: str | None = None,
        summary_max_tokens: int = 4096,
    ) -> None:
        self.limit = limit
        self.compact_at = compact_at
        self.keep_turns = max(1, keep_turns)  # 0 would split at the very first turn (a no-op trap)
        self.fast_model = fast_model
        self.summary_max_tokens = summary_max_tokens
        self.last: Compaction | None = None

    def threshold(self) -> int:
        return int(self.limit * self.compact_at)

    def should_compact(self, loop) -> bool:
        return loop.context_used >= self.threshold() and self.split_index(loop.messages) is not None

    def split_index(self, messages: Sequence[Message]) -> int | None:
        """Start of the k-th-from-last real user turn; None when there is too little to compact."""
        # an earlier summary is not a turn of its own, so repeated /compact does not re-summarize it
        real = [
            i
            for i, m in enumerate(messages)
            if m.role is Role.USER and not m.tool_results() and not m.text.startswith("<summary>")
        ]
        if len(real) <= self.keep_turns:
            return None
        return real[-self.keep_turns]

    async def compact(self, loop, *, focus: str = "") -> AsyncIterator[UIEvent]:
        split = self.split_index(loop.messages)
        if split is None:
            return
        yield CompactionStarted()
        before = loop.context_used
        dropped, kept = list(loop.messages[:split]), list(loop.messages[split:])
        summary_text, usage = await self._summarize(loop, dropped, focus)
        summary = user_message(f"<summary>\n{summary_text.strip()}\n</summary>")
        summary.id = new_id()
        loop.messages[:] = [summary, *kept]
        after = estimate_tokens(loop.messages)
        loop.context_used = after
        result = Compaction(
            summary=summary_text,
            summary_id=summary.id,
            summarized_ids=[m.id for m in dropped],
            kept_ids=[m.id for m in kept],
            before=before,
            after=after,
            usage=usage,
        )
        self.last = result
        loop.session.append(
            "compaction",
            **{
                "summary": result.summary,
                "summary_id": result.summary_id,
                "summarized_ids": result.summarized_ids,
                "kept_ids": result.kept_ids,
                "before": before,
                "after": after,
                "usage": usage.to_dict(),
            },
        )
        yield CompactionFinished(before, after)

    async def _summarize(self, loop, dropped: Sequence[Message], focus: str) -> tuple[str, Usage]:
        model = self.fast_model or loop.fast_model
        text = render_transcript(dropped)
        if focus:
            text += f"\n\n[focus instructions from the user]\n{focus}"
        msg = await retry_call(
            lambda: loop.provider.complete(
                model=model,
                system=SUMMARY_PROMPT,
                messages=[user_message(text)],
                max_tokens=self.summary_max_tokens,
            )
        )
        return msg.text, msg.usage or Usage()


def summary_from_record(rec: dict) -> Message:
    m = user_message(f"<summary>\n{rec.get('summary', '')}\n</summary>")
    m.id = str(rec.get("summary_id") or m.id)
    return m
