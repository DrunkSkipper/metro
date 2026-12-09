"""The Question tool: a fork in the work is a menu, not a guess.

The model calls it where the user's taste decides — which design, which of two fixes, a name — and
the front-end shows the question as a menu (the terminal: a box over the input block, the options
numbered, a digit or the arrows and Enter to answer, other text as the answer itself; Telegram: one
button an option, the last one "Type something"). Its result is the answer, verbatim: the loop never
parses it.

The question is asked by the loop, not by `run`: a call whose tool declares `question(args)` is
answered in a pre-pass before anything else of the step runs (`AgentLoop._run_tools`), one at a time
in model order — two questions are never on screen together, and nothing that depends on an answer
starts before it is given. `run` is what a call gets when no pre-pass asked (the tool run outside
the loop): the default when the call named one, else an error.
"""

from __future__ import annotations

from typing import Any

from metro.tools import ToolContext, ToolOutput, schema
from metro.types import QuestionSpec

INVALID = "invalid question: a question and two or more options (label + description) are needed"


class Question:
    name = "Question"
    is_read_only = True  # it changes nothing but the conversation: no permission decision

    description = (
        "Ask the user one question with a menu of choices, at a fork the user's taste decides — which "
        "design, which of two acceptable ways, a name or a wording you should not pick alone. `context` "
        "is what makes the question answerable: the findings, the trade-offs, the numbers, a few short "
        "paragraphs — shown in the question's own message, above the sentence, so the user reads it before "
        "answering (never a separate message before or after). Use it "
        "when the next step depends on the answer; not to confirm what you were told to do, and not "
        "for a question with one reasonable answer. Once per step, and a step that asks carries "
        "nothing else that depends on the answer. The result is the chosen option's label, or the "
        "text the user typed (it may be none of the options); an error when the user dismissed it."
    )

    input_schema = schema(
        {
            "context": {
                "type": "string",
                "description": "what the user needs to answer: the findings, the trade-offs, the numbers — shown above the question",
            },
            "question": {"type": "string", "description": "the question, one sentence"},
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "description": "a short name for the choice, shown on its button"},
                        "description": {"type": "string", "description": "one line on what it means"},
                    },
                    "required": ["label", "description"],
                    "additionalProperties": False,
                },
                "description": "the choices, two or more",
            },
            "default": {"type": ["string", "null"], "description": "the label of the recommended option"},
        },
        ["question", "options"],
        description="Ask the user a question with a menu of choices.",
    )

    def question(self, args: dict[str, Any]) -> QuestionSpec | None:
        """The capability the loop asks by (`tools.asks_question`): None when the arguments make no
        question, and the call then runs — `run` says why."""
        return QuestionSpec.from_args(args)

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        spec = self.question(args)
        return spec.result("") if spec is not None else ToolOutput(INVALID, True)
