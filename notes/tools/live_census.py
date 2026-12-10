"""What has run live, from the sessions' records — README's "the tree as it stands" is written off this
(2026-12-10), and the next refresh runs it again before a line of that list is changed. Read-only.

    PYTHONPATH=src python notes/tools/live_census.py [YYYYMMDD] [--since ISO] [--watch Tool,Tool]

`YYYYMMDD` (default 20261208, the day `turn_kind` records began): the sessions read — every file named
from that day on. `--since` narrows to records stamped from a moment on (the moment a change landed:
"what ran under it since"). `--watch` names the tools counted by turn origin (default: the ones a
"seen live" line is written about).

It reads, it does not infer: a turn's origin and kind are its `turn_kind` record's own words, a tool ran
in a turn when a `tool_use` block of it sits in a message record between that turn's `turn_start` and the
next. Before 2026-12-08 no turn has a kind: those count under `?`. A message record carries no turn
number, so it belongs to the last `turn_start` seen — the file is append-only, so that is exact.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOCAL = timezone(timedelta(hours=3))  # the records' ISO stamps are the Mac's wall time (+0300)
DEFAULT_WATCH = "Progress,Question,ExitPlanMode,ListMcpResources,ReadMcpResource,Skill,Agent,Git"


def stamp(value: object) -> str:
    """A record's `ts` as `YYYY-MM-DDTHH:MM:SS`, wall time: `turn_start` carries an ISO string, `message` a float epoch."""
    text = str(value or "")
    try:
        return datetime.fromtimestamp(float(text), LOCAL).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return text[:19].replace(" ", "T")


def uses(node: object, out: list[str]) -> None:
    if isinstance(node, dict):
        if node.get("type") == "tool_use" and "id" in node:
            out.append(str(node.get("name")))
        for v in node.values():
            uses(v, out)
    elif isinstance(node, list):
        for v in node:
            uses(v, out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("day", nargs="?", default="20261208")
    ap.add_argument("--since", default="")
    ap.add_argument("--watch", default=DEFAULT_WATCH)
    args = ap.parse_args()
    watch = [t for t in args.watch.split(",") if t]
    since = args.since.replace(" ", "T")[:19]

    turns: Counter[tuple[str, str]] = Counter()
    using: dict[str, Counter[str]] = defaultdict(Counter)  # origin → tool → turns that called it
    calls: Counter[tuple[str, str]] = Counter()  # (origin, tool) → calls
    tools_all: Counter[str] = Counter()
    records: Counter[str] = Counter()
    stops: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    last: dict[str, str] = {}
    cwds: Counter[str] = Counter()

    for path in sorted((Path.home() / ".metro/sessions").glob("*.jsonl")):
        if path.name < args.day:
            continue
        kinds: dict[int, tuple[str, str]] = {}
        per_turn: dict[int, Counter[str]] = defaultdict(Counter)
        cur = 0
        for line in path.read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ts = stamp(rec.get("ts"))
            if since and ts < since:
                continue
            kind = str(rec.get("type"))
            if kind == "turn_kind":
                kinds[int(rec.get("turn") or 0)] = (str(rec.get("kind")), str(rec.get("origin")))
            elif kind == "turn_start":
                cur = int(rec.get("turn") or 0)
            elif kind == "message":
                names: list[str] = []
                uses(rec.get("content"), names)
                for name in names:
                    tools_all[name] += 1
                    per_turn[cur][name] += 1
                if rec.get("stop_reason"):
                    stops[str(rec["stop_reason"])] += 1
                continue  # counted above; a message is not a record kind of its own here
            elif kind == "session_start":
                cwds[str(rec.get("cwd"))] += 1
            if kind != "turn_start":
                records[kind] += 1
                if ts >= last.get(kind, ""):
                    last[kind] = ts  # the newest across files: they are read in name order, not stamp order
            if kind == "turn_error":
                errors[str(rec.get("kind"))] += 1
        for turn, tools in per_turn.items():
            k, origin = kinds.get(turn, ("?", "?"))
            turns[(k, origin)] += 1
            for name, n in tools.items():
                calls[(origin, name)] += n
                using[origin][name] += 1

    print(f"sessions from {args.day}" + (f", records since {since}" if since else "") + f"; {sum(turns.values())} turns with tool calls")
    print("\nturns by kind and origin:")
    for (k, origin), n in sorted(turns.items()):
        print(f"  {n:>4}  {k:<14} {origin}")
    print("\nwatched tools — turns that called them / calls, by origin:")
    for name in watch:
        row = ", ".join(f"{o}: {using[o][name]}/{calls[(o, name)]}" for o in ("terminal", "telegram", "?") if using[o][name])
        print(f"  {name:<20} {row or '—'}")
    print("\nall tools (calls):", ", ".join(f"{t}={n}" for t, n in tools_all.most_common(24)))
    print("\nrecord kinds" + (" since the moment" if since else "") + ":")
    for k, n in sorted(records.items()):
        print(f"  {n:>6}  {k:<16} last at {last.get(k, '')}")
    print("\nstop reasons:", dict(stops))
    print("turn errors by kind:", dict(errors) or "none")
    worktrees = [c for c in cwds if "worktree" in c.lower()]
    print(f"session cwds: {len(cwds)} distinct; in a worktree: {len(worktrees)}")


if __name__ == "__main__":
    main()
