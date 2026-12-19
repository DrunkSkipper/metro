"""Turn economy over the recorded sessions — `metro stats`: what the API steps were, what they cost, where they repeat.

    metro stats [--verbose] [--since YYYYMMDD]        # ~/.metro/sessions/*.jsonl

The numbers behind README "Product phase 2 → Turn economy", to be re-run after a cut lands. Over `metro.records`
since 2026-12-08 (it was `notes/turn-stats.py`, which keeps that invocation as a wrapper). `--since` reads the
sessions from that date on — a session's id starts with its date — so a cut is judged on the window after it.
Two readings differ from the script's, both on purpose: every call is categorised and timed (the script could
only those with a `tool_result` record — a call cut at `max_tokens` or cancelled has none, and the burst of
2026-12-05 was invisible in its table), and a turn that never ended counts with what it had. Read-only.
"""

from __future__ import annotations

import collections
import json
import re
from pathlib import Path
from typing import Any

from metro.recap import EDITS, edit_unchecked
from metro.records import Call, Step, declared_check, read_records, sessions, writer_zone
from metro.records import turns as turns_of
from metro.tools.bash import is_check

CHECK_RE = re.compile(r"\b(make check|make test|make lint|pytest|ruff)\b")  # a check by its command, in sessions before the `check` records
GIT_STATUS_RE = re.compile(r"\bgit (status|diff|log|show|rev-parse|branch)\b")
# a compound command: another command joined to the first (`&&`, `;`, `|`), a heredoc, a loop, ssh or rsync — its
# seconds are not the first command's (2026-12-19: an ngfw day's 2-minute sbx syncs were booked under `git-status`
# because `git status` stood in their chain: 221 "git-status" calls, 1 of them plain)
COMPOUND_RE = re.compile(r"(&&|;|\||<<|^\s*(for|while|if)\b|\bssh\b|\brsync\b)", re.M)
LIST_RE = re.compile(r"^\s*(ls|find|tree|stat|wc|file)\b")
CAT_RE = re.compile(r"^\s*(cat|head|tail|sed -n|less|bat)\b")
# a shell segment that prints a range of one source file — what `Read` does (`sed -n 12,30p x.py`, `head -n 5 x.md`)
SHELL_READ_RE = re.compile(
    r"(?:^|[\s|;&(])(?:sed\s+-n\s+\S+\s+|(?:head|tail)\s+(?:-\S+\s+)?)([\w./-]+\.(?:py|md|toml|ts|js|go|c|cc|h|hpp|rs|sh|ya?ml))(?=[\s|;&)]|$)"
)
READS = ("Read", "Grep", "Glob", "List_dir", "glob", "list_dir")  # the old names too: recorded sessions carry them
TOOLS = frozenset(
    {
        "Agent",
        "Bash",
        "Diagnostics",  # offered only where a project declares one (N8): the guard below builds such a runtime
        "ExitPlanMode",
        "Fetch",
        "Git",
        "Glob",
        "Grep",
        "List_dir",
        "Progress",
        "Question",
        "Read",
        "Skill",
        "Update",
        "Write",
        "Task",
        "LoadArguments",
        "ListMcpResources",
        "ReadMcpResource",
    }
)  # metro's own, as the records name them today — `test_stats.py` holds the set to the runtime's
RENAMES = {
    "bash": "Bash",
    "read_file": "Read",
    "update_file": "Update",
    "edit_file": "Update",
    "grep": "Grep",
    "write_file": "Write",
    "glob": "Glob",
    "list_dir": "List_dir",
}
NOT_A_TOOL = "(not a tool)"


def norm(name: str | None) -> str:
    """Tool names across the renames (bash→Bash, read_file→Read, glob→Glob, list_dir→List_dir …). A name that
    is none of metro's and no server's is one row — `(not a tool)`: a degenerate response's leftovers
    (`Bashashort`, `B Russia`, `Bash血的`) were dozens of rows in the calls table (2026-12-12)."""
    name = RENAMES.get((name or "").lower(), name or "?")
    return name if name in TOOLS or name.startswith("mcp__") else NOT_A_TOOL


def target_of(c: Call) -> str | None:
    i = c.input
    return i.get("file_path") or i.get("path") or i.get("notebook_path")


def cmd_category(cmd: str) -> str:
    if CHECK_RE.search(cmd):
        return "check"
    if COMPOUND_RE.search(cmd):
        return "compound"  # its seconds belong to the whole chain, never to one word of it
    if GIT_STATUS_RE.search(cmd):
        return "git-status"
    if CAT_RE.match(cmd):
        return "shell-read"
    if LIST_RE.match(cmd) or re.match(r"^\s*rg\b", cmd):
        return "search/listing"
    return "other"


def step_kind(step: Step) -> str:
    """An API step by what it did: its only call's tool, a check run, or several calls."""
    names = [norm(c.tool) for c in step.calls]
    if not names:
        return "answer" if step.text > 200 else "think-only"
    if len(names) > 1:
        return "multi" if len(set(names)) > 1 else f"multi-{names[0]}"
    if names[0] == "Bash":
        return "check" if CHECK_RE.search(step.calls[0].input.get("command", "")) else "Bash"
    return names[0]


