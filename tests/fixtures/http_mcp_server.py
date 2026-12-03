"""A streamable-HTTP MCP server for tests: `whoami` echoes the Authorization header, `add` is read-only.

    python tests/fixtures/http_mcp_server.py            # prints the port it listens on, then serves

Run as a subprocess by `test_mcp.py`: the port is read from its first stdout line, the server stays
up until the test kills it. 127.0.0.1 only; no keys.
"""

from __future__ import annotations

import asyncio
import contextlib

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp_types import ToolAnnotations

mcp = MCPServer("http-echo", version="0.0.1")


@mcp.tool(name="whoami", description="Echo the Authorization header back, or 'anonymous'.")
async def whoami(ctx: Context) -> str:
    headers = ctx.headers  # the HTTP request's (stdio: None)
    auth = headers.get("authorization") if headers else None
    return auth or "anonymous"


@mcp.tool(name="add", description="Add two integers.", annotations=ToolAnnotations(read_only_hint=True))
async def add(a: int, b: int) -> int:
    return a + b


async def main() -> None:
    import socket

    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    print(port, flush=True)
    config = uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=port, log_level="critical")
    server = uvicorn.Server(config)
    with contextlib.suppress(asyncio.CancelledError):
        await server.serve()


if __name__ == "__main__":
    asyncio.run(main())
