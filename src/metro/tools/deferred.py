"""The model's way to a deferred tool's arguments.

An MCP tool's input schema is the weight of the tool list (measured 2026-12-10: 75 % of 150k chars), and most
tools are never called in a given directory. With `[mcp] defer_tools` (on by default) a heavy one rides the wire as its name and
description over an empty schema, and `LoadArguments` returns the whole schema as its result — a message in the
conversation, so the wire's list never changes and the cached prefix is never reset. A call that already carries
arguments runs as ever, validated against the schema on the tool's object. Read-only, offered to a sub-agent
too, and registered only while some tool is deferred (`app.Runtime._sync_loader`).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from metro.tools import ToolContext, ToolOutput, schema

if TYPE_CHECKING:
    from metro.tools import ToolRegistry

NAME = "LoadArguments"


class LoadArguments:
    name = NAME
    description = (
        "Return a tool's full arguments (its input schema) as JSON. A tool whose input schema is empty is"
        " deferred: call this with its exact name before the first call to it, then call the tool with the"
        " arguments. Nothing is run."
    )
    input_schema = schema({"tool": {"type": "string", "description": "the deferred tool's name, exactly as it is listed"}}, ["tool"])
    is_read_only = True

    def __init__(self, tools: ToolRegistry) -> None:
        self.tools = tools

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        name = str(args.get("tool") or "")
        tool = self.tools.get(name)
        if tool is None:
            return ToolOutput(f"no such tool: {name or '(none)'}", True, summary="no such tool")
        body = {"name": tool.name, "input_schema": tool.input_schema}
        return ToolOutput(json.dumps(body, ensure_ascii=False), False, summary=f"{tool.name}: its arguments")
