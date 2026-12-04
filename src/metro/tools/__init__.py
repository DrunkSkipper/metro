"""Tool protocol, context, registry and shared helpers. The model proposes; tools execute.

Risk classes drive permission defaults: read-only tools run without asking and may run concurrently.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from textwrap import dedent
from typing import Any, Protocol, runtime_checkable

from metro.types import ToolOutput, ToolSpec

_LINE = re.compile(r"[^\n\r]*\S[^\n\r]*")  # a non-blank line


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


def validate_args(tool: Tool, args: Any) -> str | None:
    """Required keys + basic JSON-Schema type check on untrusted model output."""
    if not isinstance(args, dict):
        return f"tool input is not an object: {args!r}"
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
        return None, f"path escapes the write roots: {arg}"


@runtime_checkable
class Tool(Protocol):
    name: str
    description: str
    input_schema: dict[str, Any]
    is_read_only: bool

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput: ...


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

    def names(self) -> list[str]:
        return sorted(self._tools)

    def specs(self) -> list[ToolSpec]:
        # sorted by name: a deterministic tool order keeps the cached prefix stable
        return [ToolSpec(t.name, t.description, t.input_schema) for _, t in sorted(self._tools.items())]

    def __len__(self) -> int:
        return len(self._tools)

    def __iter__(self):
        return iter(self._tools.values())


__all__ = [
    "Probe",
    "Tool",
    "ToolContext",
    "ToolRegistry",
    "ToolSpec",
    "probe",
    "schema",
    "summary_of",
    "truncate",
    "validate_args",
]
