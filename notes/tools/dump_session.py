"""Dump a session transcript compactly: user prompts, assistant text, tool calls (truncated).

usage: uv run python notes/tools/dump_session.py <path-or-id-prefix> [--all] [--grep RE] [--width N]
"""

import json
import sys
from pathlib import Path

args, flags, pending = [], {}, None  # `--opt value` and `--opt=value` alike
for a in sys.argv[1:]:
    if pending:
        flags[pending] = a
        pending = None
    elif a.startswith("--"):
        k, _, v = a[2:].partition("=")
        if v:
            flags[k] = v
        else:
            pending = k
    else:
        args.append(a)
width = int(flags.get("width", 300))
needle = flags.get("grep")
show_all = "all" in flags

root = Path.home() / ".metro" / "sessions"
ref = args[0] if args else "latest"
paths = sorted(root.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
path = next((p for p in paths if ref in p.name), None) if ref != "latest" else paths[0]
if path is None:
    sys.exit(f"no session file matching {ref!r}")
print(f"# {path.name}")

for n, line in enumerate(path.open(), 1):
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        continue
    kind = rec.get("type")
    if kind == "message":
        role = rec.get("role")
        for b in rec.get("content", []):
            t = b.get("type")
            if t == "text":
                out = f"{n:>5} {role[:1].upper()} text: {b['text']}"
            elif t == "tool_use":
                inp = json.dumps(b.get("input"), ensure_ascii=False)
                out = f"{n:>5} A call: {b.get('name')} {inp}"
            elif t == "tool_result":
                c = b.get("content")
                if isinstance(c, list):
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
                out = f"{n:>5} R  [{b.get('tool_use_id', '')[-6:]}]{' ERR' if b.get('is_error') else ''}: {c}"
            elif t == "thinking":
                if not show_all:
                    continue
                out = f"{n:>5} A think: {b.get('thinking', '')}"
            else:
                continue
            if needle and needle.lower() not in out.lower():
                continue
            print(out[:width])
    elif kind in ("turn_error", "session_resume", "restore", "checkpoint", "compaction", "model") or (show_all and kind):
        print(f"{n:>5} ## {json.dumps(rec, ensure_ascii=False)[:width]}")
