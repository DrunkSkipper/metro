"""Instructions: the METRO.md hierarchy, project rules, @imports, memory — from metro's own dirs.

The user level is metro's home (`~/.metro`, `METRO_DIR`): its `METRO.md` is the global file, the
per-project memory is `projects/<slug>/memory/`. The instructions file is `METRO.md`, and only that:
another tool's `CLAUDE.md` is not read, neither as the global file nor as a project's (2026-12-05,
the user — a repo that works under metro does so through its own `METRO.md`). In a project the
config dir is `.metro/` (`config.project_dirs`): its `METRO.md` and its `rules/`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from metro.config import expand_path, metro_dir, project_dirs, project_slug

# `@path` import tokens: ~/, ./, ../, /abs or relative with a slash; emails and inline code excluded
_IMPORT_RE = re.compile(r"(?<![\w`])@(~[^\s`]+|\.{0,2}/[^\s`]+|[\w.-]+/[\w./-]+)")


@dataclass
class LoadedDoc:
    path: Path
    text: str
    kind: str  # global | project | local | rule


def slug(path: Path) -> str:
    """The project-directory slug (Claude Code's): `config.project_slug`, shared with the trust marker."""
    return project_slug(path)


def memory_dir(cwd: Path, home: Path | None = None) -> Path:
    return (home or metro_dir()) / "projects" / slug(cwd) / "memory"


def candidate_docs(cwd: Path, home: Path | None = None) -> list[tuple[Path, str]]:
    # metro's own file is METRO.md, and nothing else: no fallback to another tool's (the user,
    # 2026-12-05). The loaded set is per path.
    docs: list[tuple[Path, str]] = [((home or metro_dir()) / "METRO.md", "global")]

    cwd = cwd.resolve()
    # ancestors from the root down to cwd, like the lookup it follows; in each the plain file, then
    # the one in a config dir (metro's `.metro`)
    for d in reversed([cwd, *cwd.parents]):
        docs.append((d / "METRO.md", "project"))
        docs.extend((p / "METRO.md", "project") for p in project_dirs(d))
    docs.append((cwd / "METRO.local.md", "local"))
    for d in project_dirs(cwd):
        docs.extend((p, "rule") for p in sorted((d / "rules").glob("*.md")))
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


def load_instructions(cwd: Path, home: Path | None = None) -> list[LoadedDoc]:
    seen: set[Path] = set()
    docs: list[LoadedDoc] = []
    for path, kind in candidate_docs(cwd, home):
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


def load_memory_index(cwd: Path, home: Path | None = None) -> str | None:
    p = memory_dir(cwd, home) / "MEMORY.md"
    return p.read_text() if p.is_file() else None
