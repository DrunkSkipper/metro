"""The Agent tool: a sub-agent — its own loop and transcript under the session's instructions,
with the read-only tools only, for at most `max_turns` steps; its final message is the call's
result. The loop runs it beside its siblings (the tool is read-only itself), at most
`max_agents` at a time: more wait on a semaphore. Nothing of the sub-agent reaches the session
file; what it spent reaches the turn's totals through `ToolOutput.usage` (`loop._run_tools`).

Every sub-agent in flight is a `SubAgent` in the `AgentRegistry` (`Runtime.agents`): the frontends'
control menu lists them, shows a transcript (`loop.messages`), pauses one (its gate: no step
starts until resumed) or cancels it — the call then answers with an error and the parent goes on,
unlike Ctrl-C, which cancels the parent and everything under it.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import time
from collections.abc import Callable
from typing import Any

from metro.agents import AgentDef, listing
from metro.config import DEFAULT_MAX_TURNS
from metro.loop import MAX_TURNS_REACHED, AgentLoop
from metro.prompts import BUDGET_NOTE, SUBAGENT_PROMPT
from metro.provider import ProviderError
from metro.session import NullSession
from metro.tools import ReadOnlyView, ToolContext, ToolOutput, ToolRegistry, exits_plan, schema, session_only, summary_of, truncate
from metro.types import (
    LoopError,
    PermissionRequest,
    QuestionRequest,
    Role,
    TextBlock,
    TurnFinished,
    Usage,
)

MAX_RESULT_CHARS = 30_000
CANCELLED = "[sub-agent cancelled by the user]"  # its call's result: the parent goes on
# the last step's prompt when the step limit is reached (`AgentLoop.wrap_up`): no tools, the answer
WRAP_UP_NOTE = (
    "The step limit is reached: no more tools may run. Write your final answer now from what you have "
    "— the findings with `file_path:line_number` references, then what is left undone; no preamble."
)


def _clamp_max_turns(value: Any, cap: int = DEFAULT_MAX_TURNS) -> int:
    """The model's `max_turns` within `1..cap`: the sub-agent must get at least one step, and no
    prompt talks it past the cap — the user's brake is not the model's to lift."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return cap
    return max(1, min(n, cap))


def _final_text(loop: AgentLoop) -> str:
    """The last assistant message's text — the answer when the turn ended, what there is when it
    was cut short (the message that carried the last calls)."""
    for m in reversed(loop.messages):
        if m.role is Role.ASSISTANT:
            return "".join(b.text for b in m.content if isinstance(b, TextBlock)).strip()
    return ""


def _notes(loop: AgentLoop) -> str:
    """All the text the sub-agent wrote between its calls, in order — the trail `SUBAGENT_PROMPT`
    asks it to leave as it goes. Its last message's text is the answer; when it ends early, the
    rest is what there is to hand back (2026-12-04: two of three audit sub-agents died of a
    provider read timeout 8-10 minutes in, and their calls answered `[ReadTimeout: ]`)."""
    parts = ["".join(b.text for b in m.content if isinstance(b, TextBlock)).strip() for m in loop.messages if m.role is Role.ASSISTANT]
    return "\n\n".join(p for p in parts if p)


def _so_far(head: str, notes: str) -> str:
    """A stopped sub-agent's result: the error line, then what it had written down."""
    return f"{head}\n\nIts findings so far:\n{notes}" if notes else head


class SubAgent:
    """A sub-agent in flight, as a control menu sees it. `state`: `waiting` for a slot, `running`,
    `paused` (its gate is shut: no step starts until `resume`), `cancelled` (stopped from the menu;
    its call answers with an error) or `done`. `loop` is its transcript once it runs; `task` the
    task its turn runs in, so a cancel reaches it and nothing else."""

    def __init__(self, id: int, description: str, prompt: str) -> None:
        self.id = id
        self.description = description
        self.prompt = prompt
        self.state = "waiting"
        self.started = time.monotonic()
        self.gate = asyncio.Event()
        self.gate.set()
        self.loop: AgentLoop | None = None
        self.task: asyncio.Task[Any] | None = None
        self.usage = Usage()
        self.api_turns = 0

    @property
    def active(self) -> bool:
        return self.state in ("waiting", "running", "paused")

    @property
    def steps(self) -> int:
        """API turns taken so far: the assistant messages of its transcript."""
        return sum(1 for m in self.loop.messages if m.role is Role.ASSISTANT) if self.loop else 0


