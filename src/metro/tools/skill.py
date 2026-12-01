"""The Skill tool: loads a SKILL.md's instructions into the conversation.

Same contract as Claude Code: the tool result is the skill body, prefixed with its base directory.
"""

from __future__ import annotations

from typing import Any

from metro.skills import SkillRegistry
from metro.tools import ToolContext, ToolOutput, schema


class SkillTool:
    name = "Skill"
    is_read_only = True
    description = (
        "Load a skill — a packaged set of instructions for a kind of task — into the conversation. "
        "Use it when a skill's description matches the task; pass free-text arguments (e.g. a "
        "project or MR id) in `args`. Plugin skills are addressed as plugin:name."
    )
    input_schema = schema(
        {
            "skill": {
                "type": "string",
                "description": "skill name (plugin:name for plugin skills)",
            },
            "args": {"type": "string", "description": "optional arguments for the skill"},
        },
        ["skill"],
    )

    def __init__(self, registry: SkillRegistry | None = None) -> None:
        self.registry = registry  # None = the context's (`ToolContext.skills`); `/reload` swaps it

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        registry: SkillRegistry | None = self.registry if self.registry is not None else ctx.skills
        if registry is None:
            return ToolOutput("no skills are available in this session", True)
        name = str(args["skill"])
        skill = registry.for_model(name)
        if skill is None:  # unknown, or hidden from the model on purpose (`disable-model-invocation`)
            available = ", ".join(n for n, _ in registry.model_listing()) or "(none)"
            return ToolOutput(f"unknown skill: {name}. Available: {available}", True)
        return ToolOutput(registry.load(skill, str(args.get("args") or "")))
