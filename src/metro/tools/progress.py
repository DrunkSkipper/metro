"""The Progress tool: the turn's plan and where it is, on the user's side of the screen.

Until 2026-12-08 a long turn said where it stood only in its own prose (the Working rules' "one line
between calls"), and a reader away from the terminal saw `typing` and nothing else — a 24-minute turn
ended with the user asking for `status`. The model publishes the plan through this tool and the harness
carries it: one dim row in the prompt block under the activity (`▸ 2/5 reading the router`), and, with the
Telegram inbox on, one status line in the chat edited in place (`Repl._telegram_progress`). A `progress`
record each time.

Read-only: it changes nothing but what the user sees. A call replaces the plan when `steps` is given and
moves `done` / `note` otherwise — a note alone is a turn with no plan saying what it does. The model's
text is made plain here, once: no control characters reach a block, a chat or the record.
"""

from __future__ import annotations

import re
from typing import Any

from metro.tools import ToolContext, ToolOutput, schema
from metro.types import Plan

MAX_STEPS = 12
MAX_STEP_CHARS = 80
MAX_NOTE_CHARS = 120
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _plain(text: str, cap: int) -> str:
    return " ".join(_CONTROL.sub("", text).split())[:cap]


class Progress:
    name = "Progress"
    is_read_only = True  # it changes nothing but what the user sees: no permission decision
    shows_progress = True  # a sub-agent is never offered it (`tools.agent`): the plan is the user's turn's

    description = (
        "Show the user the turn's plan and where you are in it. `steps`: the plan, each step a short "
        "line — it replaces the previous plan. `done`: how many steps are finished. `note`: what you are "
        "doing now, one line. Call it when a turn will take more than a handful of steps: once the steps "
        "are known, then whenever the current step changes. A two-call turn needs none of it."
    )

    input_schema = schema(
        {
            "steps": {
                "type": "array",
                "items": {"type": "string"},
                "description": f"the plan, 1 to {MAX_STEPS} short lines; replaces the previous plan",
            },
            "done": {"type": "integer", "description": "how many steps are finished (a new plan starts at 0)"},
            "note": {"type": "string", "description": "what is being done now, one line"},
        },
        [],
        description="Show the turn's plan and where it is.",
    )

    def __init__(self) -> None:
        self.current = Plan()  # the previous one: a call with a `note` alone keeps the plan

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        steps, done, note = args.get("steps"), args.get("done"), args.get("note")
        if steps is not None and (
            not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS or not all(isinstance(s, str) and s.strip() for s in steps)
        ):
            return ToolOutput(f"steps: a list of 1 to {MAX_STEPS} short lines", True)
        if done is not None and (isinstance(done, bool) or not isinstance(done, int) or done < 0):
            return ToolOutput("done: a count from 0 up", True)
        if note is not None and not isinstance(note, str):
            return ToolOutput("note: one line of text", True)
        if steps is None and done is None and note is None:
            return ToolOutput("nothing to show: give steps, done or note", True)
        plan_steps = tuple(_plain(s, MAX_STEP_CHARS) for s in steps) if steps is not None else self.current.steps
        count = (0 if steps is not None else self.current.done) if done is None else done
        plan = Plan(
            plan_steps,
            max(0, min(count, len(plan_steps))),
            _plain(note, MAX_NOTE_CHARS) if note is not None else self.current.note,
        )
        self.current = plan
        return ToolOutput(f"shown: {plan.line()}" if plan.line() else "shown", summary="shown", plan=plan)