def refusal(text: str) -> str:
    """A refused Update by its words: the reason the tool gave."""
    return (
        "not read first"
        if "not been read" in text
        else "modified since read"
        if "modified since" in text
        else "anchor not found"
        if "not found" in text
        else "other"
    )


def summary(since: str = "", *, verbose: bool = False, root: Path | None = None) -> str:
    """The report `metro stats` prints, as one text."""
    turns: list[dict[str, Any]] = []
    tools, tool_errors, tool_ms = (collections.Counter() for _ in range(3))
    bash_cats, bash_ms = collections.Counter(), collections.Counter()
    shell_reads = 0
    failed_edits: collections.Counter = collections.Counter()
    count = 0
    for path in sessions(since, root):
        count += 1
        records = read_records(path)
        declared = declared_check(records)  # the unchecked-edit warning is said only where a check is named
        for t in turns_of(records, writer_zone(records)):  # not `turns`: that name is the report's own list
            seq = t.calls
            names = [norm(c.tool) for c in seq]
            same = collections.Counter((n, json.dumps(c.input, sort_keys=True)) for n, c in zip(names, seq, strict=True))
            reads = collections.Counter(target_of(c) for c in seq if norm(c.tool) == "Read")
            edits = collections.Counter(target_of(c) for c in seq if norm(c.tool) == "Update")
            check_at = {
                i for i, c in enumerate(seq) if c.is_check or (norm(c.tool) == "Bash" and CHECK_RE.search(c.input.get("command", "")))
            }
            checks = [seq[i] for i in sorted(check_at)]
            # what the live row counts as a check (`recap.unchecked_edit`): the tool's own word, else the command as
            # `Bash` judges it with the declared one — never the loose pattern above, which 59 recorded turns read apart
            passed_at = {
                i
                for i, c in enumerate(seq)
                if c.is_check or (norm(c.tool) == "Bash" and is_check(str(c.input.get("command") or ""), declared))
            }
            for c in seq:
                name = norm(c.tool)
                tools[name] += 1
                tool_ms[name] += c.duration_ms
                tool_errors[name] += c.is_error
                if name == "Bash":
                    cmd = c.input.get("command", "")
                    cat = cmd_category(cmd)
                    bash_cats[cat] += 1
                    bash_ms[cat] += c.duration_ms
                    shell_reads += len(SHELL_READ_RE.findall(cmd))
                elif name == "Update" and c.is_error:
                    failed_edits[refusal(c.result)] += 1
            turns.append(
                {
                    "session": path.stem,
                    "steps": len(t.steps),
                    "in": t.tokens_in,
                    "cache": t.tokens_cached,
                    "out": t.tokens_out,
                    "prompt": t.prompt.replace("\n", " ")[:80],
                    "seconds": t.seconds,
                    "calls": len(seq),
                    "repeated": sum(n - 1 for n in same.values() if n > 1),
                    "rereads": sum(n - 1 for n in reads.values() if n > 1),
                    "errors": sum(1 for c in seq if c.is_error),
                    "checks": len(checks),
                    "check_ms": sum(c.duration_ms for c in checks),
                    "tool_ms": sum(c.duration_ms for c in seq),
                    "read_after_edit": sum(
                        1
                        for i, c in enumerate(seq)
                        if norm(c.tool) == "Update"
                        and any(norm(d.tool) == "Read" and target_of(d) == target_of(c) for d in seq[i + 1 : i + 4])
                    ),
                    "one_read_steps": sum(1 for s in t.steps if len(s.calls) == 1 and norm(s.calls[0].tool) in READS),
                    "one_edit_steps": sum(1 for s in t.steps if len(s.calls) == 1 and norm(s.calls[0].tool) == "Update"),
                    "kinds": collections.Counter(step_kind(s) for s in t.steps),
                    "files_edited": len(edits),
                    "edited": bool(declared) and any(norm(c.tool) in EDITS and not c.is_error for c in seq),
                    "unchecked": bool(declared)
                    and edit_unchecked(
                        (norm(c.tool) in EDITS and not c.is_error, i in passed_at and not c.is_error) for i, c in enumerate(seq)
                    ),
                    "edits_in_often_edited": sum(n for n in edits.values() if n >= 3),
                    "agents": sum(1 for c in seq if norm(c.tool) == "Agent"),
                    "thinking": sum(s.thinking for s in t.steps),
                    "kind": t.kind,
                    "size": t.size,
                }
            )

    def q(xs: list, p: float) -> int:
        return sorted(xs)[min(len(xs) - 1, int(p * len(xs)))] if xs else 0

    def total(key: str) -> int:
        return sum(t[key] for t in turns)

    def pct(part: int, whole: int) -> int:
        return round(100 * part / max(whole, 1))

    lines: list[str] = []
    steps, calls_ = total("steps"), total("calls")
    tokens_in, cached, tokens_out = total("in"), total("cache"), total("out")
    ctx = [t["in"] + t["cache"] for t in turns]
    per_step = sorted(c // max(t["steps"], 1) for c, t in zip(ctx, turns, strict=True))
    lines.append(f"sessions {count} · user turns {len(turns)} · api steps {steps} · tool calls {calls_}")
    wall = total("seconds") / 3600
    lines.append(
        f"tokens: uncached in {tokens_in / 1e6:.1f}M · cached {cached / 1e6:.0f}M · out {tokens_out / 1e6:.2f}M · wall {wall:.1f}h"
    )
    lines.append(f"context per step: median {q(per_step, 0.5) // 1000}k · p90 {q(per_step, 0.9) // 1000}k tokens")
    lines.append("\n== calls by tool (count · errors · total s)")
    for name, n in tools.most_common():
        lines.append(f"  {name:34s} {n:5d} · {tool_errors[name]:3d} · {tool_ms[name] / 1000:6.0f}s")
    lines.append("\n== Bash by category (count · total s)")
    for cat, n in bash_cats.most_common():
        lines.append(f"  {cat:14s} {n:5d} · {bash_ms[cat] / 1000:6.0f}s")
    kinds: collections.Counter = collections.Counter()
    for t in turns:
        kinds.update(t["kinds"])
    lines.append("\n== steps by kind (count · share)")
    for k, n in kinds.most_common():
        lines.append(f"  {k:16s} {n:5d} · {pct(n, steps):4d}%")
    long_ = [t for t in turns if t["steps"] >= 20]
    long_ctx = sum(t["in"] + t["cache"] for t in long_)
    long_steps = sum(t["steps"] for t in long_)
    share = f"{len(long_)} ({pct(len(long_), len(turns))}%)"
    lines.append(f"\nturns ≥ 20 steps: {share} hold {pct(long_steps, steps)}% of the steps, {pct(long_ctx, sum(ctx))}% of the context")
    rereads, after_edit = total("rereads"), total("read_after_edit")
    lines.append(f"re-reads of a file already read in the turn: {rereads} · reads right after an edit of it: {after_edit}")
    lines.append(
        f"steps with one Read/Grep as their only call: {total('one_read_steps')} · with one Update only: {total('one_edit_steps')}"
    )
    often = total("edits_in_often_edited")
    lines.append(
        f"edits: {tools['Update']} Update calls, {often} in files edited 3+ times in their turn ({total('files_edited')} file-turns)"
    )
    check_h = total("check_ms") / 3600e3
    check_share = pct(total("check_ms"), total("tool_ms"))
    errors, agents = total("errors"), total("agents")
    lines.append(f"checks: {total('checks')} runs · {check_h:.2f}h = {check_share}% of tool time · errors {errors} · Agent {agents}")
    lines.append(f"checks per 100 steps: {100 * total('checks') / max(steps, 1):.0f}")
    lines.append(
        f"edits unchecked: {total('unchecked')} of {total('edited')} turns that edited ended with the last edit "
        "unchecked — sessions that name a check; the closing row's count (`recap.UNCHECKED`)"
    )
    by_kind: dict[tuple[str, str], list[int]] = collections.defaultdict(list)
    for t in turns:
        if t["kind"]:
            by_kind[(t["kind"], t["size"])].append(t["steps"])
    if by_kind:  # the `turn_kind` records (2026-12-08): what each turn was asked to be, so a kind can be counted
        kinded = sum(len(v) for v in by_kind.values())
        lines.append(f"\n== by the turn's kind and size, as asked (median steps · turns) — {kinded} of {len(turns)} turns kinded")
        for (kind, size), xs in sorted(by_kind.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            lines.append(f"  {kind:12} {size:7} · median {q(xs, 0.5):3} steps · {len(xs)} turns")
    lines.append(
        f"reads: {tools['Read']} Read calls · {shell_reads} range prints of a source file through the shell "
        f"({pct(shell_reads, tools['Read'] + shell_reads)}% of both)"
    )
    kinds_ = " · ".join(f"{n} {k}" for k, n in failed_edits.most_common())
    failed_n = sum(failed_edits.values())
    lines.append(f"failed edits: {failed_n} of {tools['Update']} Update calls ({pct(failed_n, tools['Update'])}%) — {kinds_}")
    lines.append(f"thinking {total('thinking') / 1e6:.1f}M chars")
    lines.append("\n== the heaviest turns (steps · calls · checks · re-reads · read-after-edit · errors · minutes · prompt)")
    for t in sorted(turns, key=lambda t: -t["steps"])[:15]:
        counts = f"{t['steps']:3d} · {t['calls']:3d} · {t['checks']:2d} · {t['rereads']:2d} · {t['read_after_edit']:2d} · {t['errors']:2d}"
        lines.append(f"  {counts} · {t['seconds'] / 60:5.1f} · {t['prompt'][:60]}")
    if verbose:
        lines.append("\n== every turn (steps calls checks rereads read-after-edit one-read one-edit errors agents unchecked · prompt)")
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
                int(t["unchecked"]),
            )
            lines.append("  " + " ".join(f"{v:3d}" for v in row) + f" · {t['prompt'][:70]}")
    return "\n".join(lines) + "\n"
