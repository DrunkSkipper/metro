"""`--output-format json`: metro's third front-end — a turn as JSON lines on stdout, in Claude Code's
`stream-json` shapes; with `--input-format json` the driver's lines come back on stdin.

One JSON object a line, UTF-8, each flushed:
- `{"type": "system", "subtype": "init", …}` once, then metro's moments as `system` lines: a retry, a
  compaction, the plan's progress, each ask (`permission_request`, then `permission` once decided;
  `question_request`, then `question` once answered), a notice, a hook's word;
- `{"type": "assistant", "message": {…}}` after each step — the step's message whole, in the session
  record's shape (`Message.to_dict`: a picture is named, never its bytes — and `{"type": "user",
  "message": {…}}` once the tools have run: the results, and a prompt injected meanwhile;
- `{"type": "result", …}` at a turn's end: `subtype` `success`, `error` or `cancelled`; `result` the
  answer, else the error; `usage`, `num_turns`, `total_cost_usd`, `duration_ms`.
Text arrives whole a step, never as deltas — what the record holds too.

The loop is not touched: the front-end reads its events and `loop.messages`, and resolves the asks as a
pipe's Printer does — without `--input-format json` an ask is denied and a question takes its default, both
reported; with it, stdin's lines are the answers and a `user` line starts the next turn on the same session,
until EOF (an ask still waiting there, or arriving after it, is denied: nobody will answer; an answer may come
ahead of its ask — the next one's). A driver gone — a broken pipe — ends the run as a cancel does.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TextIO

from metro import __version__
from metro.types import (
    CompactionFinished,
    CompactionStarted,
    HookNotice,
    ImageBlock,
    LoopError,
    NoticeDelivered,
    PermissionDecided,
    PermissionRequest,
    ProgressUpdate,
    QuestionRequest,
    RetryScheduled,
    Role,
    SpendNotice,
    TurnFacts,
    TurnFinished,
    TurnStep,
    UIEvent,
)

if TYPE_CHECKING:
    from metro.app import Runtime


class _Gone(Exception):
    """The driver closed its end: the run ends, as a cancel does."""


class JsonFrontend:
    """The JSON front-end over a built runtime — `cli.run_oneshot` chooses it by `--output-format json`."""

    def __init__(self, rt: Runtime, *, input_json: bool = False, stdin: TextIO | None = None, out: TextIO | None = None) -> None:
        self.rt = rt
        self.input_json = input_json
        self.stdin = stdin if stdin is not None else sys.stdin
        self.out = out if out is not None else sys.stdout
        self.written = 0  # how many of `loop.messages` are out already: the list only grows, but a compaction shrinks it
        self.asked: dict[str, asyncio.Future[bool]] = {}  # a permission ask waiting for the driver's word
        self.questions: dict[str, asyncio.Future[str | None]] = {}
        self.early: dict[str, list[Any]] = {"permission": [], "question": []}  # an answer ahead of its ask: the next one's
        self.eof = asyncio.Event()  # stdin ended: an ask now has nobody to answer it
        self.turns: asyncio.Queue[tuple[str, tuple[ImageBlock, ...]] | None] = asyncio.Queue()  # None: stdin ended
        self.facts = TurnFacts()
        self.started = 0.0

    def line(self, obj: dict[str, Any]) -> None:
        obj.setdefault("session_id", self.rt.session.id)
        try:
            self.out.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            self.out.flush()
        except (BrokenPipeError, ValueError):  # the driver is gone, or the stream with it
            raise _Gone from None

    def drain(self) -> None:
        """The messages not out yet — by place, for the list only grows; shrunk by a compaction, the
        summary that is its first message now."""
        ms = self.rt.loop.messages
        if len(ms) < self.written:
            self.written = len(ms) - 1
        for n in range(self.written, len(ms)):
            m = ms[n]
            kind = "assistant" if m.role is Role.ASSISTANT else "user"
            self.line({"type": kind, "message": m.to_dict(), "turn": self.rt.loop.turn, "step": m.api_turn})
        self.written = len(ms)

    async def handle(self, ev: UIEvent) -> None:
        if isinstance(ev, TurnStep):
            self.drain()
        elif isinstance(ev, RetryScheduled):
            self.line({"type": "system", "subtype": "retry", "attempt": ev.attempt, "delay_s": ev.delay_s, "reason": ev.reason})
        elif isinstance(ev, SpendNotice):  # `[spend] warn_tokens`, off by default (H31): a system row, the next crossing with it
            self.line({"type": "system", "subtype": "spend", "tokens": ev.tokens, "steps": ev.steps, "next_at": ev.next_at})
        elif isinstance(ev, CompactionStarted):
            self.line({"type": "system", "subtype": "compaction", "phase": "start"})
        elif isinstance(ev, CompactionFinished):
            self.line(
                {
                    "type": "system",
                    "subtype": "compaction",
                    "phase": "done",
                    "before": ev.before,
                    "after": ev.after,
                    "summarized": ev.summarized,
                }
            )
        elif isinstance(ev, ProgressUpdate):
            self.line({"type": "system", "subtype": "progress", "steps": list(ev.plan.steps), "done": ev.plan.done, "note": ev.plan.note})
        elif isinstance(ev, PermissionRequest):
            self.line(
                {
                    "type": "system",
                    "subtype": "permission_request",
                    "call_id": ev.call.id,
                    "tool": ev.call.name,
                    "preview": ev.preview,
                    "reason": ev.reason,
                    "always": ev.always,
                }
            )
            if self.early["permission"]:
                ev.future.set_result(self.early["permission"].pop(0))  # answered ahead of its ask — stdin may have ended since
            elif not self.input_json or self.eof.is_set():
                ev.future.set_result(False)  # as on a pipe: nobody could be asked — or nobody is left to
            else:
                self.asked[ev.call.id] = ev.future
        elif isinstance(ev, PermissionDecided):
            self.line(
                {
                    "type": "system",
                    "subtype": "permission",
                    "call_id": ev.call_id,
                    "allowed": ev.allowed,
                    "source": ev.source,
                    "reason": ev.reason,
                }
            )
            self.asked.pop(ev.call_id, None)
        elif isinstance(ev, QuestionRequest):
            spec = ev.spec
            self.line(
                {
                    "type": "system",
                    "subtype": "question_request",
                    "call_id": ev.call.id,
                    "question": spec.question,
                    "context": spec.context,
                    "options": [{"label": o.label, "description": o.description} for o in spec.options],
                    "default": spec.default,
                }
            )
            ev.future.add_done_callback(lambda fut, call_id=ev.call.id: self._answered(call_id, fut))
            if self.early["question"]:
                ev.future.set_result(self.early["question"].pop(0))  # answered ahead of its ask
            elif not self.input_json or self.eof.is_set():
                ev.future.set_result("")  # the pipe's answer: the named default, else not answered
            else:
                self.questions[ev.call.id] = ev.future
        elif isinstance(ev, (NoticeDelivered, HookNotice)):
            self.line({"type": "system", "subtype": "notice", "text": ev.text})
        elif isinstance(ev, LoopError):
            self.drain()
        elif isinstance(ev, TurnFinished):
            self.drain()
            self.finish(ev)

    def _answered(self, call_id: str, fut: asyncio.Future[str | None]) -> None:
        """The question's line once its future holds the driver's word (or EOF's)."""
        if fut.cancelled():
            return
        self.questions.pop(call_id, None)
        self.line({"type": "system", "subtype": "question", "call_id": call_id, "answer": fut.result()})

    def finish(self, ev: TurnFinished) -> None:
        failure = self.facts.failure
        self.line(
            {
                "type": "result",
                "subtype": "cancelled" if ev.cancelled else "error" if self.facts.errored else "success",
                "is_error": failure is not None,
                "result": self.facts.error or self.answer(),
                "num_turns": ev.api_turns,
                "usage": ev.usage.to_dict(),
                "total_cost_usd": ev.cost_usd,
                "duration_ms": round((time.monotonic() - self.started) * 1000),
                "context_used": ev.context_used,
            }
        )

    def answer(self) -> str:
        """The turn's answer: the last assistant message that says something."""
        return next((m.text for m in reversed(self.rt.loop.messages) if m.role is Role.ASSISTANT and m.text.strip()), "")

    def _decide(self, kind: str, call_id: Any, value: Any) -> None:
        """A driver's answer: to the ask it names, else to the one of its kind still waiting (the loop asks one
        at a time), else to the next one — a driver may answer before the request's line is read."""
        waiting = self.asked if kind == "permission" else self.questions
        call_id = call_id if isinstance(call_id, str) and call_id else None
        fut = waiting.get(call_id) if call_id else next((f for f in waiting.values() if not f.done()), None)
        if fut is None and call_id is None:
            self.early[kind].append(value)
            return
        if fut is None or fut.done():
            self.line({"type": "system", "subtype": "input_error", "error": f"no ask waiting for {call_id!r}"})
            return
        fut.set_result(value)

    async def _read(self) -> None:
        """The driver's lines: an ask's answer, or the next turn. A thread a read — a pipe's `readline`
        blocks — and at EOF every ask still waiting is denied (nobody will answer)."""
        while True:
            try:
                raw = await asyncio.to_thread(self.stdin.readline)
            except (OSError, ValueError):
                raw = ""
            if not raw:
                break
            try:
                obj = json.loads(raw)
            except ValueError:
                obj = None
            kind = obj.get("type") if isinstance(obj, dict) else None
            if kind == "user":
                pictures = tuple(
                    ImageBlock(str(p.get("media_type") or ""), str(p.get("data") or ""), "", 0)
                    for p in obj.get("images") or []
                    if isinstance(p, dict)
                )
                await self.turns.put((str(obj.get("text") or ""), pictures))
            elif kind == "permission":
                self._decide("permission", obj.get("call_id"), bool(obj.get("allow")))
            elif kind == "question":
                self._decide("question", obj.get("call_id"), obj.get("answer"))
            else:
                self.line({"type": "system", "subtype": "input_error", "error": f"not a line metro reads: {raw[:120]!r}"})
        self.eof.set()
        for fut in self.asked.values():
            if not fut.done():
                fut.set_result(False)
        for fut in self.questions.values():
            if not fut.done():
                fut.set_result("")
        await self.turns.put(None)

    async def turn(self, text: str, images: Sequence[ImageBlock] = ()) -> int:
        self.facts = TurnFacts()
        self.started = time.monotonic()
        async for ev in self.rt.loop.run_turn(text, images=images):
            self.facts.see(ev)
            await self.handle(ev)
        return self.facts.exit_code

    async def run(self, first: tuple[str, Sequence[ImageBlock]] | None) -> int:
        """The turn — or, from stdin, the turns until EOF. The exit code: a failed one sticks."""
        try:
            return await self._run(first)
        except _Gone:  # the driver closed its end before a line could be written
            return 0

    async def _run(self, first: tuple[str, Sequence[ImageBlock]] | None) -> int:
        self.line(
            {
                "type": "system",
                "subtype": "init",
                "cwd": str(self.rt.cwd),
                "model": self.rt.loop.model,
                "permission_mode": self.rt.cfg.permission_mode,
                "version": __version__,
            }
        )
        reader = asyncio.create_task(self._read()) if self.input_json else None
        code = 0
        try:
            pending = [first] if first is not None else []
            while True:
                if not pending:
                    if reader is None:
                        break
                    item = await self.turns.get()
                    if item is None:
                        break
                    pending.append(item)
                text, images = pending.pop(0)
                code = await self.turn(text, images) or code
        except _Gone:
            return code
        finally:
            if reader is not None:
                reader.cancel()
        return code
