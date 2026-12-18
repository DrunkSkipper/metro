"""Tool protocol, context, registry and shared helpers. The model proposes; tools execute.

Risk classes drive permission defaults: read-only tools run without asking and may run concurrently.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from textwrap import dedent
from typing import Any, Protocol, runtime_checkable

from metro.types import QuestionSpec, ToolOutput, ToolSpec

_LINE = re.compile(r"[^\n\r]*\S[^\n\r]*")  # a non-blank line
_INT = re.compile(r"[+-]?\d+\Z")
_FLOAT = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\Z")


def summary_of(content: str, width: int = 160) -> str:
    """The first two non-blank lines of a tool's output for the frontends, one under the other,
    dedented and with spaces for tabs (Read's `N<TAB>line`), each cut to `width` — what a
    tool leaves to the loop when it declares no `summary`. Found by a scan that stops at the
    second: a capture of a few MiB costs its first lines, not a split of the whole."""
    lines = [m.group().expandtabs(4) for m in islice(_LINE.finditer(content), 2)]
    if not lines:
        return "(empty)"
    return "\n".join(ln if len(ln) <= width else ln[: width - 1] + "…" for ln in dedent("\n".join(lines)).split("\n"))


def truncate(text: str, limit: int) -> tuple[str, bool]:
    """Head 80% + marker + tail 20%; returns (text, was_truncated)."""
    if len(text) <= limit:
        return text, False
    head = int(limit * 0.8)
    tail = limit - head
    omitted = len(text) - head - tail
    return text[:head] + f"\n… [{omitted} chars truncated] …\n" + text[-tail:], True


def schema(properties: dict[str, Any], required: Sequence[str], description: str = "") -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
        **({"description": description} if description else {}),
    }


@dataclass(slots=True)
class Probe:
    exists: bool
    is_dir: bool
    is_file: bool
    size: int = 0
    mtime: float = 0.0


async def probe(path: Path) -> Probe:
    """One stat() for the async tools (keeps the event loop free for the status line)."""

    def _stat() -> Probe:
        try:
            st = path.stat()
        except OSError:
            return Probe(False, False, False)
        return Probe(True, path.is_dir(), path.is_file(), st.st_size, st.st_mtime)

    return await asyncio.to_thread(_stat)


_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def coerce_args(tool: Tool, args: Any) -> Any:
    """`args` with a number or a boolean the model wrote as text (`"10"`, `"true"`) in the type its property
    declares: a new dict when one changed, `args` itself when none did — a call's dict is its transcript block's
    too, left as sent. 2026-12-18: an MCP server's integer `offset`/`limit` came as strings and was refused a
    whole session long; the same evening `poll_telegram`'s `busy` came as `"true"`."""
    if not isinstance(args, dict):
        return args
    props = tool.input_schema.get("properties", {})
    fixed: dict[str, Any] | None = None
    for key, spec in props.items():
        value = args.get(key)
        declared = spec.get("type") if isinstance(spec, dict) else None
        if not isinstance(value, str) or not isinstance(declared, str):
            continue
        text = value.strip()
        if declared == "boolean" and text.lower() in ("true", "false"):
            fixed = dict(args) if fixed is None else fixed
            fixed[key] = text.lower() == "true"
            continue
        number: int | float | None = None
        if declared == "integer" and _INT.match(text):
            number = int(text)
        elif declared == "number":
            number = int(text) if _INT.match(text) else float(text) if _FLOAT.match(text) else None
        if number is not None:
            fixed = dict(args) if fixed is None else fixed
            fixed[key] = number
    return args if fixed is None else fixed


def validate_args(tool: Tool, args: Any) -> str | None:
    """Required keys + basic JSON-Schema type check on untrusted model output."""
    if not isinstance(args, dict):
        return f"tool input is not an object: {args!r}"
    args = coerce_args(tool, args)
    props = tool.input_schema.get("properties", {})
    required = tool.input_schema.get("required", [])
    missing = [k for k in required if k not in args]
    if missing:
        return f"missing required argument(s): {', '.join(missing)}"
    for key, spec in props.items():
        if not isinstance(spec, dict):
            continue
        value = args.get(key)
        declared = spec.get("type", "")
        union = declared if isinstance(declared, list) else [declared]
        if value is None:
            if key in required:  # models send null for "use the default" on optional arguments
                return f"argument '{key}' must not be null"
            continue
        checks = [_TYPES.get(t) for t in union]
        if any(checks) and not any(isinstance(value, t) for t in checks if t):
            wanted = "/".join(map(str, union))
            return f"argument '{key}' must be {wanted}, got {type(value).__name__}"
        enum = spec.get("enum")
        if value is not None and isinstance(enum, list) and value not in enum:
            return f"argument '{key}' must be one of {enum}"
    return None


@dataclass
class ToolContext:
    root: Path
    write_roots: list[Path] = field(default_factory=list)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    read_files: dict[Path, float] = field(default_factory=dict)  # resolved path -> mtime at read
    read_texts: dict[Path, str] = field(default_factory=dict)  # …and the text as read: a refusal says what changed
    skills: Any = None  # SkillRegistry
    env: dict[str, Any] = field(default_factory=dict)
    deny_paths: tuple[str, ...] = ()  # `permissions.deny_paths`, resolved: paths kept from the model — a sweep leaves them out (`denied`)

    def resolve_read(self, arg: str) -> Path:
        p = Path(arg).expanduser()
        return p if p.is_absolute() else (self.root / p)

    def resolve_write(self, arg: str) -> tuple[Path | None, str | None]:
        """Confine writes to the write roots (cwd, the memory dir, /tmp, metro's own config entries
        under its home and its own checkout — `app.project_roots`)."""
        p = Path(arg).expanduser()
        if not p.is_absolute():
            p = self.root / p
        try:
            target = p.resolve()
        except OSError:
            return None, f"cannot resolve path: {arg}"
        for root in self.write_roots:
            try:
                if target.is_relative_to(root.resolve()):
                    return target, None
            except OSError:
                continue
        # the roots are named: a memory directory that moved left a session's prompt pointing at the old
        # one, and the refusal alone could not say where to write instead (pt-ngfw, 2026-12-11)
        return None, "path escapes the write roots: {} — writable: {}".format(arg, ", ".join(map(str, self.write_roots)))

    def denied(self, arg: str) -> str | None:
        """The pattern a path — as a tool's argument names it — is kept from the model by, if any."""
        return denied_path(self.resolve_read(arg), self.deny_paths) if self.deny_paths else None


def glob_head(path: str) -> str:
    """What precedes the first glob character in a path or a pattern (the whole of it without one)."""
    m = re.search(r"[*?\[]", path)
    return path[: m.start() if m else len(path)]


def denied_path(target: Path | str, patterns: Sequence[str]) -> str | None:
    """The pattern a path is kept from the model by (`permissions.deny_paths`), or None. A pattern names a file
    or a directory — a directory its whole tree — and the path is resolved first, so a symlink is followed:
    `/tmp/k` → `~/.ssh/id_rsa` is the key. The patterns come resolved as `allow_paths`' do."""
    real = os.path.realpath(str(target))
    for pattern in patterns:
        head = pattern.rstrip("/")
        if fnmatch.fnmatch(real, head) or fnmatch.fnmatch(real, f"{head}/*"):
            return pattern
    return None


@runtime_checkable
class Tool(Protocol):
    name: str
    description: str
    input_schema: dict[str, Any]
    is_read_only: bool

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput: ...


def read_only_call(tool: Tool, args: dict[str, Any]) -> bool:
    """Is this *call* read-only? A tool with mixed operations (git: `status` reads, `push` does not)
    declares them with `is_read_only_call(args)`; one without it is read-only as a whole or not at
    all. The one answer the policy, the loop's parallel grouping and the sub-agent's tool view share
    (2026-12-06) — never three readings of `is_read_only` drifting apart."""
    fn = getattr(tool, "is_read_only_call", None)
    return bool(fn(args)) if callable(fn) else bool(tool.is_read_only)


def always_asks(tool: Tool, args: dict[str, Any]) -> bool:
    """Does this *call* ask whatever the rules and grants say? A tool declares its own with
    `always_asks(args)`: `Git`'s `fetch`, `pull` and `push` — what reaches the upstream is the user's
    call every time (METRO.md 2026-12-06), so no session grant covers it — and `Bash`'s `!host …`
    (leaving the sandbox). Only an explicit allow rule (`allow_tools`) may still stand over it: that is
    the user's own writing."""
    fn = getattr(tool, "always_asks", None)
    return bool(fn(args)) if callable(fn) else False


def asks_question(tool: Tool, args: dict[str, Any]) -> QuestionSpec | None:
    """Does this *call* ask the user a question? A tool declares it with `question(args)`, as `Git`
    declares its read-only operations (`read_only_call`): the loop asks before the step's other tools
    begin, and a sub-agent is not offered a tool that has it — never a tool named for it."""
    fn = getattr(tool, "question", None)
    return fn(args) if callable(fn) and isinstance(args, dict) else None


def exits_plan(tool: Tool) -> bool:
    """Does this tool end plan mode when its question is approved? Declared with `exits_plan`, as `question`
    declares the asking: the loop reads the capability, never a name — and a sub-agent is not offered it."""
    return bool(getattr(tool, "exits_plan", False))


def session_only(tool: Tool) -> bool:
    """A tool the session's main loop alone offers (declared with `session_only`): its subject is the
    session's — `Task` lists and stops the *parent's* background tasks, so a sub-agent's `Task(stop)` would
    end a task it never started, and a side loop has no task of its own to follow. Read by every fresh
    loop built from the session's tools (`tools.agent`, `/init`'s reader), never a name."""
    return bool(getattr(tool, "session_only", False))


def local_call(tool: Tool, args: dict[str, Any]) -> bool:
    """Is this *call* a local change — one that runs unasked? A tool whose operations are neither reads
    nor the user's call declares them with `is_local_call(args)`, as it declares its reads: `Git`'s
    `add`, `commit`, `checkout`, `stash` and a branch made (the user, 2026-12-09: "Worktree can be
    changed w/o ask"). Not a read — a sub-agent's view refuses it, read-only and plan modes deny it;
    in the other modes the policy allows it as a class default, under an explicit `ask_tools` rule."""
    fn = getattr(tool, "is_local_call", None)
    return bool(fn(args)) if callable(fn) else False


def runs_where(tool: Tool, args: dict[str, Any], ctx: ToolContext) -> str:
    """Where this *call* runs, in a line for the auto-mode classifier's prompt (`AutoModeClassifier._prompt`):
    `Bash` declares it with `runs_where(args, ctx)` — the sandbox, or the host and why. "" for a tool
    that does not say: the classifier judges that one by the rules alone."""
    fn = getattr(tool, "runs_where", None)
    return str(fn(args, ctx)) if callable(fn) else ""


DEFERRED_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}, "required": []}  # a deferred tool's, on the wire


