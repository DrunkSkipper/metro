"""The model's way to MCP resources: what the servers offer, and one of them by URI.

Both are read-only — no permission decision, they run beside their siblings, and a sub-agent is offered
them too — and exist only while some server has resources (`app.Runtime._register_mcp`): a session whose
servers offer none says nothing about them to the model.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from metro.tools import ToolContext, ToolOutput, schema, truncate

if TYPE_CHECKING:
    from metro.mcp_client import MCPManager

LIST = "ListMcpResources"
READ = "ReadMcpResource"
NAMES = (LIST, READ)
MAX_LIST_CHARS = 30_000


class ListMcpResources:
    name = LIST
    description = (
        "List the MCP servers' resources: documents, records and other things a server hands over by URI"
        " (its tools are separate). A template has {placeholders} — fill them from its description, then"
        " read it with ReadMcpResource. `server` narrows the list to one server."
    )
    input_schema = schema({"server": {"type": "string", "description": "only this server's resources"}}, [])
    is_read_only = True

    def __init__(self, manager: MCPManager) -> None:
        self.manager = manager

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        server = args.get("server") or None
        if server is not None and server not in self.manager.resources:
            known = ", ".join(sorted(n for n, rs in self.manager.resources.items() if rs)) or "none"
            return ToolOutput(f"no connected MCP server named '{server}' with resources (those that have some: {known})", True)
        rows = self.manager.all_resources() if server is None else self.manager.resources[server]
        if not rows:
            return ToolOutput("no MCP resources" + (f" on {server}" if server else ""), False, summary="no resources")
        lines = []
        for r in rows:
            line = f"{r.server} · {r.uri}"
            if r.template:
                line += " (template: fill the {placeholders})"
            if r.description:
                line += f" — {r.description}"
            if r.mime_type:
                line += f" [{r.mime_type}]"
            lines.append(line)
        content, truncated = truncate("\n".join(lines), MAX_LIST_CHARS)
        return ToolOutput(content, False, truncated, summary=f"{len(rows)} resource(s)")


class ReadMcpResource:
    name = READ
    description = (
        "Read one MCP resource by `server` and `uri`, as ListMcpResources gives them (a template with its"
        " {placeholders} filled in). Its text comes back as text, a picture as a picture."
    )
    input_schema = schema(
        {
            "server": {"type": "string", "description": "the MCP server's name, as ListMcpResources shows it"},
            "uri": {"type": "string", "description": "the resource's URI"},
        },
        ["server", "uri"],
    )
    is_read_only = True

    def __init__(self, manager: MCPManager) -> None:
        self.manager = manager

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        return await self.manager.read_resource(str(args.get("server") or ""), str(args.get("uri") or ""))
