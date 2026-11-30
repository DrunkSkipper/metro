"""The Agent tool: a sub-agent — its own loop and transcript under the session's instructions,
with the read-only tools only, for at most `max_turns` steps; its final message is the call's
result. The loop runs it beside its siblings (the tool is read-only itself), at most
`max_agents` at a time: more wait on a semaphore. Nothing of the sub-agent reaches the session
file; what it spent reaches the turn's totals through `ToolOutput.usage` (`loop._run_tools`).
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
from typing import Any

from metro.loop import MAX_TURNS_REACHED, AgentLoop
from metro.prompts import SUBAGENT_PROMPT
from metro.session import NullSession
from metro.tools import ToolContext, ToolOutput, ToolRegistry, schema, summary_of, truncate
from metro.types import (
    LoopError,
    PermissionRequest,
    Role,
    TextBlock,
    TurnFinished,
    Usage,
)

DEFAULT_MAX_TURNS = 25  # steps a sub-agent may take before it must answer; the parent's brake
MAX_RESULT_CHARS = 30_000


def _clamp_max_turns(value: Any) -> int:
    """The model's `max_turns` within `1..DEFAULT_MAX_TURNS`: the sub-agent must get at least one
    step, and no prompt talks it past the default — the parent's brake is not the model's to
    lift."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_TURNS
    return max(1, min(n, DEFAULT_MAX_TURNS))


def _final_text(loop: AgentLoop) -> str:
    """The last assistant message's text — the answer when the turn ended, what there is when it
    was cut short (the message that carried the last calls)."""
    for m in reversed(loop.messages):
        if m.role is Role.ASSISTANT:
            return "".join(b.text for b in m.content if isinstance(b, TextBlock)).strip()
    return ""


class Agent:
    name = "Agent"
    is_read_only = True  # it only reads — its tools are the read-only ones — so it runs beside its
    # siblings, and the permission class lets it through like a read

    def __init__(self, max_agents: int = 4) -> None:
        if max_agents < 1:  # "no sub-agents" is `max_agents = 0`, and then the tool is not built
            raise ValueError(f"max_agents must be at least 1, got {max_agents}")
        self.max_agents = max_agents
        self.description = (
            "Run a sub-agent on a task of its own: a fresh conversation with the read-only tools "
            "(read_file, list_dir, glob, grep, Skill) under the same instructions, for at most "
            "`max_turns` steps, whose final message is this call's result. Use it for research "
            "that would flood this conversation — a survey of the code, a question answered from "
            "many files. Launch several in one response to run them in parallel: "
            f"{max_agents} at a time, more wait."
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
                        "the task, self-contained: the sub-agent sees only this and the "
                        "instructions"
                    ),
                },
                "max_turns": {
                    "type": "integer",
                    "description": (
                        f"steps it may take before it must answer (default {DEFAULT_MAX_TURNS}, "
                        f"at most {DEFAULT_MAX_TURNS})"
                    ),
                },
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

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        parent = self._parent
        if parent is None:  # pragma: no cover - build_runtime attaches before any turn
            return ToolOutput("Agent tool is not attached to a loop", True)
        prompt = str(args["prompt"])
        max_turns = _clamp_max_turns(args.get("max_turns"))
        async with self._sem:  # max_agents at a time; the rest wait here, in launch order
            policy = copy.copy(parent.permissions)  # the rules, without the classifier: a
            if policy is not None:  # sub-agent cannot ask, so nothing goes to `auto` either —
                policy.auto = None  # and its spend would be lost with this loop
            loop = AgentLoop(
                provider=parent.provider,
                model=parent.model,
                fast_model=parent.fast_model,
                system=parent.system + SUBAGENT_PROMPT,
                session=NullSession(),
                tools=ToolRegistry(
                    t for t in parent.tools if t.is_read_only and t.name != self.name
                ),  # read-only, and never a sub-agent of its own
                permissions=policy,
                context=dataclasses.replace(ctx, read_files={}),  # its reads are not the parent's:
                # the read-before-write guard must not pass on a file the parent never saw
                max_turns=max_turns,
                max_tokens=parent.max_tokens,
                prices=parent.prices,
                on_activity=None,  # the toolbar is the parent's
            )
            error: str | None = None
            cancelled = False
            usage, api_turns = Usage(), 0
            async for ev in loop.run_turn(prompt):
                if isinstance(ev, PermissionRequest):
                    # a sub-agent cannot ask: what is not allowed is denied
                    ev.future.set_result(False)
                elif isinstance(ev, LoopError):
                    error = ev.message
                elif isinstance(ev, TurnFinished):
                    usage, cancelled, api_turns = ev.usage, ev.cancelled, ev.api_turns
            answer = _final_text(loop)
        if cancelled:
            # the sub-loop absorbs its cancellation into TurnFinished(cancelled); a tool must not
            # return normally from one — a direct `await` of it would carry the parent on past
            # Ctrl-C
            raise asyncio.CancelledError
        if error is not None:
            note = (
                f"stopped after {max_turns} steps without finishing; ask again with a higher "
                "max_turns or a narrower prompt"
                if error.startswith(MAX_TURNS_REACHED)
                else error
            )
            body = (answer + "\n\n" if answer else "") + f"[{note}]"
            return ToolOutput(
                body, is_error=True, summary=summary_of(body), usage=usage, api_turns=api_turns
            )
        if not answer:
            body = "(the sub-agent produced no answer)"
            return ToolOutput(body, is_error=True, summary=body, usage=usage, api_turns=api_turns)
        content, truncated = truncate(answer, MAX_RESULT_CHARS)
        return ToolOutput(
            content,
            truncated=truncated,
            summary=summary_of(answer),
            usage=usage,
            api_turns=api_turns,
        )