class AgentRegistry:
    """The sub-agents in flight. The Agent tool registers each one; the frontends list and control
    them (`pause`, `resume`, `cancel`) and are told of every change through `on_change`."""

    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        self.records: list[SubAgent] = []
        self.on_change = on_change
        self._next = 0

    def add(self, description: str, prompt: str) -> SubAgent:
        self._next += 1
        rec = SubAgent(self._next, description, prompt)
        self.records.append(rec)
        self.changed()
        return rec

    @property
    def active(self) -> list[SubAgent]:
        return [r for r in self.records if r.active]

    def get(self, id: int) -> SubAgent | None:
        return next((r for r in self.records if r.id == id), None)

    def pause(self, id: int) -> bool:
        rec = self.get(id)
        if rec is None or rec.state != "running":
            return False
        rec.state = "paused"
        rec.gate.clear()
        self.changed()
        return True

    def resume(self, id: int) -> bool:
        rec = self.get(id)
        if rec is None or rec.state != "paused":
            return False
        rec.state = "running"
        rec.gate.set()
        self.changed()
        return True

    def cancel(self, id: int) -> bool:
        """Stop it: a running one's task is cancelled (the call then answers with an error); one
        still waiting for a slot is only marked — the tool returns at once when it gets the slot."""
        rec = self.get(id)
        if rec is None or not rec.active:
            return False
        rec.state = "cancelled"
        if rec.task is not None:
            rec.task.cancel()
        self.changed()
        return True

    def changed(self) -> None:
        if self.on_change is not None:
            self.on_change()


