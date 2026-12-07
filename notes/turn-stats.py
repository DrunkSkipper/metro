#!/usr/bin/env -S uv run python
"""Turn economy over the recorded sessions: what the API steps were, what they cost, where they repeat.

    notes/turn-stats.py [--verbose] [--since YYYYMMDD]     # ~/.metro/sessions/*.jsonl

`--since` reads the sessions from that date on — a session's id starts with its date: the cumulative
numbers hold phase 1, whose turns no later cut can change, so a cut is judged on the window after it.

Reads the session records (`turn_start` → `message` → `tool_result` → `turn_end`) and prints, per
user turn and over all of them: the steps, the calls by tool (names normalised across the renames),
Bash commands by category, re-reads, edits per file, check runs and their time, errors — the numbers
behind README "Product phase 2 → Turn economy", to be re-run after a cut lands. Read-only.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import re
import sys
from pathlib import Path

SESS = Path.home() / ".metro" / "sessions"
CHECK_RE = re.compile(r"\b(make check|make test|make lint|pytest|ruff)\b")
GIT_STATUS_RE = re.compile(r"\bgit (status|diff|log|show|rev-parse|branch)\b")
LIST_RE = re.compile(r"^\s*(ls|find|tree|stat|wc|file)\b")
CAT_RE = re.compile(r"^\s*(cat|head|tail|sed -n|less|bat)\b")
# a shell segment that prints a range of one source file — what `Read` does (`sed -n 12,30p x.py`, `head -n 5 x.md`)
SHELL_READ_RE = re.compile(
    r"(?:^|[\s|;&(])(?:sed\s+-n\s+\S+\s+|(?:head|tail)\s+(?:-\S+\s+)?)([\w./-]+\.(?:py|md|toml|ts|js|go|c|cc|h|hpp|rs|sh|ya?ml))(?=[\s|;&)]|$)"
)
READS = ("Read", "Grep", "glob", "list_dir")


def epoch(ts: object) -> float:
    """A float in new records, an ISO string in the early ones."""
    return float(ts) if isinstance(ts, (int, float)) else dt.datetime.fromisoformat(str(ts)).timestamp() if ts else 0.0


def norm(name: str | None) -> str:
    """Tool names across the renames (bash→Bash, read_file→Read, update_file/edit_file→Update …)."""
    return {"bash": "Bash", "read_file": "Read", "update_file": "Update", "edit_file": "Update", "grep": "Grep", "write_file": "Write"}.get(
        (name or "").lower(), name or "?"
    )


def target_of(call: dict) -> str | None:
    i = call["input"]
    return i.get("file_path") or i.get("path") or i.get("notebook_path")


def cmd_category(cmd: str) -> str:
    if CHECK_RE.search(cmd):
        return "check"
    if GIT_STATUS_RE.search(cmd):
        return "git-status"
    if CAT_RE.match(cmd):
        return "shell-read"
    if LIST_RE.match(cmd) or re.match(r"^\s*rg\b", cmd):
        return "search/listing"
    return "other"


def step_kind(step: dict) -> str:
    """An API step by what it did: its only call's tool, a check run, or several calls."""
    names = [norm(c["name"]) for c in step["calls"]]
    if not names:
        return "answer" if step["text"] > 200 else "think-only"
    if len(names) > 1:
        return "multi" if len(set(names)) > 1 else f"multi-{names[0]}"
    if names[0] == "Bash":
        return "check" if CHECK_RE.search(step["calls"][0]["input"].get("command", "")) else "Bash"
    return names[0]


