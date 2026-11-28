"""Permission policy: deny rules > allow rules > session grants > class default.

Pure and testable — the frontend injects the interactive ask. "The model proposes, code decides
the risk": a bash allow-prefix must cover *every* `&&`/`||`/`;`/`|` segment, a deny prefix any one.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterable, Sequence
from typing import Any

from metro.tools import Tool, ToolContext
from metro.types import Allow, Ask, Decision, Deny, ToolCall, preview_of

_SEG_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S*)\s+")


def segments(command: str) -> list[str]:
    """Split a shell command into the segments an allow/deny prefix is checked against."""
    out: list[str] = []
    for seg in _SEG_SPLIT.split(" ".join(command.split())):
        seg = seg.strip().strip("({)}").strip()
        while True:
            m = _ASSIGN_RE.match(seg)
            if not m:
                break
            seg = seg[m.end() :]
        if seg:
            out.append(seg)
    return out


def _prefix_match(segment: str, prefix: str) -> bool:
    p = prefix.strip()
    return bool(p) and (segment == p or segment.startswith(p + " "))


def _name_match(name: str, patterns: Iterable[str]) -> bool:
    return any(name == pat or fnmatch.fnmatchcase(name, pat) for pat in patterns)


class PermissionPolicy:
    def __init__(
        self,
        *,
        mode: str = "ask",
        allow_tools: Sequence[str] = (),
        ask_tools: Sequence[str] = (),
        deny_tools: Sequence[str] = (),
        allow_paths: Sequence[str] = (),
        allow_bash: Sequence[str] = (),
        deny_bash: Sequence[str] = (),
        trust: dict[str, str] | None = None,
    ) -> None:
        self.mode = mode
        self.allow_tools = list(allow_tools)
        self.ask_tools = list(ask_tools)
        self.deny_tools = list(deny_tools)
        self.allow_paths = [os.path.expanduser(p) for p in allow_paths]
        self.allow_bash = list(allow_bash)
        self.deny_bash = list(deny_bash)
        self.trust = dict(trust or {})
        self.session_grants: set[str] = set()

    def decide(self, call: ToolCall, tool: Tool, ctx: ToolContext) -> Decision:
        if self.mode == "yolo":
            return Allow("yolo")
        name = tool.name
        if _name_match(name, self.deny_tools):
            return Deny("denied by rule (tool)")
        if name == "bash":
            return self._decide_bash(call)
        if name in ("write_file", "edit_file") and self._path_allowed(call, ctx):
            return Allow("rule")
        if _name_match(name, self.allow_tools):
            return Allow("rule")
        if name in self.session_grants:
            return Allow("session")
        if name.startswith("mcp__"):
            return self._decide_mcp(call, tool)
        if _name_match(name, self.ask_tools):
            return Ask(preview_of(name, call.input))
        if tool.is_read_only:
            return Allow("default")
        return Ask(preview_of(name, call.input))

    def _decide_bash(self, call: ToolCall) -> Decision:
        command = " ".join(str(call.input.get("command", "")).split())
        segs = segments(command)
        if any(_prefix_match(s, d) for d in self.deny_bash for s in segs):
            return Deny("denied by rule (bash command matches a deny prefix)")
        if segs and all(any(_prefix_match(s, a) for a in self.allow_bash) for s in segs):
            return Allow("rule")
        if command in self.session_grants:
            return Allow("session")
        return Ask(command)

    def _path_allowed(self, call: ToolCall, ctx: ToolContext) -> bool:
        target, _ = ctx.resolve_write(str(call.input.get("path", "")))
        return target is not None and any(fnmatch.fnmatch(str(target), p) for p in self.allow_paths)

    def _decide_mcp(self, call: ToolCall, tool: Tool) -> Decision:
        # mcp__<server>__<tool>; trust = all -> allow, none -> deny, read_only/None -> by annotation
        parts = call.name.split("__")
        server = parts[1] if len(parts) >= 3 else ""
        level = self.trust.get(server)
        if level == "all":
            return Allow("rule")
        if level == "none":
            return Deny("MCP server is not trusted (trust = none)")
        if tool.is_read_only:
            return Allow("default")
        return Ask(preview_of(call.name, call.input))

    def grant(self, call: ToolCall) -> None:
        """`a` (always, this session): the exact bash command, or the tool name."""
        if call.name == "bash":
            self.session_grants.add(" ".join(str(call.input.get("command", "")).split()))
        else:
            self.session_grants.add(call.name)

    def describe(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "session_grants": sorted(self.session_grants),
            "allow_bash": self.allow_bash,
            "deny_bash": self.deny_bash,
            "allow_tools": self.allow_tools,
            "ask_tools": self.ask_tools,
            "deny_tools": self.deny_tools,
            "allow_paths": self.allow_paths,
        }