def schema_chars(tool: Tool) -> int:
    """A tool's input schema as the request carries it, in chars: what `[mcp] defer_tools` defers by."""
    return len(json.dumps(tool.input_schema, separators=(",", ":")))


class ReadOnlyView:
    """A mixed tool as a sub-agent sees it: its read-only operations run, every other one is refused
    before it reaches the tool — a sub-agent gets read-only tools only (`Agent`), and `git push` is not
    read-only whatever the mode. Holds the real tool: same name, same schema, so the model is offered
    the same contract."""

    def __init__(self, tool: Tool) -> None:
        self._tool = tool

    @property
    def name(self) -> str:
        return self._tool.name

    @property
    def description(self) -> str:
        return self._tool.description

    @property
    def input_schema(self) -> dict[str, Any]:
        return self._tool.input_schema

    is_read_only = False  # as a whole it is not: read_only_call decides per call

    def is_read_only_call(self, args: dict[str, Any]) -> bool:
        return read_only_call(self._tool, args)

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        if not read_only_call(self._tool, args):
            what = args.get("operation", "this operation")
            refused = f"{self.name}: {what} is not a read-only operation — a sub-agent may only read"
            return ToolOutput(refused, True, summary="refused: not read-only")
        return await self._tool.run(args, ctx)


class ToolRegistry:
    def __init__(self, tools: Sequence[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {t.name: t for t in tools}

    def add(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def discard_prefix(self, prefix: str) -> int:
        """Drop every tool whose name starts with `prefix` (`mcp__<server>__`): a server's wrappers
        hold its client, and after a reload that client is closed. How many went."""
        gone = [n for n in self._tools if n.startswith(prefix)]
        for n in gone:
            del self._tools[n]
        return len(gone)

    def discard(self, name: str) -> bool:
        """Drop one tool by name (`app.Runtime._register_mcp`: the resource tools go when no server has
        resources left). Whether it was there."""
        return self._tools.pop(name, None) is not None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def specs(self) -> list[ToolSpec]:
        # sorted by name: a deterministic tool order keeps the cached prefix stable
        return [
            ToolSpec(t.name, t.description, DEFERRED_SCHEMA if getattr(t, "deferred", False) else t.input_schema)
            for _, t in sorted(self._tools.items())
        ]

    def deferred(self) -> list[str]:
        """The tools on the wire without their arguments (`deferred` on the tool — `app.Runtime._register_mcp`), by name."""
        return sorted(n for n, t in self._tools.items() if getattr(t, "deferred", False))

    def weight(self) -> dict[str, int]:
        """What the wire's list weighs, for the `tool_weight` record: how many tools, their chars as sent
        (`to_sdk_tools`' shape: name, description, schema), and how many ride deferred."""
        specs = self.specs()
        return {
            "tools": len(specs),
            "chars": sum(len(s.name) + len(s.description) + len(json.dumps(s.input_schema, separators=(",", ":"))) for s in specs),
            "deferred": sum(1 for t in self._tools.values() if getattr(t, "deferred", False)),
        }

    def __len__(self) -> int:
        return len(self._tools)

    def __iter__(self):
        return iter(self._tools.values())


__all__ = [
    "DEFERRED_SCHEMA",
    "Probe",
    "ReadOnlyView",
    "Tool",
    "ToolContext",
    "ToolRegistry",
    "ToolSpec",
    "always_asks",
    "denied_path",
    "glob_head",
    "local_call",
    "probe",
    "read_only_call",
    "runs_where",
    "schema",
    "schema_chars",
    "summary_of",
    "truncate",
    "validate_args",
]
