"""The numbers behind the gap list (notes/reviews/harness-gaps-2026-12-10.md) — read off ~/.metro/sessions, read-only.

    uv run python notes/tools/harness_gaps.py [SINCE] [N]     # SINCE: a session-id prefix (default: the sandbox's first
                                                             # full session); N: sessions in the first block (12)

One block a question the document asks. No secret is read or printed: paths and key *names* only.
A session whose directory is a temp dir, `metro-live` or a scratch probe is test or probe residue — counted apart,
as `metro stats` does not.
"""

from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

ROOT = Path.home() / ".metro" / "sessions"
RESIDUE = ("/var/folders/", "/private/var/folders/", "/private/tmp/", "metro-live", "notes/scratch/_")
TIMEOUT = re.compile(r"\[timeout after (\d+)s")
SECRETISH = re.compile(r"\.env|token|secret|credential|\.pem|_key|\.key$|id_rsa|id_ed")
USAGE = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
RUNS = ((60, 120, "60-119 s"), (120, 300, "120-299 s"), (300, 550, "300-549 s"), (550, 10**9, "550 s and more"))  # Bash, by seconds


def records(path: Path):
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def result_text(block: dict) -> str:
    c = block.get("content")
    return c if isinstance(c, str) else " ".join(x.get("text", "") for x in (c or []) if isinstance(x, dict))


def is_residue(cwd: str) -> bool:
    return any(mark in cwd for mark in RESIDUE)


def first_requests(files: list[Path], n: int) -> None:
    print(f"\n[request] what a fresh request carries, per session (newest {n}): the system prompt's chars (the header),")
    print("           the first step's context in tokens (system prompt + tool schemas + the first prompt), the largest step")
    for f in files[-n:][::-1]:
        prompt, first, top = "", None, 0
        for r in records(f):
            if r.get("type") == "session_start":
                prompt = len(r.get("system_prompt") or "")
            elif r.get("type") == "message" and r.get("role") == "assistant" and r.get("usage"):
                ctx = sum(int(r["usage"].get(x) or 0) for x in USAGE)
                if first is None:
                    first = ctx
                top = max(top, ctx)
        if first is None:
            continue
        print(f"  {f.stem:26} prompt {prompt:>8,} chars   first step {first:>8,} tokens   largest {top:>8,}")


def builtin_weight() -> None:
    """metro's own tools: how many, and how much schema text they are (descriptions and input schemas, as JSON)."""
    from metro.tools import ToolRegistry
    from metro.tools.agent import Agent
    from metro.tools.bash import Bash
    from metro.tools.files import builtin_tools
    from metro.tools.git import Git
    from metro.tools.plan import ExitPlanMode
    from metro.tools.progress import Progress
    from metro.tools.question import Question
    from metro.tools.search import search_tools
    from metro.tools.skill import SkillTool

    reg = ToolRegistry([*builtin_tools(), *search_tools(), Bash(), Git(), SkillTool(), Agent(), Question(), Progress(), ExitPlanMode()])
    chars = sum(len(t.description) + len(json.dumps(t.input_schema, ensure_ascii=False)) for t in reg)
    print(f"\n[tools] metro's own: {len(reg)} tools, {chars:,} chars of description + input schema:")
    print("  " + " · ".join(reg.names()))


