"""What each MCP server's tools weigh on the wire, as metro sends them (`to_sdk_tools`: name, description, the
input schema as compact JSON): the number behind the tool-weight design
(notes/reviews/tool-weight-2026-12-10.md), re-run after a change to the list. Read-only: connects, lists, closes;
no tool is called. Prints counts and sizes only: never a header, an env value or a URL. 2026-12-10: 162 tools from
four servers, 150,175 chars, 75 % of it schema.

    uv run python notes/tools/tool_chars.py            # on the host: the sandbox has no network

`codegraph` is skipped: its embedded DB is exclusive to a project, and a running REPL holds this one's lock.
Run it from a directory whose project switches no server off (`mcp.disabled` is the cwd's): here, `notes/scratch`.
`deferred` / `as sent` are what rides under `[mcp] defer_tools` as the config has it (on by default since
2026-12-12); `chars` is the whole list, what rides with the switch off.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from metro.config import Config, cwd_trusted, metro_dir
from metro.mcp_client import MCPManager, load_server_specs
from metro.tools import DEFERRED_SCHEMA

SKIP = {"codegraph"}
STUB = 200  # a stub's description: the first line of the real one, cut here (what a deferred tool would cost)
EMPTY = len(json.dumps(DEFERRED_SCHEMA, separators=(",", ":")))  # a deferred tool's schema, as it rides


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
    print(f"defer_tools={cfg.mcp_defer} · defer_floor={cfg.mcp_defer_floor} · full={cfg.mcp_full}")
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
        deferred = cfg.mcp_defer and server not in cfg.mcp_full and schema > cfg.mcp_defer_floor  # `Runtime._defer`
        # tools, chars, description chars, schema chars, as stubs, deferred, as sent
        agg = servers.setdefault(server, [0, 0, 0, 0, 0, 0, 0])
        agg[0] += 1
        agg[1] += name + desc + schema
        agg[2] += desc
        agg[3] += schema
        agg[4] += name + min(desc, STUB) + 45
        agg[5] += deferred
        agg[6] += name + desc + (EMPTY if deferred else schema)

    heads = ("tools", "chars", "desc", "schema", "avg", "as stubs", "deferred", "as sent")
    print(f"\n{'server':18} " + " ".join(f"{h:>9}" for h in heads))
    total = stubs = sent = 0
    for server, (n, chars, d, s, stub, nd, rides) in sorted(servers.items(), key=lambda kv: -kv[1][1]):
        print(f"{server:18} {n:>9} {chars:>9,} {d:>9,} {s:>9,} {chars // n:>9} {stub:>9,} {nd:>9} {rides:>9,}")
        total += chars
        stubs += stub
        sent += rides
    count = max(len(tools), 1)
    print(f"{'total':18} {len(tools):>9} {total:>9,} {'':>9} {'':>9} {total // count:>9} {stubs:>9,} {'':>9} {sent:>9,}")
    print(f"notes: {len(notes)}")
    print("\nthe heaviest tools:")
    for weight, server, name, desc, schema in sorted(rows, reverse=True)[:10]:
        print(f"  {weight:>6,}  {server:12} {name:44} desc {desc:>5,} · schema {schema:>5,}")


if __name__ == "__main__":
    asyncio.run(main())
