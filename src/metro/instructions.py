"""Instructions: the METRO.md hierarchy (CLAUDE.md as the fallback), project rules, @imports, memory — from metro's own dirs.

The user level is metro's home (`~/.metro`, `METRO_DIR`): its `METRO.md` is the global file, the
per-project memory is `projects/<slug>/memory/`. The instructions file is `METRO.md` — Claude Code's
`CLAUDE.md` is the fallback where metro's is not (a repo keeps working through either). In a project
metro reads `.metro/` first and then
Claude Code's `.claude/` (`config.project_dirs`), so a repo's existing files keep working.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from metro.config import claude_dir, expand_path, metro_dir, project_dirs, project_slug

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
    # metro's own file is METRO.md; Claude Code's CLAUDE.md is the fallback a repo keeps working
    # through. Where both sit in one directory metro's wins: only that one is a candidate (the
    # loaded set is per path, so a copy under the other name is never read twice).
    docs: list[tuple[Path, str]] = [((home or metro_dir()) / "METRO.md", "global")]
    if not docs[0][0].is_file():
        docs[0] = ((home or metro_dir()) / "CLAUDE.md", "global")

    def named(d: Path) -> Path:
        own = d / "METRO.md"
        return own if own.is_file() else d / "CLAUDE.md"

    cwd = cwd.resolve()
    # Claude Code's user-level file is its global one, not a project's: a project under $HOME has
    # ~/.claude on its ancestor walk, and metro has its own global — Claude's must not load twice.
    # Both places it can live: its config dir (CLAUDE_CONFIG_DIR) and the default ~/.claude.
    claude_globals = {(d / "CLAUDE.md").resolve() for d in {claude_dir(), Path.home() / ".claude"}}
    # ancestors from the root down to cwd, like Claude Code's lookup; in each the plain file, then
    # the ones in a config dir (metro's, Claude Code's)
    for d in reversed([cwd, *cwd.parents]):
        docs.append((named(d), "project"))
        docs.extend(
            (named(p) if p.name == ".metro" else p / "CLAUDE.md", "project")
            for p in project_dirs(d)
            if (p / "CLAUDE.md").resolve() not in claude_globals
        )
    docs.append((cwd / "CLAUDE.local.md", "local"))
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
