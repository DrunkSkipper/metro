"""Context compaction: metering, trigger, boundary-safe split, fast-model summary, record.

Client-side on purpose (works on any provider). The split is the start of the k-th-from-last *real*
user message, so an assistant(tool_use) -> user(tool_result) pair is never cut. The summary becomes
the first user message; the full history stays in the transcript (`metro sessions <id> --dump`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field

from metro.prompts import SUMMARY_PROMPT
from metro.provider import retry_call
from metro.prune import _collapse_cut_steps
from metro.types import (
    CompactionFinished,
    CompactionProgress,
    CompactionStarted,
    Message,
    Role,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UIEvent,
    Usage,
    block_to_dict,
    is_summary,
    summary_message,
    user_message,
)

RESULT_CHARS = 500
PROGRESS_EVERY_S = 0.25  # how often the summary's chars are reported: like the prompt block's ticker
# The summary's length grows as a power of the input's: measured on the real compactions (a scan of
# the `compaction` records in ~/.metro/sessions, 2026-12-03: 2.5k → 1.3k, 310k → 4.8k, 1.17M → 7.0k
# chars). A fixed
# ratio was off by 80x — 53% on a tiny transcript, 0.6% on the big one.
SUMMARY_REF = (310_537, 4770)
SUMMARY_EXPONENT = 0.29


def expected_summary_chars(input_chars: int, max_tokens: int) -> int:
    """What the summary is expected to run to, in chars — the denominator of the compaction's
    `% complete`. An estimate, as the step's output tokens are; bounded above by the summary's own
    `max_tokens` (4 chars a token), which it cannot run past."""
    ref_in, ref_out = SUMMARY_REF
    return int(min(max(ref_out * (max(input_chars, 1) / ref_in) ** SUMMARY_EXPONENT, 800), max_tokens * 4))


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
    """Chars ÷ 4 over the messages' blocks, a cut step as the wire sends it (`_collapse_cut_steps`): its
    partial input never rides, and a degenerate one is huge — 2026-12-11, 64k output tokens of whitespace
    in one `Update`, and `/compact` read "compacted 441.4k → 8.3M tokens"."""
    total = 0
    for m in _collapse_cut_steps(messages):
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
        turn_end_floor: int = 0,
        keep_turns: int = 2,
        fast_model: str | None = None,
        summary_max_tokens: int = 4096,
    ) -> None:
        self.limit = limit
        self.compact_at = compact_at
        self.turn_end_floor = turn_end_floor
        self.keep_turns = max(1, keep_turns)  # 0 would split at the very first turn (a no-op trap)
        self.fast_model = fast_model
        self.summary_max_tokens = summary_max_tokens
        self.last: Compaction | None = None

    def threshold(self) -> int:
        return int(self.limit * self.compact_at)

    def should_compact(self, loop) -> bool:
        return loop.context_used >= self.threshold() and self.split_index(loop.messages) is not None

    def should_compact_turn_end(self, loop) -> bool:
        """At a turn's end, against the soft ceiling (`turn_end_floor`, a token count; 0 = off): lower than the
        cliff, so the next prompt starts on a summarised context instead of the turn after it compacting
        mid-flight. Measured 2026-12-12: of 82 turn-ends, 74 % were over 200k and 61 % over 250k, and 4
        compactions fired in 8 sessions — the turns ran *at* the cliff, never compacting there. The split
        keeps the last `keep_turns` whole, so a turn that ended on a fresh summary is never split again."""
        return self.turn_end_floor > 0 and loop.context_used >= self.turn_end_floor and self.split_index(loop.messages) is not None

    def split_index(self, messages: Sequence[Message]) -> int | None:
        """Start of the k-th-from-last real user turn; None when there is too little to compact."""
        # an earlier summary is not a turn of its own, so repeated /compact does not re-summarize it
        real = [i for i, m in enumerate(messages) if m.role is Role.USER and not m.tool_results() and not is_summary(m)]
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
        text = render_transcript(dropped)
        if focus:
            text += f"\n\n[focus instructions from the user]\n{focus}"
        expected = expected_summary_chars(len(text), self.summary_max_tokens)
        chars = 0  # the summary's chars so far: the provider's callback counts, the poll below reports

        def on_text(delta: str) -> None:
            nonlocal chars
            chars += len(delta)

        task = asyncio.ensure_future(self._summarize(loop, text, on_text))
        try:
            while (await asyncio.wait({task}, timeout=PROGRESS_EVERY_S))[1]:  # still running
                yield CompactionProgress(chars, expected)
            summary_text, usage = task.result()
        finally:
            if not task.done():  # a Ctrl-C reached this generator: the request goes with it
                task.cancel()
        summary = summary_message(summary_text)
        loop.messages[:] = [summary, *kept]
        loop.turn_first = max(1, loop.turn_first - split + 1)  # the running turn's start moved with its messages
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
        record = dataclasses.asdict(result)
        record["usage"] = usage.to_dict()
        loop.session.append("compaction", **record)
        yield CompactionFinished(before, after, len(dropped))  # what was cut: the front-ends' filed rows move by it

    async def _summarize(self, loop, text: str, on_text: Callable[[str], None]) -> tuple[str, Usage]:
        model = self.fast_model or loop.fast_model
        msg = await retry_call(
            lambda: loop.provider.complete(
                model=model,
                system=SUMMARY_PROMPT,
                messages=[user_message(text)],
                max_tokens=self.summary_max_tokens,
                on_text=on_text,
            )
        )
        return msg.text, msg.usage or Usage()
