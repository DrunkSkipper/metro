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


def epoch(ts: object) -> float:
    """A record's `ts`: a float in the early ones, an ISO string since."""
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return dt.datetime.fromisoformat(str(ts)).timestamp() if ts else 0.0
    except ValueError:
        return 0.0


@dataclass(slots=True)
class Call:
    tool: str  # the name as the model wrote it (the renames are `stats.norm`'s to smooth)
    input: dict[str, Any]
    is_error: bool = False
    duration_ms: int = 0
    result: str = ""  # the first `RESULT_CHARS` of the result's text
    chars: int = 0  # the result's length as the model saw it
    is_check: bool = False  # the project's check, as the tool said it (`check` record); in sessions before 2026-12-08 never


@dataclass(slots=True)
class Step:
    """One API response: its calls, and what it wrote in each channel (chars)."""

    calls: list[Call] = field(default_factory=list)
    thinking: int = 0
    text: int = 0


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


def turns(records: Sequence[dict[str, Any]]) -> list[Turn]:
    """A transcript's records (`session.read_records`) as its user turns, in order — one that never ended included,
    with what it had."""
    out: list[Turn] = []
    cur: Turn | None = None
    calls: dict[str, Call] = {}
    for r in records:
        kind = r.get("type")
        if kind == "turn_start":
            if cur is not None:
                out.append(cur)
            cur, calls = Turn(number=int(r.get("turn") or len(out) + 1), started=epoch(r.get("ts"))), {}
        elif cur is None:
            continue
        elif kind == "message":
            if r.get("role") == "user":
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
                step = Step()
                for b in r.get("content", []):
                    t = b.get("type")
                    if t == "tool_use":
                        c = Call(str(b.get("name") or "?"), dict(b.get("input") or {}))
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
            cur.seconds = max(0.0, epoch(r.get("ts")) - cur.started)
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
    """`turns(read_records(path))`."""
    return turns(read_records(path))
