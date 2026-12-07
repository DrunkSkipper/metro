"""Permission policy: deny rules > allow rules > session grants > class default.

Pure and testable — the frontend injects the interactive ask. "The model proposes, code decides
the risk": a bash allow-prefix must cover *every* shell segment, a deny prefix any one (including
the inside of `$(...)`/backticks), and a command using constructs a prefix cannot reason about
(command substitution, backticks, redirection, background jobs, newlines) is never auto-allowed —
by a configured prefix or by one `a` granted for the session alike; an exact grant is the one
way around it.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterable, Sequence
from typing import Any

from metro.auto_mode import AutoModeClassifier
from metro.tools import Tool, ToolContext, always_asks, read_only_call
from metro.types import Allow, Ask, Decision, Deny, ToolCall, preview_of

_SEPARATORS = re.compile(r"&&|\|\||;|\n|\r|&|\|")
_QUOTES = "'\""
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S*)\s+")


def _escaped(text: str, i: int) -> bool:
    backslashes = 0
    j = i - 1
    while j >= 0 and text[j] == "\\":
        backslashes += 1
        j -= 1
    return backslashes % 2 == 1


def _split_outside_quotes(text: str) -> list[tuple[str, bool]]:
    """(token, is_separator) pairs; separators inside quotes are plain text."""
    out: list[tuple[str, bool]] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote and not _escaped(text, i):
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch in _QUOTES and not _escaped(text, i):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < len(text):
            buf.append(text[i : i + 2])
            i += 2
            continue
        m = _SEPARATORS.match(text, i)
        if m:
            if buf:
                out.append(("".join(buf), False))
            out.append((m.group(0), True))
            buf = []
            i = m.end()
            continue
        buf.append(ch)
        i += 1
    if buf:
        out.append(("".join(buf), False))
    return out


def _outside_quotes(text: str, opaque: str = _QUOTES) -> str:
    """The command with quoted text removed; `opaque` = quote chars that suppress expansion."""
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote and not _escaped(text, i):
                quote = None
        elif ch in opaque and not _escaped(text, i):
            quote = ch
        elif ch == "\\" and i + 1 < len(text) and text[i + 1] in "&<>|;":
            i += 2  # an escaped operator is a literal character
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def segments(command: str) -> list[str]:
    """Shell segments an allow/deny prefix is checked against (quote-aware; newlines separate)."""
    out: list[str] = []
    for token, is_sep in _split_outside_quotes(command):
        if is_sep:
            continue
        seg = " ".join(token.strip().strip("({)}").strip().split())
        while True:
            m = _ASSIGN_RE.match(seg)
            if not m:
                break
            seg = seg[m.end() :]
        if seg:
            out.append(seg)
    return out


def substitution_bodies(command: str) -> list[str]:
    """Text inside $(...) and backticks — deny prefixes are checked against it too.

    Only single quotes suppress expansion, so double-quoted text is scanned as well.
    """
    bodies: list[str] = []
    depth = 0
    start = -1
    in_single = False
    i = 0
    while i < len(command):
        ch = command[i]
        if in_single:
            if ch == "'" and not _escaped(command, i):
                in_single = False
            i += 1
            continue
        if ch == "'" and not _escaped(command, i):
            in_single = True
        elif command.startswith("$(", i):
            if depth == 0:
                start = i + 2
            depth += 1
            i += 2
            continue
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0:
                bodies.append(command[start:i])
        elif ch == "`":
            end = command.find("`", i + 1)
            if end > 0:
                bodies.append(command[i + 1 : end])
                i = end + 1
                continue
        i += 1
    return bodies


def complexities(command: str) -> list[str]:
    """Shell constructs a prefix rule cannot reason about; any of them forbids auto-allow."""
    found: list[str] = []
    if "$(" in _outside_quotes(command, opaque="'"):
        found.append("command substitution")
    if "`" in _outside_quotes(command, opaque="'"):
        found.append("backticks")
    bare = _outside_quotes(command)
    if "<" in bare or ">" in bare:
        found.append("redirection")
    if "&" in bare.replace("&&", ""):
        found.append("background job")
    if "\n" in command or "\r" in command:
        found.append("newline")
    return found


def _prefix_match(segment: str, prefix: str) -> bool:
    p = prefix.strip()
    return bool(p) and (segment == p or segment.startswith(p + " "))


def _name_match(name: str, patterns: Iterable[str]) -> bool:
    return any(name == pat or fnmatch.fnmatchcase(name, pat) for pat in patterns)


# wrappers whose subcommand is the decision: `git push` is not `git status`, `uv add` is not `uv run`
_WRAPPERS = frozenset("git uv pip pip3 npm pnpm yarn bun cargo docker docker-compose kubectl brew go poetry gh apt systemctl".split())
# a directory change or a shell keyword: a segment that starts with one is not a program to grant
_NOT_A_PROGRAM = frozenset("cd pushd popd for while until if then else do done fi { ( [ [[ true false :".split())
_PROGRAM = re.compile(r"[A-Za-z_][\w.+-]*")


def always_prefix(command: str) -> str:
    """What `a` (always) grants for a bash command — Claude Code's "don't ask again for commands
    that start with …": the first word of its first segment that is a plain command (`rm tests/x
    && git status` → `rm`), or two when the first is a wrapper whose subcommand is the decision
    (`git push`, `uv add`). A directory change, a shell keyword or a `VAR=$(…)` line is skipped:
    there is nothing to grant in them. "" when no segment qualifies (the exact command is)."""
    for seg in segments(command):
        words = seg.split()
        if not words or not _PROGRAM.fullmatch(words[0]) or words[0] in _NOT_A_PROGRAM:
            continue
        return f"{words[0]} {words[1]}" if words[0] in _WRAPPERS and len(words) > 1 else words[0]
    return ""


def _resolved_pattern(pattern: str) -> str:
    """An `allow_paths` pattern is matched against resolved targets, so its literal prefix is
    resolved too: `/tmp/*` is `/private/tmp/*` on macOS, where /tmp is a symlink. A relative
    pattern is left as it is."""
    first = re.search(r"[*?\[]", pattern)
    head = pattern[: first.start() if first else len(pattern)].rstrip("/")
    return os.path.realpath(head) + pattern[len(head) :] if os.path.isabs(head) else pattern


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
        self.allow_paths = [_resolved_pattern(os.path.expanduser(p)) for p in allow_paths]
        self.allow_bash = list(allow_bash)
        self.deny_bash = list(deny_bash)
        self.trust = dict(trust or {})
        self.session_grants: set[str] = set()
        self.session_allow_bash: list[str] = []  # what `a` granted as prefixes (`always_prefix`)
        self.auto: AutoModeClassifier | None = None  # attached by build_runtime; None = no classifier

    async def decide_async(self, call: ToolCall, tool: Tool, ctx: ToolContext, request: str = "") -> Decision:
        """Static rules first; in auto mode the remaining "ask" goes to the classifier — whose own
        "ask" (unsure, or the classifier unreachable) carries its reason to the user. Its verdict
        passes as it is: an allow runs, a deny ends the call, an ask asks.

        **A deny is a deny, whatever its reason says.** A first cut read a deny whose reason deferred
        to the user as an ask; live, the fast model kept writing deny with "user's call" for a
        force-push, and the rule would have turned that refusal into a question (2026-12-07). The
        model's label is fixed in its prompt (`CLASSIFIER_PROMPT`: deny means "must not run", never
        "the user should decide"), not re-read from its prose."""
        d = self.decide(call, tool, ctx)
        if isinstance(d, Ask) and self.mode == "auto" and self.auto is not None:
            verdict = await self.auto.classify(call, tool, ctx, request)
            if verdict.decision == "allow":
                return Allow("auto", verdict.reason)
            if verdict.decision == "deny":
                return Deny(f"auto mode: {verdict.reason}" if verdict.reason else "auto mode denied")
            return Ask(d.preview, verdict.reason)
        return d

    def decide(self, call: ToolCall, tool: Tool, ctx: ToolContext) -> Decision:
        if always_asks(tool, call.input) and self.mode != "read-only" and not _name_match(tool.name, self.allow_tools):
            # `Git`'s `push`: asks in every mode but read-only (which denies without prompting), under any
            # session grant — publishing is the user's call every time (their rule); only their own explicit
            # `allow_tools` entry stands over it. Before the mode: yolo does not publish for them.
            return Ask(preview_of(tool.name, call.input))
        if self.mode == "yolo":
            return Allow("yolo")
        if self.mode == "read-only":
            return Allow("read-only") if read_only_call(tool, call.input) else Deny("read-only mode")
        name = tool.name
        if _name_match(name, self.deny_tools):
            return Deny("denied by rule (tool)")
        if name == "Bash":
            return self._decide_bash(call)
        if name in ("Write", "Update") and self._path_allowed(call, ctx):
            return Allow("rule")
        if _name_match(name, self.allow_tools):
            return Allow("rule")
        if name in self.session_grants:
            return Allow("session")
        if name.startswith("mcp__"):
            return self._decide_mcp(call, tool)
        if _name_match(name, self.ask_tools):
            return Ask(preview_of(name, call.input))
        if read_only_call(tool, call.input):
            return Allow("default")
        return Ask(preview_of(name, call.input))

    def _decide_bash(self, call: ToolCall) -> Decision:
        raw = str(call.input.get("command", ""))
        command = " ".join(raw.split())
        segs = segments(raw)
        inner = [s for body in substitution_bodies(raw) for s in segments(body)]
        if any(_prefix_match(s, d) for d in self.deny_bash for s in [*segs, *inner]):
            return Deny("denied by rule (bash command matches a deny prefix)")
        simple = not complexities(raw)
        if simple and segs:
            by_rule = [any(_prefix_match(s, a) for a in self.allow_bash) for s in segs]
            if all(by_rule):
                return Allow("rule")
            # a session prefix adds to the configured ones: every segment still needs one of either
            if self.session_allow_bash and all(
                ok or any(_prefix_match(s, a) for a in self.session_allow_bash) for ok, s in zip(by_rule, segs, strict=True)
            ):
                return Allow("session")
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
        if read_only_call(tool, call.input):
            return Allow("default")
        return Ask(preview_of(call.name, call.input))

    def grant(self, call: ToolCall) -> None:
        """`a` (always, this session). A bash command is granted exactly — and its `always_prefix`
        (`rm`, `git push`) becomes a session allow-prefix, so a later simple command made of it
        and other allowed segments runs unasked, while a compound with anything else or a
        substitution still asks. Any other tool is granted by name."""
        if call.name == "Bash":
            raw = str(call.input.get("command", ""))
            self.session_grants.add(" ".join(raw.split()))
            prefix = always_prefix(raw)
            if prefix and prefix not in self.session_allow_bash:
                self.session_allow_bash.append(prefix)
        else:
            self.session_grants.add(call.name)

    def always_hint(self, call: ToolCall) -> str:
        """What `a` will grant, for the question's wording: the Bash prefix (`rm`, `git push`) or
        "" — the exact command only, or the tool by name."""
        if call.name != "Bash":
            return ""
        return always_prefix(str(call.input.get("command", "")))

    def describe(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "session_grants": sorted(self.session_grants),
            "session_allow_bash": list(self.session_allow_bash),
            "allow_bash": self.allow_bash,
            "deny_bash": self.deny_bash,
            "allow_tools": self.allow_tools,
            "ask_tools": self.ask_tools,
            "deny_tools": self.deny_tools,
            "allow_paths": self.allow_paths,
        }
