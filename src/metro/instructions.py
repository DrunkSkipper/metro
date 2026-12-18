"""Instructions: the METRO.md hierarchy, project rules, @imports, memory — from metro's own dirs.

The user level is metro's home (`~/.metro`, `METRO_DIR`): its `METRO.md` is the global file, and its
`memory/` the global memory — what is true of the user and of how to work in any project. A project's own
memory is the project's: `<repository>/.metro/memory` (2026-12-11, the user: ".metro dir inside project
should be used for all notes, scratch scripts & memos regarding particular project"; "global memory & stuff
still goes to ~/.metro"). Until that day it lived under the home, at `projects/<slug>/memory`, and
`migrate_memory` moves what is there once. The instructions file is `METRO.md`, and only that:
another tool's `CLAUDE.md` is not read, neither as the global file nor as a project's (2026-12-05,
the user — a repo that works under metro does so through its own `METRO.md`). In a project the
config dir is `.metro/` (`config.project_dirs`): its `METRO.md`, its `rules/` and its `memory/`.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from metro.config import expand_path, metro_dir, project_dirs, project_slug, repo_root

# `@path` import tokens: ~/, ./, ../, /abs or relative with a slash; emails and inline code excluded
_IMPORT_RE = re.compile(r"(?<![\w`])@(~[^\s`]+|\.{0,2}/[^\s`]+|[\w.-]+/[\w./-]+)")


@dataclass
class LoadedDoc:
    path: Path
    text: str
    kind: str  # global | project | local | rule


def slug(path: Path) -> str:
    """The project-directory slug (Claude Code's): `config.project_slug`, shared with the trust marker —
    where the memory lived under the home until 2026-12-11."""
    return project_slug(path)


def memory_dir(cwd: Path, home: Path | None = None) -> Path:
    """A project's memory: `<repository>/.metro/memory` — the repository's top directory (`config.repo_root`:
    a subdirectory's is the repository's, a linked worktree's the main tree's), so `utils/cli` grows no
    `.metro/` of its own and one repository has one memory. `home` is accepted for the caller's symmetry
    and not used: the memory is the project's own since 2026-12-11 (it was `home/projects/<slug>/memory`)."""
    del home
    return repo_root(cwd) / ".metro" / "memory"


def global_memory_dir(home: Path | None = None) -> Path:
    """The global memory: `~/.metro/memory`, read in every project — the user's own facts and ways of
    working, which are no project's."""
    return (home or metro_dir()) / "memory"


def _read_index(d: Path) -> str | None:
    p = d / "MEMORY.md"
    return p.read_text() if p.is_file() else None


MEMORY_HEADING = "## Project memory ({path})"  # the index's heading in a prompt: `prompt_memory_dir` reads the path back


def prompt_memory_dir(prompt: str) -> Path | None:
    """The project memory a composed prompt names — the path in its index's heading — or None when the
    prompt carries no memory index. A session resumed on a prompt composed before the memory moved
    (2026-12-11) names the old place, and a write there is refused: `app.resume_runtime` says so."""
    prefix, _, _ = MEMORY_HEADING.partition("{path}")
    for line in prompt.split("\n"):
        if line.startswith(prefix) and line.endswith(")"):
            return Path(line[len(prefix) : -1])
    return None


def load_memory_index(cwd: Path, home: Path | None = None) -> str | None:
    """`MEMORY.md` of the project's memory and of the global one, each under its own heading — the
    project's first (nearer the work), the global's under it. None when neither exists."""
    parts = [
        f"## {title}\n\n{text.strip()}"
        for title, text in (
            (MEMORY_HEADING.format(path=memory_dir(cwd, home))[3:], _read_index(memory_dir(cwd, home))),
            (f"Global memory ({global_memory_dir(home)})", _read_index(global_memory_dir(home))),
        )
        if text
    ]
    return "\n\n".join(parts) if parts else None


def migrate_memory(cwd: Path, home: Path | None = None, notes: list[str] | None = None) -> list[Path]:
    """The memory that lived under the home until 2026-12-11 (`projects/<slug>/memory`) is moved into
    the project's `.metro/memory`, once per project: every file the new place does not already have
    (a newer one there is never overwritten), the two `MEMORY.md` merged by unique lines. Returns
    what was moved; a failure to move is a note, never a lost file — the old one stays. Outside a
    repository nothing moves: the project's `.metro` would be a stray directory on disk."""
    home = home or metro_dir()
    root = repo_root(cwd)
    if not (root / ".git").exists():
        return []
    # the old place was filed under the directory the session ran in: a repository's root and each of
    # its subdirectories had a slug — and so a memory — of its own. A slug is a path with `/` and `.`
    # turned to `-`, so a sibling's is indistinguishable from a subdirectory's (`metro-probe` beside
    # `metro` and `metro/probe` under it slug alike): the prefix only names candidates, and a candidate
    # is claimed when a directory of the repository has exactly its slug. Only directories as deep as
    # the slug says are tested (its separators count), and never deeper than `MIGRATE_DEPTH`: on pt-ngfw
    # a walk of the whole tree was 165k paths and 9.7 s at every start (measured), its first three levels
    # are 530.
    projects = home / "projects"
    try:
        named = sorted(p.name for p in projects.iterdir()) if projects.is_dir() else []
    except OSError:
        return []
    root_slug = slug(root)
    own = {root_slug, slug(Path(cwd).resolve())}
    candidates = {s for s in named if s not in own and s.startswith(root_slug + "-")}
    # the deepest candidate says how deep to look: its extra `-` are a relative path's separators
    depth = max((s.count("-") - root_slug.count("-") for s in candidates), default=0)
    for d in _dirs_within(root, depth):
        if slug(d) in candidates:
            own.add(slug(d))
    olds = [projects / s / "memory" for s in sorted(own)]
    olds = [d for d in olds if d.is_dir() and not (d / ".migrated").is_file()]
    if not olds:
        return []
    new = root / ".metro" / "memory"
    moved: list[Path] = []
    for old in olds:
        moved += _move_memory(old, new, notes)
    return moved


MIGRATE_DEPTH = 3  # how deep under the repository a directory's old memory is looked for


def _dirs_within(root: Path, extra_separators: int) -> Iterator[Path]:
    """The directories under `root` whose slug holds at most `extra_separators` more `-` than the root's
    (each `/` or `.` of a relative path is one), breadth-first and never past `MIGRATE_DEPTH` levels:
    what the old memories' names say could exist. `.git`, `.metro` and the like are skipped."""
    frontier = [(root, 0)]
    while frontier:
        d, depth = frontier.pop()
        if depth >= MIGRATE_DEPTH or depth >= extra_separators:
            continue
        try:
            children = [c for c in d.iterdir() if c.is_dir() and not c.name.startswith(".")]
        except OSError:
            continue
        for c in children:
            yield c
            frontier.append((c, depth + 1))


def _move_memory(old: Path, new: Path, notes: list[str] | None) -> list[Path]:
    """One old memory directory into the project's: every file the new place does not already have (a newer
    one there is never overwritten), the two `MEMORY.md` merged by unique lines. A failure is a note, never
    a lost file — the old one stays."""
    moved: list[Path] = []
    try:
        new.mkdir(parents=True, exist_ok=True)
        for src in sorted(old.iterdir()):
            if not src.is_file():
                continue
            dst = new / src.name
            if src.name == "MEMORY.md":
                lines = dst.read_text().splitlines() if dst.is_file() else []
                seen = set(lines)
                old_lines = src.read_text().splitlines()
                dst.write_text("\n".join([*lines, *(ln for ln in old_lines if ln not in seen)]) + "\n")
                if set(old_lines) <= set(dst.read_text().splitlines()):  # every pointer is in the new index
                    src.unlink()  # …so the old copy is a duplicate: gone, and the old directory can go with it
            elif not dst.exists():
                shutil.move(str(src), str(dst))
            # one already there is the project's own, newer: kept, and named so the start can say so
            moved.append(dst)
        if not any(old.iterdir()):
            shutil.rmtree(old, ignore_errors=True)  # empty now: gone, marker and all
        else:
            (old / ".migrated").write_text("")  # a newer file was left behind: never swept again
    except OSError as e:
        if notes is not None:
            notes.append(f"memory: not moved into {new} — {e.__class__.__name__}")
    return moved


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


BRIEF = "METRO.brief.md"  # a METRO.md's distillate, beside it: the context carries the brief when one is there


def brief_of(doc: Path) -> Path | None:
    """The brief beside a `METRO.md` — `METRO.brief.md` in the same directory — when one exists. The full
    file stays the reference the model reads on demand; only what is composed into the context changes
    (2026-12-19, the user: "instead of using metro.md as context, create a separate file, use metro as at is
    standing, but the context will go from a distilled file")."""
    p = doc.parent / BRIEF
    return p if p.is_file() else None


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
        brief = brief_of(path)  # a distillate beside the file: the context carries it, the file stays the reference
        docs.append(LoadedDoc(path, expand_imports((brief or path).read_text(), path), kind))
    return docs


def render_instructions(docs: list[LoadedDoc]) -> str:
    return "\n".join(f"# Instructions from {d.path}\n\n{d.text.strip()}\n" for d in docs)