def main() -> int:
    verbose = "--verbose" in sys.argv
    since = sys.argv[sys.argv.index("--since") + 1] if "--since" in sys.argv else ""  # YYYYMMDD: a session's id starts with its date
    turns: list[dict] = []
    tools, tool_errors, tool_ms = (collections.Counter() for _ in range(3))
    bash_cats, bash_ms = collections.Counter(), collections.Counter()
    shell_reads = 0  # range prints of a source file through the shell: `Read`'s job
    failed_edits: collections.Counter = collections.Counter()  # a refused Update by the refusal's kind
    sessions = 0

    def close(cur: dict, seq: list[dict], steps: list[dict]) -> None:
        names = [norm(c["name"]) for c in seq]
        same = collections.Counter((n, json.dumps(c["input"], sort_keys=True)) for n, c in zip(names, seq, strict=True))
        reads = collections.Counter(target_of(c) for c in seq if norm(c["name"]) == "Read")
        edits = collections.Counter(target_of(c) for c in seq if norm(c["name"]) == "Update")
        checks = [c for c in seq if norm(c["name"]) == "Bash" and CHECK_RE.search(c["input"].get("command", ""))]
        after_edit = 0
        for i, c in enumerate(seq):
            if norm(c["name"]) == "Update" and any(norm(d["name"]) == "Read" and target_of(d) == target_of(c) for d in seq[i + 1 : i + 4]):
                after_edit += 1
        cur.update(
            calls=len(seq),
            repeated=sum(n - 1 for n in same.values() if n > 1),
            rereads=sum(n - 1 for n in reads.values() if n > 1),
            errors=sum(1 for c in seq if c["error"]),
            checks=len(checks),
            check_ms=sum(c["ms"] for c in checks),
            tool_ms=sum(c["ms"] for c in seq),
            read_after_edit=after_edit,
            one_read_steps=sum(1 for s in steps if len(s["calls"]) == 1 and norm(s["calls"][0]["name"]) in READS),
            one_edit_steps=sum(1 for s in steps if len(s["calls"]) == 1 and norm(s["calls"][0]["name"]) == "Update"),
            kinds=collections.Counter(step_kind(s) for s in steps),
            files_edited=len(edits),
            edits_in_often_edited=sum(n for n in edits.values() if n >= 3),
            agents=sum(1 for c in seq if norm(c["name"]) == "Agent"),
            thinking=sum(s["thinking"] for s in steps),
        )
        turns.append(cur)

    for path in sorted(p for p in SESS.glob("*.jsonl") if p.stem >= since):
        sessions += 1
        cur: dict | None = None
        calls: dict[str, dict] = {}
        seq: list[dict] = []
        steps: list[dict] = []
        for line in path.read_text().splitlines():  # read_text closes the file; a 20 MB session is fine in memory
            r = json.loads(line)
            kind = r.get("type")
            if kind == "turn_start":
                cur = {
                    "session": path.stem,
                    "steps": 0,
                    "in": 0,
                    "cache": 0,
                    "out": 0,
                    "prompt": "",
                    "seconds": 0.0,
                    "start": epoch(r["ts"]),
                }
                calls, seq, steps = {}, [], []
                failed = {}  # a refused Update by id, until its text arrives in the next user message
            elif kind == "message" and cur is not None:
                if r.get("role") == "user":
                    for b in r.get("content", []):  # a result's text lands in the user message after the metadata record
                        if b.get("type") == "tool_result" and failed.pop(b.get("tool_use_id"), None) is not None:
                            text = b.get("content") if isinstance(b.get("content"), str) else ""
                            failed_edits[
                                "not read first"
                                if "not been read" in text
                                else "modified since read"
                                if "modified since" in text
                                else "anchor not found"
                                if "not found" in text
                                else "other"
                            ] += 1
                    if not cur["prompt"]:
                        cur["prompt"] = (
                            " ".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text")
                            .strip()
                            .replace("\n", " ")[:80]
                        )
                elif r.get("role") == "assistant":
                    cur["steps"] += 1
                    step = {"calls": [], "thinking": 0, "text": 0}
                    for b in r.get("content", []):
                        if b.get("type") == "tool_use":
                            c = {"id": b.get("id"), "name": b.get("name"), "input": b.get("input") or {}, "error": False, "ms": 0}
                            calls[c["id"]] = c
                            seq.append(c)
                            step["calls"].append(c)
                            tools[norm(c["name"])] += 1
                        elif b.get("type") == "thinking":
                            step["thinking"] += len(b.get("thinking", ""))
                        elif b.get("type") == "text":
                            step["text"] += len(b.get("text", ""))
                    steps.append(step)
                    u = r.get("usage") or {}
                    cur["in"] += int(u.get("input_tokens") or 0)
                    cur["cache"] += int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                    cur["out"] += int(u.get("output_tokens") or 0)
            elif kind == "tool_result" and (c := calls.pop(r.get("tool_use_id"), None)) is not None:
                c["error"], c["ms"] = bool(r.get("is_error")), int(r.get("duration_ms") or 0)
                name = norm(c["name"])
                tool_ms[name] += c["ms"]
                tool_errors[name] += c["error"]
                if name == "Bash":
                    cat = cmd_category(c["input"].get("command", ""))
                    bash_cats[cat] += 1
                    bash_ms[cat] += c["ms"]
                    shell_reads += len(SHELL_READ_RE.findall(c["input"].get("command", "")))
                elif name == "Update" and c["error"]:
                    failed[c["id"]] = c  # its text arrives in the next user message: classified there
            elif kind == "turn_end" and cur is not None:
                cur["seconds"] = epoch(r["ts"]) - cur["start"]
                close(cur, seq, steps)
                cur = None
        if cur is not None:  # a turn that never ended (a kill): what it had
            close(cur, seq, steps)

    def q(xs: list, p: float) -> int:
        return sorted(xs)[min(len(xs) - 1, int(p * len(xs)))] if xs else 0

    def total(key: str) -> int:
        return sum(t[key] for t in turns)

    def pct(part: int, whole: int) -> int:
        return round(100 * part / max(whole, 1))

    steps, calls_ = total("steps"), total("calls")
    tokens_in, cached, tokens_out = total("in"), total("cache"), total("out")
    ctx = [t["in"] + t["cache"] for t in turns]
    per_step = sorted(c // max(t["steps"], 1) for c, t in zip(ctx, turns, strict=True))
    print(f"sessions {sessions} · user turns {len(turns)} · api steps {steps} · tool calls {calls_}")
    wall = total("seconds") / 3600
    print(f"tokens: uncached in {tokens_in / 1e6:.1f}M · cached {cached / 1e6:.0f}M · out {tokens_out / 1e6:.2f}M · wall {wall:.1f}h")
    print(f"context per step: median {q(per_step, 0.5) // 1000}k · p90 {q(per_step, 0.9) // 1000}k tokens")
    print("\n== calls by tool (count · errors · total s)")
    for name, n in tools.most_common():
        print(f"  {name:34s} {n:5d} · {tool_errors[name]:3d} · {tool_ms[name] / 1000:6.0f}s")
    print("\n== Bash by category (count · total s)")
    for cat, n in bash_cats.most_common():
        print(f"  {cat:14s} {n:5d} · {bash_ms[cat] / 1000:6.0f}s")
    kinds: collections.Counter = collections.Counter()
    for t in turns:
        kinds.update(t["kinds"])
    print("\n== steps by kind (count · share)")
    for k, n in kinds.most_common():
        print(f"  {k:16s} {n:5d} · {pct(n, steps):4d}%")
    long_ = [t for t in turns if t["steps"] >= 20]
    long_ctx = sum(t["in"] + t["cache"] for t in long_)
    long_steps = sum(t["steps"] for t in long_)
    share = f"{len(long_)} ({pct(len(long_), len(turns))}%)"
    print(f"\nturns ≥ 20 steps: {share} hold {pct(long_steps, steps)}% of the steps, {pct(long_ctx, sum(ctx))}% of the context")
    rereads, after_edit = total("rereads"), total("read_after_edit")
    print(f"re-reads of a file already read in the turn: {rereads} · reads right after an edit of it: {after_edit}")
    print(f"steps with one Read/Grep as their only call: {total('one_read_steps')} · with one Update only: {total('one_edit_steps')}")
    often = total("edits_in_often_edited")
    print(f"edits: {tools['Update']} Update calls, {often} in files edited 3+ times in their turn ({total('files_edited')} file-turns)")
    check_h = total("check_ms") / 3600e3
    check_share = pct(total("check_ms"), total("tool_ms"))
    errors, agents = total("errors"), total("agents")
    print(f"checks: {total('checks')} runs · {check_h:.2f}h = {check_share}% of tool time · errors {errors} · Agent {agents}")
    print(f"checks per 100 steps: {100 * total('checks') / max(steps, 1):.0f}")
    print(
        f"reads: {tools['Read']} Read calls · {shell_reads} range prints of a source file through the shell "
        f"({pct(shell_reads, tools['Read'] + shell_reads)}% of both)"
    )
    kinds_ = " · ".join(f"{n} {k}" for k, n in failed_edits.most_common())
    failed_n = sum(failed_edits.values())
    print(f"failed edits: {failed_n} of {tools['Update']} Update calls ({pct(failed_n, tools['Update'])}%) — {kinds_}")
    print(f"thinking {total('thinking') / 1e6:.1f}M chars")
    print("\n== the heaviest turns (steps · calls · checks · re-reads · read-after-edit · errors · minutes · prompt)")
    for t in sorted(turns, key=lambda t: -t["steps"])[:15]:
        counts = f"{t['steps']:3d} · {t['calls']:3d} · {t['checks']:2d} · {t['rereads']:2d} · {t['read_after_edit']:2d} · {t['errors']:2d}"
        print(f"  {counts} · {t['seconds'] / 60:5.1f} · {t['prompt'][:60]}")
    if verbose:
        print("\n== every turn (steps calls checks rereads read-after-edit one-read one-edit errors agents · prompt)")
        for t in turns:
            row = (
                t["steps"],
                t["calls"],
                t["checks"],
                t["rereads"],
                t["read_after_edit"],
                t["one_read_steps"],
                t["one_edit_steps"],
                t["errors"],
                t["agents"],
            )
            print("  " + " ".join(f"{v:3d}" for v in row) + f" · {t['prompt'][:70]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
