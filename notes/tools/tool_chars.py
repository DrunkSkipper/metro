"""What each MCP server's tools weigh on the wire, as metro sends them (`to_sdk_tools`: name, description, the
input schema as compact JSON): the number behind the tool-weight design
(notes/reviews/tool-weight-2026-12-10.md), re-run after a change to the list. Read-only: connects, lists, closes;
no tool is called. Prints counts and sizes only: never a header, an env value or a URL. 2026-12-10: 162 tools from
four servers, 150,175 chars, 75 % of it schema.

    uv run python notes/tools/tool_chars.py            # on the host: the sandbox has no network

`codegraph` is skipped: its embedded DB is exclusive to a project, and a running REPL holds this one's lock.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from metro.config import Config, cwd_trusted, metro_dir
from metro.mcp_client import MCPManager, load_server_specs

SKIP = {"codegraph"}
STUB = 200  # a stub's description: the first line of the real one, cut here (what a deferred tool would cost)


def dumps(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


async def main() -> None:
    cfg = Config()
    cwd = Path.cwd()
    notes: list[str] = []
    specs = [s for s in load_server_specs(cfg, cwd, notes=notes, trusted=cwd_trusted(cwd)) if s.name not in SKIP]
    for s in specs:
        extra = f" · GITLAB_TOOLSETS={s.env['GITLAB_TOOLSETS']}" if "GITLAB_TOOLSETS" in s.env else ""
        print(f"spec {s.name}: {'http' if s.is_http else 'stdio'} · env keys {sorted(s.env)}{extra}")
    manager = MCPManager(specs, log_dir=metro_dir() / "logs", warn=notes.append, call_timeout=20)
    try:
        tools = await manager.connect_all()
    finally:
        await manager.aclose()
    for name, st in manager.status.items():
        if st.state != "ok":
            print(f"server {name}: {st.state} — {str(st.error or '').split(':')[0]}")

    servers: dict[str, list[int]] = {}
    rows = []
    for t in tools:
        server = t.name.split("__")[1]
        name, desc, schema = len(t.name), len(t.description), len(dumps(t.input_schema))
        rows.append((name + desc + schema, server, t.name.removeprefix(f"mcp__{server}__"), desc, schema))
        agg = servers.setdefault(server, [0, 0, 0, 0, 0])  # tools, chars, description chars, schema chars, as stubs
        agg[0] += 1
        agg[1] += name + desc + schema
        agg[2] += desc
        agg[3] += schema
        agg[4] += name + min(desc, STUB) + 45

    print(f"\n{'server':18} {'tools':>5} {'chars':>8} {'desc':>8} {'schema':>8} {'avg':>6} {'as stubs':>9}")
    total = stubs = 0
    for server, (n, chars, desc, schema, stub) in sorted(servers.items(), key=lambda kv: -kv[1][1]):
        print(f"{server:18} {n:>5} {chars:>8,} {desc:>8,} {schema:>8,} {chars // n:>6} {stub:>9,}")
        total += chars
        stubs += stub
    count = max(len(tools), 1)
    print(f"{'total':18} {len(tools):>5} {total:>8,} {'':>8} {'':>8} {total // count:>6} {stubs:>9,}")
    print(f"notes: {len(notes)}")
    print("\nthe heaviest tools:")
    for weight, server, name, desc, schema in sorted(rows, reverse=True)[:10]:
        print(f"  {weight:>6,}  {server:12} {name:44} desc {desc:>5,} · schema {schema:>5,}")


if __name__ == "__main__":
    asyncio.run(main())
