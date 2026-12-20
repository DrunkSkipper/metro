"""The ExitPlanMode tool: plan mode's way out — the plan presented for approval.

Plan mode (`/plan`, `-p plan`, the Telegram `/mode plan`; `permissions.py`: a fifth mode, read-only with a way
out) is the user's to enter: the model reads and thinks and changes nothing until it presents a plan here and the
user takes `Go ahead`. The tool asks as `Question` does (`question(args)`: the loop's pre-pass, the menu on a
terminal and in the chat alike) — the plan is the question's `context`, the field every front-end renders as
markdown, and `Go ahead` / `Revise` the options; an approval ends
plan mode and returns to the mode it was entered from (`AgentLoop._run_tools`, a `ModeChanged` to the frontends),
a revision keeps it. Claude Code's name, so its hook matchers apply (2026-12-08).
"""

from __future__ import annotations

from typing import Any

from metro.tools import ToolContext, ToolOutput, schema
from metro.types import QuestionOption, QuestionSpec

APPROVE = "Go ahead"
INVALID = "invalid plan: the steps, one a line, are needed"
SENTENCE = "Go ahead with this plan?"  # the plan itself is the question's `context`


class ExitPlanMode:
    name = "ExitPlanMode"
    is_read_only = True  # it changes nothing but the mode, and only by the user's word: no permission decision
    exits_plan = True  # the capability the loop reads (`tools.exits_plan`): an approval ends plan mode; a sub-agent is not offered it

    description = (
        "Present your plan — in markdown, the steps one a line: what each changes and how it will be checked — "
        "and ask the user to approve it. In plan mode nothing changes until it is approved: `Go ahead` ends plan mode and "
        "the work starts, `Revise` keeps it. Use it once the plan is whole — not to ask about one step of it, "
        "and not when the user asked for the plan as the answer."
    )

    input_schema = schema(
        {
            "plan": {
                "type": "string",
                "description": "the plan, in markdown: the steps, one a line — what each changes and how it is checked",
            }
        },
        ["plan"],
        description="Present the plan and ask the user to approve it.",
    )

    def question(self, args: dict[str, Any]) -> QuestionSpec | None:
        """The capability the loop asks by (`tools.asks_question`): None when the arguments make no plan, and
        the call then runs — `run` says why. The plan is the `context`: in the sentence it was plain text by
        contract, its markdown on show (the user, 2026-12-20)."""
        plan = args.get("plan")
        if not isinstance(plan, str) or not plan.strip():
            return None
        return QuestionSpec(
            SENTENCE,
            [QuestionOption(APPROVE, "leave plan mode and do it"), QuestionOption("Revise", "stay in plan mode: refine the plan")],
            APPROVE,
            plan.strip(),
        )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        return ToolOutput(INVALID, True)
