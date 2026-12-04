"""The turn's recap: what its tool calls did, as one dim line a kind — the ledger under the usage line.

The transcript knows better than the model does: every `ToolUseBlock` and its `ToolResultBlock`
(the tool's own `summary`, `is_error`) say which files moved and by how much, which commands ran,
what the checks said, what reached the outside (MCP, by server), how many sub-agents went out.
The model's answer carries the meaning; this is the facts, scannable without re-reading the prose.
A prose-only turn has no recap line (nothing to list). Pure text: no terminal, no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from metro.types import Message, Role, ToolResultBlock, ToolUseBlock, is_prompt

FILES = frozenset({"Write", "Update"})
IGNORED = frozenset({"Read", "list_dir", "glob", "Grep", "Skill"})  # looked, touched nothing
CHECK = re.compile(r"\b(make\s+(?:check|fast|test|lint)|pytest|uv\s+run\s+pytest|ruff)\b")
MCP = re.compile(r"^mcp__([a-z0-9_-]+)__", re.IGNORECASE)
_COUNT = re.compile(r"\(\+?(\d+) -(\d+)\)|\(([^()]*?)\+(\d+) -(\d+)\)")


def _pairs(messages: Sequence[Message]) -> list[tuple[ToolUseBlock, ToolResultBlock | None]]:
    """Every tool use of the turn with its result (the next user message's block of the same id)."""
    uses: list[ToolUseBlock] = []
    results: dict[str, ToolResultBlock] = {}
    for m in messages:
        for b in m.content:
            if isinstance(b, ToolUseBlock):
                uses.append(b)
            elif isinstance(b, ToolResultBlock):
                results[b.tool_use_id] = b
    return [(u, results.get(u.id)) for u in uses]


def _file_change(name: str, summary: str) -> tuple[str, str]:
    """(`path`, `+N -M`) from a write tool's summary: `Updated x.py (+3 -1)`, `Created x (12 lines)`.
    The summary names the path too: it stands in when the input's is empty (a schema of another
    name — Claude Code's `file_path`)."""
    path = str(name or "").strip()
    if not path:
        # only a summary that names the file stands in (`Updated x.py`, `Created x`); any other
        # first word is not a path (a fake tool's "Wrote" became `files: Wrote`)
        named = re.match(r"(?:Updated|Created) (.+?)(?: \(|$)", summary)
        path = named.group(1) if named else ""
    m = _COUNT.search(summary)
    if m:
        return path, f"+{m.group(1) or m.group(4)} -{m.group(2) or m.group(5)}"
    m2 = re.search(r"\((\d+) lines?\)", summary)
    if m2:
        return path, f"+{m2.group(1)}"
    return path, ""


def recap_lines(messages: Sequence[Message]) -> list[str]:
    """One line per kind of thing the turn did, only the kinds that occurred — `files: …`,
    `bash: …`, `checks: …`, `mcp: …`, `agents: …`. Empty for a turn that only talked."""
    files: list[str] = []
    bash: list[str] = []
    checks: list[str] = []
    mcp: dict[str, int] = {}
    agents = 0
    errors = 0
    for use, res in _pairs(messages):
        summary = res.summary if res and res.summary else (res.content.splitlines()[0] if res and res.content else "")
        failed = bool(res and res.is_error)
        if failed:
            errors += 1
        if use.name in FILES:
            path, delta = _file_change(str(use.input.get("path", "")), summary)
            if "(no changes)" in summary or not path:
                continue  # nothing moved, or nothing names what did
            files.append(f"{path} ({delta})" if delta else path)
        elif use.name == "Bash":
            cmd = str(use.input.get("command", "")).strip().split("\n")[0]
            head = cmd.split()[0] if cmd.split() else "?"
            if CHECK.search(cmd):
                checks.append(("✓ " if not failed else "✗ ") + cmd[:60])
            else:
                bash.append(head + (" ✗" if failed else ""))
        elif use.name == "Agent":
            agents += 1
        elif (match := MCP.match(use.name)) is not None:
            server = match.group(1)
            mcp[server] = mcp.get(server, 0) + 1
        elif use.name not in IGNORED:
            bash.append(use.name + (" ✗" if failed else ""))  # an unknown tool counts as an action
    out: list[str] = []
    if files:
        # the names while they are few (a small turn's files are the point); a count past that — a
        # list of ten paths is no recap (the user: "too big with all filenames", 2026-12-04)
        out.append("files: " + (", ".join(files) if len(files) <= 3 else f"{len(files)} files"))
    if checks:
        out.append("checks: " + " · ".join(checks))
    if bash:
        counts: dict[str, int] = {}
        for head in bash:
            counts[head] = counts.get(head, 0) + 1
        out.append("bash: " + ", ".join(f"{k} ×{v}" if v > 1 else k for k, v in counts.items()))  # noqa: RUF001 — the count glyph is intentional
    if mcp:
        out.append("mcp: " + " · ".join(f"{k} {v}" for k, v in mcp.items()))
    if agents:
        out.append(f"agents: {agents}")
    if errors:
        out.append(f"errors: {errors}")
    return out


def turn_recaps(messages: Sequence[Message]) -> dict[int, list[str]]:
    """Each turn's recap by the index of its last assistant message — the usage line's key, so the
    renderers draw the two together. A turn is prompt-to-prompt (`is_prompt`, the renderers'
    boundary); a turn that only talked has no entry."""
    out: dict[int, list[str]] = {}
    turn: list[Message] = []
    last_i: int | None = None
    for i, m in enumerate(messages):
        if is_prompt(m):
            if last_i is not None:
                lines = recap_lines(turn)
                if lines:
                    out[last_i] = lines
            turn, last_i = [], None
            continue
        turn.append(m)
        if m.role is Role.ASSISTANT and not any(isinstance(b, ToolUseBlock) for b in m.content):
            last_i = (
                i  # the turn's answer, never a call: a call's message is the recap of nothing yet (the user: "after every tool invocation")
            )
    if last_i is not None:
        lines = recap_lines(turn)
        if lines:
            out[last_i] = lines
    return out
