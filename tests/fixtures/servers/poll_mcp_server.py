"""A stdio MCP server that stands in for the Telegram daemon in the inbox's recovery tests: `poll_telegram`
answers an empty list, `die` ends the process mid-call (the daemon rebuilt under a poll in flight).

`test_inbox_recovery.py` connects an `MCPManager` to it under the server name `telegram` — the name the
inbox's poll is written against — so its loop runs the real path: poll, the transport's death, the bounded
close, the reconnect, the poll again.
"""

from __future__ import annotations

from mcp import Implementation
from mcp.server import MCPServer

mcp = MCPServer("telegram", version="0.0.1")


@mcp.tool(name="poll_telegram", description="The daemon's long poll, in miniature: always nothing to hand over.")
async def poll_telegram(session: str = "", poll_seconds: int = 0, busy: bool = False, client: str = "") -> str:
    import asyncio

    await asyncio.sleep(min(poll_seconds, 0.05))
    return "[]"


@mcp.tool(name="die", description="The server exits mid-call: its transport dies on the client.")
async def die() -> str:
    import os

    os._exit(0)  # no response, no goodbye


if __name__ == "__main__":
    print(Implementation(name="telegram", version="0.0.1"), file=__import__("sys").stderr)
    mcp.run(transport="stdio")