class Agent:
    name = "Agent"
    is_read_only = True  # it only reads — its tools are the read-only ones — so it runs beside its
    # siblings, and the permission class lets it through like a read

    def __init__(
        self,
        max_agents: int = 4,
        registry: AgentRegistry | None = None,
        max_turns_cap: int = DEFAULT_MAX_TURNS,
        defs: dict[str, AgentDef] | None = None,
    ) -> None:
        if max_agents < 1:  # "no sub-agents" is `max_agents = 0`, and then the tool is not built
            raise ValueError(f"max_agents must be at least 1, got {max_agents}")
        self.max_agents = max_agents
        self.max_turns_cap = max(1, max_turns_cap)  # `Config.max_agent_turns`: the model's `max_turns` ceiling
        self.defs = dict(defs or {})  # the named agents (`metro.agents`): their prompt, model and budget per call
        self._registry = registry  # where the control menu finds the sub-agents; None = none kept
        self.description = (
            "Run a sub-agent on one question: a fresh conversation with the read-only tools "
            "(Read, List_dir, Glob, Grep, Skill, `Git`'s read operations — no shell) under the same instructions, for "
            "at most `max_turns` steps; its final message is this call's result. Use it for a "
            "finite answer that would flood this conversation — every place a rule lives, a flow "
            "traced end to end. It sees only its brief: put in the facts it may rely on, where to "
            "look, and the shape of the answer. Its findings are leads: re-read the evidence before "
            "you act. Ended early (the step limit, a provider failure), it hands back what it had "
            f"written so far. Several in one response run in parallel: {max_agents} at a time, more wait."
            + (" " + listing(self.defs) if self.defs else "")  # the named agents, when the user or the project defines any
        )
        self.input_schema = schema(
            {
                "description": {
                    "type": "string",
                    "description": "a few words on what it is for (shown in the UI)",
                },
                "prompt": {
                    "type": "string",
                    "description": (
                        "the one question, self-contained: the facts it may rely on, where to look "
                        "(paths, `rg` patterns), the shape of the answer — the sub-agent sees only "
                        "this and the instructions"
                    ),
                },
                "max_turns": {
                    "type": "integer",
                    "description": (
                        f"steps before it must answer (default {self.max_turns_cap}, at most {self.max_turns_cap}); "
                        "an inventory of call sites fits in 15-25, a traced flow in 25-40"
                    ),
                },
                **(
                    {
                        "agent": {
                            "type": "string",
                            "description": "a defined agent's name: its prompt comes before this brief; its model and step budget apply",
                            "enum": sorted(self.defs),
                        }
                    }
                    if self.defs
                    else {}
                ),
            },
            ["description", "prompt"],
        )
        self._sem = asyncio.Semaphore(max_agents)
        self._parent: AgentLoop | None = None

    def attach(self, loop: AgentLoop) -> None:
        """The loop that spawns the sub-agents: provider, model, prompt, prices and permission
        policy come from it (`app.build_runtime`, once the loop exists — the loop needs the
        tool, the tool needs the loop)."""
        self._parent = loop

    async def _drive(
        self, loop: AgentLoop, prompt: str, rec: SubAgent | None
    ) -> tuple[str | None, type[BaseException] | None, Usage, bool, int]:
        """The sub-loop's turn in a task of its own (the record's `task`), so a cancel from the menu
        reaches this sub-agent and nothing else; what it spends is kept on the record as it ends.
        A failure comes back as its message and the exception it rose from."""
        error: str | None = None
        kind: type[BaseException] | None = None
        usage, cancelled, api_turns = Usage(), False, 0
        async for ev in loop.run_turn(prompt):
            if isinstance(ev, PermissionRequest):
                ev.future.set_result(False)  # a sub-agent cannot ask: what is not allowed is denied
            elif isinstance(ev, QuestionRequest):
                ev.future.set_result("")  # …nor be answered: the default, else an error
            elif isinstance(ev, LoopError):
                error, kind = ev.message, ev.kind
            elif isinstance(ev, TurnFinished):
                usage, cancelled, api_turns = ev.usage, ev.cancelled, ev.api_turns
                if rec is not None:
                    rec.usage, rec.api_turns = usage, api_turns
        return error, kind, usage, cancelled, api_turns

    def _record(
        self,
        parent: AgentLoop,
        args: dict[str, Any],
        definition: AgentDef | None,
        loop: AgentLoop,
        usage: Usage,
        api_turns: int,
        cancelled: bool,
        error: str | None,
    ) -> None:
        """The `subagent` record in the parent's session (2026-12-12, G6): what the sub-agent read and concluded
        stays in the audit log — its messages as the parent's own are recorded, its spend, its end. Additive:
        a replay ignores a record it does not read."""
        with contextlib.suppress(Exception):  # a record never costs a call its result
            parent.session.append(
                "subagent",
                agent=definition.name if definition is not None else None,
                description=str(args.get("description", "")),
                prompt=str(args.get("prompt", "")),
                model=loop.model,
                messages=[m.to_dict() for m in loop.messages],
                usage=usage.to_dict(),
                api_turns=api_turns,
                cancelled=cancelled,
                error=error,
                steps=sum(1 for m in loop.messages if m.role is Role.ASSISTANT),
            )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        parent = self._parent
        if parent is None:  # pragma: no cover - build_runtime attaches before any turn
            return ToolOutput("Agent tool is not attached to a loop", True)
        prompt = str(args["prompt"])
        definition = self.defs.get(str(args.get("agent") or "")) if args.get("agent") else None
        if args.get("agent") and definition is None:
            known = ", ".join(f"`{n}`" for n in sorted(self.defs)) or "none are defined"
            return ToolOutput(f"no agent named {args['agent']!r} — defined: {known}", True, summary=f"unknown agent {args['agent']}")
        if definition is not None and definition.prompt:
            prompt = definition.prompt + "\n\n---\n\n" + prompt  # how to look, then what for
        max_turns = _clamp_max_turns(
            definition.max_turns if definition is not None and definition.max_turns else args.get("max_turns"), self.max_turns_cap
        )
        model = (parent.fast_model if definition.model == "fast" else parent.model) if definition is not None else parent.model
        rec = self._registry.add(str(args.get("description", "")), prompt) if self._registry is not None else None
        try:
            async with self._sem:  # max_agents at a time; the rest wait here, in launch order
                if rec is not None and rec.state == "cancelled":  # stopped while it waited
                    return ToolOutput(CANCELLED, True, summary=summary_of(CANCELLED))
                if parent.hooks is not None:  # SubagentStart is the parent's moment, as its stop is
                    outcome = await parent.hooks.run(
                        "SubagentStart",
                        {"tool_name": self.name, "tool_input": args, "agent_id": str(rec.id) if rec else "", "agent_type": "Explore"},
                        tool_name=self.name,
                    )
                    start_blocked = outcome.blocked and outcome.decision != "ask"  # a hook may veto the spawn
                    start_note = outcome.reason or outcome.message
                else:
                    start_blocked, start_note = False, ""
                policy = copy.copy(parent.permissions)  # the rules, without the classifier: a
                if policy is not None:  # sub-agent cannot ask, so nothing goes to `auto` either —
                    policy.auto = None  # and its spend would be lost with this loop
                loop = AgentLoop(
                    provider=parent.provider,
                    model=model,
                    fast_model=parent.fast_model,
                    degenerate_guard=parent.degenerate_guard,
                    system=parent.system + SUBAGENT_PROMPT,
                    session=NullSession(),
                    # read-only, and never a sub-agent of its own. A mixed tool (Git: `status` reads,
                    # `push` does not) comes as a view that runs its read-only operations and refuses the rest —
                    # `is_read_only` alone would either hand a sub-agent `git push` or take `git status` away
                    tools=ToolRegistry(
                        ReadOnlyView(t) if callable(getattr(t, "is_read_only_call", None)) and not t.is_read_only else t
                        for t in parent.tools
                        if (t.is_read_only or callable(getattr(t, "is_read_only_call", None)))
                        and t.name != self.name
                        and not callable(getattr(t, "question", None))  # a sub-agent cannot ask the user
                        and not getattr(t, "shows_progress", False)  # …nor publish the turn's plan: it is not this turn
                        and not exits_plan(t)  # …nor end plan mode: that is the user's turn's
                        and not session_only(t)  # …nor the session's own tools: `Task` stops the parent's tasks
                    ),
                    permissions=policy,
                    context=dataclasses.replace(ctx, read_files={}, read_texts={}),  # its reads are not the parent's:
                    # the read-before-write guard must not pass on a file the parent never saw
                    max_turns=max_turns,
                    max_tokens=parent.max_tokens,
                    prices=parent.prices,
                    redact=parent.redact,  # a sub-agent's results are the parent's transcript's: the same named secrets
                    on_activity=None,  # the toolbar is the parent's
                    resume_gate=rec.gate if rec is not None else None,
                    keep_thinking_turns=parent.keep_thinking_turns,  # the same wire view, a second turn ever
                    keep_results_turns=parent.keep_results_turns,
                    max_tool_calls=parent.max_tool_calls,
                )
                if start_blocked:  # a SubagentStart hook's veto: no loop, the record closed as a cancel's is
                    if rec is not None:
                        rec.state = "done"
                        self._registry.changed()
                    return ToolOutput(f"Blocked by a SubagentStart hook: {start_note or 'denied'}", True, summary="blocked by a hook")
                if rec is not None:
                    rec.loop, rec.state = loop, "running"
                    self._registry.changed()
                task = asyncio.create_task(self._drive(loop, BUDGET_NOTE.format(max_turns=max_turns) + prompt, rec))
                if rec is not None:
                    rec.task = task
                    if rec.state == "cancelled":  # stopped between the word and the task
                        task.cancel()
                try:
                    error, kind, usage, cancelled, api_turns = await task
                except asyncio.CancelledError:
                    if rec is None or rec.state != "cancelled":
                        raise  # the parent's own cancellation (Ctrl-C), not this sub-agent's
                    error, kind, usage, api_turns = None, None, rec.usage, rec.api_turns
                    cancelled = True
                finally:
                    if not task.done():
                        task.cancel()
                    answer = _final_text(loop)
                    self._record(parent, args, definition, loop, usage, api_turns, cancelled, error)
            if rec is not None:
                rec.task = None
                if rec.state != "cancelled":
                    rec.state = "done"
                self._registry.changed()
        except BaseException:
            if rec is not None and rec.active:  # Ctrl-C on the parent: no record lingers as live
                rec.state = "done"
                self._registry.changed()
            raise
        steps = sum(1 for m in loop.messages if m.role is Role.ASSISTANT)  # before any wrap-up
        notes = _notes(loop)
        wrapped = False
        wrap_failed = ""
        if error is not None and error.startswith(MAX_TURNS_REACHED) and not cancelled:
            # at the cap the last message carried the tool calls, so its text is narration, not an
            # answer: one step without tools writes the findings down (an error result here made the
            # parent ask again and the work was done twice — 4 of 18 sub-agents, 2026-11-28..12-03)
            try:
                wrap = await loop.wrap_up(WRAP_UP_NOTE)
            except ProviderError as e:  # the retries could not get through: the old result, and why
                wrap_failed = f"; its last step failed: {e}"
            else:
                if wrap.text.strip():
                    wrapped = True
                    usage = usage + (wrap.usage or Usage())
                    api_turns += 1
                    if rec is not None:
                        rec.usage, rec.api_turns = usage, api_turns
                    answer = wrap.text.strip()
        if rec is not None and rec.state == "cancelled":  # stopped from the menu while it wrapped up
            return ToolOutput(_so_far(CANCELLED, notes), is_error=True, summary=summary_of(CANCELLED), usage=usage, api_turns=api_turns)
        if not cancelled and parent.hooks is not None:  # SubagentStop is the parent's moment
            outcome = await parent.hooks.run(
                "SubagentStop",
                {"tool_name": self.name, "tool_input": args, "stop_hook_active": False},
                tool_name=self.name,
            )
            if outcome.blocked and answer:  # Claude Code sends the sub-agent on; the parent is told
                answer += f"\n\n[SubagentStop hook] {outcome.reason or outcome.message}"
        if cancelled:
            # the sub-loop absorbs its cancellation into TurnFinished(cancelled); a tool must not
            # return normally from one — a direct `await` of it would carry the parent on past
            # Ctrl-C — unless the menu stopped this sub-agent: then the parent is told, and goes on
            if rec is None or rec.state != "cancelled":
                raise asyncio.CancelledError
            return ToolOutput(
                _so_far(CANCELLED, notes),
                is_error=True,
                summary=summary_of(CANCELLED),
                usage=usage,
                api_turns=api_turns,
            )
        if error is not None:
            partial = wrapped  # what it found came back: a result, not an error the parent re-asks from
            if error.startswith(MAX_TURNS_REACHED):
                # at the cap there is no "higher max_turns" to ask for: the cap is `max_agent_turns`
                at_cap = f" (it ran at the cap, {max_turns}: `max_agent_turns` in the config lifts it)"
                hint = at_cap if max_turns >= self.max_turns_cap else " or a higher max_turns"
                note = f"stopped after {max_turns} steps without finishing; ask again with a narrower prompt{hint}{wrap_failed}"
            else:
                # ended early. A provider failure is the endpoint's, and what the sub-agent wrote
                # as it went is its findings so far (2026-12-04: two of three audit sub-agents
                # died of a read timeout 8-10 minutes in, and their calls answered `[ReadTimeout: ]`).
                # Any other error is a fault: said as one, the notes still on it.
                partial = bool(notes) and kind is not None and issubclass(kind, ProviderError)
                note = f"ended early after {steps} steps: {error}"
                if partial:
                    note += " — the text above is what it had found so far"
            found = answer if wrapped else notes
            body = (found + "\n\n" if found else "") + f"[{note}]"
            body, truncated = truncate(body, MAX_RESULT_CHARS)
            # with findings on it the result is what it found, not an error
            return ToolOutput(
                body,
                is_error=not partial,
                markdown=partial,  # findings on it: prose for the reader
                truncated=truncated,
                summary=summary_of(body),
                usage=usage,
                api_turns=api_turns,
            )
        if not answer:
            body = "(the sub-agent produced no answer)"
            return ToolOutput(body, is_error=True, summary=body, usage=usage, api_turns=api_turns)
        content, truncated = truncate(answer, MAX_RESULT_CHARS)
        return ToolOutput(
            content,
            markdown=True,  # the sub-agent's report: prose for the reader, drawn as the model's own text
            truncated=truncated,
            summary=summary_of(answer),
            usage=usage,
            api_turns=api_turns,
        )
