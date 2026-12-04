"""Tiny stdio MCP server for tests: echo, add (read-only), fail, img."""

from __future__ import annotations

import base64

from mcp import Implementation
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ImageContent, ToolAnnotations

mcp = MCPServer("echo", version="0.0.1")


@mcp.tool(name="echo", description="Echo the text back.")
async def echo(text: str) -> str:
    return f"echo: {text}"


@mcp.tool(name="add", description="Add two integers.", annotations=ToolAnnotations(read_only_hint=True))
async def add(a: int, b: int) -> int:
    return a + b


@mcp.tool(name="fail", description="Always fails.")
async def fail() -> str:
    raise ToolError("boom")


@mcp.tool(name="img", description="Returns a tiny image.")
async def img() -> ImageContent:
    return ImageContent(data=base64.b64encode(b"png").decode(), mime_type="image/png")


@mcp.tool(name="die", description="The server exits mid-call: its transport dies on the client (a daemon restart, in miniature).")
async def die() -> str:
    import os

    os._exit(0)  # no response, no goodbye: the read stream ends under the call in flight


if __name__ == "__main__":
    print(Implementation(name="echo", version="0.0.1"), file=__import__("sys").stderr)
    mcp.run(transport="stdio")
