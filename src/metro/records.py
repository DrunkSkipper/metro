"""The recorded sessions as data — for readings, probes and `metro stats`.

Read-only and pure (no terminal, no network): `sessions` says which transcripts there are, `turns` reads one
into its user turns — the prompt and where it came from, what it was asked to be (`turn_kind`), its steps and
each call with its outcome, the usage, how it ended. Until 2026-12-08 every scan re-implemented the join of a
result to its call and the grouping of records into turns: `notes/turn-stats.py` did it once, each throwaway
again.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from metro.prompts import prompt_check
from metro.session import read_records, sessions_dir
from metro.text import split_hook_note

PROMPT_CHARS = 200  # a turn's prompt as kept: its first line is what a reading names it by
RESULT_CHARS = 500  # a result's text as the model saw it: enough to tell a refusal by its words
_MARK = "[from telegram]"  # `prompts.TELEGRAM_MARK`


def epoch(ts: object, zone: float = 0.0) -> float:
    """A record's `ts`: a float in the early ones, an ISO string since — and the two are different clocks.
    The float is `time.time()` (UTC); the ISO string is `datetime.now()`, the writer's *local* time with no
    offset in it (both since the first commit). Read as written, a transcript is self-consistent only on a
    machine in the writer's zone: anywhere else every ISO stamp is off by that zone, and so is every span that
    subtracts one form from the other (`turns()`'s model seconds did, silently, in the sandbox and in CI).
    `zone` is the fix: the writer's, measured per transcript by `writer_zone()` — the ISO string is read as UTC
    and the zone taken off, exact on any machine. 0.0 (the default) reads it as UTC: the old behaviour off the
    writer's machine, right only there."""
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return dt.datetime.fromisoformat(str(ts)).replace(tzinfo=dt.UTC).timestamp() - zone if ts else 0.0
    except ValueError:
        return 0.0


def writer_zone(records: Sequence[dict[str, Any]]) -> float:
    """The zone the transcript's ISO stamps were written in, from the file itself: the median over adjacent
    record pairs of (ISO read as UTC, less the float beside it) — one direction whichever comes first — to the
    quarter hour: +10 800 for Moscow. A pair's own few seconds of elapsed time are the noise the median drops.
    0.0 when the transcript holds no such pair (nothing to measure: the zone is unknowable, not zero)."""
    from itertools import pairwise
    from statistics import median

    def iso(ts: str) -> float:
        return dt.datetime.fromisoformat(ts).replace(tzinfo=dt.UTC).timestamp()

    offs = []
    for a, b in pairwise(records):
        ta, tb = a.get("ts"), b.get("ts")
        try:
            if isinstance(ta, (int, float)) and isinstance(tb, str) and tb:
                offs.append(iso(tb) - float(ta))
            elif isinstance(ta, str) and ta and isinstance(tb, (int, float)):
                offs.append(iso(ta) - float(tb))
        except ValueError:
            continue
    if not offs:
        return 0.0
    return round(median(offs) / 900) * 900


@dataclass(slots=True)
class Call:
    tool: str  # the name as the model wrote it (the renames are `stats.norm`'s to smooth)
    input: dict[str, Any]
    is_error: bool = False
    duration_ms: int = 0
    result: str = ""  # the first `RESULT_CHARS` of the result's text
    chars: int = 0  # the result's length as the model saw it
    is_check: bool = False  # the project's check, as the tool said it (`check` record); in sessions before 2026-12-08 never
    at: float = 0.0  # seconds after its turn's start (`--timeline`, N7): where the call sits on the line


@dataclass(slots=True)
class Step:
    """One API response: its calls, and what it wrote in each channel (chars)."""

    calls: list[Call] = field(default_factory=list)
    thinking: int = 0
    text: int = 0
    seconds: float = 0.0  # the model's: from the step's start to its message (`--timeline`, N7)


@dataclass(slots=True)
class Span:
    """A turn's time in three buckets (`timeline`, N7): the model's seconds, the tools' as the *union* of their
    spans (four reads in parallel are four minutes, not sixteen), and the rest — an ask held, a question, a
    wait. `asleep`: the calls longer than `SLEEP_SUSPECT_S` — a machine's sleep is inside a `duration_ms`."""

    model: float = 0.0
    tools: float = 0.0
    wait: float = 0.0
    asleep: list[str] = field(default_factory=list)


SLEEP_SUSPECT_S = 600.0  # no shell call of metro's runs ten minutes awake; the machine slept under one that did
SLEEP_UNDER = frozenset({"Bash", "bash", "Task"})  # …and only under these: a sub-agent's review or a question
# held for the user is that long awake — the mark would cry wolf on every long review (the 12-18 session did)


def timeline(turn: Turn) -> Span:
    """Where a turn's seconds went, from what the record already holds."""
    spans = sorted((c.at, c.at + c.duration_ms / 1000) for s in turn.steps for c in s.calls if c.duration_ms)
    tools, end = 0.0, float("-inf")
    for a, b in spans:
        tools += max(0.0, b - max(a, end))  # the union: an overlap adds its tail only
        end = max(end, b)
    return Span(
        model=turn.model,
        tools=tools,
        wait=max(0.0, turn.seconds - turn.model - tools),
        asleep=[c.tool for s in turn.steps for c in s.calls if c.tool in SLEEP_UNDER and c.duration_ms >= SLEEP_SUSPECT_S * 1000],
    )


@dataclass(slots=True)
class Turn:
    """A user turn: what was asked, what it did, what it spent, how it ended. `stop` is "" for one that never did."""

    number: int
    prompt: str = ""
    origin: str = ""  # terminal | telegram — from the prompt's mark, or a `turn_kind` record's word
    kind: str = ""  # what it was asked to be (`turn_kind`): change, fix, review, investigate, docs, release, chat
    size: str = ""  # …and how big it sounded
    steps: list[Step] = field(default_factory=list)
    started: float = 0.0  # epoch seconds
    seconds: float = 0.0
    model: float = 0.0  # of a turn's seconds, the model's (`--timeline`, N7): the rest is tools, asks and waits
    stop: str = ""
    cancelled: bool = False
    error: str = ""  # a `turn_error`'s message: why a turn ended early
    tokens_in: int = 0  # uncached input
    tokens_cached: int = 0
    tokens_out: int = 0

    @property
    def calls(self) -> list[Call]:
        return [c for s in self.steps for c in s.calls]


def sessions(since: str = "", root: Path | None = None) -> list[Path]:
    """The transcripts under metro's home (`root` to look elsewhere), oldest first — from `since` on: a session's
    id starts with its date, so `YYYYMMDD` reads the sessions of that day and after."""
    return sorted(p for p in sessions_dir(root).glob("*.jsonl") if p.stem >= since)


def turns(records: Sequence[dict[str, Any]], zone: float = 0.0) -> list[Turn]:
    """A transcript's records (`session.read_records`) as its user turns, in order — one that never ended included,
    with what it had. `zone`: the writer's (`writer_zone`), without which a span over an ISO stamp is off by it
    off the writer's machine — `read_turns` measures it; a caller with records in hand passes its own."""
    out: list[Turn] = []
    cur: Turn | None = None
    calls: dict[str, Call] = {}
    for r in records:
        kind = r.get("type")
        if kind == "turn_start":
            if cur is not None:
                out.append(cur)
            cur, calls = Turn(number=int(r.get("turn") or len(out) + 1), started=epoch(r.get("ts"), zone)), {}
            mark = cur.started  # the clock the model's next seconds are measured from: the turn's start, then each step's end
        elif cur is None:
            continue
        elif kind == "message":
            if r.get("role") == "user":
                mark = max(mark, epoch(r.get("ts"), zone))  # the batch's results are in: the next step starts after the last of them
                if not cur.prompt:
                    text = " ".join(str(b.get("text", "")) for b in r.get("content", []) if b.get("type") == "text").strip()
                    cur.origin = "telegram" if text.startswith(_MARK) else "terminal"
                    cur.prompt = split_hook_note(text.removeprefix(_MARK).strip())[0].strip()[
                        :PROMPT_CHARS
                    ]  # the typed words: a note under them is the harness's
                for b in r.get("content", []):
                    if b.get("type") == "tool_result" and (c := calls.get(str(b.get("tool_use_id")))) is not None:
                        content = b.get("content")
                        c.result = (
                            content
                            if isinstance(content, str)
                            else " ".join(x.get("text", "") for x in (content or []) if isinstance(x, dict))
                        )[:RESULT_CHARS]
                        c.chars = len(c.result)
                        # a refused call — denied, unknown, invalid arguments — gets its error block and no `tool_result`
                        # record (`loop.py` records the calls that ran): the block is where the reading sees it
                        c.is_error = c.is_error or bool(b.get("is_error"))
            elif r.get("role") == "assistant":
                step = Step(seconds=max(0.0, epoch(r.get("ts"), zone) - mark))
                mark = epoch(r.get("ts"), zone)
                cur.model += step.seconds
                for b in r.get("content", []):
                    t = b.get("type")
                    if t == "tool_use":
                        c = Call(str(b.get("name") or "?"), dict(b.get("input") or {}), at=mark - cur.started)
                        calls[str(b.get("id"))] = c
                        step.calls.append(c)
                    elif t == "thinking":
                        step.thinking += len(str(b.get("thinking", "")))
                    elif t == "text":
                        step.text += len(str(b.get("text", "")))
                cur.steps.append(step)
                u = r.get("usage") or {}
                cur.tokens_in += int(u.get("input_tokens") or 0)
                cur.tokens_cached += int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                cur.tokens_out += int(u.get("output_tokens") or 0)
        elif kind == "tool_result":
            if (c := calls.get(str(r.get("tool_use_id")))) is not None:
                c.is_error, c.duration_ms = bool(r.get("is_error")), int(r.get("duration_ms") or 0)
        elif kind == "check":
            if (c := calls.get(str(r.get("tool_use_id")))) is not None:
                c.is_check = True
        elif kind == "turn_kind":
            cur.kind, cur.size, cur.origin = str(r.get("kind") or ""), str(r.get("size") or ""), str(r.get("origin") or cur.origin)
        elif kind == "turn_end":
            cur.seconds = max(0.0, epoch(r.get("ts"), zone) - cur.started)
            cur.stop, cur.cancelled = str(r.get("stop_reason") or ""), bool(r.get("cancelled"))
        elif kind == "turn_error":
            cur.error = str(r.get("message") or "")
    if cur is not None:
        out.append(cur)
    return out


def declared_check(records: Sequence[dict[str, Any]]) -> str | None:
    """The check the session's prompt names — its environment block's `Check:` line (`prompts.prompt_check`): the
    last `prompt` record's, else the header's. None where the project declared none. The prompt is the witness:
    the header has no key for it, and a `prompt` record exists only since 2026-12-09 (50 of the 51 real sessions
    of that month's 18th carried it there alone). `stats` says a turn's last edit went unchecked only where there
    is one."""
    for r in reversed(records):
        if r.get("type") == "prompt":
            return prompt_check(str(r.get("system_prompt") or ""))
    head = next((r for r in records if r.get("type") == "session_start"), {})
    return prompt_check(str(head.get("system_prompt") or ""))


def read_turns(path: Path) -> list[Turn]:
    """`turns(read_records(path))`, on the transcript's own zone."""
    records = read_records(path)
    return turns(records, writer_zone(records))
