"""Sub-agent definitions: a named agent with a prompt, a model and a step budget of its own.

Claude Code's layout, metro's dirs: `~/.metro/agents/<name>.md` (the user's) and `<project>/.metro/agents/<name>.md`
(the project's — it wins on a name clash). The front-matter names what the `Agent` tool takes per call —
`description`, `model` (`fast` or `main`, the classifier's resolution reused), `max_turns` — and the body is the
prompt, which comes *before* the brief a call gives: the definition says how to look, the call says what for.
Until 2026-12-12 the `Agent` tool took a free-text brief alone (the harness gaps note's G6).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from metro.skills import parse_frontmatter


@dataclass(slots=True)
class AgentDef:
    """One definition. `model` is `fast` or `main` (the word the provider's own names resolve from, never an id)."""

    name: str
    description: str
    prompt: str
    model: str = "main"  # `fast`: an inventory — cheap, and good enough to list; `main`: a judgement
    max_turns: int | None = None  # None: the call's, under the tool's cap
    tools: list[str] = field(default_factory=list)  # None in the file = the read-only set; named = that subset
    source: str = "user"  # user | project
    path: Path | None = None


def _load(path: Path, *, source: str) -> AgentDef | None:
    try:
        meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    name = str(meta.get("name") or path.stem)
    if not name.replace("-", "").replace("_", "").isalnum():
        return None
    model = str(meta.get("model") or "main").strip().lower()
    turns = meta.get("max-turns") or meta.get("max_turns")
    try:
        max_turns = max(1, int(turns)) if turns is not None else None
    except (TypeError, ValueError):
        max_turns = None
    tools = meta.get("tools")
    if isinstance(tools, str):
        tools = [t.strip() for t in tools.split(",") if t.strip()]
    return AgentDef(
        name=name,
        description=str(meta.get("description") or "").strip(),
        prompt=body.strip(),
        model=model if model in ("fast", "main") else "main",
        max_turns=max_turns,
        tools=[str(t) for t in tools] if isinstance(tools, list) else [],
        source=source,
        path=path,
    )


def discover(cwd: Path, home: Path) -> dict[str, AgentDef]:
    """The definitions by name: the user's under `home/agents/`, the project's under `<repo>/.metro/agents/` and
    `<cwd>/.metro/agents/` — a project's wins on a clash (as its skills do). A malformed file is skipped, never
    an error: an agent is the model's to pick, and a broken one must not stop a session."""
    out: dict[str, AgentDef] = {}
    for base, source in _bases(cwd, home):
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.md")):
            loaded = _load(path, source=source)
            if loaded is not None:
                out[loaded.name] = loaded
    return out


def _bases(cwd: Path, home: Path) -> list[tuple[Path, str]]:
    """The user's `home/agents/`, then the project's `<repo>/.metro/agents/` and `<cwd>/.metro/agents/` —
    the later wins on a name clash. `repo_root` runs git (a subprocess, reaped by the loop's close): asked
    once per discovery, and only for the directories that are not the cwd's own."""
    from metro.config import repo_root

    bases: list[tuple[Path, str]] = [(home / "agents", "user")]
    seen: set[Path] = set()
    for d in (repo_root(cwd), cwd):
        base = d / ".metro" / "agents"
        if base not in seen:
            seen.add(base)
            bases.append((base, "project"))
    return bases


def listing(defs: dict[str, AgentDef]) -> str:
    """What the `Agent` tool's description names (composed once per session with the prompt: stable)."""
    if not defs:
        return ""
    rows = []
    for name, d in sorted(defs.items()):
        budget = f", at most {d.max_turns} steps" if d.max_turns else ""
        what = f" — {d.description}" if d.description else ""
        rows.append(f"`{name}` (model: {d.model}{budget}){what}")
    return "Defined agents (`agent`): " + "; ".join(rows) + "."
