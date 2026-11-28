"""Claude Code-compatible instructions: the CLAUDE.md hierarchy, .claude/rules, @imports, memory.

Same files Claude Code loads, in the same order, so both tools share one set of standing
instructions.
Memory uses the very same per-project directory (`~/.claude/projects/<slug>/memory/`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from metro.config import claude_dir, expand_path

# `@path` import tokens: ~/, ./, ../, /abs or relative with a slash; emails and inline code excluded
_IMPORT_RE = re.compile(r"(?<![\w`])@(~[^\s`]+|\.{0,2}/[^\s`]+|[\w.-]+/[\w./-]+)")


@dataclass
class LoadedDoc:
    path: Path
    text: str
    kind: str  # global | project | local | rule


def slug(path: Path) -> str:
    """Claude Code's project-directory slug: absolute path with / and . replaced by '-'."""
    return str(path.resolve()).replace("/", "-").replace(".", "-")


def memory_dir(cwd: Path, claude: Path | None = None) -> Path:
    return (claude or claude_dir()) / "projects" / slug(cwd) / "memory"


def candidate_docs(cwd: Path, claude: Path | None = None) -> list[tuple[Path, str]]:
    claude = claude or claude_dir()
    docs: list[tuple[Path, str]] = [(claude / "CLAUDE.md", "global")]
    cwd = cwd.resolve()
    # ancestors from the root down to cwd, like Claude Code's lookup
    for d in reversed([cwd, *cwd.parents]):
        docs.append((d / "CLAUDE.md", "project"))
        docs.append((d / ".claude" / "CLAUDE.md", "project"))
    docs.append((cwd / "CLAUDE.local.md", "local"))
    docs.extend((p, "rule") for p in sorted((cwd / ".claude" / "rules").glob("*.md")))
    return docs


def expand_imports(text: str, base: Path, depth: int = 1) -> str:
    """Inline `@path` imports relative to `base`; one level of nesting, missing files left as-is."""

    def repl(m: re.Match[str]) -> str:
        token = m.group(1)
        target = expand_path(token) if token.startswith("~") else (base.parent / token).resolve()
        if not target.is_file():
            return m.group(0)
        inner = target.read_text()
        if depth > 0:
            inner = expand_imports(inner, target, depth - 1)
        return f"<!-- from {target} -->\n{inner.strip()}\n"

    return _IMPORT_RE.sub(repl, text)


def load_instructions(cwd: Path, claude: Path | None = None) -> list[LoadedDoc]:
    seen: set[Path] = set()
    docs: list[LoadedDoc] = []
    for path, kind in candidate_docs(cwd, claude):
        if not path.is_file():
            continue
        real = path.resolve()
        if real in seen:
            continue
        seen.add(real)
        docs.append(LoadedDoc(path, expand_imports(path.read_text(), path), kind))
    return docs


def render_instructions(docs: list[LoadedDoc]) -> str:
    return "\n".join(f"# Instructions from {d.path}\n\n{d.text.strip()}\n" for d in docs)


def load_memory_index(cwd: Path, claude: Path | None = None) -> str | None:
    p = memory_dir(cwd, claude) / "MEMORY.md"
    return p.read_text() if p.is_file() else None
