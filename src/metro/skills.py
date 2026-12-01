"""Claude Code-compatible skills: user/project/plugin discovery, frontmatter, loading.

Same locations Claude Code uses (~/.claude/skills, <cwd>/.claude/skills, enabled plugins), so one
set of skills serves both tools. Skills are plain SKILL.md instructions the `Skill` tool loads.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from metro.config import claude_dir

_MAX_DEPTH = 3  # skills/<name>/SKILL.md or skills/<group>/<name>/SKILL.md


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    body: str
    source: str  # user | project | plugin
    plugin: str | None = None
    argument_hint: str = ""
    disable_model_invocation: bool = False
    user_invocable: bool = True
    frontmatter: dict[str, Any] = field(default_factory=dict)

    @property
    def qualified_name(self) -> str:
        return f"{self.plugin}:{self.name}" if self.plugin else self.name

    @property
    def base_dir(self) -> Path:
        return self.path.parent


_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")


def _coerce(raw: str) -> Any:
    value = raw.strip()
    if value in ("true", "True"):
        return True
    if value in ("false", "False"):
        return False
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    try:
        return int(value)
    except ValueError:
        return value


def _parse_yamlish(lines: list[str]) -> dict[str, Any]:
    """Enough YAML for SKILL.md frontmatter: scalars, `>`/`|` blocks, `- item` lists."""
    data: dict[str, Any] = {}
    key: str | None = None
    first = ""
    cont: list[str] = []

    def flush() -> None:
        nonlocal key, first, cont
        if key is None:
            return
        stripped = [ln.strip() for ln in cont]
        if first in (">", "|", ">-", "|-"):
            data[key] = " ".join(stripped) if first.startswith(">") else "\n".join(stripped)
        elif cont and all(ln.startswith("- ") for ln in stripped):
            data[key] = [_coerce(ln[2:]) for ln in stripped]
        elif cont:
            data[key] = " ".join([first, *stripped]) if first else " ".join(stripped)
        else:
            data[key] = _coerce(first)
        key, first, cont = None, "", []

    for ln in lines:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        m = _KEY_RE.match(ln)
        if m and not ln.startswith(" "):
            flush()
            key, first = m.group(1), m.group(2)
        else:
            cont.append(ln)
    flush()
    return data


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        return {}, text
    return _parse_yamlish(lines[1:end]), "\n".join(lines[end + 1 :]).lstrip("\n")


def load_skill(path: Path, *, source: str, plugin: str | None = None) -> Skill:
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    heading = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
    return Skill(
        name=str(meta.get("name") or path.parent.name),
        description=str(meta.get("description") or heading),
        path=path,
        body=body,
        source=source,
        plugin=plugin,
        argument_hint=str(meta.get("argument-hint") or ""),
        disable_model_invocation=bool(meta.get("disable-model-invocation", False)),
        user_invocable=bool(meta.get("user-invocable", True)),
        frontmatter=meta,
    )


def _load_tree(base: Path, *, source: str, plugin: str | None = None) -> list[Skill]:
    if not base.is_dir():
        return []
    skills = []
    for path in sorted(base.rglob("SKILL.md")):
        if len(path.relative_to(base).parts) > _MAX_DEPTH:
            continue
        try:
            skills.append(load_skill(path, source=source, plugin=plugin))
        except (OSError, UnicodeDecodeError):
            continue
    return skills


def _enabled_plugins(claude: Path) -> dict[str, bool]:
    try:
        settings = json.loads((claude / "settings.json").read_text())
    except (OSError, ValueError):
        return {}
    enabled = settings.get("enabledPlugins") or {}
    return {k: bool(v) for k, v in enabled.items()} if isinstance(enabled, dict) else {}


class SkillRegistry:
    def __init__(self, skills: list[Skill]) -> None:
        self._skills: dict[str, Skill] = {}
        for s in skills:
            self._skills[s.qualified_name] = s

    @classmethod
    def discover(cls, cwd: Path, claude: Path | None = None) -> SkillRegistry:
        claude = claude or claude_dir()
        cwd = cwd.resolve()
        skills = _load_tree(claude / "skills", source="user")
        # project skills win over user skills on a name clash (later assignment replaces)
        skills += _load_tree(cwd / ".claude" / "skills", source="project")
        try:
            manifest = json.loads((claude / "plugins" / "installed_plugins.json").read_text())
            enabled = _enabled_plugins(claude)
        except (OSError, ValueError):
            manifest, enabled = {}, {}
        for key, entries in (manifest.get("plugins") or {}).items():
            if enabled.get(key) is not True:
                continue
            plugin = key.split("@")[0]
            for entry in entries if isinstance(entries, list) else [entries]:
                install = entry.get("installPath") if isinstance(entry, dict) else None
                if install:
                    skills += _load_tree(Path(install) / "skills", source="plugin", plugin=plugin)
        return cls(skills)

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def all(self) -> list[Skill]:
        return [self._skills[k] for k in sorted(self._skills)]

    def model_listing(self) -> list[tuple[str, str]]:
        return [(s.qualified_name, s.description) for s in self.all() if not s.disable_model_invocation]

    def for_user(self, name: str) -> Skill | None:
        """What `/name args` may load: a `user-invocable` skill (the default)."""
        skill = self.get(name)
        return skill if skill is not None and skill.user_invocable else None

    def for_model(self, name: str) -> Skill | None:
        """What the `Skill` tool may load for the model: one not marked `disable-model-invocation`."""
        skill = self.get(name)
        return skill if skill is not None and not skill.disable_model_invocation else None

    def load(self, skill: Skill, args: str = "") -> str:
        text = f"Base directory for this skill: {skill.base_dir}\n\n{skill.body}"
        if "$ARGUMENTS" in text:
            text = text.replace("$ARGUMENTS", args)
        if args:
            text += f"\n\n# Arguments\n{args}"
        return text

    def __len__(self) -> int:
        return len(self._skills)
