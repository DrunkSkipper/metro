"""The last N records of the newest session (or the one an id prefix names), one line each — what the
session actually holds. Written to answer "did `/compact` run?": a `compaction` record, a `turn_error`,
or nothing between two turns. `marks` prints the turn boundaries alone, each with its prompt's head and
the context of its last step.

    uv run python notes/tools/session_tail.py [N|marks] [id-prefix]
"""

import json
import sys
import time
from pathlib import Path

SESS = Path.home() / ".metro" / "sessions"
mode = sys.argv[1] if len(sys.argv) > 1 else "14"
prefix = sys.argv[2] if len(sys.argv) > 2 else ""
path = max(SESS.glob(f"{prefix}*.jsonl"), key=lambda p: p.stat().st_mtime)
records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def stamp(r: dict) -> str:
    try:  # a message record's ts is a float; the rest are ISO strings
        return time.strftime("%H:%M:%S", time.localtime(float(r.get("ts"))))
    except (TypeError, ValueError):
        return str(r.get("ts", ""))[11:19]


def text_of(r: dict) -> str:
    return " ".join(str(b.get("text") or "") for b in r.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")


def ctx_of(r: dict) -> int:  # the request's whole input, in thousands of tokens
    u = r.get("usage") or {}
    return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) // 1000


def one(r: dict) -> str:
    rest = {k: v for k, v in r.items() if k not in ("type", "ts", "usage")}
    if "summary" in rest:  # a compaction record: what it covers, by its ends
        summary = rest.pop("summary")
        rest.update(summary_chars=len(summary), tail=summary[-90:].replace("\n", " "))
    if r.get("type") == "message":
        parts = []
        for b in r.get("content") or []:
            t = b.get("type") if isinstance(b, dict) else type(b).__name__
            parts.append("text:" + b.get("text", "")[:60].replace("\n", " ") if t == "text" else f"call:{b.get('name')}" if t == "tool_use" else str(t))
        return f"role={r.get('role')} stop={r.get('stop_reason')} ctx={ctx_of(r)}k " + " ".join(parts)[:100]
    return json.dumps(rest, ensure_ascii=False, default=str)[:400]


if mode == "marks":
    marks = ("compaction", "turn_error", "turn_start", "turn_end", "session_start", "session_resume", "session_end", "model", "checkpoint", "restore", "hook_error")
    want = False
    last_ctx = 0
    for i, r in enumerate(records):
        kind = r.get("type")
        if kind == "message" and r.get("role") == "assistant":
            last_ctx = ctx_of(r)
        if kind in marks:
            line = one(r)
            if kind == "turn_end":
                line = f"{line[:-1]}, 'last_step_ctx': '{last_ctx}k'}}"
            print(f"{i:5d} {stamp(r)} {kind:15s} {line[:330]}")
            want = kind == "turn_start"
        elif want and kind == "message" and r.get("role") == "user" and text_of(r):
            print(f"{'':5s} {'':8s} {'prompt':15s} {text_of(r)[:100].replace(chr(10), ' ')!r}")
            want = False
    sys.exit()

n = int(mode)
print(f"{path.name} · {len(records)} records · the last {min(n, len(records))}")
for i, r in list(enumerate(records))[-n:]:
    print(f"{i:5d} {stamp(r)} {str(r.get('type')):16s} {one(r)}")