def main(argv: list[str]) -> None:
    since = argv[1] if len(argv) > 1 else "20261209T22"
    n = int(argv[2]) if len(argv) > 2 else 12
    files = sorted(ROOT.glob("*.jsonl"))
    real = [f for f in files if not is_residue(cwd_of(f))]
    perm = collections.Counter()
    asked_by_day = collections.Counter()
    sandbox = collections.Counter()
    timeouts = collections.Counter()
    long_runs = collections.Counter()
    outside = collections.Counter()
    outside_names = collections.Counter()
    outside_total = reads_total = 0
    mcp = collections.Counter()
    errors = collections.Counter()
    origin = collections.Counter()
    max_ctx = collections.Counter()
    carried = collections.Counter()
    verdict = collections.Counter()
    compactions = resumes = 0
    real_steps = real_turns = residue_steps = 0

    for f in real:
        new = f.stem >= since
        cwd = cwd_of(f)
        calls: dict[str, tuple[str, dict]] = {}
        ctx_max = 0
        for r in records(f):
            k = r.get("type")
            if k == "session_resume":
                resumes += 1
            elif k == "compaction":
                compactions += 1
            elif k == "turn_start":
                real_turns += 1
            elif k == "message":
                for b in r.get("content") or []:
                    if b.get("type") == "tool_use":
                        name = str(b.get("name") or "?")
                        calls[str(b.get("id"))] = (name, dict(b.get("input") or {}))
                        if name.startswith("mcp__"):
                            mcp[name.split("__")[1]] += 1
                    elif b.get("type") == "tool_result":
                        text = result_text(b)
                        name, args = calls.get(str(b.get("tool_use_id")), ("?", {}))
                        if name == "Bash":
                            if m := TIMEOUT.search(text):
                                timeouts[m.group(1)] += 1
                            if new:
                                cmd = str(args.get("command") or "")
                                if args.get("host") or cmd.lstrip().startswith("!host"):
                                    sandbox["host (!host / host: true)"] += 1
                                elif text.startswith("[sandboxed]"):
                                    sandbox["sandboxed"] += 1
                                elif text.startswith("[metro:"):
                                    sandbox["fell back to the host"] += 1
                                else:
                                    sandbox["no note (cancelled / cut / before the sandbox)"] += 1
                        elif name == "Read":
                            reads_total += 1
                            p = str(args.get("path") or "")
                            if (p.startswith("/") or p.startswith("~")) and not p.startswith(cwd) and not p.startswith("/tmp"):
                                outside_total += 1
                                outside["/".join(p.split("/")[:4])] += 1
                                if SECRETISH.search(p.lower().rsplit("/", 1)[-1]):
                                    outside_names[p.lower().rsplit("/", 1)[-1]] += 1
                if r.get("role") == "assistant":
                    real_steps += 1
                    u = r.get("usage") or {}
                    ctx = sum(int(u.get(x) or 0) for x in USAGE)
                    if ctx:
                        ctx_max = max(ctx_max, ctx)
                        carried["steps"] += 1
                        carried["tokens"] += ctx
                        for edge in (200_000, 300_000, 500_000):
                            if ctx > edge:
                                carried[f"steps > {edge // 1000}k"] += 1
                                carried[f"tokens > {edge // 1000}k"] += ctx
            elif k == "tool_result":
                how = str(r.get("permission") or "-")
                perm[how] += 1
                if how == "asked":
                    asked_by_day[f.stem[:8]] += 1
                name, _ = calls.get(str(r.get("tool_use_id")), ("?", {}))
                if name == "Bash":
                    dur = int(r.get("duration_ms") or 0)
                    for low, high, label in RUNS:
                        if low * 1000 <= dur < high * 1000:
                            long_runs[label] += 1
            elif k == "turn_kind":
                origin[str(r.get("origin") or "?")] += 1
            elif k == "auto_verdict":
                tool = calls.get(str(r.get("tool_use_id")), ("?", {}))[0]
                verdict[("sandbox era" if new else "before", tool, str(r.get("decision") or "?"))] += 1
            elif k == "turn_error":
                m = str(r.get("message") or "")
                key = (
                    "degenerate output"
                    if "degenerate" in m
                    else "tool burst"
                    if "tool calls in one response" in m
                    else "provider: timeout / connection"
                    if re.search(r"[Tt]ime(?:out|d out)|connection|temporarily|overloaded|5\d\d", m)
                    else "cancelled / interrupted"
                    if re.search(r"cancel|interrupt", m, re.I)
                    else "a fault in metro itself while under development"
                    if re.search(r"Error\b", m)
                    else m[:60]
                )
                errors[key] += 1
        for edge, label in ((300_000, "> 300k"), (500_000, "> 500k"), (700_000, "> 700k")):
            if ctx_max > edge:
                max_ctx[label] += 1
    for f in files:
        if f not in real:
            residue_steps += sum(1 for r in records(f) if r.get("type") == "message" and r.get("role") == "assistant")

    residue = len(files) - len(real)
    print(
        f"[sessions] {len(files)} transcripts: {len(real)} real ({real_turns} turns, {real_steps:,} steps), "
        f"{residue} test/probe residue ({residue_steps} steps)"
    )
    first_requests(real, n)
    builtin_weight()
    print("\n[permission] how each answered call was allowed (the real sessions, all time; the field exists since 2026-11-30):")
    for k, v in perm.most_common(12):
        print(f"  {k:14} {v:>7,}")
    print("  the user's own yes, by day:", dict(sorted(asked_by_day.items())))
    print("\n[classifier] verdicts by tool and decision (the record exists since 2026-12-08):")
    for (era, tool, decision), v in sorted(verdict.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
        print(f"  {era:13} {tool:12} {decision:6} {v:>4}")
    print("\n[turn errors] how real turns ended early:")
    for k, v in errors.most_common(12):
        print(f"  {k:46} {v:>4}")
    print(f"\n[context] compactions {compactions} · session resumes {resumes}")
    print("  sessions by their largest step:", " · ".join(f"{k}: {v}" for k, v in sorted(max_ctx.items())), f"(of {len(real)})")
    tot_steps, tot_tokens = carried["steps"], carried["tokens"]
    for edge in (200, 300, 500):
        s, t = carried[f"steps > {edge}k"], carried[f"tokens > {edge}k"]
        share, token_share = 100 * s / max(tot_steps, 1), 100 * t / max(tot_tokens, 1)
        print(
            f"  steps above {edge}k: {s:,} of {tot_steps:,} ({share:.0f} %) "
            f"carry {t / 1e9:.2f}B of {tot_tokens / 1e9:.2f}B tokens ({token_share:.0f} %)"
        )
    print("\n[mcp] MCP calls by server, all time:", " · ".join(f"{k}: {v}" for k, v in mcp.most_common()) or "none")
    print("[origin] kinded turns by origin (since 2026-12-08):", dict(origin))
    print(f"\n[sandbox] Bash calls from {since} by where they ran:")
    for k, v in sandbox.most_common():
        print(f"  {k:52} {v:>6,}")
    print("\n[time] Bash calls by duration, all time:")
    for _, _, label in RUNS:
        print(f"  {label:12} {long_runs[label]:>5}")
    limits = dict(sorted(timeouts.items(), key=lambda kv: int(kv[0])))
    print("  killed at the timeout:", sum(timeouts.values()), "· by the limit asked:", limits)
    print(f"\n[reads] Read calls {reads_total:,} · an absolute/~/ path outside the session's directory: {outside_total:,}")
    for k, v in outside.most_common(12):
        print(f"    {v:>5}  {k}")
    print("  …whose file name suggests a secret:", dict(outside_names) or "none")


def cwd_of(path: Path) -> str:
    with path.open(encoding="utf-8") as fh:
        first = fh.readline()
    try:
        return str(json.loads(first).get("cwd") or "")
    except ValueError:
        return ""


if __name__ == "__main__":
    main(sys.argv)
